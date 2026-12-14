"""Closed activities, lecturer feedback, Safe Exam Browser pages and notifications."""

import json
from unittest.mock import Mock

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from lms_telkom_mcp.core import mobile
from lms_telkom_mcp.core.client import redact_html_secrets
from lms_telkom_mcp.services import assign, notifications, quiz, timeline

from .test_course import FakeResponse

LMS = "https://lms.telkomuniversity.ac.id"
CLOSED = """<h1>STRUKTUR DATA</h1><div id="region-main"><div class="alert alert-danger">
Available until 14 September 2026, 6:00 AM</div><div class="generalbox">Course text</div></div>"""


def client(html, url):
    return Mock(get=Mock(return_value=FakeResponse(status_code=200, url=url, text=html)))


def test_closed_assignment_never_returns_the_course_page():
    with pytest.raises(ToolError, match="Available until 14 September 2026"):
        assign.get_assign_info(client(CLOSED, f"{LMS}/course/view.php?id=4"), 90)


def test_closed_reason_ignores_another_activitys_notice():
    page = (
        CLOSED
        + """<li id="module-90"><span class="instancename">Quiz 14</span>
    <div class="availabilityinfo"><button class="showmore-button">Show more</button><div class="collapsed-content">After ...</div>After 18 December</div></li>"""
    )
    with pytest.raises(ToolError, match="unavailable: Quiz 14. After 18 December$"):
        quiz.get_quiz_info(client(page, f"{LMS}/course/view.php?id=3"), 90)


def test_assignment_feedback_uses_the_full_comment():
    page = """<h1>Task</h1><section id="region-main"><div class="submissionstatustable"><table class="generaltable">
    <tr><th>Submission status</th><td>Submitted for grading</td></tr></table></div>
    <div class="feedbacktable"><table class="generaltable"><tr><th>Grade</th><td>60.00 / 100.00</td></tr>
    <tr><th>Graded by</th><td><a><span class="userinitials">AB</span></a>A LECTURER</td></tr>
    <tr><th>Feedback comments</th><td><div>Short ...</div><div class="hidefull">Short and complete</div></td></tr>
    </table></div></section>"""
    info = assign.get_assign_info(client(page, f"{LMS}/mod/assign/view.php?id=90"), 90)
    assert info["feedback"] == {
        "grade": "60.00 / 100.00",
        "graded_on": None,
        "graded_by": "A LECTURER",
        "comments": "Short and complete",
        "files": [],
    }


def test_seb_quiz_title_comes_from_the_tab():
    page = """<title>ABC-REG09: Quiz 11: Final | LMS</title><div class="page-header-headings"><h1>Course</h1></div>
    <section id="region-main"><div class="quizinfo"><p>Only with the Safe Exam Browser.</p></div></section>"""
    info = quiz._parse_quiz_view_html(page, 90)
    assert (info["title"], info["requires_seb"]) == ("Quiz 11: Final", True)


@pytest.mark.parametrize(
    "mod,body,expected",
    [
        (
            "quiz",
            '<div class="quizstartbuttondiv"><button>Attempt quiz</button></div>',
            (False, "Attempt quiz"),
        ),
        (
            "assign",
            '<table class="generaltable"><tr><td>Nothing has been submitted for this assignment</td></tr></table>',
            (None, "No submission"),
        ),
    ],
)
def test_timeline_ignores_the_course_menu(mod, body, expected):
    url = f"{LMS}/mod/{mod}/view.php?id=90"
    page = f'<nav>TRY OUT Safe Exam Browser (SEB)</nav><section id="region-main">{body}</section>'
    _, result = timeline._enrich_single_event(
        client(page, url), {"modulename": mod, "url": url}, False
    )
    assert (result["seb"], result["status"]) == expected


def test_timeline_reports_why_an_activity_is_closed():
    event = {"modulename": "assign", "url": f"{LMS}/mod/assign/view.php?id=90"}
    _, result = timeline._enrich_single_event(
        client(CLOSED, f"{LMS}/course/view.php?id=4"), event, True
    )
    assert "Available until 14 September 2026" in result["status"]


def inbox(total):
    items = [
        {
            "id": i,
            "subject": f"Item {i}",
            "fullmessage": "Body",
            "read": i % 60 != 59,
            "customdata": json.dumps({"icon": f"{LMS}/tokenpluginfile.php/secret/1"}),
        }
        for i in range(total)
    ]

    def call(_, args):
        start = args["offset"]
        return {"unreadcount": 7, "notifications": items[start : start + args["limit"]]}

    return Mock(call_ajax=call)


def test_notifications_hide_the_token_and_continue(monkeypatch):
    monkeypatch.setattr(mobile, "read", lambda lms, *call: lms.call_ajax(*call))
    lms = inbox(130)
    first = notifications.get_notifications(lms, limit=20)
    assert (first["count"], first["next_offset"], first["unread_count"]) == (20, 20, 7)
    assert "secret" not in json.dumps(first)
    page = notifications.get_notifications(lms, limit=1, unread_only=True)
    assert [n["id"] for n in page["notifications"]] == [59]
    rest = notifications.get_notifications(
        lms, limit=5, unread_only=True, offset=page["next_offset"]
    )
    assert ([n["id"] for n in rest["notifications"]], rest["next_offset"]) == ([119], None)
    assert notifications.get_notifications(inbox(300), search="nothing")["next_offset"] == 200
    assert notifications.get_notification_detail(lms, 3)["message"] == "Body"


def test_file_token_is_redacted_everywhere():
    for url in ("/tokenpluginfile.php/secret/1/a.png", r"\/tokenpluginfile.php\/secret\/1"):
        assert "secret" not in redact_html_secrets(url)
