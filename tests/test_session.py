import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock

import pytest
import requests
from mcp.server.fastmcp.exceptions import ToolError

from lms_telkom_mcp import runtime
from lms_telkom_mcp.auth import session
from lms_telkom_mcp.auth.cache import SessionCache
from lms_telkom_mcp.auth.oidc import LoginRequired
from lms_telkom_mcp.core.client import LMSClient
from lms_telkom_mcp.core.config import LMS_CHECK_URL
from lms_telkom_mcp.core.output import save_output
from lms_telkom_mcp.core.responses import AccessDenied, SessionExpired
from lms_telkom_mcp.server import mcp
from lms_telkom_mcp.services import assign, course, courses


@pytest.fixture
def native(monkeypatch):
    monkeypatch.delenv("LMS_MOODLE_SESSION")
    cache = runtime.sessions.cache
    with cache.lock():
        cache.write("first-session")
    login = Mock(return_value="renewed-session")
    monkeypatch.setattr(session, "sign_in", login)
    monkeypatch.setattr(session, "validate", Mock(return_value=True))
    return login


def call(name, **kwargs):
    return asyncio.run(mcp.call_tool("lms_" + name, kwargs))[1]


def test_cached_startup_and_refresh(native):
    manager = runtime.sessions
    assert manager.get() == "first-session"
    native.assert_not_called()
    assert manager.get() == "first-session"
    session.validate.assert_called_once_with("first-session")
    assert manager.get(expired="first-session") == "renewed-session"
    native.assert_called_once_with()
    assert manager.cache.read() == "renewed-session"
    assert manager.cache.path.stat().st_mode & 0o777 == 0o600
    assert manager.cache.root.stat().st_mode & 0o777 == 0o700
    assert session.SessionManager(manager.cache).get() == "renewed-session"
    assert native.call_count == 1


def test_expired_cache_on_first_tool_call(native):
    session.validate.side_effect = [False, True]
    assert runtime.sessions.get() == "renewed-session"
    assert native.call_count == 1


def test_other_process_renews_first(native):
    manager = runtime.sessions
    assert manager.get() == "first-session"
    with manager.cache.lock():
        manager.cache.write("newer-session")
    assert manager.get(expired="first-session") == "newer-session"
    native.assert_not_called()


def test_missing_credentials_require_configuration(tmp_path, monkeypatch):
    monkeypatch.delenv("LMS_MOODLE_SESSION")
    monkeypatch.delenv("ESTSAUTHPERSISTENT", raising=False)
    with pytest.raises(LoginRequired):
        session.SessionManager(SessionCache(tmp_path / "blank")).get()


def test_parallel_refresh_uses_one_login(native):
    manager = runtime.sessions
    old = manager.get()
    barrier = Barrier(8)

    def worker():
        barrier.wait(timeout=5)
        return manager.get(expired=old)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = [pool.submit(worker) for _ in range(8)]
    assert {f.result() for f in results} == {"renewed-session"}
    assert native.call_count == 1


def test_read_only_ajax_retry(native, monkeypatch):
    def comments(lms, cmid, action):
        assert action == "list"
        if lms.session.cookies["MoodleSession"] == "first-session":
            raise SessionExpired
        return {"list": [{"id": 2}]}

    operation = Mock(side_effect=comments)
    monkeypatch.setattr(assign, "handle_comments", operation)
    assert call("list_comments", cmid=7)["list"][0]["id"] == 2
    assert operation.call_count == 2
    assert native.call_count == 1


@pytest.mark.parametrize(
    ("tool", "operation", "args"),
    [
        ("submit_assignment", "submit_assignment", {"file_paths": ["draft.txt"]}),
        ("edit_assignment", "edit_assignment", {"delete_files": ["draft.txt"]}),
        ("cancel_assignment", "cancel_assignment", {}),
        ("add_comment", "handle_comments", {"content": "test"}),
        ("delete_comment", "handle_comments", {"comment_id": 4}),
    ],
)
def test_no_remote_write_replay(native, monkeypatch, tmp_path, tool, operation, args):
    (tmp_path / "draft.txt").write_text("fixture")
    write = Mock(side_effect=SessionExpired)
    monkeypatch.setattr(assign, operation, write)
    with pytest.raises(ToolError, match="not repeated"):
        call(tool, cmid=3, **args)
    assert write.call_count == native.call_count == 1
    assert runtime.sessions.get() == "renewed-session"


def test_retry_stops_after_second_failure(native, monkeypatch):
    read = Mock(side_effect=SessionExpired)
    monkeypatch.setattr(courses, "get_enrolled_courses", read)
    with pytest.raises(ToolError, match="ESTSAUTHPERSISTENT"):
        call("list_courses")
    assert read.call_count == 2
    assert native.call_count == 1


