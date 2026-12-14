import asyncio
import json
from datetime import datetime
from unittest.mock import Mock

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from lms_telkom_mcp import runtime, server
from lms_telkom_mcp.auth import exam_mode, oidc, session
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


def add(**exam):
    return asyncio.run(server.mcp.call_tool("lms_add_exam", exam))[1]


def test_add_exam_keeps_config_private():
    data = json.loads(oidc.CONFIG_PATH.read_text()) | {"estsauthpersistent": "secret"}
    oidc.CONFIG_PATH.write_text(json.dumps(data))
    exam = {"name": "UAS AKA", "start": "2099-01-05 08:00", "end": "2099-01-05 10:00"}
    result = add(**exam)
    assert result["status"] == "added" and result["exams"] == [exam]
    assert "secret" not in str(result)
    assert add(**exam)["status"] == "already_scheduled"
    saved = json.loads(oidc.CONFIG_PATH.read_text())
    assert saved["estsauthpersistent"] == "secret"
    assert saved["exam_mode"]["schedules"] == [exam]
    assert oidc.CONFIG_PATH.stat().st_mode & 0o077 == 0
    assert protection(datetime.fromisoformat("2099-01-05T07:50+07:00"))


@pytest.mark.parametrize(
    "start, end",
    [
        ("2099-01-05 10:00", "2099-01-05 08:00"),
        ("2099-01-05 08:00", "2099-01-07 08:00"),
        ("2001-01-05 08:00", "2001-01-05 10:00"),
        ("2099-02-30 08:00", "2099-02-30 10:00"),
        ("tomorrow", "2099-01-05 10:00"),
    ],
)
def test_bad_exam_changes_nothing(start, end):
    before = oidc.CONFIG_PATH.read_bytes()
    with pytest.raises(ToolError):
        add(name="UAS", start=start, end=end)
    assert oidc.CONFIG_PATH.read_bytes() == before


def test_weekly_exam_adds_one_entry_per_week():
    lab = {"name": "Lab", "start": "2098-12-24 12:30", "end": "2098-12-24 18:30"}
    result = add(**lab, repeat_weekly_until="2099-01-13")
    assert [exam["start"] for exam in result["exams"]] == [
        "2098-12-24 12:30",
        "2098-12-31 12:30",
        "2099-01-07 12:30",
    ]
    assert result["exams"][2]["end"] == "2099-01-07 18:30"
    assert protection(datetime.fromisoformat("2099-01-07T12:20+07:00"))
    assert not protection(datetime.fromisoformat("2099-01-08T13:00+07:00"))
    # Extending adds only the missing weeks.
    assert len(add(**lab, repeat_weekly_until="2099-01-14")["exams"]) == 4
    assert add(**lab, repeat_weekly_until="2099-01-14")["status"] == "already_scheduled"


@pytest.mark.parametrize("until", ["2098-12-23", "2101-01-01", "2099-02-30", "soon"])
def test_bad_repeat_changes_nothing(until):
    before = oidc.CONFIG_PATH.read_bytes()
    with pytest.raises(ToolError):
        add(
            name="Lab",
            start="2098-12-24 12:30",
            end="2098-12-24 18:30",
            repeat_weekly_until=until,
        )
    assert oidc.CONFIG_PATH.read_bytes() == before


@pytest.mark.parametrize("content", ["{}", "broken", "null", None])
def test_add_exam_rejects_broken_config(content):
    if content is None:
        oidc.CONFIG_PATH.unlink()
    else:
        oidc.CONFIG_PATH.write_text(content)
    with pytest.raises(ToolError, match="not added"):
        add(name="UAS", start="2099-01-05 08:00", end="2099-01-05 10:00")
    result = asyncio.run(server.lms_get_exam_schedule())
    assert result["code"] == "EXAM_CONFIG_INVALID"


def test_schedule_warns_when_unprotected():
    assert "nothing is protected" in asyncio.run(server.lms_get_exam_schedule())["warning"]


def test_add_exam_read_only_folder(monkeypatch):
    monkeypatch.setattr(exam_mode, "FileLock", Mock(side_effect=PermissionError))
    with pytest.raises(ToolError, match="cannot write"):
        add(name="UAS", start="2099-01-05 08:00", end="2099-01-05 10:00")
