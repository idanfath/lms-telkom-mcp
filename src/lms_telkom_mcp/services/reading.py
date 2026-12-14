"""Read Page activities and forum topics. Nothing here posts, replies or changes preferences."""

import html
import re
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from mcp.server.fastmcp.exceptions import ToolError

from ..core.client import (
    extract_filename_from_url,
    normalize_lms_url,
    parse_content_disposition_filename,
    safe_resolve_target_path,
)
from ..core.config import LMS_DOMAIN
from ..core.content import content, images, open_activity
from ..core.output import atomic_download
from . import downloads
from .quiz import _clean_rich_text

POST = "article[data-post-id]"


def _open(client, path, label):
    r, soup = open_activity(client, path, label)
    return r, soup.select_one("#region-main") or soup


def _links(node, base_url):
    """Anchors and embeds, because the plain text only keeps their labels."""
    found = {}
    for el in node.select("a[href], iframe[src]") if node else []:
        url = urljoin(base_url, html.unescape(el.get("href") or el.get("src")).strip())
        if urlsplit(url).scheme in ("http", "https"):
            found.setdefault(
                url, {"text": _clean_rich_text(el) or el.get("title") or url, "url": url}
            )
    return list(found.values())


def _notices(main):
    return [
        text
        for el in main.select(".alert")
        if not el.find_parent("article") and (text := _clean_rich_text(el))
    ]


def get_page(client, cmid, format="parsed"):
    r, main = _open(client, f"/mod/page/view.php?id={cmid}", "Page")
    body = main.select_one(".generalbox") or main.select_one('[role="main"]') or main
    info = main.select_one("[data-activityname]")
    modified = main.select_one(".modified")
    return {
        "cmid": cmid,
        "name": info["data-activityname"] if info else "",
        "url": r.url,
        **content("text", _clean_rich_text(body), body, format),
        "links": _links(body, r.url),
        "images": images(body, r.url),
        "modified": _clean_rich_text(modified) or None,
    }


def _posts(main, base_url):
    posts = []
    for article in main.select(POST):
        # Replies are nested inside their parent, so look only at this post's own block.
        own = article.select_one(":scope > [data-content='forum-post']")
        if own is None:
            continue
        body = own.select_one(".post-content-container")
        head = own.select_one("header")
        author = head.select_one('a[href*="/user/"]') if head else None
        time = head.select_one("time") if head else None
        subject = own.select_one("[data-region-content='forum-post-core-subject']")
        parent = article.find_parent("article", attrs={"data-post-id": True})
        attachments = {
            url: {"name": extract_filename_from_url(url), "url": url}
            for el in own.select('a[href*="/pluginfile.php/"], img[src*="/pluginfile.php/"]')
            if not el.find_parent("header") and not el.find_parent(class_="post-content-container")
            for url in [urljoin(base_url, html.unescape(el.get("href") or el.get("src")))]
        }
        posts.append(
            {
                "id": int(article["data-post-id"]),
                "parent_id": int(parent["data-post-id"]) if parent else None,
                "author": _clean_rich_text(author) or None,
                "time": (time.get("datetime") or _clean_rich_text(time)) if time else None,
                "subject": _clean_rich_text(subject),
                "text": _clean_rich_text(body),
                "links": _links(body, base_url),
                "images": images(body, base_url),
                "attachments": list(attachments.values()),
            }
        )
    return posts


def get_forum(client, cmid, page=0):
    path = f"/mod/forum/view.php?id={cmid}" + (f"&p={page}" if page else "")
    r, main = _open(client, path, "Forum")
    info = main.select_one("[data-activityname]")
    intro = main.select_one("#intro")
    topics = []
    for row in main.select("tr[data-discussionid]"):
        link = row.select_one('.topic a[href*="discuss.php"], a[href*="discuss.php"]')
        people = [_clean_rich_text(el) for el in row.select(".author-info > .text-truncate")]
        times = [_clean_rich_text(el) for el in row.select(".author-info time")]
        # The column set varies with rights. The only cell holding a bare number is the reply count.
        counts = [t for td in row.select("td") if (t := td.get_text(strip=True)).isdecimal()]
        locked = row.select_one("[data-region='locked-label']")
        topics.append(
            {
                "discussion_id": int(row["data-discussionid"]),
                "subject": _clean_rich_text(link),
                "author": people[0] if people else None,
                "started": times[0] if times else None,
                "last_post_by": people[-1] if len(people) > 1 else None,
                "last_post": times[-1] if len(times) > 1 else None,
                "replies": int(counts[0]) if counts else None,
                "locked": bool(locked and not locked.has_attr("hidden")),
            }
        )
    later = [
        int(n)
        for a in main.select('.pagination a[href*="p="]')
        for n in parse_qs(urlsplit(html.unescape(a["href"])).query).get("p", [])
        if n.isdecimal() and int(n) > page
    ]
    dates = main.select_one("[data-region='activity-dates']")
    result = {
        "cmid": cmid,
        "name": info["data-activityname"] if info else "",
        "url": r.url,
        "description": _clean_rich_text(intro),
        "links": _links(intro, r.url),
        "images": images(intro, r.url),
        "dates": _clean_rich_text(dates).splitlines(),
        "notices": _notices(main),
        "topics": topics,
        "next_page": min(later, default=None),
    }
    # "Single simple discussion" forums show the posts here instead of a topic list.
    if posts := _posts(main, r.url):
        result["posts"] = posts
    return result


def get_discussion(client, discussion_id, offset=0, limit=50):
    r, main = _open(client, f"/mod/forum/discuss.php?d={discussion_id}", "Topic")
    posts = _posts(main, r.url)
    if not posts:
        raise ToolError("Topic unavailable: no readable posts. Open it in Moodle.")
    result = {
        "discussion_id": discussion_id,
        "subject": posts[0]["subject"],
        "url": r.url,
        "notices": _notices(main),
        "total_posts": len(posts),
        "posts": posts[offset : offset + limit],
        "next_offset": offset + limit if offset + limit < len(posts) else None,
    }
    stated = re.search(r"Number of replies:\s*(\d+)", main.get_text(" "))
    if stated and int(stated[1]) + 1 > len(posts):
        result["warning"] = (
            f"Moodle reports {stated[1]} replies but shows {len(posts) - 1}. "
            "The account's forum display setting may collapse replies. Open the topic in Moodle."
        )
    return result


def download_files(client, urls, out_dir, stream_link=None):
    items = []
    for url in dict.fromkeys(urls):
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.netloc.lower() != LMS_DOMAIN
            or not parts.path.startswith("/pluginfile.php/")
            or ".." in unquote(parts.path).split("/")
        ):
            raise ToolError(f"Only https://{LMS_DOMAIN}/pluginfile.php/ URLs can be downloaded.")
        items.append(
            {"name": extract_filename_from_url(url) or "file", "url": normalize_lms_url(url)}
        )
    used = set()

    def save(item):
        out_dir.mkdir(parents=True, exist_ok=True)
        with downloads.open_file(client, item) as r:
            disposition = r.headers.get("Content-Disposition")
            target = safe_resolve_target_path(
                out_dir,
                parse_content_disposition_filename(disposition) or item["name"],
                used_paths=used,
                content_disposition=disposition,
                url=item["url"],
            )
            with atomic_download(target) as output:
                for chunk in r.iter_content(65536):
                    output.write(chunk)
        return str(target)

    return downloads.batch(items, save, stream_link)
