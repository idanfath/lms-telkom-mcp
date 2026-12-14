"""The app web service: token handling, the read allowlist and the fallback to the web session."""

import base64
import hashlib
import io
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from lms_telkom_mcp.auth import oidc
from lms_telkom_mcp.core import cache, mobile
from lms_telkom_mcp.core.client import LMSClient
from lms_telkom_mcp.core.mobile import MobileError
from lms_telkom_mcp.core.responses import SessionExpired
from lms_telkom_mcp.services import courses

from .test_course import FakeResponse

NOTIFICATIONS = "message_popup_get_popup_notifications"
ENROLLED_COURSES = "core_course_get_enrolled_courses_by_timeline_classification"
COURSES_BY_FIELD = "core_course_get_courses_by_field"
TOKEN = "a1b2c3d4e5f6"


class Server:
    """Stands in for LMS below requests, so redirects, hooks and cookies behave as they do live."""

    def __init__(self):
        self.launches = 0
        self.calls = []
        self.location = None
        self.launch_status = 302
        self.replies = []

    def send(self, request, **kwargs):
        url = urlsplit(request.url)
        response = requests.Response()
        response.request, response.url, response.status_code = request, request.url, 200
        response.raw = io.BytesIO()
        if url.path == "/admin/tool/mobile/launch.php":
            self.launches += 1
            passport = parse_qs(url.query)["passport"][0]
            signature = hashlib.md5((mobile.ROOT + passport).encode()).hexdigest()
            payload = base64.b64encode(f"{signature}:::{TOKEN}".encode()).decode()
            response.status_code = self.launch_status
            response.headers["Location"] = self.location or f"moodlemobile://token={payload}"
            response._content = b""
            return response
        assert url.path == "/webservice/rest/server.php"
        self.calls.append(request)
        reply = self.replies.pop(0) if self.replies else {"unreadcount": 1, "notifications": []}
        if isinstance(reply, Exception):
            raise reply
        response.headers["Content-Type"] = "application/json"
        response._content = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
        return response


@pytest.fixture
def lms(monkeypatch):
    server = Server()
    monkeypatch.setattr(
        requests.adapters.HTTPAdapter,
        "send",
        lambda _, request, **kwargs: server.send(request, **kwargs),
        raising=False,
    )
    server.client = LMSClient("web-session")
    server.client.call_ajax = Mock(return_value="from the web session")
    server.read = lambda: mobile.read(server.client, NOTIFICATIONS, {"useridto": 0, "limit": 5})
    return server


def test_token_is_reused_and_only_sent_in_the_body(lms, caplog):
    caplog.set_level(logging.DEBUG)
    assert lms.read()["unreadcount"] == lms.read()["unreadcount"] == 1
    assert (lms.launches, len(lms.calls)) == (1, 2)
    call = lms.calls[0]
    assert parse_qs(call.body)["wstoken"] == [TOKEN]
    assert TOKEN not in call.url and "Cookie" not in call.headers
    assert TOKEN not in caplog.text
    lms.client.call_ajax.assert_not_called()


def restart(user="7"):
    cache.clear()
    cache.set_owner(user)


def test_token_survives_a_restart_for_the_same_account_only(lms, monkeypatch):
    monkeypatch.delenv("LMS_MOODLE_SESSION")
    cache.set_owner("7")
    lms.read()
    assert mobile.store.path.read_text() == f"7:{TOKEN}"
    assert mobile.store.path.stat().st_mode & 0o077 == 0
    restart()
    assert lms.read()["unreadcount"] == 1
    assert lms.launches == 1
    restart(user="8")
    lms.read()
    assert lms.launches == 2
    assert mobile.store.path.read_text() == f"8:{TOKEN}"


def test_injected_session_is_never_saved(lms):
    cache.set_owner("7")
    lms.read()
    assert not mobile.store.path.exists()


def test_rejected_saved_token_is_replaced(lms, monkeypatch):
    monkeypatch.delenv("LMS_MOODLE_SESSION")
    cache.set_owner("7")
    with mobile.store.lock():
        mobile.store.write("7:0ld")
    lms.replies = [{"exception": "x", "errorcode": "invalidtoken"}]
    assert lms.read()["unreadcount"] == 1
    assert mobile.store.path.read_text() == f"7:{TOKEN}"


