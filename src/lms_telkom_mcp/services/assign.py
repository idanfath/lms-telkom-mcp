import json
import mimetypes
import re
from pathlib import Path

from bs4 import BeautifulSoup

from ..core import cache
from ..core.config import LMS_DOMAIN
from ..core.content import content, images, mark_images, open_activity
from ..core.output import atomic_download
from ..core.responses import SessionExpired
from . import downloads

# Uploads read the limits again, so an old value can't let a wrong file through.
LIMITS_TTL = 3 * cache.HOUR


def _has_action_button(soup, pattern):
    rx = re.compile(pattern, re.IGNORECASE)
    for btn in soup.find_all("button"):
        if rx.search(btn.get_text(" ", strip=True)):
            return True
    return bool(soup.find("input", value=rx))


def parse_assign_page_state(soup):
    """Parse activity dates and submission availability from /mod/assign/view.php HTML."""
    main_region = soup.find("section", id="region-main") or soup.find("div", role="main") or soup

    dates_info = {
        "opens": None,
        "opened": None,
        "due": None,
        "cutoff": None,
    }
    stop_lookahead = r"(?=\s*(?:Opens:|Opened:|Due:|Cut-off:)|$)"
    for dbox in main_region.find_all("div", class_=re.compile(r"activity-dates|dates")):
        text = dbox.get_text(" ", strip=True)
        for key, label in (
            ("opens", "Opens"),
            ("opened", "Opened"),
            ("due", "Due"),
            ("cutoff", "Cut-off"),
        ):
            if dates_info[key] is None:
                m = re.search(rf"{re.escape(label)}:\s*(.+?){stop_lookahead}", text)
                if m:
                    dates_info[key] = m.group(1).strip()

    can_submit = _has_action_button(soup, r"Add submission")
    can_edit = _has_action_button(soup, r"Edit submission")
    can_cancel = _has_action_button(soup, r"Remove submission")
    can_confirm = _has_action_button(soup, r"Submit assignment")

    if can_submit or can_edit or can_confirm:
        submission_state = "open"
    elif dates_info["opens"]:
        submission_state = "not_open"
    else:
        submission_state = "closed"

    return {
        "dates": dates_info,
        "can_submit": can_submit,
        "can_edit": can_edit,
        "can_cancel": can_cancel,
        "can_confirm": can_confirm,
        "submission_state": submission_state,
    }


def _parse_feedback(main_region):
    """Read the lecturer's grade, comments and returned files. None until there is any."""
    rows = main_region.select(".feedbacktable tr")
    result = {"grade": None, "graded_on": None, "graded_by": None, "comments": None, "files": []}
    keys = {
        "Grade": "grade",
        "Graded on": "graded_on",
        "Graded by": "graded_by",
        "Feedback comments": "comments",
    }
    for row in rows:
        th, td = row.find("th"), row.find("td")
        if not th or not td:
            continue
        for link in td.select('a[href*="/pluginfile.php/"]'):
            result["files"].append({"name": link.get_text(" ", strip=True), "url": link["href"]})
        if key := keys.get(th.get_text(" ", strip=True)):
            # Long comments appear twice: shortened, then in full. Avatars hold initials.
            cell = BeautifulSoup(str(td.select_one(".hidefull") or td), "html.parser")
            for extra in cell.select(".userinitials, noscript"):
                extra.decompose()
            mark_images(cell)
            result[key] = cell.get_text("\n" if key == "comments" else " ", strip=True) or None
    return result if rows else None


