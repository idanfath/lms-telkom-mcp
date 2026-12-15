"""Offline unit tests for the read-only My Tel-U mobile API client."""

from __future__ import annotations

import base64
import json
import stat
from datetime import date, datetime
from unittest.mock import Mock

import pytest

from lms_telkom_mcp.auth import oidc
from lms_telkom_mcp.core.transport import RestrictedSession
from lms_telkom_mcp.services import mytelu

FAKE_NIK = "3273011234560001"
FAKE_SSO = "super-secret-sso-token-xyz"
FAKE_NIM = "1301210001"


def _make_jwt(payload: dict) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode("ascii").rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii").rstrip("=")
    return f"{header}.{body}.signature"


TOKEN_1 = _make_jwt({"sub": "student", "jti": "tok1"})
TOKEN_2 = _make_jwt({"sub": "student", "jti": "tok2"})
TOKEN_WITH_NIM = _make_jwt({"numberid": FAKE_NIM, "jti": "tok-with-nim"})


class FakeResponse:
    def __init__(self, status_code: int = 200, payload=None, text: str | None = None):
        self.status_code = status_code
        self._payload = payload
        if text is not None:
            self.text = text
        elif payload is not None:
            self.text = json.dumps(payload)
        else:
            self.text = ""

    def json(self):
        if self._payload is not None:
            return self._payload
        return json.loads(self.text)


def _login_payload(token: str = TOKEN_1, nim: str = FAKE_NIM) -> dict:
    return {
        "success": True,
        "message": "Login berhasil",
        "data": {
            "numberid": nim,
            "authToken": token,
            "idcardnumber": FAKE_NIK,
            "ssoToken": FAKE_SSO,
            "fullname": "Budi Santoso",
            "studyprogram": "S1 Informatika",
            "studentclass": "IF-46-01",
            "schoolyear": "2022",
        },
    }


@pytest.fixture(autouse=True)
def isolated_mytelu(monkeypatch, tmp_path):
    cache_dir = tmp_path / "mytelu-cache"
    monkeypatch.setattr(mytelu, "CACHE_DIR", cache_dir)
    monkeypatch.delenv("MYTELU_USERNAME", raising=False)
    monkeypatch.delenv("MYTELU_PASSWORD", raising=False)
    mytelu._TOKEN_NIMS.clear()
    config_file = tmp_path / "mytelu_config.json"
    config_file.write_text(
        json.dumps({"mytelu_username": "budi", "mytelu_password": "secret-password"}),
        encoding="utf-8",
    )
    config_file.chmod(0o600)
    monkeypatch.setattr(oidc, "CONFIG_PATH", config_file)
    return cache_dir, config_file


def _install_router(monkeypatch, handler):
    calls: list[dict] = []

    def fake_request(self, method, url, **kwargs):
        call = {
            "method": method,
            "url": url,
            "params": kwargs.get("params"),
            "data": kwargs.get("data"),
            "headers": dict(self.headers) | dict(kwargs.get("headers") or {}),
            "timeout": kwargs.get("timeout"),
        }
        calls.append(call)
        return handler(call)

    monkeypatch.setattr(RestrictedSession, "request", fake_request)
    return calls


