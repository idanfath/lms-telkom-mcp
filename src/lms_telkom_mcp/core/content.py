"""Return the selected Moodle content block without page scripts or form values."""

import html
import re
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup
from mcp.server.fastmcp.exceptions import ToolError

from .client import (
    _sanitize_filename_component,
    assert_authenticated_lms_response,
    extract_filename_from_url,
    redact_html_secrets,
)
from .config import LMS_DOMAIN

_UI_ICON_CLASSES = {
    "icon",
    "questioncorrectnessicon",
    "questionflagimage",
    "activityicon",
    "emoticon",
}


def _extract_alert_danger_message(soup):
    for sel in ("#user-notifications .alert-danger", "#region-main .alert-danger", ".box.errorbox"):
        alert = soup.select_one(sel)
        if alert is not None:
            clone = BeautifulSoup(str(alert), "html.parser")
            for btn in clone.select("button, .sr-only, .accesshide"):
                btn.decompose()
            msg = re.sub(r"\s+", " ", clone.get_text(" ", strip=True)).strip()
            if msg:
                return msg
    return None


def closed_reason(soup, cmid):
    """Say why Moodle sent us to the course page instead of the activity."""
    card = soup.select_one(f"#module-{cmid}")
    if card is None:
        return _extract_alert_danger_message(soup)
    # Moodle keeps notices per session, so parallel requests can receive each other's.
    # The activity's own card on the course page is always the right one.
    card = BeautifulSoup(str(card), "html.parser")
    for extra in card.select(".collapsed-content, .showmore-button, .accesshide, .sr-only"):
        extra.decompose()
    parts = [
        re.sub(r"\s+", " ", node.get_text(" ", strip=True))
        for node in card.select(".instancename, .activity-dates, .availabilityinfo")
    ]
    return ". ".join(filter(None, parts)) or None


def open_activity(client, path, label, **kwargs):
    """Fetch an activity page, or raise Moodle's reason why it is closed or hidden."""
    r = client.get(path, **kwargs)
    assert_authenticated_lms_response(r)
    soup = BeautifulSoup(r.text or "", "html.parser")
    if r.status_code != 200:
        raise ToolError(f"{label} unavailable: HTTP {r.status_code}")
    if urlsplit(r.url).path != urlsplit(path).path:
        cmid = parse_qs(urlsplit(path).query).get("id", ["0"])[0]
        raise ToolError(f"{label} unavailable: {closed_reason(soup, cmid) or 'hidden or closed'}")
    return r, soup


def is_ui_icon(img_tag):
    src = html.unescape(img_tag.get("src") or "").strip()
    if not src:
        return True
    if "/theme/image.php/" in src or "/pix/" in src or "/user/icon/" in src:
        return True
    classes = {c.lower() for c in (img_tag.get("class") or [])}
    return bool(classes & _UI_ICON_CLASSES)


def _image_name(src):
    if src.lower().startswith("data:"):
        return "embedded"
    return _sanitize_filename_component(extract_filename_from_url(src), fallback="image")


def mark_images(clone):
    """Keep images visible in plain text: formulas as $TeX$, others as [image: name] in place."""
    for img in clone.find_all("img"):
        src = html.unescape(img.get("src") or "").strip()
        tex = (img.get("alt") or img.get("title") or "").strip()
        if tex and ("texrender" in (img.get("class") or []) or "/filter/tex/" in src):
            img.replace_with(f" ${tex}$ ")
        elif not is_ui_icon(img):
            img.replace_with(f" [image: {_image_name(src)}] ")


def images(node, base_url):
    """List the images behind the [image: name] markers. Only LMS files can be downloaded."""
    found = {}
    for img in node.find_all("img") if node else []:
        src = html.unescape(img.get("src") or "").strip()
        url = urljoin(base_url, src)
        parts = urlsplit(url)
        if is_ui_icon(img) or "/filter/tex/" in src or parts.scheme not in ("http", "https"):
            continue
        entry = {"name": _image_name(url), "url": url}
        if alt := (img.get("alt") or "").strip():
            entry["alt"] = alt
        if parts.hostname != LMS_DOMAIN or "/pluginfile.php/" not in parts.path:
            entry["external"] = True
        found.setdefault(url, entry)
    return list(found.values())


def content(name, text, node, format):
    result = {} if format == "html" else {name: text}
    if format != "parsed":
        block = BeautifulSoup(str(node) if node else "", "html.parser")
        for child in block.select(
            "script, style, input, textarea, select, button, object, iframe, embed"
        ):
            child.decompose()
        for tag in block.find_all(True):
            for key in list(tag.attrs):
                if key.startswith(("on", "data-")) or key in {"nonce", "srcdoc"}:
                    del tag[key]
        result[name.removesuffix("_text") + "_html"] = redact_html_secrets(str(block))
    return result