def test_login_failed_after_write(native, monkeypatch):
    native.side_effect = LoginRequired
    write = Mock(side_effect=SessionExpired)
    monkeypatch.setattr(assign, "submit_assignment", write)
    with pytest.raises(ToolError, match="Outcome unknown"):
        asyncio.run(runtime.run(assign.submit_assignment))
    assert write.call_count == 1


def test_download_retry_only_before_output(native, monkeypatch, tmp_path):
    before = Mock(side_effect=[SessionExpired(), {"status": "downloaded"}])
    monkeypatch.setattr(course, "download_course_files", before)
    assert call("download_course_files", course_id=7, download_all=True)["status"] == "downloaded"
    assert before.call_count == 2

    def partial(*args, **kw):
        save_output(tmp_path / "first.pdf", b"one")
        raise SessionExpired

    after = Mock(side_effect=partial)
    native.return_value = "third-session"
    monkeypatch.setattr(course, "download_course_files", after)
    with pytest.raises(ToolError, match="not repeated"):
        call("download_course_files", course_id=7, download_all=True)
    assert after.call_count == 1
    assert (tmp_path / "first.pdf").read_bytes() == b"one"


@pytest.mark.parametrize(
    ("status", "location", "body", "kind"),
    [
        (302, "/login/index.php", "", SessionExpired),
        (303, "https://login.microsoftonline.com/common", "", SessionExpired),
        (401, "", "", SessionExpired),
        (200, "", '<body id="page-login-index">', SessionExpired),
        (200, "", "<div>You are not logged in.</div>", SessionExpired),
        (200, "", '[{"error":true,"exception":{"errorcode":"invalidsesskey"}}]', SessionExpired),
        (403, "", "Forbidden", AccessDenied),
        (302, "/enrol/index.php?id=4", "", AccessDenied),
        (302, "https://example.net/", "", ValueError),
    ],
)
def test_real_request_hooks(monkeypatch, status, location, body, kind):
    def send(adapter, request, **kwargs):
        response = requests.Response()
        response.url = request.url
        response.request = request
        response.status_code = status
        response._content = body.encode()
        response._content_consumed = True
        response.headers["Content-Type"] = (
            "application/json" if body.startswith("[") else "text/html"
        )
        if location:
            response.headers["Location"] = location
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send, raising=False)
    with pytest.raises(kind):
        LMSClient("dummy").get(LMS_CHECK_URL)


def test_network_error_does_not_trigger_auth(native, monkeypatch):
    monkeypatch.setattr(courses, "get_enrolled_courses", Mock(side_effect=requests.Timeout()))
    with pytest.raises(ToolError, match="connectivity"):
        call("list_courses")
    native.assert_not_called()


def test_refresh_failure_has_a_cooldown(native):
    native.side_effect = LoginRequired
    manager = runtime.sessions
    old = manager.get()
    for _ in range(3):
        with pytest.raises(LoginRequired):
            manager.get(expired=old)
    assert native.call_count == 1
    with manager.cache.lock():
        manager.cache.write("new-interactive-session")
    assert manager.get() == "new-interactive-session"


def test_override_does_not_switch_accounts(monkeypatch, native):
    monkeypatch.setenv("LMS_MOODLE_SESSION", "temporary-session")
    manager = runtime.sessions
    assert manager.get() == "temporary-session"
    with pytest.raises(LoginRequired):
        manager.get(expired="temporary-session")
    assert manager.cache.read() == "first-session"
    native.assert_not_called()


def test_read_renews_after_html_login_and_rebuilds_client(monkeypatch, native):
    seen = []

    def send(adapter, request, **kwargs):
        seen.append(request.headers["Cookie"])
        r = requests.Response()
        r.url = request.url
        r.request = request
        r.status_code = 200
        r.headers["Content-Type"] = "text/html"
        r._content = (
            b'<form id="login"></form>' if len(seen) == 1 else b"<h1>Expected assignment</h1>"
        )
        r._content_consumed = True
        return r

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send, raising=False)
    assert call("get_assignment", cmid=3)["title"] == "Expected assignment"
    assert seen == ["MoodleSession=first-session", "MoodleSession=renewed-session"]
    assert native.call_count == 1


def test_warm_up_checks_lms_once_per_process(native):
    session.validate.return_value = False
    runtime.sessions.warm_up()
    runtime.sessions.warm_up()
    session.validate.assert_called_once()
    native.assert_not_called()