def test_login_caches_token_and_reuses_it_without_leaking_secrets(monkeypatch, isolated_mytelu):
    cache_dir, _ = isolated_mytelu
    login_count = 0

    def router(call):
        nonlocal login_count
        if call["url"] == f"{mytelu.MYTELU_BASE}/v2/auth/login":
            login_count += 1
            assert call["method"] == "POST"
            assert call["data"] == {
                "username": "budi",
                "password": "secret-password",
                "appVersion": "15004",
            }
            assert "fcmToken" not in call["data"]
            assert call["headers"]["User-Agent"] == "Dart/3.12 (dart:io)"
            assert call["timeout"] == 30
            return FakeResponse(200, _login_payload(TOKEN_1))
        if call["url"] == f"{mytelu.MYTELU_BASE}/students-auth/jadwal":
            assert call["headers"]["Authorization"] == f"Bearer {TOKEN_1}"
            assert call["data"] == {"studentID": FAKE_NIM, "day": ""}
            return FakeResponse(200, [])
        raise AssertionError(f"Unexpected call: {call}")

    _install_router(monkeypatch, router)

    first = mytelu.get_schedule()
    second = mytelu.get_schedule()

    assert login_count == 1
    assert first == {"day": None, "classes": []}
    assert second == {"day": None, "classes": []}

    token_file = cache_dir / "mytelu-token"
    assert token_file.exists()
    assert stat.S_IMODE(cache_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    cached_text = token_file.read_text(encoding="ascii")
    assert cached_text == TOKEN_1
    assert FAKE_NIK not in cached_text
    assert FAKE_SSO not in cached_text
    assert FAKE_NIK not in json.dumps(first)
    assert FAKE_SSO not in json.dumps(first)
    assert TOKEN_1 not in json.dumps(first)


def test_preexisting_jwt_cache_with_numberid_skips_login(monkeypatch, isolated_mytelu):
    cache_dir, _ = isolated_mytelu
    cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    (cache_dir / "mytelu-token").write_text(TOKEN_WITH_NIM, encoding="ascii")

    def router(call):
        if call["url"].endswith("/v2/auth/login"):
            raise AssertionError("Should reuse cached JWT without logging in")
        assert call["headers"]["Authorization"] == f"Bearer {TOKEN_WITH_NIM}"
        assert call["data"]["studentID"] == FAKE_NIM
        return FakeResponse(200, [])

    _install_router(monkeypatch, router)
    assert mytelu.get_schedule() == {"day": None, "classes": []}


def test_401_triggers_single_relogin_and_retry(monkeypatch, isolated_mytelu):
    cache_dir, _ = isolated_mytelu
    cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    (cache_dir / "mytelu-token").write_text(TOKEN_WITH_NIM, encoding="ascii")

    login_calls = 0
    schedule_calls = 0

    def router(call):
        nonlocal login_calls, schedule_calls
        if call["url"].endswith("/v2/auth/login"):
            login_calls += 1
            return FakeResponse(200, _login_payload(TOKEN_2))
        if call["url"].endswith("/students-auth/jadwal"):
            schedule_calls += 1
            if schedule_calls == 1:
                assert call["headers"]["Authorization"] == f"Bearer {TOKEN_WITH_NIM}"
                return FakeResponse(401, text="Unauthorized")
            assert call["headers"]["Authorization"] == f"Bearer {TOKEN_2}"
            return FakeResponse(200, [])
        raise AssertionError(f"Unexpected call: {call}")

    _install_router(monkeypatch, router)
    res = mytelu.get_schedule()

    assert res == {"day": None, "classes": []}
    assert login_calls == 1
    assert schedule_calls == 2
    assert (cache_dir / "mytelu-token").read_text(encoding="ascii") == TOKEN_2


def test_unauthorized_body_text_and_persistent_401_raises_auth_error(monkeypatch, isolated_mytelu):
    cache_dir, _ = isolated_mytelu
    login_mock = Mock(return_value=FakeResponse(200, _login_payload(TOKEN_2)))

    def router(call):
        if call["url"].endswith("/v2/auth/login"):
            return login_mock(call)
        return FakeResponse(200, text="Unauthorized")

    _install_router(monkeypatch, router)

    with pytest.raises(mytelu.MyTeluAuthError):
        mytelu.get_schedule()

    # Initial login + exactly one re-login on Unauthorized, then abort.
    assert login_mock.call_count == 2
    assert not (cache_dir / "mytelu-token").exists()


def test_missing_or_insecure_credentials_raise_auth_error(monkeypatch, isolated_mytelu):
    _, config_file = isolated_mytelu

    # Group/other readable config file must be rejected.
    config_file.chmod(0o644)
    with pytest.raises(mytelu.MyTeluAuthError):
        mytelu.get_schedule()

    # Missing config file must be rejected.
    config_file.unlink()
    with pytest.raises(mytelu.MyTeluAuthError):
        mytelu.get_schedule()

    # Env vars override missing/unreadable config.
    monkeypatch.setenv("MYTELU_USERNAME", "envuser")
    monkeypatch.setenv("MYTELU_PASSWORD", "envpass")

    def router(call):
        if call["url"].endswith("/v2/auth/login"):
            assert call["data"]["username"] == "envuser"
            assert call["data"]["password"] == "envpass"
            return FakeResponse(200, _login_payload(TOKEN_1))
        return FakeResponse(200, [])

    _install_router(monkeypatch, router)
    assert mytelu.get_schedule() == {"day": None, "classes": []}


@pytest.mark.parametrize(
    "bad_response",
    [
        FakeResponse(200, {"success": False, "message": "Wrong password"}),
        FakeResponse(200, {"success": True, "data": {"numberid": FAKE_NIM}}),
        FakeResponse(200, {"success": True, "data": {"numberid": FAKE_NIM, "authToken": "a b"}}),
        FakeResponse(500, text="Internal Server Error"),
    ],
)
def test_failed_login_raises_auth_error_and_writes_no_cache(
    monkeypatch, isolated_mytelu, bad_response
):
    cache_dir, _ = isolated_mytelu
    _install_router(monkeypatch, lambda _call: bad_response)

    with pytest.raises(mytelu.MyTeluAuthError):
        mytelu.get_schedule()

    assert not (cache_dir / "mytelu-token").exists()


def test_non_200_api_error_raises_mytelu_error(monkeypatch):
    def router(call):
        if call["url"].endswith("/v2/auth/login"):
            return FakeResponse(200, _login_payload(TOKEN_1))
        return FakeResponse(503, text="Service Unavailable")

    _install_router(monkeypatch, router)

    with pytest.raises(mytelu.MyTeluError) as exc_info:
        mytelu.get_schedule()
    assert not isinstance(exc_info.value, mytelu.MyTeluAuthError)


def test_attendance_parsing_below_75_and_subject_split(monkeypatch):
    payload = [
        {
            "COURSEID": "101",
            "SUBJECT": "CII3B4 - PEMROGRAMAN BERORIENTASI OBJEK",
            "CLASS": "IF-46-01",
            "HADIR": 10,
            "TOTAL_PERTEMUAN": 14,
        },
        {
            "COURSEID": 102,
            "SUBJECT": "CII3C3 - SISTEM OPERASI - REGULER",
            "CLASS": "IF-46-02",
            "HADIR": 3,
            "TOTAL_PERTEMUAN": 4,
        },
        {
            "COURSEID": 103,
            "SUBJECT": "SEMINAR TANPA KODE",
            "CLASS": "IF-46-03",
            "HADIR": 0,
            "TOTAL_PERTEMUAN": 0,
        },
    ]

    def router(call):
        if call["url"].endswith("/v2/auth/login"):
            return FakeResponse(200, _login_payload(TOKEN_1))
        assert call["url"].endswith("/students-auth/jadwal/presensi/totalkehadiran")
        assert call["data"] == {"studentID": FAKE_NIM, "semester": "1", "tahunajaran": "2627"}
        return FakeResponse(200, payload)

    _install_router(monkeypatch, router)
    result = mytelu.get_attendance(term="2627/1")

    assert result == {
        "term": "2627/1",
        "courses": [
            {
                "course_id": 101,
                "code": "CII3B4",
                "name": "PEMROGRAMAN BERORIENTASI OBJEK",
                "class_": "IF-46-01",
                "hadir": 10,
                "total": 14,
                "absent": 4,
                "percent": 71.4,
                "below_75": True,
            },
            {
                "course_id": 102,
                "code": "CII3C3",
                "name": "SISTEM OPERASI - REGULER",
                "class_": "IF-46-02",
                "hadir": 3,
                "total": 4,
                "absent": 1,
                "percent": 75.0,
                "below_75": False,
            },
            {
                "course_id": 103,
                "code": "",
                "name": "SEMINAR TANPA KODE",
                "class_": "IF-46-03",
                "hadir": 0,
                "total": 0,
                "absent": 0,
                "percent": 0,
                "below_75": True,
            },
        ],
        "below_75_count": 2,
    }
    serialized = json.dumps(result)
    assert FAKE_NIK not in serialized
    assert FAKE_SSO not in serialized
    assert TOKEN_1 not in serialized


def test_data_tidak_ditemukan_returns_empty_collections(monkeypatch):
    not_found = {"message": "Data tidak ditemukan, silakan coba lagi"}

    def router(call):
        if call["url"].endswith("/v2/auth/login"):
            return FakeResponse(200, _login_payload(TOKEN_1))
        return FakeResponse(200, not_found)

    _install_router(monkeypatch, router)

    assert mytelu.get_attendance("2627/1") == {
        "term": "2627/1",
        "courses": [],
        "below_75_count": 0,
    }
    assert mytelu.get_attendance_detail(101, "2627/1") == {
        "course_id": 101,
        "term": "2627/1",
        "sessions": [],
    }
    assert mytelu.get_schedule("senin") == {"day": "SENIN", "classes": []}
    assert mytelu.get_grades("2627/1") == {
        "term": "2627/1",
        "ipk": None,
        "sks": None,
        "tak": None,
        "semester_ip": None,
        "semester_sks": None,
        "courses": [],
    }


def test_attendance_detail_sorts_sessions_ascending(monkeypatch):
    sessions_raw = [
        {
            "DAY": "RABU",
            "LECTURESDATE": "2026-09-16",
            "LECTURESSTARTDATE": "10:30",
            "LECTURESENDDATE": "12:30",
            "NAME": "ALPA",
            "LECTURESTYPE": "PRAKTIKUM",
            "LECTURESDETAIL": "Lab 2",
            "LECTURERCODE": "DEF",
        },
        {
            "DAY": "SENIN",
            "LECTURESDATE": "2026-09-07",
            "LECTURESSTARTDATE": "08:30",
            "LECTURESENDDATE": "10:30",
            "NAME": "HADIR",
            "LECTURESTYPE": "KULIAH",
            "LECTURESDETAIL": "Pengantar",
            "LECTURERCODE": "ABC",
        },
        {
            "DAY": "SENIN",
            "LECTURESDATE": "2026-09-14",
            "LECTURESSTARTDATE": "08:30",
            "LECTURESENDDATE": "10:30",
            "NAME": "HADIR",
            "LECTURESTYPE": "ONLINE",
            "LECTURESDETAIL": "Materi 2",
            "LECTURERCODE": "ABC",
        },
    ]

    def router(call):
        if call["url"].endswith("/v2/auth/login"):
            return FakeResponse(200, _login_payload(TOKEN_1))
        assert call["url"].endswith("/students-auth/jadwal/presensi")
        assert call["data"] == {
            "studentID": FAKE_NIM,
            "courseID": "555",
            "semester": "1",
            "tahunajaran": "2627",
        }
        return FakeResponse(200, sessions_raw)

    _install_router(monkeypatch, router)
    detail = mytelu.get_attendance_detail(555, term="2627/1")

    assert detail["course_id"] == 555
    assert detail["term"] == "2627/1"
    assert [s["date"] for s in detail["sessions"]] == [
        "2026-09-07",
        "2026-09-14",
        "2026-09-16",
    ]
    assert detail["sessions"][0] == {
        "date": "2026-09-07",
        "day": "SENIN",
        "type": "KULIAH",
        "status": "HADIR",
        "start": "08:30",
        "end": "10:30",
        "lecturer": "ABC",
        "detail": "Pengantar",
    }
    assert FAKE_NIK not in json.dumps(detail)
    assert FAKE_SSO not in json.dumps(detail)


def test_grades_with_null_nilai_and_http_400_ip_semester(monkeypatch):
    def router(call):
        url = call["url"]
        if url.endswith("/v2/auth/login"):
            return FakeResponse(200, _login_payload(TOKEN_1))
        if url.endswith("/students-auth/data"):
            assert call["params"] == {"nim": FAKE_NIM}
            return FakeResponse(200, {"tak": 71, "ipk": 3.69, "sks": 40})
        if url.endswith("/students-auth/ip/semester/"):
            assert call["params"] == {"nim": FAKE_NIM, "periode": "2627", "semester": "1"}
            return FakeResponse(400, {})
        if url.endswith("/students-auth/sks/semester/"):
            return FakeResponse(200, {"sks": None})
        if url.endswith("/students-auth/nilai"):
            return FakeResponse(
                200,
                [
                    {
                        "subjectid": 9001,
                        "kodematkul": "CII3B4",
                        "matkul": "PBO",
                        "periode": "2627",
                        "sks": 4,
                        "nilai": None,
                    },
                    {
                        "subjectid": 9002,
                        "kodematkul": "CII3C3",
                        "matkul": "Sistem Operasi",
                        "periode": "2627",
                        "sks": 3,
                        "nilai": "A",
                    },
                ],
            )
        if url.endswith("/students-auth/nilaimatkul"):
            raise AssertionError("nilaimatkul must not be called when include_components=False")
        raise AssertionError(f"Unexpected call: {call}")

    _install_router(monkeypatch, router)
    grades = mytelu.get_grades(term="2627/1")

    assert grades == {
        "term": "2627/1",
        "ipk": 3.69,
        "sks": 40,
        "tak": 71,
        "semester_ip": None,
        "semester_sks": None,
        "courses": [
            {
                "subjectid": 9001,
                "code": "CII3B4",
                "name": "PBO",
                "sks": 4,
                "grade": None,
            },
            {
                "subjectid": 9002,
                "code": "CII3C3",
                "name": "Sistem Operasi",
                "sks": 3,
                "grade": "A",
            },
        ],
    }
    assert FAKE_NIK not in json.dumps(grades)
    assert FAKE_SSO not in json.dumps(grades)


def test_grades_include_components(monkeypatch):
    def router(call):
        url = call["url"]
        if url.endswith("/v2/auth/login"):
            return FakeResponse(200, _login_payload(TOKEN_1))
        if url.endswith("/students-auth/data"):
            return FakeResponse(200, {"tak": 71, "ipk": 3.69, "sks": 40})
        if url.endswith("/students-auth/ip/semester/"):
            return FakeResponse(200, {"ip": 3.75})
        if url.endswith("/students-auth/sks/semester/"):
            return FakeResponse(200, {"sks": 20})
        if url.endswith("/students-auth/nilai"):
            return FakeResponse(
                200,
                [
                    {
                        "subjectid": 9001,
                        "kodematkul": "CII3B4",
                        "matkul": "PBO",
                        "periode": "2627",
                        "sks": 4,
                        "nilai": "A",
                    }
                ],
            )
        if url.endswith("/students-auth/nilaimatkul"):
            assert call["params"] == {
                "nim": FAKE_NIM,
                "periode": "2627",
                "semester": "1",
                "subjectid": "9001",
            }
            return FakeResponse(
                200,
                {
                    "COMPONENT": [
                        {"COMPONENTNAME": "UTS", "SCORE": "88", "PERCENTAGE": "40"},
                        {"COMPONENTNAME": "UAS", "SCORE": "84.15", "PERCENTAGE": "60"},
                    ],
                    "AVG": "85.69",
                },
            )
        raise AssertionError(f"Unexpected call: {call}")

    _install_router(monkeypatch, router)
    grades = mytelu.get_grades(term="2627/1", include_components=True)

    assert grades["semester_ip"] == 3.75
    assert grades["semester_sks"] == 20
    assert grades["courses"][0]["avg"] == 85.69
    assert grades["courses"][0]["components"] == [
        {"name": "UTS", "score": 88.0, "percentage": 40.0},
        {"name": "UAS", "score": 84.15, "percentage": 60.0},
    ]


def test_schedule_day_normalization_and_parsing(monkeypatch):
    def router(call):
        if call["url"].endswith("/v2/auth/login"):
            return FakeResponse(200, _login_payload(TOKEN_1))
        assert call["url"].endswith("/students-auth/jadwal")
        assert call["data"] == {"studentID": FAKE_NIM, "day": "SELASA"}
        return FakeResponse(
            200,
            [
                {
                    "DAY": "SELASA",
                    "COURSEID": "777",
                    "SUBJECT": "CII3D3 - JARINGAN KOMPUTER",
                    "LECTURERCODE": "XYZ",
                    "CLASS": "IF-46-01",
                    "ROOMNAME": "TULT-0602",
                    "STARTHOUR": "08:30",
                    "ENDHOUR": "10:30",
                    "SCHEDULESTATUS": "AKTIF",
                    "RNUM": 1,
                    "TOTALROWS": 1,
                }
            ],
        )

    _install_router(monkeypatch, router)
    sched = mytelu.get_schedule(day="selasa")

    assert sched == {
        "day": "SELASA",
        "classes": [
            {
                "day": "SELASA",
                "course_id": 777,
                "code": "CII3D3",
                "name": "JARINGAN KOMPUTER",
                "class_": "IF-46-01",
                "room": "TULT-0602",
                "start": "08:30",
                "end": "10:30",
                "status": "AKTIF",
            }
        ],
    }
    assert FAKE_NIK not in json.dumps(sched)
    assert FAKE_SSO not in json.dumps(sched)


@pytest.mark.parametrize(
    ("sample_date", "expected"),
    [
        (date(2026, 8, 1), ("2627", "1")),
        (date(2026, 12, 15), ("2627", "1")),
        (date(2027, 1, 31), ("2627", "1")),
        (date(2027, 2, 1), ("2627", "2")),
        (date(2026, 3, 10), ("2526", "2")),
        (date(2026, 7, 31), ("2526", "2")),
    ],
)
def test_current_term_boundaries(sample_date, expected):
    assert mytelu.current_term(sample_date) == expected


def test_current_term_uses_jakarta_clock_and_bare_term_code(monkeypatch):
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz == mytelu.CAMPUS_TZ
            return cls(2026, 3, 15, 10, 0, tzinfo=tz)

    monkeypatch.setattr(mytelu, "datetime", FrozenDateTime)
    assert mytelu.current_term() == ("2526", "2")
    assert mytelu._parse_term("2627") == ("2627", "2")
    assert mytelu._parse_term("2627/1") == ("2627", "1")
    with pytest.raises(ValueError):
        mytelu._parse_term("bad-term")


def test_restricted_session_blocks_off_host_requests():
    with mytelu.MyTeluClient() as client:
        assert client.session.allowed_hosts == frozenset({mytelu.MYTELU_HOST})
        assert client.session.headers["User-Agent"] == "Dart/3.12 (dart:io)"
        with pytest.raises(ValueError):
            client.session.get("https://evil.example.com/steal")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        (123, None),
        ("uploads/img/banner.jpg", f"{mytelu.MYTELU_BASE}/uploads/img/banner.jpg"),
        ("/uploads/img/banner.jpg", f"{mytelu.MYTELU_BASE}/uploads/img/banner.jpg"),
        ("///assets/photo.png", f"{mytelu.MYTELU_BASE}/assets/photo.png"),
        ("https://cdn.telkomuniversity.ac.id/a.png", "https://cdn.telkomuniversity.ac.id/a.png"),
        ("http://media.telkomuniversity.ac.id/b.jpg", "http://media.telkomuniversity.ac.id/b.jpg"),
    ],
)
def test_abs_media_normalization(raw, expected):
    assert mytelu._abs_media(raw) == expected


