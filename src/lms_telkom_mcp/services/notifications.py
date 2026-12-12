import html
import json
import re

from bs4 import BeautifulSoup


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


def get_notifications(client, limit=20, offset=0, unread_only=False, search=None, category=None):
    """
    Fetch notifications via Moodle AJAX service with pagination & filtering.
    """
    # If search or category filtering is requested, fetch larger batch to filter accurately
    batch_size = max(limit * 3, 50) if (search or category or unread_only) else limit
    cur_offset = offset
    collected = []
    total_unread = 0

    while len(collected) < limit:
        res = client.call_ajax(
            "message_popup_get_popup_notifications",
            {"useridto": 0, "limit": min(batch_size, 50), "offset": cur_offset},
        )
        if not res:
            break

        total_unread = res.get("unreadcount", total_unread)
        batch = res.get("notifications", [])
        if not batch:
            break

        for n in batch:
            # Filter unread
            if unread_only and n.get("read"):
                continue

            # Filter category / type
            cat = categorize_notification(n)
            if category:
                cat_lower = category.lower()
                comp = n.get("component", "").lower()
                ev = n.get("eventtype", "").lower()
                if cat_lower not in cat.lower() and cat_lower not in comp and cat_lower not in ev:
                    continue

            # Filter search query
            if search:
                q = search.lower()
                text_corpus = (
                    f"{n.get('subject', '')} "
                    f"{n.get('fullmessage', '')} "
                    f"{n.get('contexturlname', '')} "
                    f"{cat}"
                ).lower()
                if q not in text_corpus:
                    continue

            # Extract smart links
            prim_link, sec_links = extract_smart_links(n)
            n_augmented = dict(n)
            n_augmented["category"] = cat
            n_augmented["primary_link"] = prim_link
            n_augmented["secondary_links"] = sec_links
            collected.append(n_augmented)

            if len(collected) >= limit:
                break

        cur_offset += len(batch)
        # If no more filtering requested or raw batch was smaller than requested, break
        if not (search or category or unread_only) or len(batch) < 50 or cur_offset >= 150:
            break

    return {"unread_count": total_unread, "count": len(collected), "notifications": collected}


def get_notification_detail(client, notif_id):
    """Fetch full detail for a specific notification ID."""
    # Search within recent batches
    offset = 0
    while offset < 200:
        res = client.call_ajax(
            "message_popup_get_popup_notifications", {"useridto": 0, "limit": 50, "offset": offset}
        )
        batch = res.get("notifications", []) if res else []
        if not batch:
            break

        for n in batch:
            if n.get("id") == notif_id or str(n.get("id")) == str(notif_id):
                prim_link, sec_links = extract_smart_links(n)
                n_aug = dict(n)
                n_aug["category"] = categorize_notification(n)
                n_aug["primary_link"] = prim_link
                n_aug["secondary_links"] = sec_links
                return n_aug

        offset += len(batch)
        if len(batch) < 50:
            break

    raise RuntimeError(f"Notification with ID {notif_id} not found in recent notifications.")
