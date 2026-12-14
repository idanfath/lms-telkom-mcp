"""Read through the web service behind the official CeLOE LMS app.

It opens no Moodle session, so calls are fast, run in parallel and never sign a browser out.
"""

import base64
import hashlib
import logging
import os
import secrets
import threading
from contextlib import suppress

import requests

from ..auth.cache import SessionCache
from ..auth.exam_mode import protection
from . import cache
from .client import LMSClient
from .config import LMS_DOMAIN, USER_AGENT
from .responses import AccessDenied
from .transport import RestrictedSession

log = logging.getLogger(__name__)
ROOT = f"https://{LMS_DOMAIN}"
# The token itself could also submit work. Nothing outside this list is ever sent.
READS = frozenset(
    {
        "message_popup_get_popup_notifications",
        "core_course_get_enrolled_courses_by_timeline_classification",
        "core_course_get_courses_by_field",
        "core_calendar_get_action_events_by_timesort",
        "core_calendar_get_calendar_monthly_view",
        "mod_assign_get_assignments",
        "mod_assign_get_submission_status",
        "core_course_get_contents",
        "mod_quiz_get_user_attempts",
        "mod_quiz_get_quiz_access_information",
    }
)
_SERVICE_ERRORS = frozenset(
    {
        "invalidtoken",
        "no token",
        "unreadable token",
        "invalid token",
        "exam mode",
        "not JSON",
        "servicenotavailable",
        "webservicenotavailable",
        "accessexception",
    }
)
TOKEN_TTL = 7 * cache.DAY
RETRY_TTL = cache.HOUR / 6
_PREFIX = "moodlemobile://token="
_KEY = ("mobile-token", "current")
store = SessionCache(name="mobile-token")
# Shared between calls, because a new TLS connection costs more than the call itself.
_adapter = requests.adapters.HTTPAdapter(pool_maxsize=8)
_token_lock = threading.Lock()
_token_gen = 0


class MobileError(RuntimeError):
    """Safe to log. Holds a Moodle error code or an exception name."""

    def __init__(self, code, *, service=False):
        super().__init__(code)
        self.service = service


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


def _token(client, failed_gen=None):
    global _token_gen
    with _token_lock:
        token = cache.get(_KEY)
        if failed_gen is not None and failed_gen == _token_gen:
            _forget()
            token = None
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
                    _token_gen += 1
                    raise MobileError(reason(exc), service=True) from None
                if persist and owner:
                    # A read-only disk only means asking again after a restart.
                    with suppress(OSError), store.lock():
                        store.write(f"{owner}:{token}")
            cache.put(_KEY, token, TOKEN_TTL)
            _token_gen += 1
        if not token:
            raise MobileError("no token", service=True)
        return token, _token_gen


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


def reason(exc):
    return str(exc) if isinstance(exc, MobileError) else type(exc).__name__


def is_service_error(exc):
    """True when the app token or service itself failed rather than one item."""
    if isinstance(exc, requests.RequestException):
        return True
    if not isinstance(exc, MobileError):
        return False
    code = str(exc)
    return exc.service or code in _SERVICE_ERRORS or code.startswith("HTTP ")


def _flatten(args, prefix=""):
    flat = {}
    if isinstance(args, dict):
        items = args.items()
    elif isinstance(args, (list, tuple)):
        items = enumerate(args)
    else:
        if args is not None and prefix:
            flat[prefix] = int(args) if isinstance(args, bool) else args
        return flat
    for key, value in items:
        name = f"{prefix}[{key}]" if prefix else str(key)
        if value is None:
            continue
        if isinstance(value, (dict, list, tuple)):
            flat.update(_flatten(value, name))
        else:
            flat[name] = int(value) if isinstance(value, bool) else value
    return flat


def _call(token, function, args):
    if function not in READS:
        raise ValueError(f"Not an allowed read: {function}")
    session = RestrictedSession(LMS_DOMAIN)
    session.mount("https://", _adapter)
    session.headers["User-Agent"] = USER_AGENT
    # The token goes in the body, because URLs end up in logs.
    try:
        response = session.post(
            f"{ROOT}/webservice/rest/server.php",
            data={
                **_flatten(args),
                "wstoken": token,
                "wsfunction": function,
                "moodlewsrestformat": "json",
            },
            allow_redirects=False,
            timeout=10,
        )
    except requests.RequestException as exc:
        raise MobileError(reason(exc), service=True) from None
    if response.status_code != 200:
        raise MobileError(f"HTTP {response.status_code}", service=True)
    try:
        data = response.json()
    except ValueError:
        raise MobileError("not JSON", service=True) from None
    if isinstance(data, dict) and "exception" in data:
        raise MobileError(str(data.get("errorcode")))
    return data


def call(client, function, args=None):
    """Call an allowlisted read-only function, raising MobileError on failure."""
    if function not in READS:
        raise ValueError(f"Not an allowed read: {function}")
    if protection() is not None:
        raise MobileError("exam mode", service=True)
    if not isinstance(client, LMSClient):
        raise MobileError("no token", service=True)
    token, gen = _token(client)
    try:
        return _call(token, function, args)
    except MobileError as exc:
        if str(exc) != "invalidtoken":
            raise
        token, _ = _token(client, failed_gen=gen)
        return _call(token, function, args)


def read(client, function, args=None):
    """Call an allowlisted read-only function. Use the web session if the app service fails."""
    if function not in READS:
        raise ValueError(f"Not an allowed read: {function}")
    if protection() is None:
        try:
            return call(client, function, args)
        except (MobileError, requests.RequestException) as exc:
            log.warning(
                "Mobile API failed for %s (%s). Used the web session.", function, reason(exc)
            )
    return client.call_ajax(function, args)
