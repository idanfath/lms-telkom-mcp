"""The app web service: token handling, the read allowlist and the fallback to the web session."""

import base64
import hashlib
import io
import json
import logging
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from lms_telkom_mcp.auth import oidc
from lms_telkom_mcp.core import cache, mobile
from lms_telkom_mcp.core.client import LMSClient
from lms_telkom_mcp.core.responses import SessionExpired

NOTIFICATIONS = "message_popup_get_popup_notifications"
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
    assert lms.calls == []
    lms.client.call_ajax.assert_not_called()
