"""Telkom's Moodle-initiated Microsoft sign-in using a configured SSO session."""

import json
import os
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from ..core.config import LMS_DOMAIN, LMS_OIDC_URL, USER_AGENT
from ..core.transport import RestrictedSession, checked_host
from .cache import valid_token

CONFIG_PATH = Path.home() / ".config" / "lms-telkom-mcp" / "config.json"
LOGIN_HOST = "login.microsoftonline.com"


class LoginRequired(RuntimeError):
    """The configured login could not finish SSO without user interaction."""


def configured_session() -> str:
    value = os.getenv("ESTSAUTHPERSISTENT")
    if value is None:
        try:
            if CONFIG_PATH.stat().st_mode & 0o077:
                raise LoginRequired
            config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise LoginRequired from None
        value = config.get("estsauthpersistent") if isinstance(config, dict) else None
    if not isinstance(value, str) or not valid_token(value):
        raise LoginRequired
    return value


def sign_in() -> str:
    with RestrictedSession(LMS_DOMAIN, LOGIN_HOST) as session:
        session.headers["User-Agent"] = USER_AGENT
        session.cookies.set(
            "ESTSAUTHPERSISTENT", configured_session(), domain=LOGIN_HOST, secure=True
        )
        response = session.get(LMS_OIDC_URL, timeout=15)
        response.raise_for_status()
        if checked_host(response.url) != LOGIN_HOST:
            raise LoginRequired
        form = BeautifulSoup(response.text, "html.parser").find("form", action=True)
        if not form or form.get("method", "").lower() != "post":
            raise LoginRequired
        callback = urljoin(response.url, form["action"])
        if (
            checked_host(callback) != LMS_DOMAIN
            or urlsplit(callback).path.rstrip("/") != "/auth/oidc"
        ):
            raise LoginRequired
        fields = {i["name"]: i.get("value", "") for i in form.select("input[name]")}
        if not fields.get("code") or not fields.get("state"):
            raise LoginRequired
        result = session.post(callback, data=fields, timeout=15)
        result.raise_for_status()
        token = session.cookies.get("MoodleSession", domain=LMS_DOMAIN)
        if not token:
            raise LoginRequired
        return token
