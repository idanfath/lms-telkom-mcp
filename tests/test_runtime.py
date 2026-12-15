import asyncio
import socket
import subprocess
import sys
import time
from unittest.mock import Mock

import httpx
import pytest
import requests
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp.exceptions import ToolError

from lms_telkom_mcp.server import mcp
from lms_telkom_mcp.services import assign, course, courses


def call(name, **args):
    return asyncio.run(mcp.call_tool("lms_" + name, args))[1]


def test_stdio_discovery_without_token():
    async def check():
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "lms_telkom_mcp"], env={"LMS_MOODLE_SESSION": ""}
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            assert len(tools) == 31
            assert all("token" not in t.inputSchema["properties"] for t in tools)
            result = await session.call_tool("lms_list_courses", {})
            assert result.isError
            assert "LMS_MOODLE_SESSION" in result.content[0].text

    asyncio.run(check())


def test_http_serves_several_clients_on_loopback():
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    server = subprocess.Popen(
        [sys.executable, "-m", "lms_telkom_mcp", "--http", "--port", str(port)],
        env={"LMS_MOODLE_SESSION": ""},
        stderr=subprocess.DEVNULL,
    )

    async def discover():
        url = f"http://127.0.0.1:{port}/mcp"
        async with (
            streamable_http_client(url) as (read, write, *_),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            return len((await session.list_tools()).tools)

    async def check():
        return await asyncio.gather(discover(), discover())

    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), 1).close()
                break
            except OSError:
                time.sleep(0.1)
        assert asyncio.run(check()) == [31, 31]
        # A gateway may send a session ID from before a restart.
        stale = httpx.post(
            f"http://127.0.0.1:{port}/mcp",
            headers={
                "Accept": "application/json, text/event-stream",
                "Mcp-Session-Id": "0" * 32,
                "Mcp-Protocol-Version": "2025-06-18",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert stale.status_code == 200 and "lms_list_courses" in stale.text
        # A web page that resolves its own hostname to loopback must be refused.
        rebound = httpx.post(
            f"http://127.0.0.1:{port}/mcp", headers={"Host": "evil.example.com"}, json={}
        )
        assert rebound.status_code == 421
    finally:
        server.terminate()
        server.wait(10)


def test_no_implicit_login(monkeypatch):
    monkeypatch.setenv("LMS_MOODLE_SESSION", "  ")
    login = Mock()
    monkeypatch.setattr("lms_telkom_mcp.auth.session.sign_in", login)
    with pytest.raises(ToolError, match="LMS_MOODLE_SESSION"):
        call("list_courses")
    login.assert_not_called()


def test_redaction_and_client_lifetime(monkeypatch):
    close = Mock()
    monkeypatch.setattr(requests.Session, "close", close)

    def load(lms, **kwargs):
        assert lms.session.cookies["MoodleSession"] == "offline-session"
        return [{"url": "/?sesskey=abc", "sesskey": "abc", "title": "offline-session"}]

    monkeypatch.setattr(courses, "get_enrolled_courses", load)
    data = call("list_courses")
    assert "offline-session" not in str(data)
    assert "abc" not in str(data)
    close.assert_called_once()


def test_safe_errors(monkeypatch):
    failure = requests.Timeout("offline-session /ajax?sesskey=secret")
    monkeypatch.setattr(courses, "get_enrolled_courses", Mock(side_effect=failure))
    with pytest.raises(ToolError, match="connectivity") as err:
        call("list_courses")
    assert "offline-session" not in str(err.value)
    assert "secret" not in str(err.value)


def test_login_redirect_rejected_before_parsing(monkeypatch):
    def redirect(adapter, request, **kwargs):
        response = requests.Response()
        response.request = request
        response._content_consumed = True
        response.status_code = 302
        response.url = request.url
        response.headers["Location"] = "/login/index.php"
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", redirect, raising=False)
    with pytest.raises(ToolError, match="LMS_MOODLE_SESSION"):
        call("get_assignment", cmid=8)


def test_other_sharepoint_tenants_are_list_only(monkeypatch):
    item = {"source": "sharepoint", "url": "https://test.sharepoint.com/file", "name": "file"}
    monkeypatch.setattr(course, "discover_course_files", Mock(return_value=[item]))
    auth = Mock()
    monkeypatch.setattr("lms_telkom_mcp.auth.session.sign_in", auth)
    assert call("download_course_files", course_id=1)["files"] == [item]
    result = call("download_course_files", course_id=1, download_all=True)
    assert result["status"] == "failed"
    assert "Unsupported SharePoint tenant" in result["errors"][0]["reason"]
    auth.assert_not_called()


@pytest.mark.parametrize("name", ["../escape", "/absolute", "linked", "a\\b"])
def test_untrusted_attachment_names(monkeypatch, tmp_path, name):
    (tmp_path / "linked").symlink_to(tmp_path.parent / "outside")
    info = {"intro_attachments": [{"name": name, "url": "/file"}]}
    monkeypatch.setattr(assign, "get_assign_info", Mock(return_value=info))
    with pytest.raises(ToolError, match="unsafe|symlink"):
        call("download_assignment_files", cmid=1, download_all=True)


def test_quiz_cache_symlink(tmp_path):
    root = tmp_path / ".quiz-cache"
    root.mkdir()
    (root / "quiz").symlink_to(tmp_path.parent)
    with pytest.raises(ToolError, match="symlinks"):
        call("review_quiz", cmid=1)


@pytest.mark.parametrize(
    ("name", "args", "message"),
    [
        ("download_course_files", {}, "course_id"),
        ("download_course_files", {"course_id": 1, "download_all": True, "files": ["a"]}, "Choose"),
        ("edit_assignment", {"cmid": 1}, "Provide"),
        ("submit_assignment", {"cmid": 1, "file_paths": ["missing"]}, "existing file"),
        ("submit_assignment", {"cmid": 1, "file_paths": ["../private"]}, "LMS_FILES_DIR"),
        ("review_quiz", {"cmid": 1, "media_dir": "outside"}, "LMS_FILES_DIR"),
        ("download_assignment_files", {"cmid": 1, "out_dir": "../"}, "LMS_FILES_DIR"),
        ("add_comment", {"cmid": 1, "content": " "}, "validation"),
        ("cancel_assignment", {"cmid": 0}, "validation"),
    ],
)
def test_invalid_inputs(tmp_path, name, args, message):
    (tmp_path / "outside").symlink_to(tmp_path.parent)
    with pytest.raises(ToolError, match=message):
        call(name, **args)


def test_download_real_assignment_parser(monkeypatch, tmp_path):
    def respond(adapter, request, **kwargs):
        assert request.headers["Cookie"] == "MoodleSession=offline-session"
        response = requests.Response()
        response.request = request
        response.url = request.url
        response.status_code = 200
        response._content_consumed = True
        if "/mod/assign/view.php" in request.url:
            response._content = b'<h1>Lab</h1><a href="/pluginfile.php/42/mod_assign/introattachment/0/lab.pdf">lab.pdf</a>'
        else:
            assert request.url.endswith("/lab.pdf")
            response._content = b"Lab notes"
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", respond, raising=False)
    info = call("get_assignment", cmid=12)
    filename = info["intro_attachments"][0]["name"]
    result = call("download_assignment_files", cmid=12, files=[filename], out_dir="lab")
    assert result["count"] == 1
    assert (tmp_path / "lab" / "lab.pdf").read_bytes() == b"Lab notes"


def test_comment_rejection_is_a_tool_error(monkeypatch):
    monkeypatch.setattr(assign, "handle_comments", Mock(return_value={"error": "offline-session"}))
    with pytest.raises(ToolError, match="Moodle rejected") as err:
        call("add_comment", cmid=3, content="Hello")
    assert "offline-session" not in str(err.value)
