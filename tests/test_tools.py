"""Exercise the MCP tool interface offline, replacing only the LMS operations."""

import asyncio
from inspect import signature
from pathlib import Path
from unittest.mock import patch

import pytest

from lms_telkom_mcp.server import mcp
from lms_telkom_mcp.services import assign, course, courses, notifications, quiz, timeline


def invoke(name, **arguments):
    text, structured = asyncio.run(mcp.call_tool(f"lms_{name}", arguments))
    assert text
    return structured


def called_with(operation, mock):
    """Compare arguments by name regardless of how the adapter passed them."""
    mock.assert_called_once()
    call = signature(operation).bind(*mock.call_args.args, **mock.call_args.kwargs)
    call.apply_defaults()
    return call.arguments


def test_tool_catalog():
    reads = {
        "list_courses",
        "get_course_sections",
        "get_section",
        "get_timeline",
        "get_assignment",
        "list_comments",
        "get_quiz_info",
        "list_notifications",
        "get_notification",
        "get_exam_schedule",
        "get_page",
        "get_forum",
        "get_forum_topic",
        "get_attendance",
        "get_attendance_detail",
        "get_grades",
        "get_schedule",
        "get_news",
        "get_feeds",
        "get_feed_comments",
        "get_notifications",
    }
    writes = {
        "download_course_files",
        "download_assignment_files",
        "review_quiz",
        "submit_assignment",
        "edit_assignment",
        "cancel_assignment",
        "add_comment",
        "delete_comment",
        "add_exam",
        "download_files",
    }
    tools = asyncio.run(mcp.list_tools())
    assert {tool.name for tool in tools} == {f"lms_{name}" for name in reads | writes}
    for tool in tools:
        name = tool.name.removeprefix("lms_")
        assert tool.description and tool.outputSchema
        assert tool.annotations.readOnlyHint == (name in reads)
        if name in {"cancel_assignment", "edit_assignment", "delete_comment"}:
            assert tool.annotations.destructiveHint is True


def test_list_courses():
    rows = [{"id": 21, "name": "Networks", "lecturers": ["Alex"]}]
    with patch.object(courses, "get_enrolled_courses", return_value=rows):
        assert invoke("list_courses")["courses"] == rows


@pytest.mark.parametrize(
    "name,operation,arguments,expected",
    [
        (
            "get_course_sections",
            course.get_course_sections,
            {"course_id": 21},
            {"course_id": 21, "section_filter": None},
        ),
        (
            "get_course_sections",
            course.get_course_sections,
            {"course_id": 21, "section_id": 8},
            {"course_id": 21, "section_filter": 8},
        ),
        ("get_section", course.get_section_by_id, {"section_id": 8}, {"section_id": 8}),
        (
            "get_timeline",
            timeline.get_timeline,
            {},
            {"days": 7, "past": 0, "include_all": False, "refresh": False},
        ),
        (
            "get_timeline",
            timeline.get_timeline,
            {"days": 3, "past": 1, "include_all": True, "refresh": True},
            {"days": 3, "past": 1, "include_all": True, "refresh": True},
        ),
        ("get_assignment", assign.get_assign_info, {"cmid": 90}, {"cmid": 90}),
        ("cancel_assignment", assign.cancel_assignment, {"cmid": 90}, {"cmid": 90}),
        ("list_comments", assign.handle_comments, {"cmid": 90}, {"cmid": 90, "action": "list"}),
        (
            "add_comment",
            assign.handle_comments,
            {"cmid": 90, "content": "Done"},
            {"cmid": 90, "action": "add", "content": "Done"},
        ),
        (
            "delete_comment",
            assign.handle_comments,
            {"cmid": 90, "comment_id": 12},
            {"cmid": 90, "action": "delete", "comment_id": 12},
        ),
        (
            "get_quiz_info",
            quiz.get_quiz_info,
            {"cmid": 80, "attempt_id": 15},
            {"cmid": 80, "attempt_id": 15},
        ),
        (
            "review_quiz",
            quiz.get_quiz_review,
            {"cmid": 80},
            {"cmid": 80, "attempt_id": None, "force_raw": False, "download_media": True},
        ),
        (
            "review_quiz",
            quiz.get_quiz_review,
            {"cmid": 80, "attempt_id": 15, "raw": True, "download_media": False},
            {"cmid": 80, "attempt_id": 15, "force_raw": True, "download_media": False},
        ),
        (
            "list_notifications",
            notifications.get_notifications,
            {},
            {"limit": 20, "offset": 0, "unread_only": False, "search": None, "category": None},
        ),
        (
            "list_notifications",
            notifications.get_notifications,
            {"limit": 5, "offset": 2, "unread_only": True, "search": "lab", "category": "quiz"},
            {"limit": 5, "offset": 2, "unread_only": True, "search": "lab", "category": "quiz"},
        ),
        (
            "get_notification",
            notifications.get_notification_detail,
            {"notification_id": 12},
            {"notif_id": 12},
        ),
    ],
)
def test_forwarding(name, operation, arguments, expected):
    result = {"status": "fixture"}
    with patch(f"{operation.__module__}.{operation.__name__}", return_value=result) as mock:
        assert invoke(name, **arguments) == result
    actual = called_with(operation, mock)
    assert {key: actual[key] for key in expected} == expected


def test_course_files_by_section(tmp_path):
    operation = course.download_course_files
    with patch.object(
        course, "download_course_files", return_value={"status": "downloaded"}
    ) as mock:
        invoke("download_course_files", section_id=8, files=["slides.pdf"], out_dir="lectures")
    args = called_with(operation, mock)
    assert args["course_id"] is None and args["section_filter"] == 8
    assert args["files"] == ["slides.pdf"] and not args["download_all"]
    assert Path(args["out_dir"]) == tmp_path / "lectures"
    assert callable(args["sharepoint_opener"])


@pytest.mark.parametrize("source,filename", [("task", "task.pdf"), ("submission", "answer.pdf")])
def test_assignment_download_sources(source, filename):
    info = {
        "intro_attachments": [{"name": "task.pdf", "url": "/task"}],
        "submission": {"files": [{"name": "answer.pdf", "url": "/answer"}]},
    }
    with patch.object(assign, "get_assign_info", return_value=info):
        result = invoke("download_assignment_files", cmid=90, source=source)
    assert result["status"] == "list"
    assert result["files"] == [filename]


def test_submit_and_edit_files(tmp_path):
    report = tmp_path / "report.pdf"
    report.write_bytes(b"offline")
    operation = assign.submit_assignment
    with patch.object(assign, "submit_assignment", return_value={"status": "submitted"}) as submit:
        assert (
            invoke("submit_assignment", cmid=90, file_paths=[report.name])["status"] == "submitted"
        )
    args = called_with(operation, submit)
    assert args["cmid"] == 90 and list(map(Path, args["file_paths"])) == [report]

    operation = assign.edit_assignment
    with patch.object(assign, "edit_assignment", return_value={"status": "edited"}) as edit:
        invoke(
            "edit_assignment",
            cmid=90,
            delete_files=["draft.pdf"],
            add_files=[report.name],
            rename_map={"old.txt": "new.txt"},
        )
    args = called_with(operation, edit)
    assert args["cmid"] == 90 and list(map(Path, args["add_files"])) == [report]
    assert args["delete_files"] == ["draft.pdf"]
    assert args["rename_map"] == {"old.txt": "new.txt"}
