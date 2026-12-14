import base64
import html
import mimetypes
import re
import urllib.parse
from pathlib import Path

from bs4 import BeautifulSoup
from mcp.server.fastmcp.exceptions import ToolError

from ..core import cache, pages
from ..core.client import (
    assert_authenticated_lms_response,
    ensure_quiz_cache_dir,
    extract_filename_from_url,
    normalize_lms_url,
    parse_content_disposition_filename,
    redact_html_secrets,
    safe_resolve_target_path,
)
from ..core.config import LMS_DOMAIN
from ..core.content import (
    _extract_alert_danger_message,
    closed_reason,
    content,
    images,
    is_ui_icon,
    mark_images,
)
from ..core.output import open_output, save_output
from ..core.responses import AccessDenied, SessionExpired
from . import downloads
from .course import _parse_activity_dates_box

REVIEW_TTL = 3 * cache.DAY
INCOMPLETE_REVIEW_TTL = 10 * 60

_CONTENT_TYPE_EXT_MAP = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "image/bmp": ".bmp",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/ogg": ".ogg",
    "audio/wav": ".wav",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "application/pdf": ".pdf",
}


def _clean_rich_text(node):
    """
    Convert Moodle rich HTML into clean readable text:
    - Strips .accesshide / .sr-only / script / style
    - Preserves <pre> blocks (indentation & newlines) verbatim
    - Converts <sup>/<sub> into ^x / ^{expr} and _x / _{expr}
    - Preserves <br> and block-level line breaks while collapsing source HTML soft wraps
    """
    if node is None:
        return ""
    clone = BeautifulSoup(str(node), "html.parser")
    for hidden in clone.select(".accesshide, .sr-only, script, style"):
        hidden.decompose()

    mark_images(clone)

    pre_blocks = []
    for pre in clone.find_all("pre"):
        idx = len(pre_blocks)
        raw_pre = pre.get_text()
        raw_pre = raw_pre.strip("\r\n")
        pre_blocks.append(raw_pre)
        pre.replace_with(f"\x00BLK\x00\x00PRE_{idx}\x00\x00BLK\x00")

    for tag in reversed(clone.find_all(["sup", "sub"])):
        inner = re.sub(r"\s+", " ", tag.get_text("", strip=True)).strip()
        if inner:
            op = "^" if tag.name == "sup" else "_"
            if len(inner) == 1 and inner.isalnum():
                repl = f"{op}{inner}"
            else:
                repl = f"{op}{{{inner}}}"
            tag.replace_with(repl)
        else:
            tag.decompose()

    for br in clone.find_all("br"):
        br.replace_with("\x00BR\x00")

    block_tags = (
        "p",
        "div",
        "li",
        "tr",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "blockquote",
        "ul",
        "ol",
        "table",
    )
    for blk in clone.find_all(block_tags):
        blk.insert_before("\x00BLK\x00")
        blk.append("\x00BLK\x00")

    raw_text = clone.get_text("")
    raw_text = re.sub(r"[\r\n\t \xa0]+", " ", raw_text)
    raw_text = raw_text.replace("\x00BR\x00", "\n")
    raw_text = re.sub(r"(?:\s*\x00BLK\x00\s*)+", "\n", raw_text)

    lines = [ln.strip() for ln in raw_text.split("\n")]
    joined = "\n".join(lines)
    joined = re.sub(r"\n{3,}", "\n\n", joined).strip()

    for idx, pre_txt in enumerate(pre_blocks):
        joined = joined.replace(f"\x00PRE_{idx}\x00", pre_txt)

    return joined


def _question_text(node, slot_prefix):
    """Question text with each answer blank shown in place as its input short_name, e.g. [p1]."""
    if node is None:
        return ""
    clone = BeautifulSoup(str(node), "html.parser")
    for el in clone.find_all(["select", "textarea", "input", "button"]):
        name = el.get("name") or ""
        kind = (el.get("type") or "text").lower()
        if (
            el.name != "button"
            and slot_prefix
            and name.startswith(slot_prefix)
            and (el.name != "input" or kind in ("text", "number"))
        ):
            el.replace_with(f" [{name.removeprefix(slot_prefix)}] ")
        else:
            el.decompose()
    return _clean_rich_text(clone)


def _format_seconds_hms(seconds):
    if seconds is None:
        return None
    sec = max(int(seconds), 0)
    h = sec // 3600
    m = (sec % 3600) // 60
    s = sec % 60
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _extract_timer_seconds(html_text):
    if not html_text:
        return None
    for pat in (
        r"M\.mod_quiz\.timer\.init\s*\(\s*[^,]+,\s*(\d+)",
        r"M\.mod_quiz\.timer\.init[^;\n]*?\[\s*(\d+)\s*,",
    ):
        m = re.search(pat, html_text)
        if m:
            return int(m.group(1))
    return None


def _infer_extension_from_content_type(content_type):
    if not content_type:
        return ".bin"
    mime = content_type.split(";", 1)[0].strip().lower()
    if mime in _CONTENT_TYPE_EXT_MAP:
        return _CONTENT_TYPE_EXT_MAP[mime]
    guessed = mimetypes.guess_extension(mime)
    return guessed or ".bin"


def _resolve_target_media_dir(cmid, attempt_id, media_dir=None, cache_root=None):
    if media_dir is not None:
        p = Path(media_dir).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p
    return ensure_quiz_cache_dir(cmid, attempt_id, cache_root=cache_root)


def _resolve_target_dump_dir(cmid, attempt_id, dump_html_dir=None, cache_root=None):
    if dump_html_dir is not None:
        p = Path(dump_html_dir).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p
    return ensure_quiz_cache_dir(cmid, attempt_id, cache_root=cache_root)


def _download_media_url(
    client,
    norm_url,
    cache_dir_path,
    used_paths,
    file_prefix="",
    fallback_stem="media",
):
    """Download an authenticated LMS media URL into cache_dir_path, rejecting text/html."""
    with downloads.open_file(client, {"url": norm_url}, None) as r:
        ctype = ((r.headers or {}).get("Content-Type") or "").lower()
        cd = (r.headers or {}).get("Content-Disposition")
        raw_name = (
            parse_content_disposition_filename(cd)
            or extract_filename_from_url(getattr(r, "url", None) or norm_url)
            or fallback_stem
        )
        if not Path(raw_name).suffix:
            raw_name = f"{raw_name}{_infer_extension_from_content_type(ctype)}"

        clean_base = Path(str(raw_name).replace("\\", "/")).name or fallback_stem
        deterministic_name = f"{file_prefix}_{clean_base}" if file_prefix else clean_base

        target_path = safe_resolve_target_path(
            cache_dir_path,
            deterministic_name,
            used_paths=used_paths,
            overwrite_existing=True,
        )
        with open_output(target_path) as fh:
            for chunk in r.iter_content(chunk_size=65536):
                if chunk:
                    fh.write(chunk)
        return str(target_path)