def test_get_notifications_happy_path_pagination_and_images(monkeypatch, isolated_mytelu):
    cache_dir, _ = isolated_mytelu
    payload = {
        "success": True,
        "message": "OK",
        "data": [
            {
                "id": "501",
                "title": "Pengumuman UTS",
                "userid": "u-1",
                "body": "Jadwal UTS telah terbit.",
                "image": "uploads/notif/uts.png",
                "topic": "akademik",
                "timestamp": "2026-10-01 09:00:00",
                "author": "BAA",
                "authorid": "a-1",
                "readCounter": "12",
            },
            {
                "id": 502,
                "title": "Beasiswa",
                "userid": "u-1",
                "body": "Pendaftaran dibuka.",
                "image": "https://cdn.telkomuniversity.ac.id/beasiswa.jpg",
                "topic": "kemahasiswaan",
                "timestamp": "2026-10-02 10:30:00",
                "author": "Kemahasiswaan",
                "authorid": "a-2",
                "readCounter": 3,
            },
            {
                "id": 503,
                "title": "Tanpa Gambar",
                "userid": "u-1",
                "body": "Info singkat.",
                "image": "",
                "topic": "umum",
                "timestamp": "2026-10-03 08:00:00",
                "author": "Admin",
                "authorid": "a-3",
                "readCounter": None,
            },
        ],
        "metadata": {
            "totalData": 35,
            "currentPage": 2,
            "dataPerPage": 15,
            "totalPage": 3,
        },
    }

    def router(call):
        if call["url"].endswith("/v2/auth/login"):
            assert "fcmToken" not in call["data"]
            return FakeResponse(200, _login_payload(TOKEN_1))
        if call["url"].endswith("/v2/notifications/user-list"):
            assert call["method"] == "GET"
            assert call["params"] == {"currentPage": "2", "pageSize": "15"}
            assert "nim" not in call["params"]
            assert call["headers"]["Authorization"] == f"Bearer {TOKEN_1}"
            return FakeResponse(200, payload)
        raise AssertionError(f"Unexpected call: {call}")

    calls = _install_router(monkeypatch, router)
    result = mytelu.get_notifications(page=2)

    assert len(calls) == 2
    assert result == {
        "page": 2,
        "total_pages": 3,
        "total": 35,
        "notifications": [
            {
                "id": 501,
                "title": "Pengumuman UTS",
                "body": "Jadwal UTS telah terbit.",
                "topic": "akademik",
                "timestamp": "2026-10-01 09:00:00",
                "author": "BAA",
                "image": f"{mytelu.MYTELU_BASE}/uploads/notif/uts.png",
                "read_count": 12,
            },
            {
                "id": 502,
                "title": "Beasiswa",
                "body": "Pendaftaran dibuka.",
                "topic": "kemahasiswaan",
                "timestamp": "2026-10-02 10:30:00",
                "author": "Kemahasiswaan",
                "image": "https://cdn.telkomuniversity.ac.id/beasiswa.jpg",
                "read_count": 3,
            },
            {
                "id": 503,
                "title": "Tanpa Gambar",
                "body": "Info singkat.",
                "topic": "umum",
                "timestamp": "2026-10-03 08:00:00",
                "author": "Admin",
                "image": None,
                "read_count": 0,
            },
        ],
    }
    serialized = json.dumps(result)
    cached_text = (cache_dir / "mytelu-token").read_text(encoding="ascii")
    assert FAKE_NIK not in serialized and FAKE_NIK not in cached_text
    assert FAKE_SSO not in serialized and FAKE_SSO not in cached_text
    assert TOKEN_1 not in serialized


