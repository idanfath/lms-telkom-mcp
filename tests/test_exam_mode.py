import json
from datetime import datetime
from unittest.mock import Mock

import pytest

from lms_telkom_mcp import runtime
from lms_telkom_mcp.auth import oidc, session
from lms_telkom_mcp.auth.exam_mode import ExamBlocked, protection


def config(*exams):
    oidc.CONFIG_PATH.write_text(
        json.dumps(
            {
                "exam_mode": {
                    "enabled": True,
                    "timezone": "Asia/Jakarta",
                    "schedules": [
                        {"name": "UAS", "start": start, "end": end} for start, end in exams
                    ],
                }
            }
        )
    )


@pytest.mark.parametrize(
    ("at", "active"), [("00:44", False), ("00:45", True), ("03:14", True), ("03:15", False)]
)
def test_jakarta_buffer(at, active):
    config(("2026-12-15 08:00", "2026-12-15 10:00"))
    block = protection(datetime.fromisoformat(f"2026-12-15T{at}+00:00"))
    assert bool(block) == active
    if active:
        assert block.until == "2026-12-15T10:15:00+07:00"


def test_adjacent_windows():
    config(("2026-12-15 08:00", "2026-12-15 10:00"), ("2026-12-15 10:30", "2026-12-15 12:00"))
    assert (
        protection(datetime.fromisoformat("2026-12-15T09:00+07:00")).until
        == "2026-12-15T12:15:00+07:00"
    )


@pytest.fixture
def login(monkeypatch):
    monkeypatch.delenv("LMS_MOODLE_SESSION")
    login = Mock(return_value="fresh")
    monkeypatch.setattr(session, "sign_in", login)
    monkeypatch.setattr(session, "validate", lambda token: token != "invalid")
    return login


@pytest.mark.parametrize("content", ["{}", "broken", "null", None])
def test_fail_closed(login, content):
    if content is None:
        oidc.CONFIG_PATH.unlink()
    else:
        oidc.CONFIG_PATH.write_text(content)
    with pytest.raises(ExamBlocked, match="EXAM_CONFIG_INVALID"):
        runtime.sessions.get()
    login.assert_not_called()


def test_hot_reload_and_valid_session(login):
    manager = runtime.sessions
    with manager.cache.lock():
        manager.cache.write("valid")
    config(("2000-01-01 10:00", "2099-01-01 11:00"))
    assert manager.get() == "valid"
    with pytest.raises(ExamBlocked, match="EXAM_MODE_ACTIVE"):
        manager.get(expired="valid")
    login.assert_not_called()
    config()
    assert manager.get() == "fresh"


@pytest.mark.parametrize("saved", [None, "invalid", "valid"])
def test_startup_never_regenerates(login, saved):
    manager = runtime.sessions
    if saved:
        with manager.cache.lock():
            manager.cache.write(saved)
    manager.warm_up()
    login.assert_not_called()
    assert manager.get() == ("valid" if saved == "valid" else "fresh")


@pytest.mark.parametrize(
    "minutes, code",
    [
        (5, None),
        (10, "EXAM_MODE_ACTIVE"),
        (-1, "EXAM_CONFIG_INVALID"),
        (True, "EXAM_CONFIG_INVALID"),
    ],
)
def test_configured_buffer(minutes, code):
    config(("2026-12-15 08:00", "2026-12-15 10:00"))
    data = json.loads(oidc.CONFIG_PATH.read_text())
    data["exam_mode"]["buffer_minutes"] = minutes
    oidc.CONFIG_PATH.write_text(json.dumps(data))
    block = protection(datetime.fromisoformat("2026-12-15T07:50+07:00"))
    assert (block.code if block else None) == code