def _extract_media_from_node(
    node,
    client,
    cmid,
    attempt_id,
    base_url,
    q_tag="0",
    download_media=True,
    media_dir=None,
    cache_root=None,
    url_cache=None,
    used_paths=None,
):
    if node is None:
        return []

    effective_base = base_url or f"https://{LMS_DOMAIN}/mod/quiz/attempt.php"
    if url_cache is None:
        url_cache = {}
    if used_paths is None:
        used_paths = set()

    raw_sources = []
    for img in node.find_all("img"):
        if is_ui_icon(img):
            continue
        src = html.unescape(img.get("src") or "").strip()
        if src:
            raw_sources.append(src)

    for media_el in node.select("audio[src], video[src], audio source[src], video source[src]"):
        src = html.unescape(media_el.get("src") or "").strip()
        if src:
            raw_sources.append(src)

    results = []
    seen_in_node = set()

    for idx, src in enumerate(raw_sources, start=1):
        if src in seen_in_node:
            continue
        seen_in_node.add(src)

        # 1. Inline data:image/<ext>;base64,...
        m_data = re.match(
            r"^data:image/([a-zA-Z0-9.+-]+);base64,(.+)$", src, flags=re.IGNORECASE | re.DOTALL
        )
        if m_data:
            if not download_media:
                results.append({"url": src, "local_path": None})
                continue
            if src in url_cache:
                results.append({"url": src, "local_path": url_cache[src]})
                continue
            subtype = m_data.group(1).lower()
            b64_payload = re.sub(r"\s+", "", m_data.group(2))
            ext = _CONTENT_TYPE_EXT_MAP.get(
                f"image/{subtype}", f".{subtype}" if subtype.isalnum() else ".bin"
            )
            try:
                raw_bytes = base64.b64decode(b64_payload, validate=False)
                attempt_dir = _resolve_target_media_dir(
                    cmid, attempt_id, media_dir=media_dir, cache_root=cache_root
                )
                target = safe_resolve_target_path(
                    attempt_dir,
                    f"q{q_tag}_{idx}_inline{ext}",
                    used_paths=used_paths,
                    overwrite_existing=True,
                )
                save_output(target, raw_bytes)
                local_str = str(target)
            except (OSError, ValueError):
                local_str = None
            url_cache[src] = local_str
            results.append({"url": src, "local_path": local_str})
            continue

        # 2. HTTP/HTTPS or relative URL
        joined = urllib.parse.urljoin(effective_base, src)
        parsed = urllib.parse.urlparse(joined)
        if parsed.scheme not in ("http", "https"):
            continue

        if (parsed.hostname or "").lower() == LMS_DOMAIN.lower():
            norm_u = normalize_lms_url(joined, base_url=effective_base)
            if not download_media:
                results.append({"url": norm_u, "local_path": None})
                continue
            if norm_u in url_cache:
                results.append({"url": norm_u, "local_path": url_cache[norm_u]})
                continue
            attempt_dir = _resolve_target_media_dir(
                cmid, attempt_id, media_dir=media_dir, cache_root=cache_root
            )
            try:
                local_str = _download_media_url(
                    client,
                    norm_u,
                    attempt_dir,
                    used_paths=used_paths,
                    file_prefix=f"q{q_tag}_{idx}",
                    fallback_stem="media",
                )
            except (SessionExpired, AccessDenied):
                raise
            except (ValueError, OSError, RuntimeError):
                local_str = None
            url_cache[norm_u] = local_str
            results.append({"url": norm_u, "local_path": local_str})
        else:
            # External image host: never send MoodleSession off-domain
            results.append({"url": joined, "local_path": None})

    return results


def parse_attempt_summary_html(html_text, base_url=None):
    """Parse /mod/quiz/summary.php HTML into slot statuses, counts, timer, due_by, and finish form."""
    effective_base = base_url or f"https://{LMS_DOMAIN}/mod/quiz/summary.php"
    soup = BeautifulSoup(html_text or "", "html.parser")
    main_region = soup.find("section", id="region-main") or soup.find("div", role="main") or soup

    table = main_region.select_one("table.quizsummaryofattempt")
    slots = []
    total_questions = 0
    answered_count = 0
    unanswered_count = 0

    if table is not None:
        rows = table.select("tbody tr") or table.find_all("tr")
        for tr in rows:
            if tr.find("th") and not tr.find("td"):
                continue
            classes = set(tr.get("class") or [])
            if "quizsummaryheading" in classes:
                continue
            tds = tr.find_all("td")
            if len(tds) < 2:
                continue

            q_cell = tds[0]
            status_cell = tds[1]

            # Extract link to attempt page if present
            page_num = None
            slot_url = None
            a_tag = q_cell.find("a", href=True)
            if a_tag:
                raw_href = html.unescape(a_tag["href"]).strip()
                try:
                    slot_url = normalize_lms_url(raw_href, base_url=effective_base)
                    if "attempt.php" in slot_url:
                        m_pg = re.search(r"[?&]page=(\d+)", slot_url)
                        page_num = int(m_pg.group(1)) if m_pg else 0
                except ValueError:
                    slot_url = None

            flagged = bool(
                q_cell.find("img", class_=re.compile(r"flag", re.IGNORECASE))
                or "flagged" in " ".join(tr.get("class") or []).lower()
            )

            # Extract visible question number (strip accesshide like "Flagged")
            q_clone = BeautifulSoup(str(q_cell), "html.parser")
            for hid in q_clone.select(".accesshide, .sr-only"):
                hid.decompose()
            q_raw = q_clone.get_text(" ", strip=True)

            m_qno = re.match(r"^(\d+)\b", q_raw)
            if m_qno:
                is_question = True
                q_number = int(m_qno.group(1))
            else:
                is_question = False
                q_number = None

            status_text = _clean_rich_text(status_cell)
            st_low = status_text.lower().strip()

            is_incomplete_or_unanswered = bool(
                re.search(
                    r"not yet answered|not answered|belum dijawab|incomplete|tidak lengkap|invalid|tidak valid",
                    st_low,
                )
                or st_low in ("", "-")
            )
            is_answered = is_question and (not is_incomplete_or_unanswered)

            if is_question:
                total_questions += 1
                if is_answered:
                    answered_count += 1
                else:
                    unanswered_count += 1

            slots.append(
                {
                    "number": q_number,
                    "label": q_raw or "Information",
                    "is_question": is_question,
                    "status": status_text,
                    "is_answered": is_answered,
                    "flagged": flagged,
                    "page": page_num,
                    "url": slot_url,
                }
            )

    timer_sec = _extract_timer_seconds(html_text)
    timer_el = soup.find(id="quiz-time-left")
    timer_dom_str = timer_el.get_text(strip=True) if timer_el else ""
    timer_str = timer_dom_str or _format_seconds_hms(timer_sec)

    due_by = None
    region_text = _clean_rich_text(main_region)
    m_due = re.search(r"must be submitted by\s+([^\.\n]+)", region_text, flags=re.IGNORECASE)
    if m_due:
        due_by = m_due.group(1).strip()

    return {
        "total_questions": total_questions,
        "answered_count": answered_count,
        "unanswered_count": unanswered_count,
        "time_remaining_seconds": timer_sec,
        "time_remaining_str": timer_str,
        "due_by": due_by,
        "slots": slots,
    }