def test_get_news_happy_path_pagination_and_images(monkeypatch, isolated_mytelu):
    cache_dir, _ = isolated_mytelu
    payload = {
        "success": True,
        "data": [
            {
                "id": "88",
                "title": "Tel-U Raih Prestasi",
                "content": "<p>Isi berita lengkap.</p>",
                "category": "Kampus",
                "image": "/images/news/88.jpg",
                "author": "Humas",
                "userid": "u-9",
                "created_at": "2026-10-01 07:00:00",
                "updated_at": "2026-10-01 08:00:00",
                "totalReader": "240",
            },
            {
                "id": 89,
                "title": "Agenda Wisuda",
                "content": "Detail wisuda.",
                "category": "Akademik",
                "image": "https://telkomuniversity.ac.id/img/wisuda.png",
                "author": "BAA",
                "userid": "u-10",
                "created_at": "2026-10-02 09:00:00",
                "updated_at": None,
                "totalReader": 15,
            },
            {
                "id": 90,
                "title": "Tanpa Thumbnail",
                "content": "Ringkas.",
                "category": "Umum",
                "image": None,
                "author": "Admin",
                "userid": "u-11",
                "created_at": "2026-10-03 09:00:00",
                "updated_at": "",
                "totalReader": 0,
            },
        ],
        "metadata": {
            "totalData": "42",
            "currentPage": "3",
            "dataPerPage": 10,
            "totalPage": "5",
        },
    }

    def router(call):
        if call["url"].endswith("/v2/auth/login"):
            return FakeResponse(200, _login_payload(TOKEN_1))
        if call["url"].endswith("/v2/news/list"):
            assert call["method"] == "GET"
            assert call["params"] == {"currentPage": "3", "pageSize": "10"}
            assert "nim" not in call["params"]
            return FakeResponse(200, payload)
        raise AssertionError(f"Unexpected call: {call}")

    _install_router(monkeypatch, router)
    result = mytelu.get_news(page=3)

    assert result == {
        "page": 3,
        "total_pages": 5,
        "total": 42,
        "news": [
            {
                "id": 88,
                "title": "Tel-U Raih Prestasi",
                "content": "<p>Isi berita lengkap.</p>",
                "category": "Kampus",
                "author": "Humas",
                "image": f"{mytelu.MYTELU_BASE}/images/news/88.jpg",
                "created_at": "2026-10-01 07:00:00",
                "updated_at": "2026-10-01 08:00:00",
                "total_reader": 240,
            },
            {
                "id": 89,
                "title": "Agenda Wisuda",
                "content": "Detail wisuda.",
                "category": "Akademik",
                "author": "BAA",
                "image": "https://telkomuniversity.ac.id/img/wisuda.png",
                "created_at": "2026-10-02 09:00:00",
                "updated_at": "",
                "total_reader": 15,
            },
            {
                "id": 90,
                "title": "Tanpa Thumbnail",
                "content": "Ringkas.",
                "category": "Umum",
                "author": "Admin",
                "image": None,
                "created_at": "2026-10-03 09:00:00",
                "updated_at": "",
                "total_reader": 0,
            },
        ],
    }
    serialized = json.dumps(result)
    cached_text = (cache_dir / "mytelu-token").read_text(encoding="ascii")
    assert FAKE_NIK not in serialized and FAKE_NIK not in cached_text
    assert FAKE_SSO not in serialized and FAKE_SSO not in cached_text
    assert TOKEN_1 not in serialized


