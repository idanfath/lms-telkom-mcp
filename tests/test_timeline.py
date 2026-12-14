import base64
import hashlib
import io
import json
import logging
import threading
import time
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from lms_telkom_mcp.auth import oidc
from lms_telkom_mcp.core import cache, mobile
from lms_telkom_mcp.core.client import LMSClient
from lms_telkom_mcp.core.responses import SessionExpired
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


TOKEN = "t1o2k3e4n5"
LMS_ROOT = "https://lms.telkomuniversity.ac.id"


class TimelineServer:
    """In-memory LMS serving both the mobile REST API and the web session routes."""

    def __init__(
        self,
        *,
        courses,
        future_events,
        past_months=None,
        assignments=None,
        statuses=None,
        contents=None,
        quiz_attempts=None,
        quiz_access=None,
        web_pages=None,
    ):
        self.courses = courses
        self.future_events = future_events
        self.past_months = past_months or {}
        self.assignments = assignments or []
        self.statuses = statuses or {}
        self.contents = contents or {}
        self.quiz_attempts = quiz_attempts or {}
        self.quiz_access = quiz_access or {}
        self.web_pages = web_pages or {}
        self.api_calls = []
        self.web_gets = []
        self.launches = 0
        self.launch_location = None
        self.override_api = None
        self._lock = threading.Lock()

    def _response(self, request, body, *, status=200, headers=None, url=None):
        resp = requests.Response()
        resp.request = request
        resp.url = url or request.url
        resp.status_code = status
        resp.raw = io.BytesIO()
        if headers:
            resp.headers.update(headers)
        resp._content = body if isinstance(body, bytes) else body.encode()
        return resp

    def _dispatch_ws(self, fn, args):
        if self.override_api:
            res = self.override_api(fn, args)
            if res is not None:
                return res
        if fn == "core_calendar_get_action_events_by_timesort":
            after = int(args.get("aftereventid") or 0)
            limit = int(args.get("limitnum") or 50)
            evs = [e for e in self.future_events if e["id"] > after]
            return {"events": evs[:limit]}
        if fn == "core_calendar_get_calendar_monthly_view":
            key = (int(args["year"]), int(args["month"]))
            return self.past_months.get(key, {"weeks": []})
        if fn == "core_course_get_enrolled_courses_by_timeline_classification":
            return {"courses": self.courses}
        if fn == "mod_assign_get_assignments":
            return {"courses": self.assignments, "warnings": []}
        if fn == "mod_assign_get_submission_status":
            aid = int(args["assignid"])
            reply = self.statuses[aid]
            return reply() if callable(reply) else reply
        if fn == "core_course_get_contents":
            cid = int(args["courseid"])
            return self.contents.get(cid, [])
        if fn == "mod_quiz_get_user_attempts":
            qid = int(args["quizid"])
            return {"attempts": self.quiz_attempts.get(qid, []), "warnings": []}
        if fn == "mod_quiz_get_quiz_access_information":
            qid = int(args["quizid"])
            return self.quiz_access.get(
                qid,
                {
                    "canattempt": True,
                    "activerulenames": [],
                    "preventaccessreasons": [],
                    "warnings": [],
                },
            )
        if fn == "core_courseformat_get_state":
            return json.dumps({"cm": []})
        raise AssertionError(f"Unexpected Moodle function: {fn}")

    def send(self, request, **kwargs):
        parsed = urlsplit(request.url)
        if parsed.path == "/admin/tool/mobile/launch.php":
            with self._lock:
                self.launches += 1
            passport = parse_qs(parsed.query)["passport"][0]
            sig = hashlib.md5((mobile.ROOT + passport).encode()).hexdigest()
            payload = base64.b64encode(f"{sig}:::{TOKEN}".encode()).decode()
            loc = self.launch_location or f"moodlemobile://token={payload}"
            return self._response(request, b"", status=302, headers={"Location": loc})

        if parsed.path == "/webservice/rest/server.php":
            flat = {k: v[0] for k, v in parse_qs(request.body).items()}
            fn = flat["wsfunction"]
            with self._lock:
                self.api_calls.append((fn, flat))
            result = self._dispatch_ws(fn, flat)
            if isinstance(result, Exception):
                raise result
            if isinstance(result, tuple):
                status, body = result
                return self._response(request, body, status=status)
            return self._response(
                request, json.dumps(result), headers={"Content-Type": "application/json"}
            )

        if parsed.path == "/lib/ajax/service.php":
            calls = json.loads(request.body)
            out = []
            for entry in calls:
                data = self._dispatch_ws(entry["methodname"], entry.get("args") or {})
                out.append({"error": False, "data": data})
            return self._response(
                request, json.dumps(out), headers={"Content-Type": "application/json"}
            )

        if parsed.path == "/my/":
            return self._response(request, '"sesskey":"sk1" "userId":7')

        path_query = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
        with self._lock:
            self.web_gets.append(path_query)
        page = self.web_pages.get(path_query)
        if page is None:
            raise AssertionError(f"Unexpected web GET: {path_query}")
        if isinstance(page, tuple):
            final_url, html_body = page
            return self._response(request, html_body, url=final_url)
        return self._response(request, page)