def _parse_quiz_view_html(html_text, cmid, base_url=None, format="parsed"):
    effective_base = base_url or f"https://{LMS_DOMAIN}/mod/quiz/view.php?id={int(cmid)}"
    soup = BeautifulSoup(html_text or "", "html.parser")
    main_region = soup.find("section", id="region-main") or soup.find("div", role="main") or soup

    # Breadcrumb metadata
    course_id = None
    course_code = ""
    course_name = ""
    section_id = None
    section_name = ""

    for a in soup.select("ol.breadcrumb a[href], nav[aria-label*='breadcrumb' i] a[href]"):
        href = html.unescape(a.get("href", ""))
        if "course/view.php" in href and course_id is None:
            m_cid = re.search(r"[?&]id=(\d+)", href)
            if m_cid:
                course_id = int(m_cid.group(1))
            course_code = _clean_rich_text(a)
            course_name = (a.get("title") or "").strip() or course_code
        elif "course/section.php" in href and section_id is None:
            m_sid = re.search(r"[?&]id=(\d+)", href)
            if m_sid:
                section_id = int(m_sid.group(1))
            section_name = _clean_rich_text(a)

    if course_id is None:
        back_inp = main_region.select_one(
            '.continuebutton form[action*="course/view.php"] input[name="id"]'
        )
        if back_inp and (back_inp.get("value") or "").isdigit():
            course_id = int(back_inp["value"])

    # Quiz title
    title = ""
    act_info = main_region.select_one(".activity-information[data-activityname]")
    if act_info and (act_info.get("data-activityname") or "").strip():
        title = html.unescape(act_info["data-activityname"]).strip()
    if not title and not soup.select_one("ol.breadcrumb") and soup.title:
        # Safe Exam Browser pages have no breadcrumb and their heading names the course.
        # Their tab title is "COURSE: Quiz name | LMS".
        _, _, tab_title = _clean_rich_text(soup.title).rpartition(" | ")[0].partition(": ")
        title = tab_title.strip()
    if not title:
        h1 = soup.select_one(".page-header-headings h1")
        if h1:
            title = _clean_rich_text(h1)
    if not title:
        bcs = soup.select("ol.breadcrumb li.breadcrumb-item")
        if bcs:
            title = _clean_rich_text(bcs[-1])
    if not title:
        title = f"Quiz {cmid}"

    dates = _parse_activity_dates_box(main_region)

    intro_div = main_region.find("div", id="intro") or main_region.find(
        "div", class_="activity-description"
    )
    description = _clean_rich_text(intro_div) if intro_div else ""

    # .quizinfo rules
    rules = []
    attempts_allowed = None
    time_limit = None
    grading_method = None
    quizinfo_div = main_region.select_one(".quizinfo")
    if quizinfo_div:
        p_tags = quizinfo_div.find_all("p")
        raw_rules = (
            [_clean_rich_text(p) for p in p_tags]
            if p_tags
            else _clean_rich_text(quizinfo_div).splitlines()
        )
        for r_line in raw_rules:
            if not r_line:
                continue
            rules.append(r_line)
            m_att = re.search(r"Attempts allowed:\s*(.+)$", r_line, flags=re.IGNORECASE)
            if m_att:
                val = m_att.group(1).strip()
                attempts_allowed = int(val) if val.isdigit() else val
            m_tl = re.search(r"Time limit:\s*(.+)$", r_line, flags=re.IGNORECASE)
            if m_tl:
                time_limit = m_tl.group(1).strip()
            m_gm = re.search(r"Grading method:\s*(.+)$", r_line, flags=re.IGNORECASE)
            if m_gm:
                grading_method = m_gm.group(1).strip()

    # SEB & password checks
    region_text = _clean_rich_text(main_region)
    requires_seb = bool(
        "quizaccess_seb" in (html_text or "")
        or re.search(r"Safe Exam Browser", region_text, flags=re.IGNORECASE)
        or main_region.find("a", href=re.compile(r"(\.seb(?:$|\?)|^seb://)", re.IGNORECASE))
    )

    preflight_form = main_region.find("form", id="mod_quiz_preflight_form")
    has_password_input = bool(
        preflight_form and preflight_form.find("input", attrs={"name": "quizpassword"})
    )
    requires_password = bool(
        has_password_input
        or re.search(
            r"need to know the quiz password|quiz password", region_text, flags=re.IGNORECASE
        )
    )
    has_honesty_check = bool(
        preflight_form and preflight_form.find("input", attrs={"name": "honestycheck"})
    )

    # Feedback / Final grade
    fb_div = main_region.find("div", id="feedback")
    final_grade = _clean_rich_text(fb_div) if fb_div else None

    # Start / Continue button & form
    start_div = main_region.select_one(".quizstartbuttondiv")
    start_form = start_div.find("form") if start_div else None
    start_btn = start_div.select_one("button, input[type='submit']") if start_div else None
    start_button_text = None
    if start_btn is not None:
        start_button_text = (
            _clean_rich_text(start_btn)
            if start_btn.name == "button"
            else (start_btn.get("value") or "").strip()
        )

    quizattempt_msg = None
    qa_box = main_region.select_one(".quizattempt")
    if qa_box:
        qa_p = qa_box.find("p")
        if qa_p:
            quizattempt_msg = _clean_rich_text(qa_p)

    # Parse attempts: 1) Edwiser RemUI .card table.quizreviewsummary
    attempts = []
    for card in main_region.select(".card"):
        tbl = card.select_one("table.quizreviewsummary")
        if tbl is None:
            continue
        card_title_el = card.select_one(".card-title, .card-header h4, .card-header, caption")
        card_title = _clean_rich_text(card_title_el) if card_title_el else ""
        m_num = re.search(r"Attempt\s+(\d+)", card_title, flags=re.IGNORECASE)
        att_num = int(m_num.group(1)) if m_num else (len(attempts) + 1)

        row_map = {}
        for tr in tbl.find_all("tr"):
            th = tr.find("th")
            td = tr.find("td")
            if th and td:
                row_map[_clean_rich_text(th).lower()] = _clean_rich_text(td)

        att_id = None
        review_url = None
        continue_url = None
        for a in card.find_all("a", href=True):
            href = html.unescape(a["href"]).strip()
            m_aid = re.search(r"[?&]attempt=(\d+)", href)
            if m_aid and att_id is None:
                att_id = int(m_aid.group(1))
            try:
                norm_h = normalize_lms_url(href, base_url=effective_base)
            except ValueError:
                norm_h = None
            if norm_h:
                if "/mod/quiz/review.php" in norm_h:
                    review_url = norm_h
                elif "/mod/quiz/attempt.php" in norm_h or "/mod/quiz/summary.php" in norm_h:
                    continue_url = norm_h

        norev_el = card.select_one(".noreviewmessage")
        norev_msg = _clean_rich_text(norev_el) if norev_el else None
        if review_url:
            review_permitted = True
        elif norev_el is not None:
            review_permitted = False
        else:
            review_permitted = None

        attempts.append(
            {
                "attempt_number": att_num,
                "attempt_id": att_id,
                "status": row_map.get("status", "Unknown"),
                "started": row_map.get("started"),
                "completed": row_map.get("completed"),
                "duration": row_map.get("duration"),
                "marks": row_map.get("marks"),
                "grade": row_map.get("grade"),
                "review_url": review_url,
                "continue_url": continue_url,
                "review_permitted": review_permitted,
                "noreview_reason": norev_msg,
            }
        )

    # 2) Classic Moodle table.quizattemptsummary fallback
    classic_tbl = main_region.select_one("table.quizattemptsummary")
    if classic_tbl is not None and not attempts:
        headers = [_clean_rich_text(th).lower() for th in classic_tbl.select("thead th")]
        body_rows = classic_tbl.select("tbody tr")
        for tr in body_rows:
            tds = tr.find_all("td")
            if not tds:
                continue
            col_map = {}
            for idx, td in enumerate(tds):
                h_name = headers[idx] if idx < len(headers) else f"col_{idx}"
                col_map[h_name] = td

            att_num = len(attempts) + 1
            for k, td in col_map.items():
                if "attempt" in k:
                    txt = _clean_rich_text(td)
                    if txt.isdigit():
                        att_num = int(txt)
                    break

            state_td = next(
                (td for k, td in col_map.items() if "state" in k or "status" in k), tds[0]
            )
            state_lines = [
                ln.strip() for ln in _clean_rich_text(state_td).splitlines() if ln.strip()
            ]
            status_val = state_lines[0] if state_lines else "Unknown"
            completed_val = None
            for sl in state_lines[1:]:
                m_sub = re.sub(r"^Submitted\s*", "", sl, flags=re.IGNORECASE).strip()
                if m_sub:
                    completed_val = m_sub

            marks_val = None
            grade_val = None
            for k, td in col_map.items():
                if "mark" in k:
                    marks_val = _clean_rich_text(td) or None
                elif "grade" in k:
                    grade_val = _clean_rich_text(td) or None

            att_id = None
            review_url = None
            continue_url = None
            for a in tr.find_all("a", href=True):
                href = html.unescape(a["href"]).strip()
                m_aid = re.search(r"[?&]attempt=(\d+)", href)
                if m_aid and att_id is None:
                    att_id = int(m_aid.group(1))
                try:
                    norm_h = normalize_lms_url(href, base_url=effective_base)
                except ValueError:
                    norm_h = None
                if norm_h:
                    if "/mod/quiz/review.php" in norm_h:
                        review_url = norm_h
                    elif "/mod/quiz/attempt.php" in norm_h or "/mod/quiz/summary.php" in norm_h:
                        continue_url = norm_h

            norev_el = tr.select_one(".noreviewmessage")
            norev_msg = _clean_rich_text(norev_el) if norev_el else None
            review_permitted = True if review_url else (False if norev_el is not None else None)

            attempts.append(
                {
                    "attempt_number": att_num,
                    "attempt_id": att_id,
                    "status": status_val,
                    "started": None,
                    "completed": completed_val,
                    "duration": None,
                    "marks": marks_val,
                    "grade": grade_val,
                    "review_url": review_url,
                    "continue_url": continue_url,
                    "review_permitted": review_permitted,
                    "noreview_reason": norev_msg,
                }
            )

    # Determine in-progress attempt state strictly from DOM (zero POSTs)
    in_progress_attempt_id = None
    has_in_progress_attempt = False

    for att in attempts:
        st_low = (att.get("status") or "").lower()
        if re.search(r"\b(in progress|sedang dikerjakan|overdue)\b", st_low):
            has_in_progress_attempt = True
            if att.get("attempt_id") is not None:
                in_progress_attempt_id = att["attempt_id"]

    if start_button_text and re.search(
        r"\b(continue|lanjutkan)\b", start_button_text, flags=re.IGNORECASE
    ):
        has_in_progress_attempt = True

    if in_progress_attempt_id is None:
        for a in main_region.find_all("a", href=True):
            href = html.unescape(a["href"])
            m_open = re.search(
                r"/mod/quiz/(?:attempt|summary)\.php\?[^\"'#]*?\battempt=(\d+)", href
            )
            if m_open:
                in_progress_attempt_id = int(m_open.group(1))
                has_in_progress_attempt = True
                break

    if in_progress_attempt_id is None and start_form is not None:
        att_inp = start_form.find("input", attrs={"name": "attempt"})
        if att_inp and (att_inp.get("value") or "").isdigit():
            in_progress_attempt_id = int(att_inp["value"])
            has_in_progress_attempt = True

    parsed_info = {
        "cmid": int(cmid),
        "title": title,
        "url": f"https://{LMS_DOMAIN}/mod/quiz/view.php?id={int(cmid)}",
        "course_id": course_id,
        "course_code": course_code,
        "course_name": course_name,
        "section_id": section_id,
        "section_name": section_name,
        "dates": dates,
        **content("description", description, intro_div, format),
        "images": images(intro_div, base_url or f"https://{LMS_DOMAIN}/mod/quiz/view.php"),
        "rules": rules,
        "attempts_allowed": attempts_allowed,
        "time_limit": time_limit,
        "grading_method": grading_method,
        "requires_seb": requires_seb,
        "requires_password": requires_password,
        "has_honesty_check": has_honesty_check,
        "start_button_text": start_button_text,
        "can_start": bool(start_form is not None and not requires_seb),
        "availability_message": quizattempt_msg,
        "final_grade": final_grade,
        "attempts": attempts,
        "has_in_progress_attempt": has_in_progress_attempt,
        "in_progress_attempt_id": in_progress_attempt_id,
        "active_attempt_summary": None,
    }
    return parsed_info