def test_get_feeds_happy_path_coercions_and_images(monkeypatch, isolated_mytelu):
    cache_dir, _ = isolated_mytelu
    payload = {
        "success": True,
        "data": [
            {
                "id": "301",
                "userid": "u-55",
                "username": "budi",
                "fullname": "Budi Santoso",
                "photo": "uploads/profiles/budi.jpg",
                "content": "Halo kampus!",
                "image": "/uploads/feeds/post1.png",
                "created_at": "2026-10-05 14:20:00",
                "likecount": "19",
                "commentcount": "4",
                "likestatus": True,
                "pinned": 1,
                "commentable": "0",
            },
            {
                "id": 302,
                "userid": "u-56",
                "username": "siti",
                "fullname": "Siti Aminah",
                "photo": "https://cdn.telkomuniversity.ac.id/siti.png",
                "content": "Post tanpa lampiran",
                "image": "",
                "created_at": "2026-10-05 15:00:00",
                "likecount": None,
                "commentcount": 0,
                "likestatus": False,
                "pinned": False,
                "commentable": True,
            },
        ],
        "metadata": {
            "totalData": 20,
            "currentPage": 1,
            "totalPage": 2,
        },
    }

    def router(call):
        if call["url"].endswith("/v2/auth/login"):
            return FakeResponse(200, _login_payload(TOKEN_1))
        if call["url"].endswith("/v2/feeds/list"):
            assert call["method"] == "GET"
            assert call["params"] == {"currentPage": "1"}
            assert "nim" not in call["params"]
            assert "pageSize" not in call["params"]
            return FakeResponse(200, payload)
        raise AssertionError(f"Unexpected call: {call}")

    _install_router(monkeypatch, router)
    result = mytelu.get_feeds()

    assert result == {
        "page": 1,
        "total_pages": 2,
        "total": 20,
        "feeds": [
            {
                "id": 301,
                "author": {
                    "username": "budi",
                    "fullname": "Budi Santoso",
                    "photo": f"{mytelu.MYTELU_BASE}/uploads/profiles/budi.jpg",
                },
                "content": "Halo kampus!",
                "image": f"{mytelu.MYTELU_BASE}/uploads/feeds/post1.png",
                "created_at": "2026-10-05 14:20:00",
                "like_count": 19,
                "comment_count": 4,
                "pinned": True,
                "commentable": False,
            },
            {
                "id": 302,
                "author": {
                    "username": "siti",
                    "fullname": "Siti Aminah",
                    "photo": "https://cdn.telkomuniversity.ac.id/siti.png",
                },
                "content": "Post tanpa lampiran",
                "image": None,
                "created_at": "2026-10-05 15:00:00",
                "like_count": 0,
                "comment_count": 0,
                "pinned": False,
                "commentable": True,
            },
        ],
    }
    serialized = json.dumps(result)
    cached_text = (cache_dir / "mytelu-token").read_text(encoding="ascii")
    assert FAKE_NIK not in serialized and FAKE_NIK not in cached_text
    assert FAKE_SSO not in serialized and FAKE_SSO not in cached_text
    assert TOKEN_1 not in serialized