def _assign_view_html(
    status_text, grading_text="Not graded", *, buttons=(), opened=None, opens=None
):
    dates = ""
    if opened:
        dates += f"<div>Opened: {opened}</div>"
    if opens:
        dates += f"<div>Opens: {opens}</div>"
    btns = "".join(f"<button>{b}</button>" for b in buttons)
    return (
        f'<section id="region-main">'
        f'<div class="activity-dates">{dates}</div>'
        f'<table class="generaltable">'
        f"<tr><th>Submission status</th><td>{status_text}</td></tr>"
        f"<tr><th>Grading status</th><td>{grading_text}</td></tr>"
        f"</table>{btns}</section>"
    )


def _index_html(rows):
    body = "".join(
        f'<tr><td>{sec}</td><td><a href="{LMS_ROOT}/mod/assign/view.php?id={cmid}">{name}</a></td>'
        f"<td>{due}</td><td>{status}</td><td>{grade}</td></tr>"
        for sec, cmid, name, due, status, grade in rows
    )
    return (
        f'<section id="region-main"><table class="generaltable"><tr></tr>{body}</table></section>'
    )


def _make_parity_scenario():
    now = 1797264000  # 2026-12-14 23:00 WIB
    opened_ts = 1789124400  # 2026-09-11 18:00 WIB
    opened_str = "Friday, 11 September 2026, 6:00 PM"
    opens_ts = now + 86400  # 2026-12-15 23:00 WIB
    opens_str = "Tuesday, 15 December 2026, 11:00 PM"

    course1 = {"id": 1, "shortname": "CS101", "fullname": "Algorithms"}
    course2 = {"id": 2, "shortname": "MA102", "fullname": "Calculus"}

    def ev(
        eid,
        inst,
        mod,
        name,
        ts,
        cmid,
        *,
        eventtype="due",
        course=course1,
        action_name="Add submission",
    ):
        return {
            "id": eid,
            "instance": inst,
            "modulename": mod,
            "eventtype": eventtype,
            "name": name,
            "timesort": ts,
            "timestart": ts,
            "course": course,
            "url": f"{LMS_ROOT}/mod/{mod}/view.php?id={cmid}",
            "action": {"name": action_name, "actionable": True},
        }

    future_events = [
        ev(1, 101, "assign", "Open task is due", now + 3600, 1001),
        ev(2, 102, "assign", "Submitted task is due", now + 7200, 1002),
        ev(3, 103, "assign", "Graded task is due", now + 10800, 1003),
        ev(4, 104, "assign", "Draft task is due", now + 14400, 1004),
        ev(5, 105, "assign", "Not open task is due", now + 18000, 1005),
        ev(6, 106, "assign", "Team task is due", now + 21600, 1006),
        ev(7, 107, "assign", "Reopened task is due", now + 25200, 1007),
        ev(8, 108, "assign", "Hidden task is due", now + 28800, 1008),
        ev(
            9,
            201,
            "quiz",
            "SEB Quiz closes",
            now + 32400,
            2001,
            eventtype="close",
            action_name="Attempt quiz now",
        ),
        ev(
            10,
            202,
            "quiz",
            "Finished Quiz closes",
            now + 36000,
            2002,
            eventtype="close",
            action_name="Attempt quiz now",
        ),
        ev(
            11,
            203,
            "quiz",
            "Active Quiz closes",
            now + 39600,
            2003,
            eventtype="close",
            action_name="Attempt quiz now",
        ),
        ev(
            12,
            204,
            "quiz",
            "Open Quiz closes",
            now + 43200,
            2004,
            eventtype="close",
            action_name="Attempt quiz now",
        ),
    ]
    past_ev = ev(13, 109, "assign", "Closed task is due", now - 3600, 1009)
    past_months = {(2026, 12): {"weeks": [{"days": [{"events": [past_ev]}]}]}}

    assignments = [
        {
            "id": 1,
            "assignments": [
                {
                    "id": 101,
                    "cmid": 1001,
                    "name": "Open task",
                    "duedate": now + 3600,
                    "allowsubmissionsfromdate": opened_ts,
                    "grade": 100,
                    "teamsubmission": 0,
                },
                {
                    "id": 102,
                    "cmid": 1002,
                    "name": "Submitted task",
                    "duedate": now + 7200,
                    "allowsubmissionsfromdate": opened_ts,
                    "grade": 100,
                    "teamsubmission": 0,
                },
                {
                    "id": 103,
                    "cmid": 1003,
                    "name": "Graded task",
                    "duedate": now + 10800,
                    "allowsubmissionsfromdate": opened_ts,
                    "grade": 100,
                    "teamsubmission": 0,
                },
                {
                    "id": 104,
                    "cmid": 1004,
                    "name": "Draft task",
                    "duedate": now + 14400,
                    "allowsubmissionsfromdate": opened_ts,
                    "grade": 100,
                    "teamsubmission": 0,
                },
                {
                    "id": 105,
                    "cmid": 1005,
                    "name": "Not open task",
                    "duedate": now + 18000,
                    "allowsubmissionsfromdate": opens_ts,
                    "grade": 100,
                    "teamsubmission": 0,
                },
                {
                    "id": 106,
                    "cmid": 1006,
                    "name": "Team task",
                    "duedate": now + 21600,
                    "allowsubmissionsfromdate": opened_ts,
                    "grade": 100,
                    "teamsubmission": 1,
                },
                {
                    "id": 107,
                    "cmid": 1007,
                    "name": "Reopened task",
                    "duedate": now + 25200,
                    "allowsubmissionsfromdate": opened_ts,
                    "grade": 100,
                    "teamsubmission": 0,
                },
                {
                    "id": 109,
                    "cmid": 1009,
                    "name": "Closed task",
                    "duedate": now - 3600,
                    "allowsubmissionsfromdate": opened_ts,
                    "grade": 100,
                    "teamsubmission": 0,
                },
                # Undated assignments in course 1:
                {
                    "id": 110,
                    "cmid": 1010,
                    "name": "Undated open",
                    "duedate": 0,
                    "allowsubmissionsfromdate": opened_ts,
                    "grade": 100,
                    "teamsubmission": 0,
                },
                {
                    "id": 111,
                    "cmid": 1011,
                    "name": "Undated submitted",
                    "duedate": 0,
                    "allowsubmissionsfromdate": opened_ts,
                    "grade": 100,
                    "teamsubmission": 0,
                },
            ],
        },
        {
            "id": 2,
            "assignments": [
                {
                    "id": 112,
                    "cmid": 1012,
                    "name": "Undated general",
                    "duedate": 0,
                    "allowsubmissionsfromdate": 0,
                    "grade": -1,
                    "teamsubmission": 0,
                },
            ],
        },
    ]
    # Note: 108 (cmid 1008) is intentionally omitted from mod_assign_get_assignments (hidden/closed).

    statuses = {
        101: {
            "lastattempt": {
                "canedit": True,
                "cansubmit": False,
                "locked": False,
                "submissionsenabled": True,
                "gradingstatus": "notgraded",
            }
        },
        102: {
            "lastattempt": {
                "submission": {"status": "submitted"},
                "canedit": True,
                "cansubmit": False,
                "locked": False,
                "submissionsenabled": True,
                "gradingstatus": "notgraded",
            }
        },
        103: {
            "lastattempt": {
                "submission": {"status": "submitted"},
                "canedit": False,
                "cansubmit": False,
                "locked": True,
                "submissionsenabled": True,
                "gradingstatus": "graded",
            },
            "feedback": {"gradefordisplay": "90.00&nbsp;/&nbsp;100.00"},
        },
        104: {
            "lastattempt": {
                "submission": {"status": "draft"},
                "canedit": True,
                "cansubmit": True,
                "locked": False,
                "submissionsenabled": True,
                "gradingstatus": "notgraded",
            }
        },
        105: {
            "lastattempt": {
                "canedit": False,
                "cansubmit": False,
                "locked": False,
                "submissionsenabled": True,
                "gradingstatus": "notgraded",
            }
        },
        106: {
            "lastattempt": {
                "teamsubmission": {"status": "submitted"},
                "submissiongroup": 5,
                "canedit": False,
                "cansubmit": False,
                "locked": False,
                "submissionsenabled": True,
                "gradingstatus": "graded",
            }
        },
        107: {
            "lastattempt": {
                "submission": {"status": "reopened"},
                "canedit": True,
                "cansubmit": False,
                "locked": False,
                "submissionsenabled": True,
                "gradingstatus": "notgraded",
            }
        },
        109: {
            "lastattempt": {
                "canedit": False,
                "cansubmit": False,
                "locked": False,
                "submissionsenabled": True,
                "gradingstatus": "notgraded",
            }
        },
        110: {
            "lastattempt": {
                "canedit": True,
                "cansubmit": False,
                "locked": False,
                "submissionsenabled": True,
                "gradingstatus": "notgraded",
            }
        },
        111: {
            "lastattempt": {
                "submission": {"status": "submitted"},
                "canedit": False,
                "cansubmit": False,
                "locked": False,
                "submissionsenabled": True,
                "gradingstatus": "graded",
            },
            "feedback": {"gradefordisplay": "85.00&nbsp;/&nbsp;100.00"},
        },
        112: {
            "lastattempt": {
                "submission": {"status": "draft"},
                "canedit": True,
                "cansubmit": True,
                "locked": False,
                "submissionsenabled": True,
                "gradingstatus": "notgraded",
            },
            "feedback": {"gradefordisplay": "Competent"},
        },
    }

    contents = {
        1: [
            {
                "id": 10,
                "section": 1,
                "name": "Week 3",
                "modules": [{"id": 1010, "modname": "assign"}, {"id": 1011, "modname": "assign"}],
            },
        ],
        2: [
            {
                "id": 20,
                "section": 0,
                "name": "Custom Intro",
                "modules": [{"id": 1012, "modname": "assign"}],
            },
        ],
    }

    quiz_attempts = {
        201: [],
        202: [{"id": 1, "state": "finished"}],
        203: [{"id": 2, "state": "inprogress"}],
        204: [],
    }
    quiz_access = {
        201: {
            "canattempt": True,
            "activerulenames": ["quizaccess_seb"],
            "preventaccessreasons": ["Only with Safe Exam Browser."],
            "warnings": [],
        },
        202: {
            "canattempt": True,
            "activerulenames": [],
            "preventaccessreasons": [],
            "warnings": [],
        },
        203: {
            "canattempt": True,
            "activerulenames": [],
            "preventaccessreasons": [],
            "warnings": [],
        },
        204: {
            "canattempt": True,
            "activerulenames": [],
            "preventaccessreasons": [],
            "warnings": [],
        },
    }

    closed_redirect = (
        f"{LMS_ROOT}/course/view.php?id=1",
        '<section id="region-main"><div class="alert alert-danger">Available until 14 September 2026, 6:00 AM</div></section>',
    )
    web_pages = {
        "/mod/assign/index.php?id=1": _index_html(
            [
                ("Week 1", 1001, "Open task", "Monday", "No submission", "-"),
                ("Week 1", 1002, "Submitted task", "Monday", "Submitted for grading", "-"),
                ("Week 1", 1003, "Graded task", "Monday", "Submitted for grading", "90.00"),
                ("Week 1", 1004, "Draft task", "Monday", "Draft (not submitted)", "-"),
                ("Week 1", 1005, "Not open task", "Monday", "No submission", "-"),
                ("Week 1", 1006, "Team task", "Monday", "Submitted for grading", "100.00"),
                ("Week 1", 1007, "Reopened task", "Monday", "Reopened", "-"),
                ("Week 1", 1009, "Closed task", "Monday", "No submission", "-"),
                ("Week 3", 1010, "Undated open", "-", "No submission", "-"),
                ("", 1011, "Undated submitted", "-", "Submitted for grading", "85.00"),
            ]
        ),
        "/mod/assign/index.php?id=2": _index_html(
            [
                ("", 1012, "Undated general", "-", "Draft (not submitted)", "Competent"),
            ]
        ),
        "/mod/assign/view.php?id=1001": _assign_view_html(
            "No submissions have been made yet", buttons=("Add submission",), opened=opened_str
        ),
        "/mod/assign/view.php?id=1002": _assign_view_html(
            "Submitted for grading", buttons=("Edit submission",), opened=opened_str
        ),
        "/mod/assign/view.php?id=1003": _assign_view_html(
            "Submitted for grading", "Graded", opened=opened_str
        ),
        "/mod/assign/view.php?id=1004": _assign_view_html(
            "Draft (not submitted)",
            buttons=("Edit submission", "Submit assignment"),
            opened=opened_str,
        ),
        "/mod/assign/view.php?id=1005": _assign_view_html(
            "No submissions have been made yet", opens=opens_str
        ),
        "/mod/assign/view.php?id=1006": _assign_view_html(
            "Submitted for grading", "Graded", opened=opened_str
        ),
        "/mod/assign/view.php?id=1007": _assign_view_html(
            "Reopened", buttons=("Add a new attempt",), opened=opened_str
        ),
        "/mod/assign/view.php?id=1008": closed_redirect,
        "/mod/assign/view.php?id=1009": _assign_view_html(
            "No submissions have been made yet", opened=opened_str
        ),
        "/mod/assign/view.php?id=1010": _assign_view_html(
            "No submissions have been made yet", buttons=("Add submission",), opened=opened_str
        ),
        "/mod/assign/view.php?id=1011": _assign_view_html(
            "Submitted for grading", "Graded", opened=opened_str
        ),
        "/mod/assign/view.php?id=1012": _assign_view_html(
            "Draft (not submitted)", buttons=("Edit submission", "Submit assignment")
        ),
        "/mod/quiz/view.php?id=2001": '<section id="region-main"><div class="quizinfo"><p>Safe Exam Browser required.</p></div></section>',
        "/mod/quiz/view.php?id=2002": '<section id="region-main"><div class="card"><table class="quizreviewsummary"><tr><th>Status</th><td>Finished</td></tr></table></div></section>',
        "/mod/quiz/view.php?id=2003": '<section id="region-main"><div class="card"><table class="quizreviewsummary"><tr><th>Status</th><td>In progress</td></tr></table></div></section>',
        "/mod/quiz/view.php?id=2004": '<section id="region-main"><div class="quizstartbuttondiv"><button>Attempt quiz</button></div></section>',
    }

    server = TimelineServer(
        courses=[course1, course2],
        future_events=future_events,
        past_months=past_months,
        assignments=assignments,
        statuses=statuses,
        contents=contents,
        quiz_attempts=quiz_attempts,
        quiz_access=quiz_access,
        web_pages=web_pages,
    )
    return now, server


