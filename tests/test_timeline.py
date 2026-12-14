import json
import time
from unittest.mock import Mock

import pytest

from lms_telkom_mcp.services import timeline

from .test_course import FakeResponse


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
    event = {
        "id": 1,
        "instance": 2,
        "modulename": "quiz",
        "eventtype": "close",
        "name": "Quiz closes",
        "timesort": due,
    }
    client = Mock()
    client.call_ajax_batch.return_value = [{"events": [event]}, {"courses": []}]
    result = timeline.get_timeline(client)
    assert result["dated_events"][0]["due_date"] == "2026-12-12 23:59"
    assert result["range"]["from_date"] == "2026-12-12 22:59"


def test_past_events_cover_every_campus_month(utc_host):
    start = 1798736400  # 2026-12-31 17:00 UTC, already January in WIB
    january = {"year": 2027, "month": 1}
    assert [args for _, args in timeline._month_calls(start, start + 60)] == [january]
    assert [args for _, args in timeline._month_calls(start - 60, start)] == [
        {"year": 2026, "month": 12},
        january,
    ]


def index(*rows):
    cells = "".join(
        f'<tr><td>1</td><td><a href="/mod/assign/view.php?id={cmid}">Task</a></td>'
        f"<td>{due}</td><td>{status}</td><td>-</td></tr>"
        for cmid, due, status in rows
    )
    return (
        f'<section id="region-main"><table class="generaltable"><tr></tr>{cells}</table></section>'
    )


class LMS:
    """Two courses: 1 has only dated work, 2 has an undated task."""

    def __init__(self):
        self.read = []
        self.dated_status = "No submission"
        self.visible = [10]
        self.calls = []

    def call_ajax_batch(self, calls):
        self.calls = calls
        event = {
            "id": 1,
            "instance": 2,
            "modulename": "assign",
            "eventtype": "due",
            "name": "Task is due",
            "timesort": int(time.time()) + 60,
            "url": "https://lms.telkomuniversity.ac.id/mod/assign/view.php?id=20",
            "action": {"name": "Add submission", "actionable": True},
        }
        state = json.dumps(
            {"cm": [{"id": str(i), "module": "assign", "uservisible": True} for i in self.visible]}
        )
        return [{"events": [event]}, {"courses": [{"id": 1}, {"id": 2}]}, *[state] * len(calls[2:])]

    def get(self, url, **kwargs):
        self.read.append(url.split("/mod/assign/")[1])
        if "index.php?id=1" in url:
            html = index((10, "Monday", "Submitted for grading"))
        elif "index.php?id=2" in url:
            html = index((20, "Monday", self.dated_status), (21, "-", "No submission"))
        else:
            html = """<section id="region-main"><div class="activity-dates">Opened: Friday, 11 September 2026, 6:00 PM</div>
            <button>Add submission</button></section>"""
        if not url.startswith("https"):
            url = "https://lms.telkomuniversity.ac.id" + url
        return FakeResponse(status_code=200, url=url, text=html)


def read_again(lms, **kwargs):
    lms.read.clear()
    return timeline.get_timeline(lms, **kwargs)


def test_second_timeline_skips_fixed_details_but_keeps_status_live():
    lms = LMS()
    first = read_again(lms)
    assert sorted(lms.read) == [
        "index.php?id=1",
        "index.php?id=2",
        "view.php?id=20",
        "view.php?id=21",
    ]
    second = read_again(lms)
    assert sorted(lms.read) == ["index.php?id=2", "view.php?id=21"]
    assert second["undated_events"] == first["undated_events"]
    event = second["dated_events"][0]
    assert (event["status"], event["can_submit"], event["can_edit"]) == (
        "No submission",
        True,
        False,
    )
    assert event["opened_date"] == "2026-09-11 18:00"
    assert read_again(lms, refresh=True)["undated_events"]
    assert len(lms.read) == 4


def test_drafts_and_new_assignments_are_always_read():
    lms = LMS()
    read_again(lms)
    lms.dated_status = "Draft (not submitted)"
    read_again(lms)
    assert "view.php?id=20" in lms.read
    lms.visible = [10, 11]
    read_again(lms)
    assert "index.php?id=1" in lms.read
