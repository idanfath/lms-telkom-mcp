import html
import json
import re

from bs4 import BeautifulSoup
from mcp.server.fastmcp.exceptions import ToolError

from ..core import mobile
from .timeline import _campus_time


def categorize_notification(n):
    """Derive clean human-readable category in English from Moodle taxonomy."""
    comp = n.get("component", "")
    ev = n.get("eventtype", "")
    cdata = {}
    if n.get("customdata"):
        try:
            cdata = json.loads(n["customdata"])
        except (TypeError, ValueError):
            cdata = {}
    if not isinstance(cdata, dict):
        cdata = {}
    mtype = cdata.get("messagetype", "")

    if comp == "mod_assign":
        if mtype == "submissionreceipt":
            return "Assignment: Submitted"
        if mtype == "feedbackavailable":
            return "Assignment: Feedback"
        if ev == "assign_due_soon":
            return "Assignment: Due Soon"
        if ev == "assign_overdue":
            return "Assignment: Overdue"
        if ev == "assign_due_digest":
            return "Assignment: Digest"
        return "Assignment"

    if comp == "mod_quiz":
        if ev == "quiz_open_soon":
            return "Quiz: Opens Soon"
        if ev == "quiz_due_soon":
            return "Quiz: Due Soon"
        if ev == "quiz_overdue":
            return "Quiz: Overdue"
        return "Quiz"

    if comp == "moodle":
        if ev == "newlogin":
            return "Security: New Login"
        return "System"

    if comp == "mod_forum":
        return "Forum"

    # Fallback to component title
    clean_comp = comp.replace("mod_", "").replace("core_", "").title()
    return clean_comp or "General"


def _clean_url(url):
    """Unescape and normalize URL."""
    if not url:
        return ""
    u = html.unescape(url).strip()
    return u


def extract_smart_links(n):
    """
    Extract and deduplicate links from contexturl and message body.
    Returns:
      primary_link: Main action URL (contexturl or last sentence link)
      secondary_links: Other distinct action links (if different from primary)
    """
    context_url = _clean_url(n.get("contexturl"))

    # Parse HTML message to find links
    html_content = n.get("fullmessagehtml") or ""
    soup = BeautifulSoup(html_content, "html.parser")
    found_links = []

    for a in soup.find_all("a", href=True):
        href = _clean_url(a["href"])
        text = a.get_text(strip=True)
        # Skip pure breadcrumb links
        if any(
            b in href for b in ["/course/view.php", "/mod/assign/index.php", "/mod/quiz/index.php"]
        ):
            continue
        if href and not any(l["url"] == href for l in found_links):
            found_links.append({"name": text or "Link", "url": href})

    # Fallback to plain text URLs if no HTML links found
    if not found_links:
        full_text = n.get("fullmessage") or ""
        text_urls = re.findall(r"https?://[^\s\)]+", full_text)
        for u in text_urls:
            cu = _clean_url(u)
            if not any(l["url"] == cu for l in found_links):
                found_links.append({"name": "Link", "url": cu})

    primary_link = None
    secondary_links = []

    if context_url:
        primary_link = context_url
        # Any other distinct links become secondary
        for item in found_links:
            u = item["url"]
            if u.removesuffix("&action=view") != context_url.removesuffix(
                "&action=view"
            ) and not any(sl["url"] == u for sl in secondary_links):
                secondary_links.append(item)
    elif found_links:
        # Context URL is empty: prioritize the last action link (e.g. 'change your password')
        primary_link = found_links[-1]["url"]
        secondary_links = found_links[:-1]

    return primary_link, secondary_links


def _entry(n):
    """Keep the readable parts. Moodle's customdata holds a private file token."""
    primary, secondary = extract_smart_links(n)
    created = n.get("timecreated")
    return {
        "id": n.get("id"),
        "subject": n.get("subject", ""),
        "category": categorize_notification(n),
        "read": bool(n.get("read")),
        "created": _campus_time(created).strftime("%Y-%m-%d %H:%M") if created else None,
        "activity": n.get("contexturlname") or None,
        "primary_link": primary,
        "secondary_links": secondary,
    }


def _matches(n, unread_only, search, category):
    if unread_only and n.get("read"):
        return False
    kind = categorize_notification(n)
    if category and not any(
        category.lower() in value.lower()
        for value in (kind, n.get("component") or "", n.get("eventtype") or "")
    ):
        return False
    text = " ".join(
        [n.get("subject") or "", n.get("fullmessage") or "", n.get("contexturlname") or "", kind]
    )
    return not search or search.lower() in text.lower()


def _batch(client, offset, limit=50):
    res = mobile.read(
        client,
        "message_popup_get_popup_notifications",
        {"useridto": 0, "limit": limit, "offset": offset},
    )
    return res or {}


def get_notifications(client, limit=20, offset=0, unread_only=False, search=None, category=None):
    """List notifications. next_offset continues the scan and is None at the end."""
    filtered = bool(search or category or unread_only)
    size = 50 if filtered else min(limit, 50)
    position = offset
    collected = []
    unread = 0
    more = True

    # One call reads at most 200 entries, so a filter with few matches stays quick.
    while more and len(collected) < limit and position < offset + 200:
        res = _batch(client, position, size)
        unread = res.get("unreadcount", unread)
        batch = res.get("notifications", [])
        more = len(batch) == size
        for n in batch:
            if len(collected) >= limit:
                more = True
                break
            position += 1
            if _matches(n, unread_only, search, category):
                collected.append(_entry(n))

    return {
        "unread_count": unread,
        "count": len(collected),
        "next_offset": position if more else None,
        "notifications": collected,
    }


def get_notification_detail(client, notif_id):
    """Find a notification by ID among the latest 200 and include its full message."""
    for offset in range(0, 200, 50):
        batch = _batch(client, offset).get("notifications", [])
        for n in batch:
            if str(n.get("id")) == str(notif_id):
                return {**_entry(n), "message": n.get("fullmessage") or n.get("smallmessage") or ""}
        if len(batch) < 50:
            break
    raise ToolError(f"Notification {notif_id} isn't among the latest 200.")
