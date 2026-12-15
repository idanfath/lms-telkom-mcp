"""Read-only client for Telkom University's My Tel-U mobile API."""

from __future__ import annotations

import base64
import json
import os
import re
from datetime import date, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Any, Self
from zoneinfo import ZoneInfo

import requests
from filelock import FileLock

from ..auth import oidc
from ..auth.cache import valid_token
from ..core import config as core_config
from ..core.config import CACHE_DIR
from ..core.transport import RestrictedSession

_DEFAULT_CACHE_DIR = CACHE_DIR

MYTELU_HOST = "mobile.telkomuniversity.ac.id"
MYTELU_BASE = f"https://{MYTELU_HOST}"
USER_AGENT = "Dart/3.12 (dart:io)"
APP_VERSION = "15004"
REQUEST_TIMEOUT = 30
CAMPUS_TZ = ZoneInfo("Asia/Jakarta")

# In-memory map of authToken -> numberid (NIM) for the current process.
# Only non-sensitive student IDs are held here; NIK/ssoToken are never stored.
_TOKEN_NIMS: dict[str, str] = {}
_TOKEN_NIMS_LOCK = Lock()

_DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%d %b %Y",
    "%d %B %Y",
    "%d-%b-%Y",
    "%d-%b-%y",
)


class MyTeluError(RuntimeError):
    """Raised when a My Tel-U API request fails."""


class MyTeluAuthError(MyTeluError):
    """Raised when My Tel-U credentials are missing or rejected."""


def current_term(today: date | None = None) -> tuple[str, str]:
    """Return (academic_year_code, semester) for today in Asia/Jakarta.

    Ganjil ("1") spans August through January; genap ("2") spans February through July.
    """
    if today is None:
        now = datetime.now(CAMPUS_TZ)
        year, month = now.year, now.month
    else:
        year, month = today.year, today.month

    if month >= 8:
        y1, sem = year, "1"
    elif month == 1:
        y1, sem = year - 1, "1"
    else:
        y1, sem = year - 1, "2"
    code = f"{y1 % 100:02d}{(y1 + 1) % 100:02d}"
    return code, sem


def _parse_term(term: str | None) -> tuple[str, str]:
    if term is None or not str(term).strip():
        return current_term()
    raw = str(term).strip()
    match = re.fullmatch(r"(\d{4})/([123])", raw)
    if match:
        return match.group(1), match.group(2)
    match = re.fullmatch(r"(\d{4})([123])", raw)
    if match:
        return match.group(1), match.group(2)
    if re.fullmatch(r"\d{4}", raw):
        return raw, current_term()[1]
    raise ValueError(f"Invalid term {term!r}; expected format like '2627/1' or '2627'.")


def _read_config() -> dict[str, Any]:
    path = oidc.CONFIG_PATH
    try:
        if path.stat().st_mode & 0o077:
            return {}
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _load_credentials() -> tuple[str, str]:
    username = os.getenv("MYTELU_USERNAME")
    password = os.getenv("MYTELU_PASSWORD")
    if username is None or password is None:
        config = _read_config()
        if username is None:
            username = config.get("mytelu_username")
        if password is None:
            password = config.get("mytelu_password")

    if (
        not isinstance(username, str)
        or not isinstance(password, str)
        or not username.strip()
        or not password
    ):
        raise MyTeluAuthError("My Tel-U credentials are missing or unavailable.")
    return username.strip(), password