def _fetch_and_parse_quiz_view(client, cmid, format="parsed"):
    cid = int(cmid)
    r = client.get(f"/mod/quiz/view.php?id={cid}")
    assert_authenticated_lms_response(r)

    soup = BeautifulSoup(r.text or "", "html.parser")
    res_url = getattr(r, "url", "") or ""
    if "/course/view.php" in res_url:
        alert_msg = closed_reason(soup, cid) or "Activity is currently hidden or unavailable."
        raise ToolError(f"Quiz {cid} unavailable: {alert_msg}")

    if r.status_code != 200:
        raise RuntimeError(f"Failed to fetch quiz {cid} (HTTP {r.status_code})")

    # Check if alert-danger rendered without quiz page structure
    if not soup.select_one(
        ".quizinfo, .quizattempt, .quizstartbuttondiv, table.quizreviewsummary, table.quizattemptsummary"
    ):
        alert_msg = _extract_alert_danger_message(soup)
        if alert_msg:
            raise ToolError(f"Quiz {cid} unavailable: {alert_msg}")

    return _parse_quiz_view_html(
        r.text,
        cid,
        format=format,
        base_url=res_url or f"https://{LMS_DOMAIN}/mod/quiz/view.php?id={cid}",
    )


def get_quiz_info(client, cmid, attempt_id=None, format="parsed"):
    """
    Fetch quiz metadata, rules, attempts, SEB/password flags, and optional active attempt summary.
    Strictly 100% GET-only — never performs any HTTP POST.
    """
    info = _fetch_and_parse_quiz_view(client, cmid, format=format)
    target_aid = int(attempt_id) if attempt_id is not None else info.get("in_progress_attempt_id")

    if target_aid is not None:
        r_sum = client.get(f"/mod/quiz/summary.php?attempt={target_aid}&cmid={int(cmid)}")
        assert_authenticated_lms_response(r_sum)
        if r_sum.status_code == 200 and "quizsummaryofattempt" in (r_sum.text or ""):
            summary = parse_attempt_summary_html(
                r_sum.text,
                base_url=getattr(r_sum, "url", None)
                or f"https://{LMS_DOMAIN}/mod/quiz/summary.php",
            )
            summary["attempt_id"] = target_aid
            info["active_attempt_summary"] = summary

    return info