def get_assign_info(client, cmid, format="parsed", refresh=False):
    """Fetch assignment details, instructions, files, due date, and submission status."""
    url = f"/mod/assign/view.php?id={cmid}"
    _, soup = open_activity(client, url, f"Assignment {cmid}")

    # 1. Title & Course info
    page_title = soup.title.string.strip() if soup.title else f"Assignment {cmid}"

    # Parse breadcrumb or heading
    activity_header = soup.find("div", class_="page-header-headings") or soup.find("h1")
    title = activity_header.get_text(strip=True) if activity_header else page_title

    main_region = soup.find("section", id="region-main") or soup.find("div", role="main") or soup

    # 2. Activity Description / Instructions
    intro_div = (
        main_region.find("div", id="intro")
        or main_region.find("div", class_="activity-description")
        or main_region.find("div", class_="generalbox")
    )
    marked = BeautifulSoup(str(intro_div or ""), "html.parser")
    mark_images(marked)
    intro_text = marked.get_text("\n", strip=True)

    # 3. Teacher Task Attachments (Prompt files)
    intro_attachments = []
    # Check introattachments or links to mod_assign/introattachment
    for a in main_region.find_all("a", href=True):
        href = a["href"]
        if "mod_assign/introattachment" in href or "mod_assign/intro" in href:
            name = a.get_text(strip=True)
            if not name:
                name = href.split("/")[-1].split("?")[0]
            if not any(f["url"] == href for f in intro_attachments):
                intro_attachments.append({"name": name, "url": href})

    # 4. Dates & Criteria (Opens, Opened, Due Date, Cut-off) & Submission Availability
    page_state = parse_assign_page_state(soup)
    dates_info = page_state["dates"]

    # 5. Submission Status Table
    sub_table = main_region.select_one(".submissionstatustable table") or main_region.find(
        "table", class_="generaltable"
    )
    table_data = {}
    submission_files = []

    if sub_table:
        for tr in sub_table.find_all("tr"):
            th = tr.find("th")
            td = tr.find("td")
            if th and td:
                key = th.get_text(strip=True)
                val = td.get_text(strip=True)
                table_data[key] = val

                # If this row is File submissions, extract download links
                if "File submissions" in key:
                    for fa in td.find_all("a", href=True):
                        f_url = fa["href"]
                        f_name = fa.get_text(strip=True)
                        if f_url and "forcedownload" in f_url or "assignsubmission_file" in f_url:
                            submission_files.append({"name": f_name, "url": f_url})

    # 6. Buttons / Actions available
    can_submit = page_state["can_submit"]
    can_edit = page_state["can_edit"]
    can_cancel = page_state["can_cancel"]
    submission_state = page_state["submission_state"]

    # 7. Comment info
    comment_info = {}
    comment_div = soup.find("div", class_="comment-area")
    if comment_div:
        # Extract client_id from element IDs like dlg-content-6b02b0fbaca69
        cid_match = re.search(r"dlg-content-([a-zA-Z0-9]+)", comment_div.decode())
        client_id = cid_match.group(1) if cid_match else ""

        # Extract itemid and contextid from Show comments link
        comm_a = soup.find("a", href=re.compile(r"comment_itemid=(\d+)"))
        if comm_a:
            m_item = re.search(r"comment_itemid=(\d+)", comm_a["href"])
            m_ctx = re.search(r"comment_context=(\d+)", comm_a["href"])
            comment_info = {
                "client_id": client_id,
                "itemid": int(m_item.group(1)) if m_item else None,
                "contextid": int(m_ctx.group(1)) if m_ctx else None,
            }

    # 8. Fetch file limits if can_submit or can_edit
    limits = {"maxbytes": None, "maxbytes_str": None, "maxfiles": None, "accepted_types": []}
    known = None if refresh else cache.get(("limits", cmid))
    if (can_submit or can_edit) and known:
        limits = known
    elif can_submit or can_edit:
        try:
            r_edit = client.get(f"/mod/assign/view.php?id={cmid}&action=editsubmission")
            m_opts = re.search(r"M\.form_filemanager\.init\(Y,\s*({.+?})\);", r_edit.text)
            if m_opts:
                opts = json.loads(m_opts.group(1))
                mb = opts.get("maxbytes")
                if mb is not None:
                    mb_int = int(mb)
                    limits["maxbytes"] = mb_int
                    limits["maxbytes_str"] = (
                        f"{mb_int // (1024 * 1024)} MB"
                        if mb_int >= 1024 * 1024
                        else f"{mb_int // 1024} KB"
                    )
                limits["maxfiles"] = int(opts.get("maxfiles", 20))
                limits["accepted_types"] = opts.get("accepted_types", [])
                cache.put(("limits", cmid), limits, LIMITS_TTL)
        except SessionExpired:
            raise
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            # Optional enrichment can fail independently of the main result.
            pass

    return {
        "cmid": cmid,
        "title": title,
        **content("instructions", intro_text, intro_div, format),
        "images": images(intro_div, f"https://{LMS_DOMAIN}{url}"),
        "intro_attachments": intro_attachments,
        "dates": {
            "opens": dates_info.get("opens") or "-",
            "opened": dates_info.get("opened") or table_data.get("Opened", "-"),
            "due": dates_info.get("due") or table_data.get("Due date", "-"),
            "cutoff": dates_info.get("cutoff") or "-",
            "time_remaining": table_data.get("Time remaining", "-"),
        },
        "submission": {
            "status": table_data.get("Submission status", "Unknown"),
            "grading_status": table_data.get("Grading status", "Unknown"),
            "last_modified": table_data.get("Last modified", "-"),
            "online_text": table_data.get("Online text"),
            "group": table_data.get("Group"),
            "files": submission_files,
            "can_submit": can_submit,
            "can_edit": can_edit,
            "can_cancel": can_cancel,
            "submission_state": submission_state,
        },
        "feedback": _parse_feedback(main_region),
        "limits": limits,
        "comment_info": comment_info,
    }