def test_rejected_token_is_renewed_once(lms):
    expired = {"exception": "x", "errorcode": "invalidtoken", "message": "m"}
    lms.read()
    lms.replies = [expired]
    assert lms.read()["unreadcount"] == 1
    assert lms.launches == 2
    lms.replies = [expired, expired]
    assert lms.read() == "from the web session"


@pytest.mark.parametrize(
    "reply",
    [
        {"exception": "x", "errorcode": "accessexception", "message": "private detail"},
        b"<html>maintenance</html>",
        requests.ConnectionError("private detail"),
    ],
)
def test_failure_uses_the_web_session(lms, caplog, reply):
    lms.replies = [reply]
    assert lms.read() == "from the web session"
    assert "Used the web session" in caplog.text
    assert "private detail" not in caplog.text and TOKEN not in caplog.text


@pytest.mark.parametrize(
    "location",
    [
        "https://lms.telkomuniversity.ac.id/my/",
        "moodlemobile://token=%%%",
        "moodlemobile://token=" + base64.b64encode(b"wrong:::stolen").decode(),
    ],
)
def test_bad_launch_is_not_repeated(lms, location):
    lms.location = location
    assert lms.read() == lms.read() == "from the web session"
    assert (lms.launches, lms.calls) == (1, [])


def test_forbidden_launch_uses_the_web_session(lms):
    lms.launch_status = 403
    assert lms.read() == "from the web session"


def test_expired_web_session_is_reported_for_renewal(lms):
    lms.location = "https://lms.telkomuniversity.ac.id/login/index.php"
    with pytest.raises(SessionExpired):
        lms.read()
    lms.location = None
    assert lms.read()["unreadcount"] == 1


@pytest.mark.parametrize(
    "schedules", ['[{"name":"UAS","start":"2000-01-01 08:00","end":"2099-01-01 08:00"}]', "broken"]
)
def test_exam_mode_keeps_using_the_web_session(lms, schedules):
    oidc.CONFIG_PATH.write_text(
        '{"exam_mode":{"enabled":true,"timezone":"Asia/Jakarta","schedules":' + schedules + "}}"
    )
    assert lms.read() == "from the web session"
    assert (lms.launches, lms.calls) == (0, [])


def test_writes_are_never_sent(lms):
    with pytest.raises(ValueError, match="Not an allowed read"):
        mobile.read(lms.client, "mod_assign_save_submission", {})
    with pytest.raises(ValueError, match="Not an allowed read"):
        mobile.call(lms.client, "mod_assign_save_submission", {})
    assert lms.calls == []
    lms.client.call_ajax.assert_not_called()


def test_nested_args_and_booleans_are_flattened(lms):
    args = {
        "courseids": [5, 8],
        "options": [{"name": "excludecontents", "value": True}, {"name": "flag", "value": False}],
        "nested": {"a": {"b": "x"}, "skip": None},
        "wstoken": "spoofed",
    }
    mobile.call(lms.client, NOTIFICATIONS, args)
    body = parse_qs(lms.calls[0].body)
    assert body["courseids[0]"] == ["5"]
    assert body["courseids[1]"] == ["8"]
    assert body["options[0][name]"] == ["excludecontents"]
    assert body["options[0][value]"] == ["1"]
    assert body["options[1][name]"] == ["flag"]
    assert body["options[1][value]"] == ["0"]
    assert body["nested[a][b]"] == ["x"]
    assert "nested[skip]" not in body
    assert body["wstoken"] == [TOKEN]


def test_call_raises_mobile_error_in_exam_mode_and_read_stays_silent(lms, caplog):
    oidc.CONFIG_PATH.write_text(
        '{"exam_mode":{"enabled":true,"timezone":"Asia/Jakarta","schedules":'
        '[{"name":"UAS","start":"2000-01-01 08:00","end":"2099-01-01 08:00"}]}}'
    )
    with pytest.raises(MobileError, match="exam mode"):
        mobile.call(lms.client, NOTIFICATIONS, {})
    caplog.clear()
    assert lms.read() == "from the web session"
    assert caplog.text == ""
    assert (lms.launches, lms.calls) == (0, [])