@pytest.mark.parametrize("include_all", [False, True])
def test_timeline_api_matches_web_parity(monkeypatch, include_all):
    now, server = _make_parity_scenario()
    monkeypatch.setattr(timeline.time, "time", lambda: now)
    monkeypatch.setattr(
        requests.adapters.HTTPAdapter,
        "send",
        lambda _, req, **kw: server.send(req, **kw),
        raising=False,
    )

    api_result = timeline.get_timeline(LMSClient("sess"), days=7, past=1, include_all=include_all)
    # Only the hidden assignment (1008) and the open non-SEB quiz with no attempts (2004) needed web reads.
    assert sorted(server.web_gets) == ["/mod/assign/view.php?id=1008", "/mod/quiz/view.php?id=2004"]

    # Run the exact same scenario via the web version and require identical output.
    cache.clear()
    server.web_gets.clear()
    web_result = timeline._get_timeline_web(
        LMSClient("sess"), 7, 1, include_all, False, now, now - 86400, now + 7 * 86400
    )
    assert api_result == web_result

    by_name = {e["name"]: e for e in api_result["dated_events"]}
    assert by_name["Open task"]["status"] == "No submission"
    assert (by_name["Open task"]["can_submit"], by_name["Open task"]["can_edit"]) == (True, False)
    assert by_name["Submitted task"]["status"] == "Submitted"
    assert (by_name["Submitted task"]["can_submit"], by_name["Submitted task"]["can_edit"]) == (
        False,
        True,
    )
    assert by_name["Graded task"]["status"] == "Submitted (Graded)"
    assert by_name["Draft task"]["status"] == "Draft (not submitted)"
    assert by_name["Not open task"]["submission_state"] == "not_open"
    assert by_name["Not open task"]["opens_date"] == "2026-12-15 23:00"
    assert by_name["Closed task"]["submission_state"] == "closed"
    assert by_name["Team task"]["status"] == "Submitted (Graded)"
    assert by_name["Reopened task"]["status"] == "In progress"
    assert "Available until 14 September 2026" in by_name["Hidden task"]["status"]
    assert (by_name["SEB Quiz"]["seb"], by_name["SEB Quiz"]["status"]) == (True, "Attempt quiz now")
    assert (by_name["Finished Quiz"]["seb"], by_name["Finished Quiz"]["status"]) == (
        False,
        "Finished",
    )
    assert (by_name["Active Quiz"]["seb"], by_name["Active Quiz"]["status"]) == (
        False,
        "In progress",
    )
    assert (by_name["Open Quiz"]["seb"], by_name["Open Quiz"]["status"]) == (False, "Attempt quiz")

    undated = {u["name"]: u for u in api_result["undated_events"]}
    assert undated["Undated open"]["section"] == "Week 3"
    assert undated["Undated open"]["grade"] is None
    assert undated["Undated general"]["section"] == "General"
    assert undated["Undated general"]["grade"] == "Competent"
    if include_all:
        assert undated["Undated submitted"]["status"] == "Submitted for grading"
        assert undated["Undated submitted"]["grade"] == "85.00"
    else:
        assert "Undated submitted" not in undated


