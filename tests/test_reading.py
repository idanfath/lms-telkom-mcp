import asyncio

import pytest
import requests
from mcp.server.fastmcp.exceptions import ToolError

from lms_telkom_mcp import server

from .test_relay import response

POST = """<article data-post-id="{id}"><div data-content="forum-post">
<header><img src="/pluginfile.php/1/user/icon/remui/f1"><h3 data-region-content="forum-post-core-subject">{subject}</h3>
by <a href="/user/view.php?id=1">{author}</a> <time datetime="2026-11-13T16:27:18+07:00">x</time>{count}</header>
<div class="content-alignment-container"><div class="post-content-container">{text}</div>{files}</div></div>
<div data-region="replies-container">{replies}</div></article>"""


def post(id, text, replies="", files="", count=""):
    return POST.format(
        id=id,
        text=text,
        replies=replies,
        files=files,
        count=count,
        subject=f"S{id}",
        author=f"A{id}",
    )


def serve(monkeypatch, body, url=None):
    def send(adapter, request, **kwargs):
        r = response(request, 200, f'<section id="region-main">{body}</section>'.encode())
        r.url = url or request.url
        return r

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send, raising=False)


def test_page(monkeypatch):
    serve(
        monkeypatch,
        """<div data-activityname="Presensi"></div><div role="main"><div class="generalbox">
        <p>Isi <a href="https://forms.example.org/a?b=1&amp;c=2">form ini</a></p>
        <img src="/pluginfile.php/2/mod_page/content/1/QR%20code.png"></div><div class="modified">Today</div></div>
        <div class="activity-navigation">Next</div>""",
    )
    page = asyncio.run(server.lms_get_page(4))
    assert page["name"] == "Presensi" and page["text"] == "Isi form ini\n[image: QR code.png]"
    assert page["links"] == [{"text": "form ini", "url": "https://forms.example.org/a?b=1&c=2"}]
    assert page["images"][0]["url"].endswith("QR%20code.png")


def test_closed_page_says_why(monkeypatch):
    serve(
        monkeypatch,
        '<div id="user-notifications"><div class="alert alert-danger">Available until <b>3 October</b></div></div>',
        "https://lms.telkomuniversity.ac.id/course/view.php?id=1",
    )
    with pytest.raises(ToolError, match="Available until 3 October"):
        asyncio.run(server.lms_get_page(4))


def test_topic_tree(monkeypatch):
    attachment = '<a href="/pluginfile.php/3/mod_forum/attachment/2/a%20b.pdf">a b.pdf</a>'
    thread = post(
        1,
        "Ask",
        post(2, "Reply", post(3, "Nested"), attachment) + post(4, "Last"),
        count="Number of replies: 3",
    )
    serve(monkeypatch, '<div class="alert">Due yesterday</div>' + thread)
    topic = asyncio.run(server.lms_get_forum_topic(9, limit=3))
    assert [(p["id"], p["parent_id"], p["author"], p["text"]) for p in topic["posts"]] == [
        (1, None, "A1", "Ask"),
        (2, 1, "A2", "Reply"),
        (3, 2, "A3", "Nested"),
    ]
    assert [a["name"] for p in topic["posts"] for a in p["attachments"]] == ["a b.pdf"]
    assert topic["notices"] == ["Due yesterday"] and "warning" not in topic
    assert topic["total_posts"] == 4 and topic["next_offset"] == 3


def test_topic_warns_about_collapsed_replies(monkeypatch):
    serve(monkeypatch, post(1, "Ask", count="Number of replies: 5"))
    assert "5 replies but shows 0" in asyncio.run(server.lms_get_forum_topic(9))["warning"]


def test_forum_topics(monkeypatch):
    person = (
        '<td><div class="author-info"><div class="text-truncate">{}</div><time>{}</time></div></td>'
    )
    serve(
        monkeypatch,
        f"""<div data-activityname="Forum"></div><div id="intro">Rules</div><table><tr data-discussionid="7">
        <th class="topic"><a href="discuss.php?d=7">Week 1</a><span data-region="locked-label" hidden>Locked</span></th>
        {person.format("Ann", "1 Nov")}{person.format("Bob", "2 Nov")}<td><span>12</span></td></tr></table>
        <ul class="pagination"><a href="view.php?id=5&amp;p=1">2</a><a href="view.php?id=5&amp;p=2">3</a></ul>""",
    )
    forum = asyncio.run(server.lms_get_forum(5))
    assert forum["description"] == "Rules" and forum["next_page"] == 1
    assert forum["topics"] == [
        {
            "discussion_id": 7,
            "subject": "Week 1",
            "author": "Ann",
            "started": "1 Nov",
            "last_post_by": "Bob",
            "last_post": "2 Nov",
            "replies": 12,
            "locked": False,
        }
    ]


def test_download_by_url(monkeypatch, tmp_path):
    monkeypatch.setattr(
        requests.adapters.HTTPAdapter,
        "send",
        lambda a, r, **kw: response(r, 200, r.url.encode(), **{"Content-Type": "image/png"}),
        raising=False,
    )
    base = "https://lms.telkomuniversity.ac.id/pluginfile.php/"
    result = asyncio.run(server.lms_download_files([base + "1/image.png", base + "2/image.png"]))
    assert result["count"] == 2
    assert len({p.read_bytes() for p in tmp_path.glob("*.png")}) == 2


@pytest.mark.parametrize(
    "url",
    [
        "https://example.org/pluginfile.php/1/a.png",
        "https://lms.telkomuniversity.ac.id@example.org/pluginfile.php/1/a.png",
        "http://lms.telkomuniversity.ac.id/pluginfile.php/1/a.png",
        "https://lms.telkomuniversity.ac.id/mod/forum/post.php?delete=1",
        "https://lms.telkomuniversity.ac.id/pluginfile.php/../mod/forum/post.php?delete=1",
    ],
)
def test_download_rejects_other_urls(url):
    with pytest.raises(ToolError, match="Only https"):
        asyncio.run(server.lms_download_files([url]))