def test_concurrent_invalidtoken_renews_once_without_deleting_new_token(monkeypatch):
    monkeypatch.delenv("LMS_MOODLE_SESSION")
    cache.set_owner("7")
    with mobile.store.lock():
        mobile.store.write("7:0ldtoken")

    barrier = threading.Barrier(2, timeout=5)
    launches = 0
    launch_lock = threading.Lock()
    new_token = "newtoken999"

    def send(_, request, **kwargs):
        nonlocal launches
        url = urlsplit(request.url)
        response = requests.Response()
        response.request, response.url, response.status_code = request, request.url, 200
        response.raw = io.BytesIO()
        if url.path == "/admin/tool/mobile/launch.php":
            with launch_lock:
                launches += 1
            passport = parse_qs(url.query)["passport"][0]
            sig = hashlib.md5((mobile.ROOT + passport).encode()).hexdigest()
            payload = base64.b64encode(f"{sig}:::{new_token}".encode()).decode()
            response.status_code = 302
            response.headers["Location"] = f"moodlemobile://token={payload}"
            response._content = b""
            return response
        token = parse_qs(request.body)["wstoken"][0]
        if token == "0ldtoken":
            # Both threads hit invalidtoken before either starts renewing.
            barrier.wait()
            reply = {"exception": "moodle_exception", "errorcode": "invalidtoken"}
        else:
            assert token == new_token
            reply = {"unreadcount": 3, "notifications": []}
        response.headers["Content-Type"] = "application/json"
        response._content = json.dumps(reply).encode()
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send, raising=False)
    client = LMSClient("web-session")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda _: mobile.call(client, NOTIFICATIONS, {"useridto": 0}), range(2))
        )
    assert [r["unreadcount"] for r in results] == [3, 3]
    assert launches == 1
    assert mobile.store.path.read_text() == f"7:{new_token}"


def test_courses_api_matches_web_output(lms):
    raw_courses = [
        {"id": 10, "shortname": "CS101", "fullname": "Algorithms", "coursecategory": "CS"},
        {"id": 20, "shortname": "MA102", "fullname": "Calculus", "coursecategory": "Math"},
        {"id": 30, "shortname": "PH103", "fullname": "Physics", "coursecategory": "Sci"},
    ]
    lms.replies = [
        {"courses": raw_courses},
        {
            "courses": [
                {
                    "id": 10,
                    "contacts": [
                        {"id": 1, "fullname": "Dr. Alpha"},
                        {"id": 2, "fullname": "Dr. Beta"},
                    ],
                },
                {"id": 20, "contacts": []},
                {"id": 30, "contacts": [{"id": 3, "fullname": "Dr. Gamma"}]},
            ]
        },
    ]
    api_result = courses.get_enrolled_courses(lms.client)
    assert [parse_qs(c.body)["wsfunction"][0] for c in lms.calls] == [
        ENROLLED_COURSES,
        COURSES_BY_FIELD,
    ]
    assert parse_qs(lms.calls[1].body)["field"] == ["ids"]
    assert parse_qs(lms.calls[1].body)["value"] == ["10,20,30"]

    # Compare against the web version on the same data.
    cache.clear()
    web_client = Mock()
    web_client.call_ajax.return_value = {"courses": raw_courses}
    pages = {
        "/course/info.php?id=10": '<ul class="teachers"><a>Dr. Alpha</a><a>Dr. Beta</a></ul>',
        "/course/info.php?id=20": '<ul class="teachers"></ul>',
        "/course/info.php?id=30": '<ul class="teachers"><a>Dr. Gamma</a></ul>',
    }
    web_client.get.side_effect = lambda url, **k: FakeResponse(status_code=200, text=pages[url])
    web_result = courses._get_enrolled_courses_web(web_client)
    assert api_result == web_result