def download_file_list(client, file_items, filter_names, download_all, out_dir, stream_link=None):
    """Download matching file items to out_dir."""
    out_path = Path(out_dir).resolve()

    if not file_items:
        return {"status": "empty", "message": "No files found to download."}

    if not download_all and not filter_names:
        # User did not specify --all or --files; return file list
        return {
            "status": "list",
            "files": [f["name"] for f in file_items],
            "message": f"Found {len(file_items)} file(s). Set download_all or specify files.",
        }

    targets = []
    if download_all:
        targets = file_items
    else:
        filter_set = {n.strip().lower() for n in filter_names}
        for item in file_items:
            if item["name"].strip().lower() in filter_set:
                targets.append(item)

    if not targets:
        available = ", ".join(f["name"] for f in file_items)
        return {
            "status": "not_found",
            "message": f"No files matched your selection. Available files: {available}",
        }

    def save_file(item):
        out_path.mkdir(parents=True, exist_ok=True)
        target_file = out_path / item["name"]
        with downloads.open_file(client, item) as response, atomic_download(target_file) as output:
            for chunk in response.iter_content(chunk_size=65536):
                output.write(chunk)
        return str(target_file)

    result = downloads.batch(targets, save_file, stream_link)
    if not stream_link:
        result["target_dir"] = str(out_path)
    return result


def _get_draft_context(client, cmid):
    """Fetch editsubmission form and parse draft options & form inputs."""
    r = client.get(f"/mod/assign/view.php?id={cmid}&action=editsubmission")
    if r.status_code != 200:
        raise RuntimeError(
            f"Could not open edit submission page for assignment {cmid} (HTTP {r.status_code})"
        )

    soup = BeautifulSoup(r.text, "html.parser")
    form = soup.find("form", id="mform1") or soup.find("form", class_="mform")
    if not form:
        raise RuntimeError(
            f"Submission form not found on assignment {cmid}. Submission might be locked or closed."
        )

    form_data = {}
    for inp in form.find_all("input"):
        name = inp.get("name")
        # NEVER include cancel button input
        if name and name != "cancel":
            form_data[name] = inp.get("value", "")

    m_opts = re.search(r"M\.form_filemanager\.init\(Y,\s*({.+?})\);", r.text)
    if not m_opts:
        raise RuntimeError("Filemanager configuration not found in page.")

    opts = json.loads(m_opts.group(1))
    return {
        "form_data": form_data,
        "form_action": form.get("action") or "/mod/assign/view.php",
        "itemid": opts["itemid"],
        "client_id": opts["client_id"],
        "author": opts.get("author", ""),
        "maxbytes": int(opts.get("maxbytes", 10485760)),
        "maxfiles": int(opts.get("maxfiles", 20)),
        "accepted_types": opts.get("accepted_types", []),
    }