def _find_label_for_input(inp, container, soup):
    aria_id = (inp.get("aria-labelledby") or "").strip()
    if aria_id:
        lbl_nodes = [soup.find(id=aid) for aid in aria_id.split() if aid]
        lbl_nodes = [n for n in lbl_nodes if n is not None]
        if lbl_nodes:
            return lbl_nodes[0]
    inp_id = inp.get("id")
    if inp_id:
        lbl = container.find("label", attrs={"for": inp_id}) or soup.find(
            "label", attrs={"for": inp_id}
        )
        if lbl is not None:
            return lbl
    parent_lbl = inp.find_parent("label")
    if parent_lbl is not None:
        return parent_lbl
    sib = inp.find_next_sibling(attrs={"data-region": "answer-label"})
    return sib


def _extract_choice_correctness(wrapper):
    if wrapper is None:
        return None
    classes = {c.lower() for c in (wrapper.get("class") or [])}
    if "correct" in classes:
        return "correct"
    if "partiallycorrect" in classes:
        return "partiallycorrect"
    if "incorrect" in classes or "notanswered" in classes:
        return "incorrect" if "incorrect" in classes else None
    icon = wrapper.select_one("i[title], img[title]")
    if icon:
        t = (icon.get("title") or "").strip().lower()
        if t in ("correct", "incorrect", "partially correct"):
            return t.replace(" ", "")
    return None


def _collect_inputs_inventory(formulation, soup, slot_prefix):
    """Build Layer 2 inputs inventory inside div.formulation."""
    if formulation is None:
        return []

    checkbox_names = {
        el.get("name")
        for el in formulation.find_all("input")
        if (el.get("type") or "").lower() == "checkbox" and el.get("name")
    }

    inventory = []
    for el in formulation.find_all(["input", "textarea", "select"]):
        name = el.get("name")
        if not name:
            continue
        if (
            name.endswith(("_:sequencecheck", "_-submit"))
            or ":flagged" in name
            or "questionflagpostdata" in (el.get("class") or [])
        ):
            continue

        disabled = el.has_attr("disabled")
        short_name = (
            name[len(slot_prefix) :] if slot_prefix and name.startswith(slot_prefix) else name
        )
        lbl_node = _find_label_for_input(el, formulation, soup)
        lbl_text = _clean_rich_text(lbl_node) if lbl_node is not None else None

        if el.name == "input":
            itype = (el.get("type") or "text").lower()
            if itype in ("submit", "button", "reset", "image"):
                continue
            if itype == "hidden" and name in checkbox_names and el.get("value") == "0":
                continue
            item = {
                "tag": "input",
                "type": itype,
                "name": name,
                "short_name": short_name,
                "value": el.get("value", ""),
                "disabled": disabled,
            }
            if itype in ("radio", "checkbox"):
                item["checked"] = el.has_attr("checked")
            if lbl_text:
                item["label"] = lbl_text
            inventory.append(item)

        elif el.name == "textarea":
            item = {
                "tag": "textarea",
                "type": "textarea",
                "name": name,
                "short_name": short_name,
                "value": el.text,
                "disabled": disabled,
            }
            if lbl_text:
                item["label"] = lbl_text
            inventory.append(item)

        elif el.name == "select":
            is_multi = el.has_attr("multiple")
            options = []
            for opt in el.find_all("option"):
                options.append(
                    {
                        "value": opt.get("value", opt.text),
                        "text": _clean_rich_text(opt),
                        "selected": opt.has_attr("selected"),
                    }
                )
            item = {
                "tag": "select",
                "type": "select-multiple" if is_multi else "select-one",
                "name": name,
                "short_name": short_name,
                "options": options,
                "disabled": disabled,
            }
            if lbl_text:
                item["label"] = lbl_text
            inventory.append(item)

    return inventory


def _write_redacted_question_dump(
    que_div,
    page_soup,
    cmid,
    attempt_id,
    q_number,
    slot,
    dump_html_dir=None,
    cache_root=None,
):
    attempt_dir = _resolve_target_dump_dir(
        cmid, attempt_id, dump_html_dir=dump_html_dir, cache_root=cache_root
    )
    q_id_attr = que_div.get("id") or ""
    quba_slot_tok = ""
    m_qs = re.match(r"^question-(\d+)-(\d+)$", q_id_attr)
    if m_qs:
        quba_slot_tok = f"q{m_qs.group(1)}:{m_qs.group(2)}"

    matching_scripts = []
    for sc in page_soup.find_all("script"):
        sc_str = str(sc)
        if (
            (q_id_attr and q_id_attr in sc_str)
            or (quba_slot_tok and quba_slot_tok in sc_str)
            or "qtype_" in sc_str
            or "M.qtype" in sc_str
        ):
            matching_scripts.append(sc_str)

    raw_doc = str(que_div)
    if matching_scripts:
        raw_doc = raw_doc + "\n<!-- Matching Page Scripts -->\n" + "\n".join(matching_scripts)

    scrubbed = redact_html_secrets(raw_doc)
    q_lbl = str(q_number) if q_number is not None else f"slot{slot}"
    fname = f"q{q_lbl}_slot{slot if slot is not None else 0}.html"
    target = safe_resolve_target_path(attempt_dir, fname, overwrite_existing=True)
    save_output(target, scrubbed)
    return str(target)