def test_courses_lecturer_cache_refresh_and_partial_answers(lms):
    raw_courses = [
        {"id": 10, "shortname": "CS101", "fullname": "Algorithms", "coursecategory": "CS"},
        {"id": 20, "shortname": "MA102", "fullname": "Calculus", "coursecategory": "Math"},
        {"id": 30, "shortname": "PH103", "fullname": "Physics", "coursecategory": "Sci"},
    ]
    # Course 20 omitted (inaccessible), course 30 missing contacts (partial): neither may be cached.
    lms.replies = [
        {"courses": raw_courses},
        {
            "courses": [
                {"id": 10, "contacts": [{"id": 1, "fullname": "Dr. Alpha"}]},
                {"id": 30},
            ],
            "warnings": [{"item": "course", "itemid": 20, "warningcode": "1"}],
        },
    ]
    first = courses.get_enrolled_courses(lms.client)
    assert [c["lecturers"] for c in first] == [["Dr. Alpha"], [], []]
    assert cache.get(("lecturers", 10)) == ["Dr. Alpha"]
    assert cache.get(("lecturers", 20)) is None
    assert cache.get(("lecturers", 30)) is None

    # Second call asks only for the uncached courses (20, 30), then caches them.
    lms.replies = [
        {"courses": raw_courses},
        {
            "courses": [
                {"id": 20, "contacts": [{"id": 2, "fullname": "Dr. Beta"}]},
                {"id": 30, "contacts": []},
            ]
        },
    ]
    second = courses.get_enrolled_courses(lms.client)
    assert parse_qs(lms.calls[-1].body)["value"] == ["20,30"]
    assert [c["lecturers"] for c in second] == [["Dr. Alpha"], ["Dr. Beta"], []]

    # Third call skips core_course_get_courses_by_field entirely.
    calls_before = len(lms.calls)
    lms.replies = [{"courses": raw_courses}]
    third = courses.get_enrolled_courses(lms.client)
    assert len(lms.calls) == calls_before + 1
    assert [parse_qs(c.body)["wsfunction"][0] for c in lms.calls[calls_before:]] == [
        ENROLLED_COURSES
    ]
    assert third == second

    # refresh=True fetches all lecturers again.
    lms.replies = [
        {"courses": raw_courses},
        {
            "courses": [
                {"id": 10, "contacts": [{"id": 1, "fullname": "Dr. Updated"}]},
                {"id": 20, "contacts": []},
                {"id": 30, "contacts": []},
            ]
        },
    ]
    refreshed = courses.get_enrolled_courses(lms.client, refresh=True)
    assert parse_qs(lms.calls[-1].body)["value"] == ["10,20,30"]
    assert refreshed[0]["lecturers"] == ["Dr. Updated"]


def test_courses_fallback_and_exam_mode(lms, caplog, monkeypatch):
    raw_courses = [{"id": 10, "shortname": "CS101", "fullname": "Algo", "coursecategory": "CS"}]
    lms.client.call_ajax = Mock(return_value={"courses": raw_courses})
    monkeypatch.setattr(
        lms.client,
        "get",
        lambda url, **k: (
            LMSClient.get(lms.client, url, **k)
            if "launch.php" in url
            else FakeResponse(status_code=200, text='<ul class="teachers"><a>Web Doc</a></ul>')
        ),
    )

    # API failure falls back with one warning and never leaks message text or token.
    lms.replies = [{"exception": "x", "errorcode": "accessexception", "message": "secret detail"}]
    result = courses.get_enrolled_courses(lms.client)
    assert result[0]["lecturers"] == ["Web Doc"]
    assert "Mobile API failed for courses (accessexception)" in caplog.text
    assert "secret detail" not in caplog.text and TOKEN not in caplog.text

    # SessionExpired propagates rather than falling back silently.
    cache.clear()
    lms.location = "https://lms.telkomuniversity.ac.id/login/index.php"
    with pytest.raises(SessionExpired):
        courses.get_enrolled_courses(lms.client)

    # Exam Mode skips the API with no warning.
    lms.location = None
    caplog.clear()
    calls_before = (lms.launches, len(lms.calls))
    oidc.CONFIG_PATH.write_text(
        '{"exam_mode":{"enabled":true,"timezone":"Asia/Jakarta","schedules":'
        '[{"name":"UAS","start":"2000-01-01 08:00","end":"2099-01-01 08:00"}]}}'
    )
    result = courses.get_enrolled_courses(lms.client)
    assert result[0]["lecturers"] == ["Web Doc"]
    assert (lms.launches, len(lms.calls)) == calls_before
    assert caplog.text == ""