def test_timeline_api_pages_action_events_and_caches_sections_until_refresh(monkeypatch):
    now = 1797264000
    monkeypatch.setattr(timeline.time, "time", lambda: now)
    course = {"id": 1, "shortname": "CS101", "fullname": "Algorithms"}
    events = [
        {
            "id": i,
            "instance": i,
            "modulename": "forum",
            "eventtype": "expectcompletionon",
            "name": f"Post {i}",
            "timesort": now + i * 60,
            "course": course,
            "url": f"{LMS_ROOT}/mod/forum/view.php?id={i}",
            "action": {"name": "View"},
        }
        for i in range(1, 53)
    ]
    server = TimelineServer(
        courses=[course],
        future_events=events,
        assignments=[
            {
                "id": 1,
                "assignments": [
                    {
                        "id": 500,
                        "cmid": 5000,
                        "name": "Undated",
                        "duedate": 0,
                        "allowsubmissionsfromdate": 0,
                        "grade": 100,
                    }
                ],
            }
        ],
        statuses={
            500: {
                "lastattempt": {
                    "canedit": True,
                    "cansubmit": False,
                    "submissionsenabled": True,
                    "gradingstatus": "notgraded",
                }
            }
        },
        contents={
            1: [
                {
                    "id": 1,
                    "section": 1,
                    "name": "Topic 1",
                    "modules": [{"id": 5000, "modname": "assign"}],
                }
            ]
        },
    )
    monkeypatch.setattr(
        requests.adapters.HTTPAdapter,
        "send",
        lambda _, req, **kw: server.send(req, **kw),
        raising=False,
    )
    client = LMSClient("sess")
    first = timeline.get_timeline(client)
    assert len(first["dated_events"]) == 52
    assert first["undated_events"][0]["section"] == "Topic 1"
    # Second call skips core_course_get_contents but still fetches live submission status.
    server.api_calls.clear()
    server.statuses[500] = {
        "lastattempt": {
            "submission": {"status": "draft"},
            "canedit": True,
            "cansubmit": True,
            "submissionsenabled": True,
            "gradingstatus": "notgraded",
        }
    }
    second = timeline.get_timeline(client)
    fns = [fn for fn, _ in server.api_calls]
    assert "core_course_get_contents" not in fns
    assert "mod_assign_get_submission_status" in fns
    assert second["undated_events"][0]["status"] == "Draft (not submitted)"

    # refresh=True re-reads core_course_get_contents.
    server.api_calls.clear()
    server.contents[1] = [
        {
            "id": 1,
            "section": 1,
            "name": "Topic Renamed",
            "modules": [{"id": 5000, "modname": "assign"}],
        }
    ]
    refreshed = timeline.get_timeline(client, refresh=True)
    assert "core_course_get_contents" in [fn for fn, _ in server.api_calls]
    assert refreshed["undated_events"][0]["section"] == "Topic Renamed"


