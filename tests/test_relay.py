import asyncio
import hashlib
from email.parser import BytesParser
from email.policy import default
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
import requests
from mcp.server.fastmcp.exceptions import ToolError
from starlette.testclient import TestClient

from lms_telkom_mcp import files, server, transfers
from lms_telkom_mcp.core.config import LMS_DOMAIN
from lms_telkom_mcp.services import assign, course

TENANT = "telkomuniversityofficial.sharepoint.com"


def response(request, status, body=b"", **headers):
    r = requests.Response()
    r.url = request.url
    r.request = request
    r.status_code = status
    r._content = body
    r._content_consumed = True
    r.headers.update(headers)
    return r


def test_redirect_stream(monkeypatch, tmp_path):
    links = transfers.Transfers("https://files.example.org")
    monkeypatch.setattr(files, "transfers", links)
    item = {"name": "table.pptx", "url": "/pluginfile.php/table.pptx", "source": "resource"}
    monkeypatch.setattr(course, "discover_course_files", Mock(return_value=[item]))
    calls = []

    def send(adapter, request, **kwargs):
        calls.append(request.url)
        if urlsplit(request.url).hostname == LMS_DOMAIN:
            assert "MoodleSession" in request.headers["Cookie"]
            return response(
                request, 303, Location=f"https://{TENANT}/download.aspx?authkey=private"
            )
        assert request.url == f"https://{TENANT}/download.aspx?authkey=private"
        assert "Cookie" not in request.headers
        return response(request, 200, b"pptx")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send, raising=False)
    result = asyncio.run(server.lms_download_course_files(9148, download_all=True))
    assert result["status"] == "ready" and not calls and "authkey" not in str(result)
    url = result["links"][0]["url"]
    with TestClient(links.app) as http:
        assert http.head(url).status_code == 200
        assert http.get(url).content == b"pptx"
        assert http.get(url).status_code == 404
    assert len(calls) == 2
    assert not (tmp_path / "downloads").exists()


def test_stream_draft(monkeypatch, tmp_path):
    links = transfers.Transfers("https://files.example.org")
    monkeypatch.setattr(files, "transfers", links)
    ctx = {
        "maxbytes": 100000,
        "maxfiles": 2,
        "itemid": 99,
        "author": "a",
        "client_id": "c",
        "form_data": {"sesskey": "key"},
    }
    monkeypatch.setattr(assign, "_get_draft_context", Mock(return_value=ctx))
    monkeypatch.setattr(transfers.LMSClient, "get_sesskey", lambda self: "key")
    finalize = Mock(return_value="Submitted for grading")
    monkeypatch.setattr(assign, "_finalize_submission", finalize)
    data = b"demo" * 20000

    def send(adapter, request, **kwargs):
        assert "repository_ajax.php?action=upload" in request.url
        body = b"".join(request.body)
        assert int(request.headers["Content-Length"]) == len(body)
        msg = BytesParser(policy=default).parsebytes(
            b"Content-Type: " + request.headers["Content-Type"].encode() + b"\r\n\r\n" + body
        )
        file = list(msg.iter_parts())[-1]
        assert file.get_payload(decode=True) == data
        return response(request, 200, ('{"file":"' + file.get_filename() + '"}').encode())

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send, raising=False)
    ref = None
    with TestClient(links.app) as http:
        for name in ["a.pdf", "b.pdf"]:
            link = links.lms_create_upload_link(name, 123, ref)
            assert "path" not in link
            r = http.put(link["url"], content=data)
            assert r.status_code == 200, r.text
            assert http.put(link["url"], content=data).status_code == 404
            assert r.json()["sha256"] == hashlib.sha256(data).hexdigest()
            ref = r.json()["draft_ref"]
    finalize.assert_not_called()
    assert not (tmp_path / "uploads").exists()
    with pytest.raises(ToolError):
        asyncio.run(server.lms_submit_assignment(124, draft_ref=ref))
    result = asyncio.run(server.lms_submit_assignment(123, draft_ref=ref))
    assert result["files"] == ["a.pdf", "b.pdf"]
    with pytest.raises(ToolError):
        asyncio.run(server.lms_submit_assignment(123, draft_ref=ref))
    finalize.assert_called_once()