def _write_redacted_page_dump(
    raw_html, cmid, attempt_id, page_num, dump_html_dir=None, cache_root=None
):
    dump_dir = _resolve_target_dump_dir(
        cmid, attempt_id, dump_html_dir=dump_html_dir, cache_root=cache_root
    )
    target = safe_resolve_target_path(
        dump_dir, f"page_{int(page_num)}.html", overwrite_existing=True
    )
    save_output(target, redact_html_secrets(raw_html))
    return str(target)


def _parse_single_question_div(
    que_div,
    page_soup,
    client,
    cmid,
    attempt_id,
    page_num,
    base_url,
    force_raw=False,
    download_media=True,
    media_dir=None,
    dump_html_dir=None,
    cache_root=None,
    url_cache=None,
    used_paths=None,
):
    qtype_classes = list(que_div.get("class") or [])
    known_states_behaviours = {
        "que",
        "deferredfeedback",
        "interactive",
        "adaptive",
        "adaptivenopenalty",
        "immediatefeedback",
        "deferredcbm",
        "immediatecbm",
        "interactivecountback",
        "manualgraded",
        "informationitem",
        "notyetanswered",
        "answersaved",
        "complete",
        "todo",
        "invalidanswer",
        "correct",
        "incorrect",
        "partiallycorrect",
        "notanswered",
        "requiresgrading",
    }
    qtype = "unknown"
    for cls in qtype_classes:
        if cls not in known_states_behaviours:
            qtype = cls
            break

    # Extract qubaid & slot
    qubaid = None
    slot = None
    sequencecheck = None
    seq_inp = que_div.find("input", attrs={"name": re.compile(r"^q\d+:\d+_:sequencecheck$")})
    if seq_inp:
        m_seq = re.match(r"^q(\d+):(\d+)_:sequencecheck$", seq_inp["name"])
        if m_seq:
            qubaid = int(m_seq.group(1))
            slot = int(m_seq.group(2))
        sequencecheck = seq_inp.get("value")

    if slot is None:
        m_id = re.match(r"^question-(\d+)-(\d+)$", que_div.get("id") or "")
        if m_id:
            qubaid = int(m_id.group(1))
            slot = int(m_id.group(2))

    if slot is None:
        any_named = que_div.find(
            ["input", "textarea", "select"], attrs={"name": re.compile(r"^q(\d+):(\d+)_")}
        )
        if any_named:
            m_any = re.match(r"^q(\d+):(\d+)_", any_named["name"])
            if m_any:
                qubaid = int(m_any.group(1))
                slot = int(m_any.group(2))

    slot_prefix = f"q{qubaid}:{slot}_" if (qubaid is not None and slot is not None) else ""

    # Info block (.qno, .state, .grade)
    info_div = que_div.select_one(".info")
    q_number = None
    if info_div:
        qno_el = info_div.select_one(".qno")
        if qno_el:
            qno_txt = qno_el.get_text(strip=True)
            if qno_txt.isdigit():
                q_number = int(qno_txt)
            elif qno_txt and qno_txt.lower() != "i":
                q_number = qno_txt

    state_el = info_div.select_one(".state") if info_div else None
    grade_el = info_div.select_one(".grade") if info_div else None
    state_txt = _clean_rich_text(state_el) if state_el else None
    marks_txt = _clean_rich_text(grade_el) if grade_el else None

    flag_cb = que_div.find("input", attrs={"type": "checkbox", "name": re.compile(r":flagged$")})
    flagged = bool(flag_cb and flag_cb.has_attr("checked"))

    formulation = que_div.select_one(".formulation")
    qtext_div = formulation.select_one(".qtext") if formulation else None
    prompt_text = _question_text(qtext_div if qtext_div is not None else formulation, slot_prefix)

    q_tag = str(q_number) if q_number is not None else f"slot{slot or 0}"

    # Determine if Layer 1 (verified multichoice or truefalse, and not force_raw)
    can_use_layer1 = (
        (not force_raw) and qtype in ("multichoice", "truefalse") and formulation is not None
    )
    choices = []
    multiple = False
    current_answer = None
    has_clear_choice = False

    if can_use_layer1:
        ans_container = formulation.select_one(".answer") or formulation
        choice_inputs = [
            inp
            for inp in ans_container.find_all("input")
            if (inp.get("type") or "").lower() in ("radio", "checkbox")
            and (inp.get("name") or "")
            and ":flagged" not in (inp.get("name") or "")
        ]
        if not choice_inputs:
            can_use_layer1 = False
        elif qtype == "multichoice":
            checkbox_inputs = [
                i for i in choice_inputs if (i.get("type") or "").lower() == "checkbox"
            ]
            radio_inputs = [i for i in choice_inputs if (i.get("type") or "").lower() == "radio"]

            if checkbox_inputs:
                multiple = True
                selected_letters = []
                for idx, inp in enumerate(checkbox_inputs):
                    wrapper = inp.find_parent(class_=re.compile(r"\br[01]\b")) or inp.parent
                    lbl_node = _find_label_for_input(inp, wrapper or ans_container, page_soup)
                    letter = chr(ord("a") + idx)
                    lbl_for_text = None
                    if lbl_node is not None:
                        lbl_clone = BeautifulSoup(str(lbl_node), "html.parser")
                        ans_num_el = lbl_clone.select_one(".answernumber")
                        if ans_num_el:
                            raw_let = ans_num_el.get_text(strip=True).rstrip(".").strip()
                            if raw_let:
                                letter = raw_let
                            ans_num_el.decompose()
                        lbl_for_text = lbl_clone
                    c_text = _clean_rich_text(lbl_for_text) if lbl_for_text is not None else ""
                    c_media = _extract_media_from_node(
                        lbl_node,
                        client,
                        cmid,
                        attempt_id,
                        base_url,
                        q_tag=f"{q_tag}_{letter}",
                        download_media=download_media,
                        media_dir=media_dir,
                        cache_root=cache_root,
                        url_cache=url_cache,
                        used_paths=used_paths,
                    )
                    checked = inp.has_attr("checked")
                    if checked:
                        selected_letters.append(letter)
                    fname = inp["name"]
                    short_n = (
                        fname[len(slot_prefix) :]
                        if slot_prefix and fname.startswith(slot_prefix)
                        else fname
                    )
                    c_dict = {
                        "letter": letter,
                        "value": inp.get("value", "1"),
                        "field_name": fname,
                        "short_name": short_n,
                        "text": c_text,
                        "checked": checked,
                        "media": c_media,
                    }
                    corr = _extract_choice_correctness(wrapper)
                    if corr:
                        c_dict["correctness"] = corr
                    choices.append(c_dict)
                current_answer = selected_letters

            elif radio_inputs:
                multiple = False
                real_idx = 0
                for inp in radio_inputs:
                    val = inp.get("value", "")
                    if val == "-1":
                        has_clear_choice = True
                        if inp.has_attr("checked"):
                            current_answer = None
                        continue
                    wrapper = inp.find_parent(class_=re.compile(r"\br[01]\b")) or inp.parent
                    lbl_node = _find_label_for_input(inp, wrapper or ans_container, page_soup)
                    letter = chr(ord("a") + real_idx)
                    real_idx += 1
                    lbl_for_text = None
                    if lbl_node is not None:
                        lbl_clone = BeautifulSoup(str(lbl_node), "html.parser")
                        ans_num_el = lbl_clone.select_one(".answernumber")
                        if ans_num_el:
                            raw_let = ans_num_el.get_text(strip=True).rstrip(".").strip()
                            if raw_let:
                                letter = raw_let
                            ans_num_el.decompose()
                        lbl_for_text = lbl_clone
                    c_text = _clean_rich_text(lbl_for_text) if lbl_for_text is not None else ""
                    c_media = _extract_media_from_node(
                        lbl_node,
                        client,
                        cmid,
                        attempt_id,
                        base_url,
                        q_tag=f"{q_tag}_{letter}",
                        download_media=download_media,
                        media_dir=media_dir,
                        cache_root=cache_root,
                        url_cache=url_cache,
                        used_paths=used_paths,
                    )
                    checked = inp.has_attr("checked")
                    if checked:
                        current_answer = letter
                    c_dict = {
                        "letter": letter,
                        "value": val,
                        "field_name": inp["name"],
                        "text": c_text,
                        "checked": checked,
                        "media": c_media,
                    }
                    corr = _extract_choice_correctness(wrapper)
                    if corr:
                        c_dict["correctness"] = corr
                    choices.append(c_dict)
                if not choices:
                    can_use_layer1 = False
            else:
                can_use_layer1 = False

        elif qtype == "truefalse":
            radio_inputs = [
                i
                for i in choice_inputs
                if (i.get("type") or "").lower() == "radio" and i.get("value") != "-1"
            ]
            if not radio_inputs:
                can_use_layer1 = False
            else:
                for inp in radio_inputs:
                    wrapper = inp.find_parent(class_=re.compile(r"\br[01]\b")) or inp.parent
                    lbl_node = _find_label_for_input(inp, wrapper or ans_container, page_soup)
                    c_text = (
                        _clean_rich_text(lbl_node) if lbl_node is not None else inp.get("value", "")
                    )
                    c_media = _extract_media_from_node(
                        lbl_node,
                        client,
                        cmid,
                        attempt_id,
                        base_url,
                        q_tag=f"{q_tag}_tf",
                        download_media=download_media,
                        media_dir=media_dir,
                        cache_root=cache_root,
                        url_cache=url_cache,
                        used_paths=used_paths,
                    )
                    checked = inp.has_attr("checked")
                    if checked:
                        current_answer = c_text
                    c_dict = {
                        "value": inp.get("value", ""),
                        "field_name": inp["name"],
                        "text": c_text,
                        "checked": checked,
                        "media": c_media,
                    }
                    corr = _extract_choice_correctness(wrapper)
                    if corr:
                        c_dict["correctness"] = corr
                    choices.append(c_dict)

    # Extract question stem media
    if can_use_layer1 and formulation is not None:
        stem_clone = BeautifulSoup(str(formulation), "html.parser")
        for ans_blk in stem_clone.select(".ablock, .answer"):
            ans_blk.decompose()
        q_media = _extract_media_from_node(
            stem_clone,
            client,
            cmid,
            attempt_id,
            base_url,
            q_tag=q_tag,
            download_media=download_media,
            media_dir=media_dir,
            cache_root=cache_root,
            url_cache=url_cache,
            used_paths=used_paths,
        )
    else:
        q_media = _extract_media_from_node(
            formulation,
            client,
            cmid,
            attempt_id,
            base_url,
            q_tag=q_tag,
            download_media=download_media,
            media_dir=media_dir,
            cache_root=cache_root,
            url_cache=url_cache,
            used_paths=used_paths,
        )

    q_obj = {
        "number": q_number,
        "qubaid": qubaid,
        "slot": slot,
        "page": page_num,
        "qtype": qtype,
        "known_qtype": bool(can_use_layer1),
        "state": state_txt,
        "marks": marks_txt,
        "flagged": flagged,
        "sequencecheck": sequencecheck,
        "prompt_text": prompt_text,
        "media": q_media,
    }

    if can_use_layer1:
        q_obj["multiple"] = multiple
        q_obj["choices"] = choices
        q_obj["current_answer"] = current_answer
        if qtype == "multichoice" and not multiple:
            q_obj["has_clear_choice"] = has_clear_choice
        if dump_html_dir is not None:
            q_obj["raw_html_path"] = _write_redacted_question_dump(
                que_div,
                page_soup,
                cmid,
                attempt_id,
                q_number,
                slot,
                dump_html_dir=dump_html_dir,
                cache_root=cache_root,
            )
    else:
        formulation_html = redact_html_secrets(str(formulation)) if formulation is not None else ""
        prompt_html = (
            redact_html_secrets(str(qtext_div)) if qtext_div is not None else formulation_html
        )
        inputs_inv = _collect_inputs_inventory(formulation, page_soup, slot_prefix)
        raw_html_path = _write_redacted_question_dump(
            que_div,
            page_soup,
            cmid,
            attempt_id,
            q_number,
            slot,
            dump_html_dir=dump_html_dir,
            cache_root=cache_root,
        )
        q_obj["qtype_classes"] = qtype_classes
        q_obj["formulation_html"] = formulation_html
        q_obj["prompt_html"] = prompt_html
        q_obj["inputs"] = inputs_inv
        q_obj["raw_html_path"] = raw_html_path

    # Outcome / Review feedback if present (review.php or interactive/adaptive feedback)
    outcome_div = que_div.select_one(".outcome")
    comment_div = que_div.select_one(".comment")
    if outcome_div is not None or comment_div is not None:
        spec_fb = outcome_div.select_one(".specificfeedback") if outcome_div else None
        gen_fb = outcome_div.select_one(".generalfeedback") if outcome_div else None
        right_ans = outcome_div.select_one(".rightanswer") if outcome_div else None

        fb_media = _extract_media_from_node(
            outcome_div,
            client,
            cmid,
            attempt_id,
            base_url,
            q_tag=f"{q_tag}_feedback",
            download_media=download_media,
            media_dir=media_dir,
            cache_root=cache_root,
            url_cache=url_cache,
            used_paths=used_paths,
        )
        q_obj["specific_feedback"] = _clean_rich_text(spec_fb) if spec_fb else None
        q_obj["general_feedback"] = _clean_rich_text(gen_fb) if gen_fb else None
        raw_right = _clean_rich_text(right_ans) if right_ans else None
        if raw_right and "\n" in raw_right:
            parts = [p.strip() for p in raw_right.splitlines() if p.strip()]
            if len(parts) == 2 and parts[0].endswith(":"):
                raw_right = f"{parts[0]} {parts[1]}"
        q_obj["right_answer"] = raw_right
        q_obj["teacher_comment"] = _clean_rich_text(comment_div) if comment_div else None
        q_obj["feedback_media"] = fb_media

    return q_obj


