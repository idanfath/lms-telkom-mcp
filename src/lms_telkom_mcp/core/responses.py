"""Classify authentication failures before parsers or downloaders see a response."""

import re
from urllib.parse import urlsplit

import requests


class SessionExpired(RuntimeError):
    """The current Moodle session can no longer be used."""


class AccessDenied(RuntimeError):
    """The account lacks permission. Refreshing the session won't help."""


_LOGIN_PAGE = re.compile(
    r"""<(?:body|form)\b[^>]*\bid=["'](?:page-login-index|login)["']"""
    r"""|<body\b[^>]*\bclass=["'][^"']*\bnotloggedin\b"""
    r"""|<(?:title|h[12]|div|p|span)\b[^>]*>\s*you(?: are|'re) not logged in\b""",
    re.IGNORECASE,
)
_EXPIRED_CODES = {
    "requireloginerror",
    "servicerequireslogin",
    "invalidsesskey",
    "sessionerror",
    "notloggedin",
    "sessionexpired",
}


def assert_authenticated_lms_response(res) -> None:
    for response in [*(getattr(res, "history", None) or []), res]:
        for url in (
            response.url,
            response.headers.get("Location") or response.headers.get("location"),
        ):
            if not url:
                continue
            dest = urlsplit(url)
            path = dest.path.lower()
            if dest.hostname == "login.microsoftonline.com" or path.startswith(
                ("/login/", "/auth/oidc")
            ):
                raise SessionExpired("LMS session expired.")
            if path.startswith("/enrol/"):
                raise AccessDenied("Not enrolled in this course or access restricted.")
    if res.status_code == 401:
        raise SessionExpired("LMS session expired.")


def _check_body(response: requests.Response, stream: bool) -> None:
    content_type = response.headers.get("Content-Type", "").lower()
    if ("html" in content_type or (not stream and not content_type)) and _LOGIN_PAGE.search(
        response.text
    ):
        raise SessionExpired("LMS login page returned.")
    if not stream and ("json" in content_type or "ajax" in urlsplit(response.url).path):
        try:
            data = response.json()
        except ValueError:
            return
        for entry in data if isinstance(data, list) else [data]:
            if not isinstance(entry, dict):
                continue
            error = entry.get("exception")
            if not isinstance(error, dict):
                error = entry
            if error.get("errorcode") in _EXPIRED_CODES:
                raise SessionExpired("Moodle rejected the session.")


def check_response(response: requests.Response, *, stream=False, **kwargs) -> None:
    # The requests hook runs on every hop, including before a cross-origin redirect.
    try:
        assert_authenticated_lms_response(response)
        _check_body(response, stream)
        if response.status_code == 403:
            raise AccessDenied("Access denied.")
        response.raise_for_status()
    except (SessionExpired, AccessDenied, requests.RequestException):
        response.close()
        raise