def test_get_feed_comments_happy_path_feed_id_and_images(monkeypatch, isolated_mytelu):
    cache_dir, _ = isolated_mytelu
    payload = {
        "success": True,
        "data": [
            {
                "comment_id": "901",
                "userid": "u-70",
                "username": "andi",
                "fullname": "Andi Wijaya",
                "profile_photo": "uploads/avatar/andi.jpg",
                "comment_": "Mantap infonya!",
                "comment_photo": "/uploads/comments/901.png",
                "created_at": "2026-10-05 16:00:00",
            },
            {
                "comment_id": 902,
                "userid": "u-71",
                "username": "rina",
                "fullname": "Rina Sari",
                "profile_photo": "https://cdn.telkomuniversity.ac.id/rina.jpg",
                "comment_": "Terima kasih",
                "comment_photo": None,
                "created_at": "2026-10-05 16:05:00",
            },
        ],
        "metadata": {
            "totalData": 12,
            "currentPage": 2,
            "dataPerPage": 5,
            "totalPage": 3,
        },
    }

    def router(call):
        if call["url"].endswith("/v2/auth/login"):
            return FakeResponse(200, _login_payload(TOKEN_1))
        if call["url"].endswith("/v2/feeds/comments/list"):
            assert call["method"] == "GET"
            assert call["params"] == {"feedId": "301", "currentPage": "2", "pageSize": "5"}
            assert "nim" not in call["params"]
            return FakeResponse(200, payload)
        raise AssertionError(f"Unexpected call: {call}")

    _install_router(monkeypatch, router)
    result = mytelu.get_feed_comments(feed_id=301, page=2)

    assert result == {
        "feed_id": 301,
        "page": 2,
        "total_pages": 3,
        "total": 12,
        "comments": [
            {
                "id": 901,
                "author": {
                    "username": "andi",
                    "fullname": "Andi Wijaya",
                    "photo": f"{mytelu.MYTELU_BASE}/uploads/avatar/andi.jpg",
                },
                "text": "Mantap infonya!",
                "image": f"{mytelu.MYTELU_BASE}/uploads/comments/901.png",
                "created_at": "2026-10-05 16:00:00",
            },
            {
                "id": 902,
                "author": {
                    "username": "rina",
                    "fullname": "Rina Sari",
                    "photo": "https://cdn.telkomuniversity.ac.id/rina.jpg",
                },
                "text": "Terima kasih",
                "image": None,
                "created_at": "2026-10-05 16:05:00",
            },
        ],
    }
    serialized = json.dumps(result)
    cached_text = (cache_dir / "mytelu-token").read_text(encoding="ascii")
    assert FAKE_NIK not in serialized and FAKE_NIK not in cached_text
    assert FAKE_SSO not in serialized and FAKE_SSO not in cached_text
    assert TOKEN_1 not in serialized