def test_timeline_per_item_fallback_keeps_rest_on_api(monkeypatch):
    now, server = _make_parity_scenario()
    monkeypatch.setattr(timeline.time, "time", lambda: now)
    server.statuses[101] = {
        "exception": "required_capability_exception",
        "errorcode": "nopermission",
    }
    server.statuses[110] = {
        "exception": "required_capability_exception",
        "errorcode": "nopermission",
    }
    monkeypatch.setattr(
        requests.adapters.HTTPAdapter,
        "send",
        lambda _, req, **kw: server.send(req, **kw),
        raising=False,
    )

    result = timeline.get_timeline(LMSClient("sess"), days=7, past=1)
    by_name = {e["name"]: e for e in result["dated_events"]}
    assert by_name["Open task"]["status"] == "No submission"
    assert by_name["Open task"]["can_submit"] is True
    undated = {u["name"]: u for u in result["undated_events"]}
    assert undated["Undated open"]["section"] == "Week 3"
    # Only the two failed items (plus hidden 1008 and open quiz 2004) used web reads.
    assert "/mod/assign/view.php?id=1001" in server.web_gets
    assert "/mod/assign/view.php?id=1010" in server.web_gets
    assert "/mod/assign/view.php?id=1002" not in server.web_gets


def test_timeline_whole_feature_fallback_aborts_on_service_error(monkeypatch, caplog):
    now = 1797264000
    monkeypatch.setattr(timeline.time, "time", lambda: now)
    course = {"id": 1, "shortname": "CS101", "fullname": "Algorithms"}
    # 20 assignments: if the service goes down on status calls, abort rather than issuing all 20.
    assigns = [
        {
            "id": 100 + i,
            "cmid": 1000 + i,
            "name": f"Task {i}",
            "duedate": now + (i + 1) * 60,
            "allowsubmissionsfromdate": 0,
            "grade": 100,
        }
        for i in range(20)
    ]
    events = [
        {
            "id": i + 1,
            "instance": 100 + i,
            "modulename": "assign",
            "eventtype": "due",
            "name": f"Task {i} is due",
            "timesort": now + (i + 1) * 60,
            "course": course,
            "url": f"{LMS_ROOT}/mod/assign/view.php?id={1000 + i}",
            "action": {"name": "Add submission", "actionable": True},
        }
        for i in range(20)
    ]
    web_pages = {
        "/mod/assign/index.php?id=1": _index_html(
            [("Week 1", 1000 + i, f"Task {i}", "Monday", "No submission", "-") for i in range(20)]
        )
    }
    for i in range(20):
        web_pages[f"/mod/assign/view.php?id={1000 + i}"] = _assign_view_html(
            "No submissions have been made yet", buttons=("Add submission",)
        )

    server = TimelineServer(
        courses=[course],
        future_events=events,
        assignments=[{"id": 1, "assignments": assigns}],
        statuses={100 + i: (503, b"Service Unavailable") for i in range(20)},
        web_pages=web_pages,
    )
    monkeypatch.setattr(
        requests.adapters.HTTPAdapter,
        "send",
        lambda _, req, **kw: server.send(req, **kw),
        raising=False,
    )

    caplog.set_level(logging.WARNING)
    result = timeline.get_timeline(LMSClient("sess"))
    assert len(result["dated_events"]) == 20
    assert "Mobile API failed for timeline (HTTP 503)" in caplog.text
    assert TOKEN not in caplog.text
    status_calls = [fn for fn, _ in server.api_calls if fn == "mod_assign_get_submission_status"]
    assert len(status_calls) <= 8