def _pick_latest_attempt(attempt_list):
    """Select the highest attempt_number / attempt_id regardless of ascending (Boost) or descending (RemUI) DOM order."""
    if not attempt_list:
        return None
    return max(
        enumerate(attempt_list),
        key=lambda pair: (
            pair[1].get("attempt_number") or 0,
            pair[1].get("attempt_id") or 0,
            pair[0],
        ),
    )[1]


def _parse_review_summary_table(soup):
    summary = {}
    tbl = soup.select_one("table.quizreviewsummary")
    if tbl is None:
        return summary
    for tr in tbl.find_all("tr"):
        th = tr.find("th")
        td = tr.find("td")
        if th and td:
            key = _clean_rich_text(th).lower().replace(" ", "_")
            summary[key] = _clean_rich_text(td)
    return summary


def _review_complete(questions):
    graded = [q for q in questions if q.get("qtype") != "description"]
    return bool(graded) and all(
        q.get("right_answer") and re.search(r"\d\S* out of", q.get("marks") or "") for q in graded
    )


def get_quiz_review(
    client,
    cmid,
    attempt_id=None,
    force_raw=False,
    download_media=True,
    media_dir=None,
    dump_html_dir=None,
    cache_dir=None,
    refresh=False,
):
    """
    Fetch and parse post-submission quiz review (review.php?attempt=X&cmid=Y&showall=1).
    Handles review-disabled quizzes (Sample 6 noreviewmessage & Sample 4 303 redirect) gracefully
    while raising on authentication / enrollment redirects.
    """
    cid = int(cmid)
    fallback_card_summary = {}

    if attempt_id is None:
        info = get_quiz_info(client, cid)
        finished = [
            a
            for a in info.get("attempts", [])
            if (a.get("status") or "").lower().startswith("finished")
        ]
        if not finished:
            raise ToolError(f"No finished attempts found to review for quiz {cid}.")
        latest = _pick_latest_attempt(finished)
        fallback_card_summary = {
            k: v
            for k, v in latest.items()
            if k in ("status", "started", "completed", "duration", "marks", "grade")
            and v is not None
        }
        if latest.get("review_permitted") is False and latest.get("attempt_id") is None:
            return {
                "cmid": cid,
                "attempt_id": None,
                "review_permitted": False,
                "reason": latest.get("noreview_reason") or "Review not permitted",
                "summary": fallback_card_summary,
                "questions": [],
            }
        target_aid = latest.get("attempt_id")
        if target_aid is None:
            return {
                "cmid": cid,
                "attempt_id": None,
                "review_permitted": False,
                "reason": latest.get("noreview_reason") or "Review link not available on quiz page",
                "summary": fallback_card_summary,
                "questions": [],
            }
    else:
        target_aid = int(attempt_id)

    rev_path = f"/mod/quiz/review.php?attempt={target_aid}&cmid={cid}&showall=1"
    rev_base = f"https://{LMS_DOMAIN}{rev_path}"
    key = ("review", target_aid, cid)
    saved = None if refresh else pages.load(key)
    r = saved or client.get(rev_path, allow_redirects=False)
    assert_authenticated_lms_response(r)

    if 300 <= r.status_code < 400:
        headers = getattr(r, "headers", None) or {}
        loc = headers.get("Location") or headers.get("location") or ""
        dest_url = normalize_lms_url(loc, base_url=rev_base)

        if "/mod/quiz/review.php" in dest_url:
            r = client.get(dest_url)
            assert_authenticated_lms_response(r)
        else:
            r_dest = client.get(dest_url)
            assert_authenticated_lms_response(r_dest)
            dest_soup = BeautifulSoup(r_dest.text or "", "html.parser")
            reason = (
                _extract_alert_danger_message(dest_soup)
                or _clean_rich_text(dest_soup.select_one(".noreviewmessage"))
                or "Review not permitted"
            )
            if "/mod/quiz/view.php" in dest_url and not fallback_card_summary:
                v_info = _parse_quiz_view_html(r_dest.text, cid, base_url=dest_url)
                if v_info.get("attempts"):
                    att = next(
                        (a for a in v_info["attempts"] if a.get("attempt_id") == target_aid),
                        _pick_latest_attempt(v_info["attempts"]),
                    )
                    fallback_card_summary = {
                        k: v
                        for k, v in att.items()
                        if k in ("status", "started", "completed", "duration", "marks", "grade")
                        and v is not None
                    }
            return {
                "cmid": cid,
                "attempt_id": target_aid,
                "review_permitted": False,
                "reason": reason,
                "summary": fallback_card_summary,
                "questions": [],
            }

    r_url = getattr(r, "url", None) or rev_base
    if "/course/view.php" in r_url or "/mod/quiz/view.php" in r_url:
        dest_soup = BeautifulSoup(r.text or "", "html.parser")
        reason = (
            _extract_alert_danger_message(dest_soup)
            or _clean_rich_text(dest_soup.select_one(".noreviewmessage"))
            or "Review not permitted"
        )
        return {
            "cmid": cid,
            "attempt_id": target_aid,
            "review_permitted": False,
            "reason": reason,
            "summary": fallback_card_summary,
            "questions": [],
        }

    if r.status_code != 200:
        raise RuntimeError(f"Failed to fetch quiz review (HTTP {r.status_code})")

    soup = BeautifulSoup(r.text or "", "html.parser")
    main_region = soup.find("section", id="region-main") or soup.find("div", role="main") or soup
    summary = _parse_review_summary_table(main_region) or fallback_card_summary

    page_html_paths = []
    if dump_html_dir is not None:
        page_html_paths.append(
            _write_redacted_page_dump(
                r.text or "",
                cid,
                target_aid,
                0,
                dump_html_dir=dump_html_dir,
                cache_root=cache_dir,
            )
        )

    url_cache = {}
    used_paths = set()
    questions = []
    for que_div in main_region.select("div.que"):
        q_parsed = _parse_single_question_div(
            que_div,
            soup,
            client,
            cid,
            target_aid,
            page_num=0,
            base_url=r_url,
            force_raw=force_raw,
            download_media=download_media,
            media_dir=media_dir,
            dump_html_dir=dump_html_dir,
            cache_root=cache_dir,
            url_cache=url_cache,
            used_paths=used_paths,
        )
        questions.append(q_parsed)

    rev_dict = {
        "cmid": cid,
        "attempt_id": target_aid,
        "review_permitted": True,
        "reason": None,
        "summary": summary,
        "question_count": len(questions),
        "questions": questions,
    }
    if dump_html_dir is not None:
        rev_dict["page_html_paths"] = page_html_paths
    if not saved:
        # Answer keys, essay grades and feedback can appear later, so recheck until all are there.
        pages.save(key, r, REVIEW_TTL if _review_complete(questions) else INCOMPLETE_REVIEW_TTL)
    return rev_dict