def _nim_from_jwt(token: str) -> str | None:
    """Best-effort extraction of student numberid from a JWT payload without verification."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (ValueError, UnicodeError):
        return None
    if not isinstance(payload, dict):
        return None
    for key in ("numberid", "numberId", "nim", "studentid", "studentID", "student_id"):
        val = payload.get(key)
        if isinstance(val, (str, int)) and not isinstance(val, bool) and str(val).strip():
            return str(val).strip()
    return None


def _split_subject(subject: str | None) -> tuple[str, str]:
    raw = (subject or "").strip()
    if " - " in raw:
        code, name = raw.split(" - ", 1)
        return code.strip(), name.strip()
    return "", raw


def _to_int(value: Any, default: int = 0) -> int:
    parsed = _to_int_or_none(value)
    return default if parsed is None else parsed


def _to_int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None


def _to_int_or_raw(value: Any) -> Any:
    parsed = _to_int_or_none(value)
    return parsed if parsed is not None else value


def _to_float_or_none(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y"}
    return bool(value)


def _abs_media(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.lower().startswith(("http://", "https://")):
        return raw
    return f"{MYTELU_BASE}/" + raw.lstrip("/")


def _extract_page_meta(
    payload: dict[str, Any],
    requested_page: int,
) -> tuple[int, int | None, int | None]:
    meta = payload.get("metadata")
    if not isinstance(meta, dict):
        return requested_page, None, None
    current = _to_int_or_none(meta.get("currentPage"))
    page = current if current is not None else requested_page
    total_pages = _to_int_or_none(meta.get("totalPage"))
    total = _to_int_or_none(meta.get("totalData"))
    return page, total_pages, total


def _extract_data_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    raw = payload.get("data")
    if not isinstance(raw, list):
        return []
    return [row for row in raw if isinstance(row, dict)]


def _is_unauthorized(response: Any) -> bool:
    if getattr(response, "status_code", None) == 401:
        return True
    text = getattr(response, "text", "")
    return isinstance(text, str) and text.strip().lower() == "unauthorized"


def _is_not_found(payload: Any) -> bool:
    if isinstance(payload, dict):
        message = payload.get("message")
        if isinstance(message, str) and "data tidak ditemukan" in message.lower():
            return True
    return False


def _date_sort_key(date_str: str) -> tuple[int, str, str]:
    raw = (date_str or "").strip()
    if not raw:
        return (2, "", "")
    iso_candidate = raw.removesuffix("Z")
    try:
        parsed = datetime.fromisoformat(iso_candidate)
        return (0, parsed.strftime("%Y-%m-%d %H:%M:%S"), raw)
    except ValueError:
        pass
    for fmt in _DATE_FORMATS:
        try:
            parsed = datetime.strptime(raw, fmt)
            return (0, parsed.strftime("%Y-%m-%d %H:%M:%S"), raw)
        except ValueError:
            continue
    return (1, raw, raw)


class _TokenCache:
    """Private, atomic token cache stored in CACHE_DIR/mytelu-token."""

    def __init__(self, root: Path):
        self.root = root
        self.path = root / "mytelu-token"

    def lock(self) -> FileLock:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.chmod(0o700)
        return FileLock(self.root / "mytelu.lock", timeout=35)

    def read(self) -> str | None:
        try:
            value = self.path.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            return None
        return value if valid_token(value) else None

    def write(self, token: str) -> None:
        if not valid_token(token):
            raise MyTeluAuthError("Invalid My Tel-U auth token.")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.chmod(0o700)
        with NamedTemporaryFile(dir=self.root, delete=False) as tmp:
            try:
                tmp.write(token.encode("ascii"))
                tmp.close()
                os.replace(tmp.name, self.path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)


def _resolve_cache_dir() -> Path:
    if CACHE_DIR != _DEFAULT_CACHE_DIR:
        return CACHE_DIR
    return core_config.CACHE_DIR


class MyTeluClient:
    """Self-contained read-only HTTP client for My Tel-U mobile endpoints."""

    def __init__(
        self,
        cache_dir: Path | None = None,
        session: RestrictedSession | None = None,
    ):
        self._cache = _TokenCache(cache_dir if cache_dir is not None else _resolve_cache_dir())
        if session is None:
            session = RestrictedSession(MYTELU_HOST)
            session.headers["User-Agent"] = USER_AGENT
        self.session = session
        self._token: str | None = None
        self._nim: str | None = None
        self._lock = Lock()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self.session.close()

    def _raw_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        url = f"{MYTELU_BASE}{path}"
        try:
            return self.session.request(
                method,
                url,
                params=params,
                data=data,
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestException as exc:
            raise MyTeluError(f"My Tel-U request failed: {exc}") from exc

    def _login(self) -> tuple[str, str]:
        username, password = _load_credentials()
        # Never send fcmToken or any device identifier.
        payload = {
            "username": username,
            "password": password,
            "appVersion": APP_VERSION,
        }
        response = self._raw_request("POST", "/v2/auth/login", data=payload)
        if response.status_code != 200:
            raise MyTeluAuthError(f"My Tel-U login failed with HTTP {response.status_code}.")
        try:
            body = response.json()
        except ValueError as exc:
            raise MyTeluAuthError("My Tel-U login returned invalid JSON.") from exc

        if not isinstance(body, dict) or body.get("success") is not True:
            raise MyTeluAuthError("My Tel-U login was rejected.")

        data = body.get("data")
        if not isinstance(data, dict):
            raise MyTeluAuthError("My Tel-U login response missing account data.")

        # Explicitly retain ONLY authToken and numberid; never keep idcardnumber or ssoToken.
        token = data.get("authToken")
        raw_nim = data.get("numberid")
        if not isinstance(token, str) or not valid_token(token):
            raise MyTeluAuthError("My Tel-U login response missing a valid authToken.")
        if raw_nim is None or isinstance(raw_nim, bool) or not str(raw_nim).strip():
            raise MyTeluAuthError("My Tel-U login response missing student numberid.")

        nim = str(raw_nim).strip()
        with self._cache.lock():
            self._cache.write(token)
        with _TOKEN_NIMS_LOCK:
            _TOKEN_NIMS[token] = nim
        self._token = token
        self._nim = nim
        return token, nim

    def _ensure_auth(self) -> tuple[str, str]:
        if self._token and self._nim:
            return self._token, self._nim

        cached = self._cache.read()
        if cached:
            nim = self._nim or _nim_from_jwt(cached)
            if not nim:
                with _TOKEN_NIMS_LOCK:
                    nim = _TOKEN_NIMS.get(cached)
            if nim:
                self._token = cached
                self._nim = nim
                with _TOKEN_NIMS_LOCK:
                    _TOKEN_NIMS[cached] = nim
                return cached, nim

        return self._login()

    def _discard_token(self, token: str | None) -> None:
        if token:
            with _TOKEN_NIMS_LOCK:
                _TOKEN_NIMS.pop(token, None)
        self._token = None
        self._cache.clear()

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        allow_400_empty: bool = False,
        inject_nim: bool = True,
    ) -> Any:
        with self._lock:
            token, nim = self._ensure_auth()
            retried = False
            while True:
                req_params = (
                    {"nim": nim, **(params or {})}
                    if method == "GET" and inject_nim
                    else params
                )
                req_data = (
                    {"studentID": nim, **(data or {})}
                    if method == "POST" and inject_nim
                    else data
                )
                response = self._raw_request(
                    method,
                    path,
                    params=req_params,
                    data=req_data,
                    headers={"Authorization": f"Bearer {token}"},
                )

                if _is_unauthorized(response):
                    self._discard_token(token)
                    if retried:
                        raise MyTeluAuthError("My Tel-U session rejected after re-login.")
                    retried = True
                    token, nim = self._login()
                    continue

                if allow_400_empty and response.status_code == 400:
                    return {}

                if response.status_code != 200:
                    raise MyTeluError(f"My Tel-U API error (HTTP {response.status_code}).")

                try:
                    return response.json()
                except ValueError as exc:
                    raise MyTeluError("My Tel-U API returned invalid JSON.") from exc

    def _request_list(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        inject_nim: bool = True,
    ) -> list[dict[str, Any]]:
        payload = self._request(
            method,
            path,
            params=params,
            data=data,
            inject_nim=inject_nim,
        )
        if payload is None or payload == {} or _is_not_found(payload):
            return []
        if not isinstance(payload, list):
            raise MyTeluError("Unexpected non-list payload from My Tel-U API.")
        return [row for row in payload if isinstance(row, dict)]

    def _request_dict(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        allow_400_empty: bool = False,
        inject_nim: bool = True,
    ) -> dict[str, Any]:
        payload = self._request(
            method,
            path,
            params=params,
            data=data,
            allow_400_empty=allow_400_empty,
            inject_nim=inject_nim,
        )
        if payload is None or _is_not_found(payload):
            return {}
        if not isinstance(payload, dict):
            raise MyTeluError("Unexpected non-object payload from My Tel-U API.")
        return payload

    def get_attendance(self, term: str | None = None) -> dict[str, Any]:
        code, sem = _parse_term(term)
        rows = self._request_list(
            "POST",
            "/students-auth/jadwal/presensi/totalkehadiran",
            data={"semester": sem, "tahunajaran": code},
        )
        courses: list[dict[str, Any]] = []
        for row in rows:
            course_code, course_name = _split_subject(row.get("SUBJECT"))
            hadir = _to_int(row.get("HADIR"), 0)
            total = _to_int(row.get("TOTAL_PERTEMUAN"), 0)
            absent = total - hadir
            percent = round(100 * hadir / total, 1) if total else 0
            below_75 = percent < 75
            courses.append(
                {
                    "course_id": _to_int_or_raw(row.get("COURSEID")),
                    "code": course_code,
                    "name": course_name,
                    "class_": str(row.get("CLASS") or ""),
                    "hadir": hadir,
                    "total": total,
                    "absent": absent,
                    "percent": percent,
                    "below_75": below_75,
                }
            )
        return {
            "term": f"{code}/{sem}",
            "courses": courses,
            "below_75_count": sum(1 for course in courses if course["below_75"]),
        }

    def get_attendance_detail(self, course_id: int, term: str | None = None) -> dict[str, Any]:
        code, sem = _parse_term(term)
        rows = self._request_list(
            "POST",
            "/students-auth/jadwal/presensi",
            data={"courseID": str(course_id), "semester": sem, "tahunajaran": code},
        )
        sessions = [
            {
                "date": str(row.get("LECTURESDATE") or ""),
                "day": str(row.get("DAY") or ""),
                "type": str(row.get("LECTURESTYPE") or ""),
                "status": str(row.get("NAME") or ""),
                "start": str(row.get("LECTURESSTARTDATE") or ""),
                "end": str(row.get("LECTURESENDDATE") or ""),
                "lecturer": str(row.get("LECTURERCODE") or ""),
                "detail": str(row.get("LECTURESDETAIL") or ""),
            }
            for row in rows
        ]
        sessions.sort(key=lambda s: (_date_sort_key(s["date"]), s["start"]))
        return {
            "course_id": course_id,
            "term": f"{code}/{sem}",
            "sessions": sessions,
        }

    def get_grades(
        self,
        term: str | None = None,
        include_components: bool = False,
    ) -> dict[str, Any]:
        code, sem = _parse_term(term)
        term_params = {"periode": code, "semester": sem}

        summary = self._request_dict("GET", "/students-auth/data")
        ip_data = self._request_dict(
            "GET",
            "/students-auth/ip/semester/",
            params=term_params,
            allow_400_empty=True,
        )
        sks_data = self._request_dict(
            "GET",
            "/students-auth/sks/semester/",
            params=term_params,
            allow_400_empty=True,
        )
        rows = self._request_list("GET", "/students-auth/nilai", params=term_params)

        courses: list[dict[str, Any]] = []
        for row in rows:
            subjectid = _to_int_or_raw(row.get("subjectid"))
            raw_grade = row.get("nilai")
            grade = None if raw_grade in (None, "") else raw_grade
            entry: dict[str, Any] = {
                "subjectid": subjectid,
                "code": str(row.get("kodematkul") or ""),
                "name": str(row.get("matkul") or ""),
                "sks": _to_int_or_none(row.get("sks")),
                "grade": grade,
            }
            if include_components and subjectid is not None:
                comp_data = self._request_dict(
                    "GET",
                    "/students-auth/nilaimatkul",
                    params={**term_params, "subjectid": str(subjectid)},
                    allow_400_empty=True,
                )
                raw_comps = comp_data.get("COMPONENT")
                comp_list = raw_comps if isinstance(raw_comps, list) else []
                entry["components"] = [
                    {
                        "name": str(c.get("COMPONENTNAME") or ""),
                        "score": _to_float_or_none(c.get("SCORE")),
                        "percentage": _to_float_or_none(c.get("PERCENTAGE")),
                    }
                    for c in comp_list
                    if isinstance(c, dict)
                ]
                entry["avg"] = _to_float_or_none(comp_data.get("AVG"))
            courses.append(entry)

        return {
            "term": f"{code}/{sem}",
            "ipk": _to_float_or_none(summary.get("ipk")),
            "sks": _to_int_or_none(summary.get("sks")),
            "tak": _to_int_or_none(summary.get("tak")),
            "semester_ip": _to_float_or_none(ip_data.get("ip")),
            "semester_sks": _to_int_or_none(sks_data.get("sks")),
            "courses": courses,
        }

    def get_schedule(self, day: str | None = None) -> dict[str, Any]:
        norm_day = day.strip().upper() if day and day.strip() else ""
        rows = self._request_list(
            "POST",
            "/students-auth/jadwal",
            data={"day": norm_day},
        )
        classes: list[dict[str, Any]] = []
        for row in rows:
            course_code, course_name = _split_subject(row.get("SUBJECT"))
            classes.append(
                {
                    "day": str(row.get("DAY") or ""),
                    "course_id": _to_int_or_raw(row.get("COURSEID")),
                    "code": course_code,
                    "name": course_name,
                    "class_": str(row.get("CLASS") or ""),
                    "room": str(row.get("ROOMNAME") or ""),
                    "start": str(row.get("STARTHOUR") or ""),
                    "end": str(row.get("ENDHOUR") or ""),
                    "status": str(row.get("SCHEDULESTATUS") or ""),
                }
            )
        return {
            "day": norm_day or None,
            "classes": classes,
        }

    def get_notifications(self, page: int = 1) -> dict[str, Any]:
        payload = self._request_dict(
            "GET",
            "/v2/notifications/user-list",
            params={"currentPage": str(page), "pageSize": "15"},
            inject_nim=False,
        )
        current_page, total_pages, total = _extract_page_meta(payload, page)
        rows = _extract_data_rows(payload)
        notifications = [
            {
                "id": _to_int_or_raw(row.get("id")),
                "title": str(row.get("title") or ""),
                "body": str(row.get("body") or ""),
                "topic": str(row.get("topic") or ""),
                "timestamp": str(row.get("timestamp") or ""),
                "author": str(row.get("author") or ""),
                "image": _abs_media(row.get("image")),
                "read_count": _to_int(row.get("readCounter"), 0),
            }
            for row in rows
        ]
        return {
            "page": current_page,
            "total_pages": total_pages,
            "total": total,
            "notifications": notifications,
        }

    def get_news(self, page: int = 1) -> dict[str, Any]:
        payload = self._request_dict(
            "GET",
            "/v2/news/list",
            params={"currentPage": str(page), "pageSize": "10"},
            inject_nim=False,
        )
        current_page, total_pages, total = _extract_page_meta(payload, page)
        rows = _extract_data_rows(payload)
        news = [
            {
                "id": _to_int_or_raw(row.get("id")),
                "title": str(row.get("title") or ""),
                "content": str(row.get("content") or ""),
                "category": str(row.get("category") or ""),
                "author": str(row.get("author") or ""),
                "image": _abs_media(row.get("image")),
                "created_at": str(row.get("created_at") or ""),
                "updated_at": str(row.get("updated_at") or ""),
                "total_reader": _to_int(row.get("totalReader"), 0),
            }
            for row in rows
        ]
        return {
            "page": current_page,
            "total_pages": total_pages,
            "total": total,
            "news": news,
        }

    def get_feeds(self, page: int = 1) -> dict[str, Any]:
        payload = self._request_dict(
            "GET",
            "/v2/feeds/list",
            params={"currentPage": str(page)},
            inject_nim=False,
        )
        current_page, total_pages, total = _extract_page_meta(payload, page)
        rows = _extract_data_rows(payload)
        feeds = [
            {
                "id": _to_int_or_raw(row.get("id")),
                "author": {
                    "username": str(row.get("username") or ""),
                    "fullname": str(row.get("fullname") or ""),
                    "photo": _abs_media(row.get("photo")),
                },
                "content": str(row.get("content") or ""),
                "image": _abs_media(row.get("image")),
                "created_at": str(row.get("created_at") or ""),
                "like_count": _to_int(row.get("likecount"), 0),
                "comment_count": _to_int(row.get("commentcount"), 0),
                "pinned": _to_bool(row.get("pinned")),
                "commentable": _to_bool(row.get("commentable")),
            }
            for row in rows
        ]
        return {
            "page": current_page,
            "total_pages": total_pages,
            "total": total,
            "feeds": feeds,
        }

    def get_feed_comments(self, feed_id: int, page: int = 1) -> dict[str, Any]:
        payload = self._request_dict(
            "GET",
            "/v2/feeds/comments/list",
            params={"feedId": str(feed_id), "currentPage": str(page), "pageSize": "5"},
            inject_nim=False,
        )
        current_page, total_pages, total = _extract_page_meta(payload, page)
        rows = _extract_data_rows(payload)
        comments = [
            {
                "id": _to_int_or_raw(row.get("comment_id")),
                "author": {
                    "username": str(row.get("username") or ""),
                    "fullname": str(row.get("fullname") or ""),
                    "photo": _abs_media(row.get("profile_photo")),
                },
                "text": str(row.get("comment_") or ""),
                "image": _abs_media(row.get("comment_photo")),
                "created_at": str(row.get("created_at") or ""),
            }
            for row in rows
        ]
        return {
            "feed_id": feed_id,
            "page": current_page,
            "total_pages": total_pages,
            "total": total,
            "comments": comments,
        }


def get_attendance(term: str | None = None) -> dict[str, Any]:
    """Fetch attendance summary per course for the given or current term."""
    with MyTeluClient() as client:
        return client.get_attendance(term=term)


def get_attendance_detail(course_id: int, term: str | None = None) -> dict[str, Any]:
    """Fetch per-session attendance history for a course, sorted by date ascending."""
    with MyTeluClient() as client:
        return client.get_attendance_detail(course_id=course_id, term=term)


def get_grades(term: str | None = None, include_components: bool = False) -> dict[str, Any]:
    """Fetch cumulative stats, term GPA/SKS, and course grades for a term."""
    with MyTeluClient() as client:
        return client.get_grades(term=term, include_components=include_components)


def get_schedule(day: str | None = None) -> dict[str, Any]:
    """Fetch weekly or single-day class schedule."""
    with MyTeluClient() as client:
        return client.get_schedule(day=day)


def get_notifications(page: int = 1) -> dict[str, Any]:
    """Fetch paginated My Tel-U user notifications."""
    with MyTeluClient() as client:
        return client.get_notifications(page=page)


def get_news(page: int = 1) -> dict[str, Any]:
    """Fetch paginated Telkom University campus news articles."""
    with MyTeluClient() as client:
        return client.get_news(page=page)


def get_feeds(page: int = 1) -> dict[str, Any]:
    """Fetch paginated My Tel-U campus social feed posts."""
    with MyTeluClient() as client:
        return client.get_feeds(page=page)


def get_feed_comments(feed_id: int, page: int = 1) -> dict[str, Any]:
    """Fetch paginated comments for a My Tel-U feed post."""
    with MyTeluClient() as client:
        return client.get_feed_comments(feed_id=feed_id, page=page)