def test_timeline_edge_cases_team_no_group_draft_confirm_and_section_skip(monkeypatch):
    now = 1797264000
    monkeypatch.setattr(timeline.time, "time", lambda: now)
    course1 = {"id": 1, "shortname": "CS101", "fullname": "Algorithms"}
    course2 = {"id": 2, "shortname": "MA102", "fullname": "Calculus"}
    events = [
        {
            "id": 1,
            "instance": 301,
            "modulename": "assign",
            "eventtype": "due",
            "name": "No-group team is due",
            "timesort": now + 3600,
            "course": course1,
            "url": f"{LMS_ROOT}/mod/assign/view.php?id=3001",
            "action": {"name": "Add submission", "actionable": False},
        },
        {
            "id": 2,
            "instance": 302,
            "modulename": "assign",
            "eventtype": "due",
            "name": "Confirm-only draft is due",
            "timesort": now + 7200,
            "course": course1,
            "url": f"{LMS_ROOT}/mod/assign/view.php?id=3002",
            "action": {"name": "Submit assignment", "actionable": True},
        },
    ]
    assignments = [
        {
            "id": 1,
            "assignments": [
                {
                    "id": 301,
                    "cmid": 3001,
                    "name": "No-group team",
                    "duedate": now + 3600,
                    "allowsubmissionsfromdate": 0,
                    "grade": 100,
                    "teamsubmission": 1,
                    "preventsubmissionnotingroup": 1,
                },
                {
                    "id": 302,
                    "cmid": 3002,
                    "name": "Confirm-only draft",
                    "duedate": now + 7200,
                    "allowsubmissionsfromdate": 0,
                    "grade": 100,
                    "teamsubmission": 0,
                },
            ],
        },
        {
            "id": 2,
            "assignments": [
                {
                    "id": 303,
                    "cmid": 3003,
                    "name": "Already submitted undated",
                    "duedate": 0,
                    "allowsubmissionsfromdate": 0,
                    "grade": 100,
                    "teamsubmission": 0,
                }
            ],
        },
    ]
    statuses = {
        301: {
            "lastattempt": {
                "canedit": False,
                "cansubmit": False,
                "locked": False,
                "submissionsenabled": True,
                "gradingstatus": "notgraded",
            }
        },
        302: {
            "lastattempt": {
                "submission": {"status": "draft"},
                "canedit": False,
                "cansubmit": True,
                "locked": False,
                "submissionsenabled": True,
                "gradingstatus": "notgraded",
            }
        },
        303: {
            "lastattempt": {
                "submission": {"status": "submitted"},
                "canedit": False,
                "cansubmit": False,
                "locked": False,
                "submissionsenabled": True,
                "gradingstatus": "notgraded",
            }
        },
    }
    web_pages = {
        "/mod/assign/index.php?id=1": _index_html(
            [
                ("Week 1", 3001, "No-group team", "Monday", "No submission", "-"),
                ("Week 1", 3002, "Confirm-only draft", "Monday", "Draft (not submitted)", "-"),
            ]
        ),
        "/mod/assign/index.php?id=2": _index_html(
            [("Week 1", 3003, "Already submitted undated", "-", "Submitted for grading", "-")]
        ),
        "/mod/assign/view.php?id=3001": _assign_view_html(
            "Nothing has been submitted for this assignment"
        ),
        "/mod/assign/view.php?id=3002": _assign_view_html(
            "Draft (not submitted)", buttons=("Submit assignment",)
        ),
    }
    server = TimelineServer(
        courses=[course1, course2],
        future_events=events,
        assignments=assignments,
        statuses=statuses,
        web_pages=web_pages,
    )
    monkeypatch.setattr(
        requests.adapters.HTTPAdapter,
        "send",
        lambda _, req, **kw: server.send(req, **kw),
        raising=False,
    )
    api_result = timeline.get_timeline(LMSClient("sess"), include_all=False)
    # Course 2's only undated item was filtered out, so core_course_get_contents must not be called.
    assert "core_course_get_contents" not in [fn for fn, _ in server.api_calls]

    cache.clear()
    web_result = timeline._get_timeline_web(
        LMSClient("sess"), 7, 0, False, False, now, now, now + 7 * 86400
    )
    assert api_result == web_result
    by_name = {e["name"]: e for e in api_result["dated_events"]}
    assert by_name["No-group team"]["status"] == "No submission"
    assert by_name["No-group team"]["submission_state"] == "closed"
    assert by_name["Confirm-only draft"]["status"] == "Draft (not submitted)"
    assert (
        by_name["Confirm-only draft"]["can_submit"],
        by_name["Confirm-only draft"]["can_edit"],
    ) == (
        False,
        False,
    )
    assert by_name["Confirm-only draft"]["submission_state"] == "open"