def test_partial_sections_and_content(monkeypatch):
    def send(adapter, request, **kwargs):
        if "section.php" in request.url:
            return response(request, 404)
        return response(
            request,
            200,
            b"""<section id="region-main">
        <li class="section" data-for="section" data-id="9" data-number="1">
        <a href="/course/section.php?id=9">Hidden</a></li>
        <li class="section" data-for="section" data-id="10" data-number="2">
        <ul data-for="cmlist" class="section"><li id="module-44" class="activity modtype_label" data-for="cm" data-id="44">
        <div class="activity-altcontent"><b>Task</b><p>Second line</p>
        <script>secret</script><input name="sesskey" value="secret"></div></li></ul></li></section>""",
        )

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send, raising=False)
    result = asyncio.run(server.lms_get_course_sections(2, format="both"))
    assert result["errors"] == [{"section_id": 9, "reason": "HTTP 404"}]
    a = result["sections"][1]["activities"][0]
    assert "Second line" in a["description"]
    assert "<b>Task</b>" in a["description_html"] and "secret" not in str(a)


def test_mixed_batch(monkeypatch, tmp_path):
    items = [
        {"name": "a", "url": "https://other.sharepoint.com/a", "source": "sharepoint"},
        {"name": "b", "url": "/b"},
    ]
    monkeypatch.setattr(course, "discover_course_files", Mock(return_value=items))
    monkeypatch.setattr(
        requests.adapters.HTTPAdapter,
        "send",
        lambda a, r, **kw: response(r, 200, b"ok"),
        raising=False,
    )
    result = asyncio.run(server.lms_download_course_files(3, download_all=True))
    assert result["status"] == "partial" and result["count"] == 1
    assert (tmp_path / "b").read_bytes() == b"ok"
    assert result["errors"][0]["filename"] == "a"


def test_sharepoint_sso_is_isolated(monkeypatch):
    from lms_telkom_mcp.services import downloads

    monkeypatch.delenv("LMS_MOODLE_SESSION")
    monkeypatch.setattr(downloads, "configured_session", lambda: "microsoft-cookie")
    guard = Mock()
    monkeypatch.setattr(downloads, "require_unblocked", guard)

    def send(adapter, request, **kwargs):
        if urlsplit(request.url).hostname == downloads.LOGIN_HOST:
            assert request.headers["Cookie"] == "ESTSAUTHPERSISTENT=microsoft-cookie"
            return response(
                request,
                200,
                f'<form action="https://{TENANT}/_forms/default.aspx" method="POST"><input name="code" value="test"></form>'.encode(),
                **{"Content-Type": "text/html"},
            )
        assert "Cookie" not in request.headers
        if request.method == "POST":
            assert request.body == "code=test"
            return response(request, 302, Location="/download.aspx")
        if request.url.endswith("/download.aspx"):
            return response(request, 200, b"notes")
        assert request.url.endswith("?download=1")
        return response(request, 302, Location=f"https://{downloads.LOGIN_HOST}/login")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send, raising=False)
    with downloads.sharepoint(f"https://{TENANT}/:b:/example") as result:
        assert result.content == b"notes"
    assert guard.call_count == 2


def test_sharepoint_exam_block(monkeypatch):
    from lms_telkom_mcp.auth.exam_mode import Block, ExamBlocked
    from lms_telkom_mcp.services import downloads

    monkeypatch.setattr(
        downloads, "require_unblocked", Mock(side_effect=ExamBlocked(Block("blocked", "exam")))
    )
    cookie = Mock()
    monkeypatch.setattr(downloads, "configured_session", cookie)
    monkeypatch.setattr(
        requests.adapters.HTTPAdapter,
        "send",
        lambda a, r, **kw: response(r, 302, Location=f"https://{downloads.LOGIN_HOST}/login"),
        raising=False,
    )
    with pytest.raises(ExamBlocked):
        downloads.sharepoint(f"https://{TENANT}/:b:/example")
    cookie.assert_not_called()


def test_assignment_and_quiz_html(monkeypatch):
    def send(adapter, r, **kw):
        return response(
            r, 200, b'<div id="intro"><b>Instructions</b><a href="?sesskey=private">link</a></div>'
        )

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send, raising=False)
    for tool, field in [
        (server.lms_get_assignment, "instructions"),
        (server.lms_get_quiz_info, "description"),
    ]:
        info = asyncio.run(tool(1, format="html"))
        assert field not in info
        assert "<b>Instructions</b>" in info[field + "_html"]
        assert "private" not in info[field + "_html"]