def draft_fields(client, ctx, filename):
    return {
        "repo_id": 5,
        "itemid": ctx["itemid"],
        "title": filename,
        "author": ctx["author"],
        "license": "unknown",
        "sesskey": client.get_sesskey(),
        "client_id": ctx["client_id"],
    }


def _upload_file_to_draft(client, draft_ctx, file_path):
    """Upload a single file to Moodle draft area."""
    p = Path(file_path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"File not found: {file_path}")

    size = p.stat().st_size
    if size > draft_ctx["maxbytes"]:
        raise ValueError(
            f"File {p.name} ({size} bytes) exceeds maximum allowed size ({draft_ctx['maxbytes']} bytes)"
        )

    filename = p.name
    mime_type, _ = mimetypes.guess_type(str(p))
    mime_type = mime_type or "application/octet-stream"

    with open(p, "rb") as f:
        data = draft_fields(client, draft_ctx, filename)
        res = client.post(
            "/repository/repository_ajax.php?action=upload",
            data=data,
            files={"repo_upload_file": (filename, f, mime_type)},
        )

    if res.status_code != 200:
        raise RuntimeError(f"Draft upload failed for {filename} (HTTP {res.status_code})")

    res_data = res.json()
    if "error" in res_data:
        raise RuntimeError(f"Moodle repository error: {res_data.get('error')}")

    return res_data


def _finalize_submission(client, cmid, draft_ctx):
    """Save changes and perform 2-step submit confirmation if required."""
    form_data = draft_ctx["form_data"]
    form_data["files_filemanager"] = str(draft_ctx["itemid"])
    form_data["submitbutton"] = "Save changes"

    res = client.post(draft_ctx["form_action"], data=form_data)
    if res.status_code != 200:
        raise RuntimeError(f"Failed to save submission (HTTP {res.status_code})")

    # Check status on view page
    soup = BeautifulSoup(res.text, "html.parser")

    # Check if 2-step submit confirmation is needed
    submit_btn = soup.find(
        "input", value=re.compile(r"Submit assignment", re.IGNORECASE)
    ) or soup.find("button", string=re.compile(r"Submit assignment", re.IGNORECASE))
    if submit_btn:
        # Step 2: Confirm final submission
        confirm_res = client.post(
            "/mod/assign/view.php",
            data={"id": cmid, "action": "submit", "confirm": "1", "sesskey": client.get_sesskey()},
        )
        soup = BeautifulSoup(confirm_res.text, "html.parser")

    # Verify final status
    status_text = "Unknown"
    for tr in soup.find_all("tr"):
        t = tr.get_text(strip=True)
        if "Submission status" in t:
            status_text = t.replace("Submission status", "").strip()
            break

    return status_text


def submit_assignment(client, cmid, file_paths):
    """Upload files and submit assignment."""
    if not file_paths:
        raise ValueError("At least one file path must be provided to submit.")

    draft_ctx = _get_draft_context(client, cmid)

    uploaded = []
    for fp in file_paths:
        res = _upload_file_to_draft(client, draft_ctx, fp)
        uploaded.append(res.get("file", Path(fp).name))

    status = _finalize_submission(client, cmid, draft_ctx)
    return {"status": status, "files": uploaded, "cmid": cmid}


