"""Read through the web service behind the official CeLOE LMS app.

It opens no Moodle session, so calls are fast, run in parallel and never sign a browser out.
"""

import base64
import hashlib
import logging
import os
import secrets
from contextlib import suppress

import requests

from ..auth.cache import SessionCache
from ..auth.exam_mode import protection
from . import cache
from .config import LMS_DOMAIN, USER_AGENT
from .responses import AccessDenied
from .transport import RestrictedSession

log = logging.getLogger(__name__)
ROOT = f"https://{LMS_DOMAIN}"
# The token itself could also submit work. Nothing outside this list is ever sent.
READS = frozenset({"message_popup_get_popup_notifications"})
TOKEN_TTL = 7 * cache.DAY
RETRY_TTL = cache.HOUR / 6
_PREFIX = "moodlemobile://token="
_KEY = ("mobile-token", "current")
store = SessionCache(name="mobile-token")
# Shared between calls, because a new TLS connection costs more than the call itself.
_adapter = requests.adapters.HTTPAdapter(pool_maxsize=8)


class MobileError(RuntimeError):
    """Safe to log. Holds a Moodle error code or an exception name."""


def _request_token(client):
    """LMS returns the account's existing app token, or creates one.
    Never revoke it: the phone app uses the same token.
    """
    passport = secrets.token_hex(16)
    response = client.get(
        "/admin/tool/mobile/launch.php",
        params={
            "service": "moodle_mobile_app",
            "passport": passport,
            "urlscheme": "moodlemobile",
        },
        allow_redirects=False,
    )
    location = response.headers.get("Location") or ""
    if not location.startswith(_PREFIX):
        raise MobileError("no token")
    try:
        encoded = location.removeprefix(_PREFIX)
        signature, token, *_ = (
            base64.b64decode(encoded + "=" * (-len(encoded) % 4)).decode("ascii").split(":::")
        )
    except ValueError:
        raise MobileError("unreadable token") from None
    expected = hashlib.md5((ROOT + passport).encode(), usedforsecurity=False).hexdigest()
    if signature != expected or not token.isalnum():
        raise MobileError("invalid token")
    return token


def _token(client):
    token = cache.get(_KEY)
    if token is None:
        # An injected session is isolated from the local account, so its token stays in memory.
        persist = os.getenv("LMS_MOODLE_SESSION") is None
        if persist and cache.owner() is None:
            client.get_sesskey()
        owner = cache.owner()
        token = _saved(owner) if persist and owner else None
        if token is None:
            try:
                token = _request_token(client)
            except (MobileError, AccessDenied, requests.RequestException) as exc:
                # Don't repeat a failing request on every call.
                cache.put(_KEY, "", RETRY_TTL)
                raise MobileError(_reason(exc)) from None
            if persist and owner:
                # A read-only disk only means asking again after a restart.
                with suppress(OSError), store.lock():
                    store.write(f"{owner}:{token}")
        cache.put(_KEY, token, TOKEN_TTL)
    if not token:
        raise MobileError("no token")
    return token


def _saved(owner):
    saved = None
    with suppress(OSError):
        saved = store.read()
    user, _, token = (saved or "").partition(":")
    return token if user == owner and token.isalnum() else None


def _forget():
    cache.forget(_KEY[0])
    if os.getenv("LMS_MOODLE_SESSION") is None:
        with suppress(OSError):
            store.path.unlink(missing_ok=True)


def _reason(exc):
    return str(exc) if isinstance(exc, MobileError) else type(exc).__name__


def _call(token, function, args):
    if function not in READS:
        raise ValueError(f"Not an allowed read: {function}")
    session = RestrictedSession(LMS_DOMAIN)
    session.mount("https://", _adapter)
    session.headers["User-Agent"] = USER_AGENT
    # The token goes in the body, because URLs end up in logs.
    response = session.post(
        f"{ROOT}/webservice/rest/server.php",
        data={
            **args,
            "wstoken": token,
            "wsfunction": function,
            "moodlewsrestformat": "json",
        },
        allow_redirects=False,
        timeout=10,
    )
    if response.status_code != 200:
        raise MobileError(f"HTTP {response.status_code}")
    try:
        data = response.json()
    except ValueError:
        raise MobileError("not JSON") from None
    if isinstance(data, dict) and "exception" in data:
        raise MobileError(str(data.get("errorcode")))
    return data


def read(client, function, args):
    """Call a read-only function with scalar args. Use the web session if the app service fails."""
    if protection() is None:
        try:
            try:
                return _call(_token(client), function, args)
            except MobileError as exc:
                if str(exc) != "invalidtoken":
                    raise
                _forget()
                return _call(_token(client), function, args)
        except (MobileError, requests.RequestException) as exc:
            log.warning(
                "Mobile API failed for %s (%s). Used the web session.", function, _reason(exc)
            )
    return client.call_ajax(function, args)