def test_failed_assignment_download_preserves_old_file(tmp_path, monkeypatch):
    def broken_response(adapter, r, **kw):
        result = response(r, 200)

        def chunks(**kw):
            yield b"partial"
            raise requests.ConnectionError("sensitive details")

        result.iter_content = chunks
        return result

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", broken_response, raising=False)
    monkeypatch.setattr(
        assign,
        "get_assign_info",
        Mock(return_value={"intro_attachments": [{"name": "work.pdf", "url": "/work.pdf"}]}),
    )
    path = tmp_path / "work.pdf"
    path.write_bytes(b"previous")
    result = asyncio.run(server.lms_download_assignment_files(123, download_all=True))
    assert result["status"] == "failed"
    assert "sensitive" not in str(result)
    assert path.read_bytes() == b"previous"


def test_expired_session_renews_and_failed_link_survives(monkeypatch):
    links = transfers.Transfers("https://files.example.org")
    sessions = Mock()
    sessions.get.side_effect = lambda expired=None: "fresh" if expired else "stale"
    monkeypatch.setattr(transfers.runtime, "sessions", sessions)
    broken = True

    def send(adapter, request, **kwargs):
        if broken or "stale" in request.headers["Cookie"]:
            return response(request, 303, Location=f"https://{LMS_DOMAIN}/login/index.php")
        return response(request, 200, b"image", **{"Content-Type": "image/png"})

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send, raising=False)
    url = links.stream_link({"name": "a.png", "url": "/pluginfile.php/1/a.png"})["url"]
    with TestClient(links.app) as http:
        assert http.get(url).status_code == 403
        sessions.invalidate.assert_called_once_with("fresh")
        broken = False
        assert http.get(url).content == b"image"
        assert http.get(url).status_code == 404


def test_section_images_stay_visible_and_downloadable(monkeypatch, tmp_path):
    intro = "/pluginfile.php/5/mod_forum/intro/image%20%282%29.png"

    def send(adapter, request, **kwargs):
        if "pluginfile.php" in request.url:
            return response(request, 200, b"png", **{"Content-Type": "image/png"})
        return response(
            request,
            200,
            f"""<section id="region-main"><li class="section" data-for="section" data-id="9" data-number="1">
        <div class="summarytext"><a href="/pluginfile.php/5/course/section/9/a.pdf">a.pdf</a></div>
        <ul data-for="cmlist"><li id="module-44" class="activity modtype_forum" data-id="44">
        <div class="activity-altcontent"><img src="/theme/image.php/remui/forum/1/monologo"><p>Penilaian</p>
        <img alt="Bobot" src="{intro}"><p>Distribusi</p><img src="https://example.org/x.png">
        </div></li></ul></li></section>""".encode(),
        )

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send, raising=False)
    sec = asyncio.run(server.lms_get_section(9))["sections"][0]
    assert sec["activities"][0]["description"] == (
        "Penilaian\n[image: image (2).png]\nDistribusi\n[image: x.png]"
    )
    assert [(i["name"], i.get("external", False)) for i in sec["images"]] == [
        ("image (2).png", False),
        ("x.png", True),
    ]
    everything = asyncio.run(server.lms_download_course_files(section_id=9, download_all=True))
    assert everything["count"] == 1 and everything["images_not_included"] == 1
    asyncio.run(server.lms_download_course_files(section_id=9, files=["image (2).png"]))
    assert (tmp_path / "image (2).png").read_bytes() == b"png"


def test_assignment_images(monkeypatch, tmp_path):
    def send(adapter, request, **kwargs):
        if "pluginfile.php" in request.url:
            return response(request, 200, request.url.encode(), **{"Content-Type": "image/png"})
        return response(
            request,
            200,
            b"""<section id="region-main"><div id="intro"><p>Look</p>
        <img src="/pluginfile.php/7/mod_assign/intro/a.png"></div>
        <a href="/pluginfile.php/7/mod_assign/introattachment/0/a.png">a.png</a></section>""",
        )

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send, raising=False)
    assert asyncio.run(server.lms_get_assignment(7))["instructions"] == "Look\n[image: a.png]"
    asyncio.run(server.lms_download_assignment_files(7, download_all=True))
    assert b"introattachment" in (tmp_path / "a.png").read_bytes()
    assert b"/intro/" in (tmp_path / "image_a.png").read_bytes()