def test_inject_nim_false_on_new_endpoints_and_true_on_existing_get(monkeypatch):
    def router(call):
        url = call["url"]
        if url.endswith("/v2/auth/login"):
            return FakeResponse(200, _login_payload(TOKEN_1))
        if url.endswith("/students-auth/data"):
            return FakeResponse(200, {"ipk": 3.8, "sks": 60, "tak": 50})
        if url.endswith("/students-auth/ip/semester/"):
            return FakeResponse(200, {"ip": 3.9})
        if url.endswith("/students-auth/sks/semester/"):
            return FakeResponse(200, {"sks": 20})
        if url.endswith("/students-auth/nilai"):
            return FakeResponse(200, [])
        return FakeResponse(200, {"data": [], "metadata": {}})

    calls = _install_router(monkeypatch, router)

    mytelu.get_notifications(page=1)
    mytelu.get_news(page=1)
    mytelu.get_feeds(page=1)
    mytelu.get_feed_comments(feed_id=77, page=1)
    mytelu.get_grades(term="2627/1")

    by_path = {c["url"].removeprefix(mytelu.MYTELU_BASE): c for c in calls}
    for path in (
        "/v2/notifications/user-list",
        "/v2/news/list",
        "/v2/feeds/list",
        "/v2/feeds/comments/list",
    ):
        assert "nim" not in by_path[path]["params"]

    assert by_path["/students-auth/data"]["params"] == {"nim": FAKE_NIM}
    assert by_path["/students-auth/nilai"]["params"]["nim"] == FAKE_NIM


