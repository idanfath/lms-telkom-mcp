"""Open file streams without sharing credentials between Moodle and SharePoint."""

import os
from contextlib import contextmanager
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

from ..auth.exam_mode import ExamBlocked, require_unblocked
from ..auth.oidc import LOGIN_HOST, LoginRequired, configured_session
from ..core.config import LMS_DOMAIN, STORAGE_HOST, USER_AGENT
from ..core.responses import AccessDenied, assert_authenticated_lms_response
from ..core.transport import RestrictedSession, checked_host
from . import file_cache

TENANTS = {"telkomuniversityofficial.sharepoint.com", "telkomuniversityofficial-my.sharepoint.com"}


class FileError(RuntimeError):
    """Safe to display without exposing signed URLs."""


def failure(exc):
    if isinstance(exc, ExamBlocked):
        return "Microsoft sign-in blocked by exam mode"
    if isinstance(exc, FileError):
        return str(exc)
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, AccessDenied):
        return "Access denied"
    if isinstance(exc, requests.Timeout):
        return "Request timed out"
    if isinstance(exc, requests.RequestException):
        return "Network error"
    if isinstance(exc, OSError):
        return "File write failed"
    return "Invalid file or destination"


def sharepoint(url):
    if checked_host(url) not in TENANTS:
        raise FileError("Unsupported SharePoint tenant")
    parts = urlsplit(url)
    if not parts.path.lower().endswith("/download.aspx") and "download=" not in parts.query.lower():
        url = parts._replace(query=(parts.query + "&download=1").lstrip("&")).geturl()
    with RestrictedSession(*TENANTS, LOGIN_HOST) as session:
        session.trust_env = False
        session.headers["User-Agent"] = USER_AGENT
        fields = None
        signed_in = False
        for _ in range(10):
            host = checked_host(url)
            if host not in TENANTS and host != LOGIN_HOST:
                raise FileError("Unsupported SharePoint redirect")
            if host == LOGIN_HOST:
                require_unblocked()
                if not signed_in:
                    if os.getenv("LMS_MOODLE_SESSION") is not None:
                        raise FileError("SharePoint requires Microsoft sign-in")
                    try:
                        cookie = configured_session()
                    except LoginRequired:
                        raise FileError("SharePoint requires Microsoft sign-in") from None
                    session.cookies.set(
                        "ESTSAUTHPERSISTENT", cookie, domain=LOGIN_HOST, secure=True
                    )
                    signed_in = True
            r = session.request(
                "POST" if fields else "GET",
                url,
                data=fields,
                stream=True,
                allow_redirects=False,
                timeout=30,
            )
            fields = None
            if (
                r.status_code == 200
                and host in TENANTS
                and "html" not in r.headers.get("Content-Type", "").lower()
            ):
                return r
            with r:
                if r.is_redirect:
                    url = urljoin(url, r.headers["Location"])
                    continue
                if r.status_code != 200:
                    raise FileError(f"SharePoint HTTP {r.status_code}")
                if host != LOGIN_HOST:
                    raise FileError("SharePoint returned a viewer or sign-in page")
                form = BeautifulSoup(r.text, "html.parser").select_one(
                    "form[method=post i][action]"
                )
                if not form:
                    raise FileError("SharePoint requires interactive Microsoft sign-in")
                url = urljoin(url, form["action"])
                if (
                    checked_host(url) not in TENANTS
                    or urlsplit(url).path.rstrip("/").lower() != "/_forms/default.aspx"
                ):
                    raise FileError("Unexpected SharePoint login callback")
                fields = {i["name"]: i.get("value", "") for i in form.select("input[name]")}
                if not fields.keys() & {"code", "id_token", "wresult"}:
                    raise FileError("Incomplete Microsoft sign-in")
                require_unblocked()
    raise FileError("Too many SharePoint redirects")


def _storage(url):
    """Follow a signed storage link from Moodle without sending any cookie."""
    with RestrictedSession(STORAGE_HOST) as session:
        session.trust_env = False
        session.headers["User-Agent"] = USER_AGENT
        return session.get(url, stream=True, allow_redirects=False, timeout=30)


@contextmanager
def open_file(client, item, opener=sharepoint, **options):
    url = item["url"]
    redirected = False
    for _ in range(8):
        host = checked_host(urljoin(f"https://{LMS_DOMAIN}/", url))
        if host == STORAGE_HOST and redirected:
            r = _storage(url)
        elif host != LMS_DOMAIN or item.get("source") == "sharepoint":
            if not opener:
                raise FileError("SharePoint requires a separate sign-in")
            r = opener(url)
        else:
            r = client.get(url, stream=True, allow_redirects=False, **options)
        try:
            if host == LMS_DOMAIN:
                assert_authenticated_lms_response(r)
                if 300 <= r.status_code < 400 and r.headers.get("Location"):
                    url = urljoin(r.url, r.headers["Location"])
                    redirected = True
                    continue
            if r.status_code != 200:
                raise FileError(f"HTTP {r.status_code}")
            if "html" in r.headers.get("Content-Type", "").lower():
                raise FileError("Unexpected text/html instead of file")
            if host == LMS_DOMAIN:
                r = file_cache.reuse(r)
            yield r
            return
        finally:
            r.close()
    raise FileError("Too many file redirects")


def batch(targets, save, stream_link=None, errors=None):
    errors = list(errors or [])
    results = []
    for item in targets:
        try:
            results.append((stream_link or save)(item))
        except (AccessDenied, OSError, ValueError, FileError, ExamBlocked) as exc:
            errors.append(
                {"filename": item["name"], "cmid": item.get("cmid"), "reason": failure(exc)}
            )
    status = "ready" if stream_link else "downloaded"
    if errors:
        status = "partial" if results else "failed"
    return {
        "status": status,
        "count": len(results),
        "links" if stream_link else "downloaded": results,
        "errors": errors,
    }