def edit_assignment(client, cmid, delete_files=None, add_files=None, rename_map=None):
    """
    Atomically edit existing submission:
    1. Delete specified files.
    2. Rename specified files.
    3. Upload new files.
    4. Save changes once.
    """
    draft_ctx = _get_draft_context(client, cmid)
    sesskey = client.get_sesskey()
    deleted = []
    renamed = []
    added = []

    # 1. Execute deletions first (frees slot)
    if delete_files:
        for fname in delete_files:
            fname = fname.strip()
            del_res = client.post(
                "/repository/draftfiles_ajax.php?action=delete",
                data={
                    "sesskey": sesskey,
                    "client_id": draft_ctx["client_id"],
                    "filepath": "/",
                    "itemid": draft_ctx["itemid"],
                    "filename": fname,
                },
            )
            if del_res.status_code == 200:
                deleted.append(fname)
            else:
                raise RuntimeError(
                    f"Failed to delete {fname} from draft (HTTP {del_res.status_code})"
                )

    # 2. Execute renames
    if rename_map:
        for old_name, new_name in rename_map.items():
            ren_res = client.post(
                "/repository/draftfiles_ajax.php?action=updatefile",
                data={
                    "sesskey": sesskey,
                    "client_id": draft_ctx["client_id"],
                    "filepath": "/",
                    "itemid": draft_ctx["itemid"],
                    "filename": old_name,
                    "newfilename": new_name,
                    "newfilepath": "/",
                    "newlicense": "unknown",
                    "newauthor": draft_ctx["author"],
                },
            )
            if ren_res.status_code == 200:
                renamed.append(f"{old_name} -> {new_name}")
            else:
                raise RuntimeError(f"Failed to rename {old_name} to {new_name}")

    # 3. Upload new files
    if add_files:
        for fp in add_files:
            res = _upload_file_to_draft(client, draft_ctx, fp)
            added.append(res.get("file", Path(fp).name))

    # 4. Save changes
    final_status = _finalize_submission(client, cmid, draft_ctx)

    return {
        "status": final_status,
        "deleted": deleted,
        "renamed": renamed,
        "added": added,
        "cmid": cmid,
    }


def cancel_assignment(client, cmid):
    """Cancel / remove existing submission."""
    # First get user id from editsubmission or view page
    r_edit = client.get(f"/mod/assign/view.php?id={cmid}&action=editsubmission")
    soup_edit = BeautifulSoup(r_edit.text, "html.parser")
    uid_inp = soup_edit.find("input", {"name": "userid"})
    if not uid_inp:
        raise RuntimeError("User ID not found; unable to cancel submission.")
    userid = uid_inp["value"]

    sesskey = client.get_sesskey()
    res = client.post(
        "/mod/assign/view.php",
        data={"id": cmid, "action": "removesubmission", "sesskey": sesskey, "userid": userid},
    )
    if res.status_code != 200:
        raise RuntimeError(f"Failed to cancel submission (HTTP {res.status_code})")

    soup_after = BeautifulSoup(res.text, "html.parser")
    status_text = "Unknown"
    for tr in soup_after.find_all("tr"):
        t = tr.get_text(strip=True)
        if "Submission status" in t:
            status_text = t.replace("Submission status", "").strip()
            break

    return {"status": status_text, "cmid": cmid}


def handle_comments(client, cmid, action, content=None, comment_id=None):
    """
    Handle submission comments.
    action: 'list' | 'add' | 'delete'
    """
    info = get_assign_info(client, cmid)
    c_info = info.get("comment_info", {})
    if not c_info.get("itemid") or not c_info.get("client_id"):
        raise RuntimeError(
            f"Submission comment metadata not found on assignment {cmid}. Submission might not exist yet."
        )

    sesskey = client.get_sesskey()
    base_data = {
        "sesskey": sesskey,
        "itemid": c_info["itemid"],
        "area": "submission_comments",
        "component": "assignsubmission_comments",
        "contextid": c_info["contextid"],
        "client_id": c_info["client_id"],
    }

    if action == "list":
        data = {**base_data, "action": "get", "page": 0}
        res = client.post("/comment/comment_ajax.php", data=data)
        return res.json()

    elif action == "add":
        if not content:
            raise ValueError("Comment content must be provided.")
        data = {**base_data, "action": "add", "content": content}
        res = client.post("/comment/comment_ajax.php", data=data)
        return res.json()

    elif action == "delete":
        if not comment_id:
            raise ValueError("Comment ID must be provided to delete.")
        data = {**base_data, "action": "delete", "commentid": comment_id}
        res = client.post("/comment/comment_ajax.php", data=data)
        return res.json()

    else:
        raise ValueError(f"Unknown comment action: {action}")