@pytest.mark.parametrize(
    "empty_payload",
    [
        {},
        {"success": True, "data": []},
        {"success": True, "data": None},
        {"message": "Data tidak ditemukan"},
    ],
)
def test_new_endpoints_handle_empty_or_missing_data(monkeypatch, empty_payload):
    def router(call):
        if call["url"].endswith("/v2/auth/login"):
            return FakeResponse(200, _login_payload(TOKEN_1))
        return FakeResponse(200, empty_payload)

    _install_router(monkeypatch, router)

    assert mytelu.get_notifications(page=4) == {
        "page": 4,
        "total_pages": None,
        "total": None,
        "notifications": [],
    }
    assert mytelu.get_news(page=5) == {
        "page": 5,
        "total_pages": None,
        "total": None,
        "news": [],
    }
    assert mytelu.get_feeds(page=6) == {
        "page": 6,
        "total_pages": None,
        "total": None,
        "feeds": [],
    }
    assert mytelu.get_feed_comments(feed_id=404, page=7) == {
        "feed_id": 404,
        "page": 7,
        "total_pages": None,
        "total": None,
        "comments": [],
    }


@pytest.mark.parametrize(
    ("endpoint_path", "call_fn", "item_key", "sample_row"),
    [
        (
            "/v2/notifications/user-list",
            lambda: mytelu.get_notifications(page=2),
            "notifications",
            {"id": 1, "title": "Notif", "body": "Body"},
        ),
        (
            "/v2/news/list",
            lambda: mytelu.get_news(page=2),
            "news",
            {"id": 2, "title": "Berita", "content": "Isi"},
        ),
        (
            "/v2/feeds/list",
            lambda: mytelu.get_feeds(page=2),
            "feeds",
            {"id": 3, "username": "u", "fullname": "User", "content": "Post"},
        ),
        (
            "/v2/feeds/comments/list",
            lambda: mytelu.get_feed_comments(feed_id=10, page=2),
            "comments",
            {"comment_id": 4, "username": "u", "fullname": "User", "comment_": "Hi"},
        ),
    ],
)
def test_new_endpoints_401_triggers_single_relogin_and_retry(
    monkeypatch,
    isolated_mytelu,
    endpoint_path,
    call_fn,
    item_key,
    sample_row,
):
    cache_dir, _ = isolated_mytelu
    cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    (cache_dir / "mytelu-token").write_text(TOKEN_WITH_NIM, encoding="ascii")

    login_calls = 0
    endpoint_calls = 0

    def router(call):
        nonlocal login_calls, endpoint_calls
        if call["url"].endswith("/v2/auth/login"):
            login_calls += 1
            assert "fcmToken" not in call["data"]
            return FakeResponse(200, _login_payload(TOKEN_2))
        if call["url"].endswith(endpoint_path):
            endpoint_calls += 1
            assert "nim" not in call["params"]
            if endpoint_calls == 1:
                assert call["headers"]["Authorization"] == f"Bearer {TOKEN_WITH_NIM}"
                return FakeResponse(401, text="Unauthorized")
            assert call["headers"]["Authorization"] == f"Bearer {TOKEN_2}"
            return FakeResponse(
                200,
                {
                    "success": True,
                    "data": [sample_row],
                    "metadata": {"currentPage": 2, "totalPage": 4, "totalData": 40},
                },
            )
        raise AssertionError(f"Unexpected call: {call}")

    _install_router(monkeypatch, router)
    result = call_fn()

    assert login_calls == 1
    assert endpoint_calls == 2
    assert result["page"] == 2
    assert result["total_pages"] == 4
    assert result["total"] == 40
    assert len(result[item_key]) == 1
    assert (cache_dir / "mytelu-token").read_text(encoding="ascii") == TOKEN_2
    serialized = json.dumps(result)
    assert FAKE_NIK not in serialized
    assert FAKE_SSO not in serialized
    assert TOKEN_2 not in serialized