def test_timeline_exam_mode_skips_api_and_session_expired_propagates(monkeypatch, caplog):
    now, server = _make_parity_scenario()
    monkeypatch.setattr(timeline.time, "time", lambda: now)
    monkeypatch.setattr(
        requests.adapters.HTTPAdapter,
        "send",
        lambda _, req, **kw: server.send(req, **kw),
        raising=False,
    )

    # Exam Mode: zero mobile calls, no warning.
    oidc.CONFIG_PATH.write_text(
        '{"exam_mode":{"enabled":true,"timezone":"Asia/Jakarta","schedules":'
        '[{"name":"UAS","start":"2000-01-01 08:00","end":"2099-01-01 08:00"}]}}'
    )
    caplog.set_level(logging.WARNING)
    res = timeline.get_timeline(LMSClient("sess"), days=7, past=1)
    assert res["dated_events"]
    assert server.api_calls == [] and server.launches == 0
    assert caplog.text == ""

    # Turn off Exam Mode and expire the web session on launch -> SessionExpired propagates.
    oidc.CONFIG_PATH.write_text(
        '{"exam_mode":{"enabled":true,"timezone":"Asia/Jakarta","schedules":[]}}'
    )
    server.launch_location = f"{LMS_ROOT}/login/index.php"
    with pytest.raises(SessionExpired):
        timeline.get_timeline(LMSClient("sess"))


