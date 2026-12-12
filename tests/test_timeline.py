import time
from unittest.mock import Mock

import pytest

from lms_telkom_mcp.services import timeline


@pytest.fixture
def utc_host(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_deadlines_use_campus_time_on_a_utc_server(utc_host, monkeypatch):
    due = 1797094740  # 2026-12-12 16:59 UTC, 23:59 WIB
    monkeypatch.setattr(timeline.time, "time", lambda: due - 3600)
    monkeypatch.setattr(timeline, "_fetch_undated_course_assignments", lambda *a, **k: [])
    event = {
        "id": 1,
        "instance": 2,
        "modulename": "quiz",
        "eventtype": "close",
        "name": "Quiz closes",
        "timesort": due,
    }
    client = Mock()
    client.call_ajax.return_value = {"events": [event]}
    result = timeline.get_timeline(client)
    assert result["dated_events"][0]["due_date"] == "2026-12-12 23:59"
    assert result["range"]["from_date"] == "2026-12-12 22:59"


def test_past_events_start_in_the_campus_month(utc_host):
    start = 1798736400  # 2026-12-31 17:00 UTC, already January in WIB
    client = Mock()
    client.call_ajax.return_value = {}
    timeline._fetch_monthly_events(client, start, start + 60)
    client.call_ajax.assert_called_once_with(
        "core_calendar_get_calendar_monthly_view", {"year": 2027, "month": 1}
    )
