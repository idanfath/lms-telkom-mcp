import html
import re
import urllib.parse
from pathlib import Path

from bs4 import BeautifulSoup

from ..core import cache, pages
from ..core.client import (
    assert_authenticated_lms_response,
    extract_filename_from_url,
    normalize_lms_url,
    parse_content_disposition_filename,
    safe_resolve_target_path,
)
from ..core.config import LMS_DOMAIN
from ..core.content import content, images, mark_images
from ..core.output import atomic_download
from ..core.responses import AccessDenied
from . import downloads

# Section pages and file lists. Deadlines come from the timeline, which is live.
SECTION_TTL = cache.HOUR // 2


def _is_sharepoint_file_url(url):
    """
    Return True if url is an HTTPS SharePoint single-file link (:b:, :w:, :x:, :p:, download.aspx,
    or direct document extension), excluding :f: folders and :o: OneNote notebooks.
    """
    if not url:
        return False
    parsed = urllib.parse.urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host.endswith(".sharepoint.com"):
        return False
    path = parsed.path or ""
    if re.match(r"^/:[fo]:/", path, flags=re.IGNORECASE):
        return False
    if re.match(r"^/:[bwxp]:/", path, flags=re.IGNORECASE):
        return True
    if "/_layouts/15/download.aspx" in path.lower():
        return True
    lower_path = urllib.parse.unquote(path).lower()
    return lower_path.endswith((".pdf", ".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".xls", ".zip"))


def _clean_node_text(node, separator=" "):
    if node is None:
        return ""
    clone = BeautifulSoup(str(node), "html.parser")
    for hidden in clone.select(".accesshide, .sr-only, script, style"):
        hidden.decompose()
    if separator == "\n":
        mark_images(clone)
        for br in clone.find_all("br"):
            br.replace_with("\n")
        raw = clone.get_text("\n", strip=True)
        lines = [re.sub(r"[ \t\xa0]+", " ", ln).strip() for ln in raw.splitlines()]
        lines = [ln for ln in lines if ln]
        return "\n".join(lines)
    text = clone.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def _parse_activity_dates_box(container):
    dates = {}
    if container is None:
        return dates
    stop_lookahead = r"(?=\s*(?:Opens:|Opened:|Closes:|Closed:|Due:|Cut-off:)|$)"
    label_map = (
        ("opens", "Opens"),
        ("opened", "Opened"),
        ("closes", "Closes"),
        ("closed", "Closed"),
        ("due", "Due"),
        ("cutoff", "Cut-off"),
    )
    for dbox in container.select('[data-region="activity-dates"], .activity-dates'):
        text = _clean_node_text(dbox, separator=" ")
        for key, label in label_map:
            if key not in dates:
                m = re.search(
                    rf"{re.escape(label)}:\s*(.+?){stop_lookahead}", text, flags=re.IGNORECASE
                )
                if m:
                    dates[key] = m.group(1).strip()
    return dates


def _extract_links_from_html_block(
    node,
    effective_base,
    summary_files,
    seen_file_urls,
    external_links,
    seen_ext_urls,
    source="summary",
    cmid=None,
):
    if node is None:
        return
    for a in node.find_all("a", href=True):
        raw_href = html.unescape(a.get("href", "")).strip()
        if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        joined = urllib.parse.urljoin(effective_base, raw_href)
        parsed = urllib.parse.urlparse(joined)
        if parsed.scheme not in ("http", "https"):
            continue

        link_label = _clean_node_text(a) or joined
        host = (parsed.hostname or "").lower()

        if host == LMS_DOMAIN.lower():
            if "/pluginfile.php/" in parsed.path:
                norm_url = normalize_lms_url(joined, base_url=effective_base)
                if norm_url not in seen_file_urls:
                    seen_file_urls.add(norm_url)
                    fname = extract_filename_from_url(norm_url) or link_label or "download.bin"
                    entry = {
                        "name": fname,
                        "label": link_label,
                        "url": norm_url,
                        "source": source,
                    }
                    if cmid is not None:
                        entry["cmid"] = cmid
                    summary_files.append(entry)
        else:
            if joined not in seen_ext_urls:
                seen_ext_urls.add(joined)
                ext_entry = {
                    "name": link_label,
                    "url": joined,
                    "source": source,
                }
                if cmid is not None:
                    ext_entry["cmid"] = cmid
                external_links.append(ext_entry)


def _resolve_section_name(sec_li, soup, sid, sec_num, is_single_section_page):
    # 1. h3.sectionname (or .sectionname inside header)
    h3 = sec_li.select_one("h3.sectionname, .course-section-header .sectionname")
    if h3 is not None:
        h3_text = _clean_node_text(h3)
        if h3_text:
            return h3_text, True

    # 2. Breadcrumb matching section.php?id={sid} or last non-course breadcrumb on single-section page
    breadcrumbs = soup.select(
        "ol.breadcrumb li.breadcrumb-item, nav[aria-label*='breadcrumb' i] li"
    )
    if sid is not None:
        for li in breadcrumbs:
            a = li.find("a", href=True)
            if a and re.search(rf"section\.php\?(?:[^#]*&)?id={sid}\b", html.unescape(a["href"])):
                bc_text = _clean_node_text(a)
                if bc_text:
                    return bc_text, False

    if is_single_section_page and breadcrumbs:
        last_bc = breadcrumbs[-1]
        last_a = last_bc.find("a", href=True)
        last_href = html.unescape(last_a["href"]) if last_a else ""
        if "course/view.php" not in last_href:
            bc_text = _clean_node_text(last_bc)
            if bc_text:
                return bc_text, False

    # 3. .page-header-headings h1 (when single-section page)
    if is_single_section_page:
        h1 = soup.select_one(".page-header-headings h1")
        if h1 is not None:
            h1_text = _clean_node_text(h1)
            if h1_text:
                return h1_text, False

        # 4. <title>
        if soup.title and soup.title.string:
            raw_title = soup.title.string.strip()
            cleaned_title = re.sub(
                r"^\s*(?:Section|Course)\s*:\s*", "", raw_title, flags=re.IGNORECASE
            )
            cleaned_title = re.split(r"\s*[|\-—]\s*LMS\b", cleaned_title, maxsplit=1)[0].strip()
            if cleaned_title:
                return cleaned_title, False

    # 5. Fallback Section {number}
    if sec_num is not None:
        return f"Section {sec_num}", False
    if sid is not None:
        return f"Section {sid}", False
    return "Section", False


class SectionError(RuntimeError):
    pass


def _parse_sections_internal(html_text, course_id, base_url=None, format="parsed"):
    effective_base = base_url or (
        f"https://{LMS_DOMAIN}/course/view.php?id={course_id}"
        if course_id is not None
        else f"https://{LMS_DOMAIN}/course/section.php"
    )
    soup = BeautifulSoup(html_text or "", "html.parser")
    main_region = soup.find("section", id="region-main") or soup.find("div", role="main") or soup

    # Course metadata from breadcrumb or header
    resolved_cid = int(course_id) if course_id is not None else None
    course_code = ""
    course_name = ""
    for a in soup.select("ol.breadcrumb a[href], nav[aria-label*='breadcrumb' i] a[href]"):
        href = html.unescape(a.get("href", ""))
        if "course/view.php" in href:
            course_code = _clean_node_text(a)
            course_name = (a.get("title") or "").strip() or course_code
            if resolved_cid is None:
                m_cid = re.search(r"[?&]id=(\d+)", href)
                if m_cid:
                    resolved_cid = int(m_cid.group(1))
            break
    if not course_name:
        h1 = soup.select_one(".page-header-headings h1")
        if h1:
            course_name = _clean_node_text(h1)
        elif soup.title and soup.title.string:
            course_name = soup.title.string.strip()

    raw_sec_nodes = main_region.select('li[data-for="section"], li.section.main')
    if not raw_sec_nodes:
        err_el = main_region.select_one(".errorbox, .alert-danger")
        if err_el is not None:
            err_clone = BeautifulSoup(str(err_el), "html.parser")
            for btn in err_clone.select("button, .sr-only, .accesshide, script, style"):
                btn.decompose()
            err_msg = re.sub(r"\s+", " ", err_clone.get_text(" ", strip=True)).strip()
            lbl = f"Course {resolved_cid}" if resolved_cid is not None else "Section"
            raise SectionError(f"{lbl} error: {err_msg or 'Unable to access course/section'}")

    sec_nodes = []
    seen_ids = set()
    for node in raw_sec_nodes:
        if id(node) in seen_ids:
            continue
        if node.find_parent("li", attrs={"data-for": "section"}):
            continue
        seen_ids.add(id(node))
        sec_nodes.append(node)

    is_single_section_page = (
        bool(main_region.select_one("div.single-section")) or len(sec_nodes) == 1
    )

    sections = []
    hydration_meta = {}

    for sec_li in sec_nodes:
        # Section ID
        sid = None
        raw_did = sec_li.get("data-id")
        if not raw_did:
            hdr = sec_li.select_one(".course-section-header[data-id]")
            if hdr:
                raw_did = hdr.get("data-id")
        if raw_did and str(raw_did).strip().isdigit():
            sid = int(str(raw_did).strip())
        else:
            sec_a = sec_li.select_one('a[href*="course/section.php"]')
            if sec_a:
                m_sid = re.search(r"[?&]id=(\d+)", html.unescape(sec_a.get("href", "")))
                if m_sid:
                    sid = int(m_sid.group(1))

        # Section Number
        sec_num = None
        for attr in ("data-number", "data-sectionid"):
            val = sec_li.get(attr)
            if val is not None and str(val).strip().isdigit():
                sec_num = int(str(val).strip())
                break
        if sec_num is None:
            li_id = sec_li.get("id") or ""
            m_num = re.match(r"^section-(\d+)$", li_id.strip())
            if m_num:
                sec_num = int(m_num.group(1))

        sec_name, had_h3_name = _resolve_section_name(
            sec_li, soup, sid, sec_num, is_single_section_page
        )

        # Section URL
        sec_url = None
        sec_link_el = sec_li.select_one(
            '.course-section-header a[href*="course/section.php"], h3.sectionname a[href*="course/section.php"]'
        )
        if sec_link_el:
            try:
                sec_url = normalize_lms_url(sec_link_el["href"], base_url=effective_base)
            except ValueError:
                sec_url = None
        elif sid is not None:
            sec_url = f"https://{LMS_DOMAIN}/course/section.php?id={sid}"

        # Summary text, inline pluginfile.php files, and external links
        summary_div = sec_li.select_one(".summarytext")
        summary_text = _clean_node_text(summary_div, separator="\n") if summary_div else ""

        summary_files = []
        seen_file_urls = set()
        external_links = []
        seen_ext_urls = set()
        section_images = [
            image | {"source": "summary"} for image in images(summary_div, effective_base)
        ]

        _extract_links_from_html_block(
            summary_div,
            effective_base,
            summary_files,
            seen_file_urls,
            external_links,
            seen_ext_urls,
            source="summary",
        )

        # Inline cmlist presence check
        cmlist_ul = sec_li.select_one('ul[data-for="cmlist"], ul.section')
        has_inline_cmlist = cmlist_ul is not None

        # Activities
        raw_act_nodes = sec_li.select(
            'ul[data-for="cmlist"] > li.activity, ul.section > li.activity, li.activity[data-for="cmitem"]'
        )
        act_nodes = []
        seen_act_objs = set()
        for anode in raw_act_nodes:
            if id(anode) not in seen_act_objs:
                seen_act_objs.add(id(anode))
                act_nodes.append(anode)

        activities = []
        for act_li in act_nodes:
            # cmid
            cmid = None
            act_did = act_li.get("data-id")
            if act_did and str(act_did).strip().isdigit():
                cmid = int(str(act_did).strip())
            else:
                mod_id_attr = act_li.get("id") or ""
                m_cm = re.match(r"^module-(\d+)$", mod_id_attr.strip())
                if m_cm:
                    cmid = int(m_cm.group(1))

            # modtype
            modtype = "unknown"
            for cls in act_li.get("class") or []:
                if cls.startswith("modtype_"):
                    modtype = cls[len("modtype_") :]
                    break

            # Activity link
            act_a = act_li.select_one(
                "a.aalink[href], .activityname a[href], .activityinstance a[href]"
            )
            act_url = None
            if act_a:
                raw_act_href = html.unescape(act_a.get("href", "")).strip()
                if raw_act_href:
                    joined_act = urllib.parse.urljoin(effective_base, raw_act_href)
                    p_act = urllib.parse.urlparse(joined_act)
                    if (p_act.hostname or "").lower() == LMS_DOMAIN.lower():
                        act_url = normalize_lms_url(joined_act, base_url=effective_base)
                        if cmid is None:
                            m_id = re.search(r"[?&]id=(\d+)", act_url)
                            if m_id:
                                cmid = int(m_id.group(1))
                        if modtype == "unknown":
                            m_mt = re.search(r"/mod/([a-z0-9_]+)/", p_act.path)
                            if m_mt:
                                modtype = m_mt.group(1)
                    elif p_act.scheme in ("http", "https"):
                        act_url = joined_act

            # Activity clean name
            act_name = ""
            card_el = act_li.select_one("[data-activityname]")
            if card_el and (card_el.get("data-activityname") or "").strip():
                act_name = html.unescape(card_el["data-activityname"]).strip()
            if not act_name:
                inst_el = act_li.select_one(".instancename") or act_li.select_one(".activityname")
                if inst_el:
                    act_name = _clean_node_text(inst_el)
            if not act_name and modtype == "label":
                alt_el = act_li.select_one(".activity-altcontent")
                alt_txt = _clean_node_text(alt_el, separator="\n")
                first_line = alt_txt.splitlines()[0] if alt_txt else "Label"
                act_name = first_line[:80]

            # Extract links inside modtype_label .activity-altcontent (and any inline activity description)
            alt_content = act_li.select_one(".activity-altcontent")
            if modtype == "label" and alt_content is not None:
                _extract_links_from_html_block(
                    alt_content,
                    effective_base,
                    summary_files,
                    seen_file_urls,
                    external_links,
                    seen_ext_urls,
                    source="label",
                    cmid=cmid,
                )
            elif alt_content is not None:
                # Still capture external links (e.g. Google Drive / SharePoint) in activity descriptions
                _extract_links_from_html_block(
                    alt_content,
                    effective_base,
                    summary_files,
                    seen_file_urls,
                    external_links,
                    seen_ext_urls,
                    source="activity_description",
                    cmid=cmid,
                )

            if (
                act_url
                and urllib.parse.urlparse(act_url).hostname
                and (urllib.parse.urlparse(act_url).hostname.lower() != LMS_DOMAIN.lower())
                and act_url not in seen_ext_urls
            ):
                seen_ext_urls.add(act_url)
                external_links.append(
                    {
                        "name": act_name or act_url,
                        "url": act_url,
                        "source": modtype,
                        "cmid": cmid,
                    }
                )

            section_images += [
                image | {"source": modtype, "cmid": cmid}
                for image in images(alt_content, effective_base)
            ]
            dates = _parse_activity_dates_box(act_li)

            activities.append(
                {
                    "cmid": cmid,
                    "modtype": modtype,
                    "name": act_name,
                    "url": act_url,
                    "dates": dates,
                    **content(
                        "description",
                        _clean_node_text(alt_content, separator="\n"),
                        alt_content,
                        format,
                    ),
                }
            )

        sec_dict = {
            "id": sid,
            "number": sec_num,
            "name": sec_name,
            "url": sec_url,
            **content("summary_text", summary_text, summary_div, format),
            "summary_files": summary_files,
            "external_links": external_links,
            "images": section_images,
            "activities": activities,
        }
        sections.append(sec_dict)
        hydration_meta[id(sec_dict)] = {
            "has_inline_cmlist": has_inline_cmlist,
            "has_section_link": sec_link_el is not None,
            "had_h3_name": had_h3_name,
        }

    result = {
        "course_id": resolved_cid,
        "course_code": course_code,
        "course_name": course_name,
        "url": (
            f"https://{LMS_DOMAIN}/course/view.php?id={resolved_cid}"
            if resolved_cid is not None
            else effective_base
        ),
        "sections": sections,
    }
    return result, hydration_meta


def parse_course_sections_html(html_text, course_id=None, base_url=None):
    """Parse Moodle / Edwiser RemUI course/view.php or course/section.php HTML into structured sections."""
    result, _meta = _parse_sections_internal(html_text, course_id, base_url=base_url)
    return result


def get_section_by_id(client, section_id, format="parsed", refresh=False):
    """Fetch a single section directly via GET /course/section.php?id={section_id} without requiring course_id."""
    sid = int(section_id)
    r = pages.get(client, f"/course/section.php?id={sid}", SECTION_TTL, refresh)
    assert_authenticated_lms_response(r)
    if r.status_code != 200:
        raise RuntimeError(f"Failed to fetch section {sid} (HTTP {r.status_code})")
    parsed, _ = _parse_sections_internal(
        r.text,
        None,
        format=format,
        base_url=getattr(r, "url", None) or f"https://{LMS_DOMAIN}/course/section.php?id={sid}",
    )
    return parsed


def get_course_sections(client, course_id, section_filter=None, format="parsed", refresh=False):
    """
    Fetch course sections and activities.
    If section_filter is provided, matches section['id'] == int(sec_id) first,
    falling back to section['number'] == int(sec_id).
    Hydrates sections via GET /course/section.php?id={sid} when course/view.php omits inline cmlist.
    """
    cid = int(course_id)
    r = pages.get(client, f"/course/view.php?id={cid}", SECTION_TTL, refresh)
    assert_authenticated_lms_response(r)
    if r.status_code != 200:
        raise RuntimeError(f"Failed to fetch course {cid} (HTTP {r.status_code})")

    parsed, hydration_meta = _parse_sections_internal(
        r.text,
        cid,
        format=format,
        base_url=getattr(r, "url", None) or f"https://{LMS_DOMAIN}/course/view.php?id={cid}",
    )
    sections = parsed["sections"]

    if section_filter is not None:
        target = int(section_filter)
        by_id = [s for s in sections if s.get("id") == target]
        if by_id:
            sections = by_id
        else:
            sections = [s for s in sections if s.get("number") == target]

    hydrated_sections = []
    for sec in sections:
        meta = hydration_meta.get(id(sec), {})
        sid = sec.get("id")
        if (
            sid is not None
            and not meta.get("has_inline_cmlist", True)
            and (meta.get("has_section_link") or sec.get("url"))
        ):
            view_name = sec.get("name")
            try:
                r_sec = pages.get(client, f"/course/section.php?id={sid}", SECTION_TTL, refresh)
                assert_authenticated_lms_response(r_sec)
                if r_sec.status_code != 200:
                    raise downloads.FileError(f"HTTP {r_sec.status_code}")
                sec_parsed, sec_meta = _parse_sections_internal(
                    r_sec.text,
                    cid,
                    format=format,
                    base_url=getattr(r_sec, "url", None)
                    or f"https://{LMS_DOMAIN}/course/section.php?id={sid}",
                )
                sub_secs = sec_parsed["sections"]
                matched_sub = next(
                    (x for x in sub_secs if x.get("id") == sid), sub_secs[0] if sub_secs else None
                )
                if matched_sub is not None:
                    sub_m = sec_meta.get(id(matched_sub), {})
                    if view_name and not sub_m.get("had_h3_name"):
                        matched_sub["name"] = view_name
                    sec = matched_sub
                else:
                    raise downloads.FileError("Section content missing")
            except (AccessDenied, OSError, downloads.FileError, SectionError) as exc:
                sec["error"] = (
                    "Section unavailable"
                    if isinstance(exc, SectionError)
                    else downloads.failure(exc)
                )
                parsed.setdefault("errors", []).append({"section_id": sid, "reason": sec["error"]})
        hydrated_sections.append(sec)

    parsed["sections"] = hydrated_sections
    return parsed


def _probe_resource_file(client, cmid, activity_name):
    probe_path = f"/mod/resource/view.php?id={int(cmid)}&redirect=1"
    probe_base = f"https://{LMS_DOMAIN}{probe_path}"
    r = client.get(probe_path, allow_redirects=False, stream=True)
    try:
        assert_authenticated_lms_response(r)
        status = r.status_code

        if 300 <= status < 400:
            loc = (r.headers or {}).get("Location") or (r.headers or {}).get("location") or ""
            if not loc:
                return None
            try:
                file_url = normalize_lms_url(loc, base_url=getattr(r, "url", None) or probe_base)
            except ValueError:
                if _is_sharepoint_file_url(loc):
                    # Keep signed destinations out of discovery responses. Resolve on GET.
                    return {"name": activity_name or f"resource_{cmid}", "url": probe_base}
                return None
            fname = extract_filename_from_url(file_url) or activity_name or f"resource_{cmid}"
            return {"name": fname, "url": file_url}

        if status == 200:
            ctype = ((r.headers or {}).get("Content-Type") or "").lower()
            if "text/html" in ctype:
                html_body = r.text
                soup = BeautifulSoup(html_body or "", "html.parser")
                region = (
                    soup.find("section", id="region-main") or soup.find("div", role="main") or soup
                )
                candidates = []
                for sel, attr in (
                    (".resourceworkaround a[href]", "href"),
                    (".resourcecontent iframe[src]", "src"),
                    (".resourcecontent object[data]", "data"),
                    (".resourcecontent embed[src]", "src"),
                    ('iframe[src*="pluginfile.php"]', "src"),
                    ('object[data*="pluginfile.php"]', "data"),
                    ('a[href*="pluginfile.php"]', "href"),
                ):
                    for el in region.select(sel):
                        val = el.get(attr)
                        if val:
                            candidates.append(val)
                for raw_u in candidates:
                    try:
                        norm_u = normalize_lms_url(
                            raw_u, base_url=getattr(r, "url", None) or probe_base
                        )
                    except ValueError:
                        continue
                    if "/pluginfile.php/" in norm_u:
                        fname = (
                            extract_filename_from_url(norm_u) or activity_name or f"resource_{cmid}"
                        )
                        return {"name": fname, "url": norm_u}
                return None

            # Direct 200 binary stream
            cd = (r.headers or {}).get("Content-Disposition")
            final_u = normalize_lms_url(getattr(r, "url", None) or probe_base, base_url=probe_base)
            fname = (
                parse_content_disposition_filename(cd)
                or extract_filename_from_url(final_u)
                or activity_name
                or f"resource_{cmid}.bin"
            )
            return {"name": fname, "url": final_u}

        return None
    finally:
        if hasattr(r, "close"):
            r.close()


def _probe_folder_files(client, cmid, activity_name):
    folder_path = f"/mod/folder/view.php?id={int(cmid)}"
    folder_base = f"https://{LMS_DOMAIN}{folder_path}"
    r = client.get(folder_path)
    assert_authenticated_lms_response(r)
    if r.status_code != 200:
        return []

    soup = BeautifulSoup(r.text or "", "html.parser")
    region = soup.find("section", id="region-main") or soup.find("div", role="main") or soup
    links = region.select('a[href*="/pluginfile.php/"][href*="/mod_folder/content/"]')
    if not links:
        links = region.select('.foldertree a[href*="/pluginfile.php/"]')

    found = []
    seen = set()
    eff_base = getattr(r, "url", None) or folder_base
    for a in links:
        try:
            norm_u = normalize_lms_url(a["href"], base_url=eff_base)
        except ValueError:
            continue
        if norm_u in seen:
            continue
        seen.add(norm_u)
        fname = extract_filename_from_url(norm_u) or _clean_node_text(a) or activity_name or "file"
        found.append({"name": fname, "url": norm_u})
    return found


def _probe(kind, find, client, cmid, name, refresh):
    """Remember where an activity's files are. Opening each activity is the slow part of listing."""
    key = (kind, cmid)
    if not refresh and (known := cache.get(key)) is not None:
        return known
    found = find(client, cmid, name)
    if found:
        cache.put(key, found, SECTION_TTL)
    return found


def discover_course_files(client, course_id=None, section_filter=None, errors=None, refresh=False):
    """
    Discover downloadable LMS files (and SharePoint single-file links) across matched course sections.
    Filters sections FIRST before probing mod/resource or mod/folder endpoints.
    """
    if course_id is None:
        if section_filter is None:
            raise ValueError("Provide either course_id or section_filter.")
        course_data = get_section_by_id(client, section_filter, refresh=refresh)
    else:
        course_data = get_course_sections(
            client, course_id, section_filter=section_filter, refresh=refresh
        )

    if errors is None:
        errors = []
    errors.extend(course_data.get("errors", []))
    discovered = []
    seen_urls = set()

    for sec in course_data.get("sections", []):
        sec_id = sec.get("id")
        sec_num = sec.get("number")
        sec_name = sec.get("name")

        for sf in sec.get("summary_files", []):
            f_url = sf["url"]
            if f_url in seen_urls:
                continue
            seen_urls.add(f_url)
            discovered.append(
                {
                    "name": sf["name"],
                    "activity_name": sf.get("label") or sf["name"],
                    "url": f_url,
                    "source": sf.get("source", "summary"),
                    "cmid": sf.get("cmid"),
                    "section_id": sec_id,
                    "section_number": sec_num,
                    "section_name": sec_name,
                }
            )

        for image in sec.get("images", []):
            if image.get("external") or image["url"] in seen_urls:
                continue
            seen_urls.add(image["url"])
            discovered.append(
                {
                    "name": image["name"],
                    "activity_name": image.get("alt") or image["name"],
                    "url": image["url"],
                    "source": "image",
                    "cmid": image.get("cmid"),
                    "section_id": sec_id,
                    "section_number": sec_num,
                    "section_name": sec_name,
                }
            )

        for el in sec.get("external_links", []):
            e_url = el.get("url") or ""
            if not _is_sharepoint_file_url(e_url) or e_url in seen_urls:
                continue
            seen_urls.add(e_url)
            e_label = el.get("name") or extract_filename_from_url(e_url) or "sharepoint_file"
            discovered.append(
                {
                    "name": e_label,
                    "activity_name": e_label,
                    "url": e_url,
                    "source": "sharepoint",
                    "cmid": el.get("cmid"),
                    "section_id": sec_id,
                    "section_number": sec_num,
                    "section_name": sec_name,
                }
            )

        for act in sec.get("activities", []):
            modtype = act.get("modtype")
            cmid = act.get("cmid")
            act_name = act.get("name") or ""
            if not cmid:
                continue

            if modtype == "resource":
                try:
                    res_item = _probe(
                        "resource", _probe_resource_file, client, cmid, act_name, refresh
                    )
                except (AccessDenied, OSError, ValueError, downloads.FileError) as exc:
                    errors.append(
                        {"cmid": cmid, "section_id": sec_id, "reason": downloads.failure(exc)}
                    )
                    continue
                if res_item and res_item["url"] not in seen_urls:
                    seen_urls.add(res_item["url"])
                    discovered.append(
                        {
                            "name": res_item["name"],
                            "activity_name": act_name or res_item["name"],
                            "url": res_item["url"],
                            "source": "resource",
                            "cmid": cmid,
                            "section_id": sec_id,
                            "section_number": sec_num,
                            "section_name": sec_name,
                        }
                    )

            elif modtype == "folder":
                try:
                    folder_items = _probe(
                        "folder", _probe_folder_files, client, cmid, act_name, refresh
                    )
                except (AccessDenied, OSError, ValueError, downloads.FileError) as exc:
                    errors.append(
                        {"cmid": cmid, "section_id": sec_id, "reason": downloads.failure(exc)}
                    )
                    continue
                for f_item in folder_items:
                    if f_item["url"] in seen_urls:
                        continue
                    seen_urls.add(f_item["url"])
                    discovered.append(
                        {
                            "name": f_item["name"],
                            "activity_name": act_name or f_item["name"],
                            "url": f_item["url"],
                            "source": "folder",
                            "cmid": cmid,
                            "section_id": sec_id,
                            "section_number": sec_num,
                            "section_name": sec_name,
                        }
                    )

    return discovered


def download_course_files(
    client,
    course_id=None,
    section_filter=None,
    files=None,
    download_all=False,
    out_dir=".",
    sharepoint_opener=downloads.sharepoint,
    stream_link=None,
    refresh=False,
):
    """
    List or download course files (LMS pluginfile.php + Telkom SharePoint file links).
    Returns status='list' when neither download_all nor files is provided.
    """
    cid = int(course_id) if course_id is not None else None
    if cid is None and section_filter is None:
        raise ValueError("Specify course_id or section_id.")
    filter_list = [f.strip() for f in (files or []) if f and f.strip()]
    if download_all and filter_list:
        raise ValueError("Choose download_all or files.")

    errors = []
    items = discover_course_files(
        client, cid, section_filter=section_filter, errors=errors, refresh=refresh
    )
    if cid is None and items:
        cid = items[0].get("course_id")

    if not items:
        return {
            "status": "empty",
            "course_id": cid,
            "errors": errors,
            "count": 0,
            "files": [],
            "downloaded": [],
            "message": "No downloadable LMS files found in the selected course/section.",
        }

    if not download_all and not filter_list:
        return {
            "status": "list",
            "course_id": cid,
            "errors": errors,
            "count": len(items),
            "files": items,
            "downloaded": [],
            "message": (f"Found {len(items)} file(s). Set download_all or specify files."),
        }

    if download_all:
        # Section banners would bury the materials. Images stay selectable by name.
        targets = [it for it in items if it.get("source") != "image"]
    else:
        wanted = {name.lower() for name in filter_list}
        targets = [
            it
            for it in items
            if (it.get("name") or "").strip().lower() in wanted
            or (it.get("activity_name") or "").strip().lower() in wanted
        ]

    if not targets:
        available = ", ".join(it["name"] for it in items)
        return {
            "status": "not_found",
            "course_id": cid,
            "errors": errors,
            "count": 0,
            "files": items,
            "downloaded": [],
            "message": f"No files matched selection. Available files: {available}",
        }

    out_path = Path(out_dir).resolve()
    used_paths = set()

    def save_file(item):
        out_path.mkdir(parents=True, exist_ok=True)
        url = item["url"]
        is_sp = item.get("source") == "sharepoint"
        with downloads.open_file(client, item, sharepoint_opener) as r:
            cd = (r.headers or {}).get("Content-Disposition")
            final_resp_url = getattr(r, "url", None) or url
            if is_sp:
                raw_name = (
                    parse_content_disposition_filename(cd)
                    or extract_filename_from_url(final_resp_url)
                    or item.get("name")
                )
            else:
                raw_name = (
                    parse_content_disposition_filename(cd)
                    or item.get("name")
                    or extract_filename_from_url(final_resp_url)
                )
            sec_num = item.get("section_number")
            sec_id = item.get("section_id")
            prefix = (
                f"sec{sec_num}"
                if sec_num is not None
                else (f"sec{sec_id}" if sec_id is not None else None)
            )
            target_file = safe_resolve_target_path(
                out_path,
                raw_name,
                prefix_on_collision=prefix,
                used_paths=used_paths,
                content_disposition=cd,
                url=url,
            )
            with atomic_download(target_file) as fh:
                for chunk in r.iter_content(chunk_size=65536):
                    if chunk:
                        fh.write(chunk)
            return str(target_file)

    result = downloads.batch(targets, save_file, stream_link, errors)
    result["course_id"] = cid
    if download_all and (skipped := len(items) - len(targets)):
        result["images_not_included"] = skipped
    if not stream_link:
        result["target_dir"] = str(out_path)
    return result