def test_undated_work_keeps_page_order_and_is_never_dropped(monkeypatch):
    now = 1797264000
    monkeypatch.setattr(timeline.time, "time", lambda: now)
    listed = {"id": 1, "shortname": "CS101", "fullname": "Algorithms"}
    left_out = {"id": 2, "shortname": "MA102", "fullname": "Calculus"}

    def undated(aid, **extra):
        return {"id": aid, "cmid": aid * 10, "name": f"Task {aid}", "duedate": 0, **extra}

    def page(status, button):
        return _assign_view_html(status, buttons=[button])

    blank = {"lastattempt": {"canedit": True, "submissionsenabled": True}}
    server = TimelineServer(
        courses=[listed, left_out],
        future_events=[],
        assignments=[{"id": 1, "assignments": [undated(1), undated(2), undated(3, timelimit=600)]}],
        statuses={1: blank, 2: blank, 3: blank},
        contents={
            1: [{"id": 1, "section": 1, "name": "Week 1", "modules": [{"id": 20}, {"id": 10}]}]
        },
        web_pages={
            "/mod/assign/index.php?id=1": _index_html(
                [("Week 2", 30, "Task 3", "-", "No submission", "-")]
            ),
            "/mod/assign/index.php?id=2": _index_html(
                [("Week 5", 70, "Task 7", "-", "No submission", "-")]
            ),
            "/mod/assign/view.php?id=30": page("No submission", "Begin assignment"),
            "/mod/assign/view.php?id=70": page("No submission", "Add submission"),
        },
    )
    monkeypatch.setattr(
        requests.adapters.HTTPAdapter,
        "send",
        lambda _, req, **kw: server.send(req, **kw),
        raising=False,
    )

    items = {u["name"]: u for u in timeline.get_timeline(LMSClient("sess"))["undated_events"]}
    assert [name for name in items if name in ("Task 1", "Task 2")] == ["Task 2", "Task 1"]
    # Only the page knows that a timed assignment must be started first.
    assert items["Task 3"]["can_submit"] is False
    # The service didn't return this course, so its index page was read.
    assert (items["Task 7"]["section"], items["Task 7"]["can_submit"]) == ("Week 5", True)
