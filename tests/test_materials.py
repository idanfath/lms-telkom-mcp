"""Course files come from LMS, its signed storage or our verified copy."""

import hashlib
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import requests

from lms_telkom_mcp.auth import exam_mode
from lms_telkom_mcp.core import cache, pages
from lms_telkom_mcp.core.client import LMSClient
from lms_telkom_mcp.core.config import LMS_DOMAIN, STORAGE_HOST
from lms_telkom_mcp.services import assign, course, downloads, file_cache, quiz

from .test_course import FakeLMSClient, FakeResponse
from .test_relay import response

MATERIAL = "/pluginfile.php/5/mod_resource/content/1/slides.pdf"


def serve(monkeypatch, handler):
    seen = []

    def send(adapter, request, **kwargs):
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send, raising=False)
    return seen


def read(url=MATERIAL):
    with downloads.open_file(LMSClient("session"), {"url": url}, None) as r:
        return type(r).__name__, b"".join(r.iter_content(2)), r.headers.get("Content-Length")


def etag(body):
    return f'"{hashlib.sha1(body).hexdigest()}"'


def saved():
    return sorted(p.name for p in file_cache.ROOT.glob("*"))


def test_signed_storage_gets_no_cookie_and_is_not_kept(monkeypatch):
    signed = f"https://{STORAGE_HOST}/production/ab?X-Amz-Signature=s"

    def handler(request):
        if urlsplit(request.url).hostname == LMS_DOMAIN:
            return response(request, 303, Location=signed)
        assert "Cookie" not in request.headers
        return response(request, 200, b"data", ETag=etag(b"data"))

    serve(monkeypatch, handler)
    assert read()[1] == b"data"
    assert saved() == []
    # Only a redirect from Moodle may lead there.
    with pytest.raises(downloads.FileError):
        read(signed)


def test_material_is_reused_until_the_lecturer_replaces_it(monkeypatch):
    body = [b"first"]
    seen = serve(monkeypatch, lambda r: response(r, 200, body[0], ETag=etag(body[0])))
    assert read()[:2] == ("_Saving", b"first")
    assert read() == ("_Saved", b"first", "5")
    assert len(seen) == 2  # LMS is asked every time.
    body[0] = b"second"
    assert read()[:2] == ("_Saving", b"second")
    assert len(saved()) == 2


@pytest.mark.parametrize(
    "url,tag",
    [
        ("/pluginfile.php/5/assignsubmission_file/submission_files/1/mine.pdf", etag(b"data")),
        (MATERIAL, etag(b"something else")),
        (MATERIAL, '"version-1"'),
    ],
)
def test_private_or_unverified_files_are_not_kept(monkeypatch, url, tag):
    serve(monkeypatch, lambda r: response(r, 200, b"data", ETag=tag))
    assert read(url)[1] == b"data"
    assert saved() == []


def test_stopped_download_and_full_disk(monkeypatch, tmp_path):
    serve(monkeypatch, lambda r: response(r, 200, b"data", ETag=etag(b"data")))
    with downloads.open_file(LMSClient("session"), {"url": MATERIAL}, None) as r:
        next(r.iter_content(1))
    assert saved() == []
    (tmp_path / "file").write_text("")
    monkeypatch.setattr(file_cache, "ROOT", tmp_path / "file" / "nope")
    assert read()[1] == b"data"


def test_old_files_and_the_least_used_are_dropped(monkeypatch):
    file_cache.ROOT.mkdir()
    now = file_cache.time.time()
    for name, age in (("expired", file_cache.KEEP + 60), ("older", 60), ("newer", 0)):
        path = Path(file_cache.ROOT, name)
        path.write_bytes(b"12345")
        os.utime(path, (now - age, now - age))
    file_cache._evict()
    assert saved() == ["newer", "older"]
    monkeypatch.setattr(file_cache, "MAX_TOTAL", 5)
    file_cache._evict()
    assert saved() == ["newer"]


SECTION = f"https://{LMS_DOMAIN}/course/section.php?id=9"


def test_sections_are_reused_except_on_refresh_or_during_an_exam(monkeypatch):
    lms = FakeLMSClient({SECTION: FakeResponse(text='<section id="region-main"></section>')})
    monkeypatch.setattr(exam_mode, "protection", lambda: None)
    first = course.get_section_by_id(lms, 9)
    assert course.get_section_by_id(lms, 9) == first
    assert len(lms.calls) == 1
    course.get_section_by_id(lms, 9, refresh=True)
    assert len(lms.calls) == 2
    monkeypatch.setattr(exam_mode, "protection", lambda: object())
    course.get_section_by_id(lms, 9)
    assert len(lms.calls) == 3


def test_redirected_pages_are_not_kept():
    moved = FakeResponse(text="notice", url=f"https://{LMS_DOMAIN}/course/view.php?id=1")
    lms = FakeLMSClient({SECTION: moved})
    for _ in range(2):
        pages.get(lms, "/course/section.php?id=9", 60)
    assert len(lms.calls) == 2


def test_file_limits_are_reused_while_status_stays_live():
    view = f"https://{LMS_DOMAIN}/mod/assign/view.php?id=90"
    edit = 'M.form_filemanager.init(Y, {"maxbytes": 1048576, "maxfiles": 2});'
    lms = FakeLMSClient(
        {
            view: FakeResponse(
                text='<section id="region-main"><button>Add submission</button></section>'
            ),
            view + "&action=editsubmission": FakeResponse(text=edit),
        }
    )
    results = [assign.get_assign_info(lms, 90, refresh=r)["limits"] for r in (False, False, True)]
    assert [r["maxfiles"] for r in results] == [2, 2, 2]
    urls = [url for _, url, _ in lms.calls]
    assert (urls.count(view), urls.count(view + "&action=editsubmission")) == (3, 2)


def question(mark, answer):
    return f"""<div class="que multichoice deferredfeedback complete" id="question-1-1">
    <div class="info"><div class="state">Complete</div><div class="grade">{mark}</div></div>
    <div class="content"><div class="formulation"><div class="qtext">Why?</div></div>
    <div class="outcome">{answer}</div></div></div>"""


@pytest.mark.parametrize(
    "mark,answer,ttl",
    [
        ("Mark 1.00 out of 1.00", '<div class="rightanswer">Because</div>', quiz.REVIEW_TTL),
        (
            "Marked out of 1.00",
            '<div class="rightanswer">Because</div>',
            quiz.INCOMPLETE_REVIEW_TTL,
        ),
        ("Mark 1.00 out of 1.00", "", quiz.INCOMPLETE_REVIEW_TTL),
    ],
)
def test_review_is_kept_longer_once_complete(monkeypatch, tmp_path, mark, answer, ttl):
    kept = []
    put = cache.put
    monkeypatch.setattr(cache, "put", lambda k, v, t: (kept.append(t), put(k, v, t)))
    url = f"https://{LMS_DOMAIN}/mod/quiz/review.php?attempt=7&cmid=90&showall=1"
    page = f'<section id="region-main">{question(mark, answer)}</section>'
    lms = FakeLMSClient({url: FakeResponse(text=page)})
    reviews = [quiz.get_quiz_review(lms, 90, attempt_id=7, cache_dir=tmp_path) for _ in range(2)]
    assert reviews[0] == reviews[1]
    assert (len(lms.calls), kept) == (1, [ttl])
    quiz.get_quiz_review(lms, 90, attempt_id=7, cache_dir=tmp_path, refresh=True)
    assert len(lms.calls) == 2
