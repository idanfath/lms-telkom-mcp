import html
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from mcp.server.fastmcp.exceptions import ToolError

from ..auth.exam_mode import protection
from ..core import cache, mobile
from ..core.config import LMS_DOMAIN
from ..core.content import open_activity
from ..core.mobile import MobileError
from ..core.responses import SessionExpired
from .assign import parse_assign_page_state
from .quiz import _parse_quiz_view_html

log = logging.getLogger(__name__)

# LMS pages show campus time. The server may run in UTC.
CAMPUS_TZ = ZoneInfo("Asia/Jakarta")

# How long to trust which courses have undated work, section names, and when assignments opened.
STATIC_TTL = 3 * cache.HOUR

# Moodle's assign/index.php submission status strings (lang/en/assign.php:631-638).
_INDEX_STATUS = {
    "": "No submission",
    "new": "No submission",
    "draft": "Draft (not submitted)",
    "submitted": "Submitted for grading",
    "reopened": "Reopened",
    "marked": "Graded",
}


def _campus_time(timestamp):
    return datetime.fromtimestamp(timestamp, CAMPUS_TZ)


def _format_moodle_date(date_str):
    if not date_str:
        return None
    raw = date_str.strip()
    for fmt in ("%A, %d %B %Y, %I:%M %p", "%d %B %Y, %I:%M %p"):
        try:
            return datetime.strptime(raw, fmt).strftime("%Y-%m-%d %H:%M")
        except ValueError:
            continue
    return raw


def _is_submitted_status(status):
    return bool(status and status.strip().lower().startswith("submitted"))


def _action_events_call(timesortfrom, timesortto, after_id=0):
    args = {"timesortfrom": timesortfrom, "timesortto": timesortto, "limitnum": 50}
    if after_id:
        args["aftereventid"] = after_id
    return "core_calendar_get_action_events_by_timesort", args


def _fetch_more_action_events(caller, first_page, timesortfrom, timesortto):
    batch = (first_page or {}).get("events", [])
    events = list(batch)
    while len(batch) == 50 and batch[-1].get("id"):
        page = caller(*_action_events_call(timesortfrom, timesortto, batch[-1]["id"]))
        batch = (page or {}).get("events", [])
        events.extend(batch)
    return events


def _month_calls(past_limit, now):
    """One calendar call per campus month that overlaps [past_limit, now]."""
    start, end = _campus_time(past_limit), _campus_time(now)
    months = range(start.year * 12 + start.month - 1, end.year * 12 + end.month)
    return [
        ("core_calendar_get_calendar_monthly_view", {"year": m // 12, "month": m % 12 + 1})
        for m in months
    ]


def _past_events(months, past_limit, now):
    return [
        ev
        for month in months
        if isinstance(month, dict)
        for week in month.get("weeks", [])
        for day in week.get("days", [])
        for ev in day.get("events", [])
        if past_limit <= (ev.get("timestart") or 0) <= now
        and ev.get("eventtype") in ("due", "close")
    ]


def _visible_assignments(state):
    """Assignment IDs in a course-state reply, or None if it can't be read."""
    try:
        return {
            int(cm["id"])
            for cm in json.loads(state)["cm"]
            if cm.get("module") == "assign" and cm.get("uservisible")
        }
    except (TypeError, ValueError, KeyError):
        return None


def _cmid(url):
    return int((parse_qs(urlsplit(url or "").query).get("id") or ["0"])[0])


def _default_event_info(ev, is_past):
    return {
        "seb": None,
        "status": (ev.get("action") or {}).get("name", "Actionable") if not is_past else "Closed",
        "can_submit": None,
        "can_edit": None,
        "submission_state": None,
        "opened_date": None,
        "opens_date": None,
    }


def _enrich_single_event(client, ev, is_past, index_status=None):
    mod = ev.get("modulename", "").lower()
    url = ev.get("url", "")
    res = _default_event_info(ev, is_past)

    if not url:
        return ev, res

    # Moodle only offers this action while submissions are open. The fresh course index separates
    # "No submission" from a draft, so these two live answers replace a slow page read.
    opened = cache.get(("opened", _cmid(url)))
    action = ev.get("action") or {}
    if mod == "assign" and opened and action.get("actionable") and index_status == "No submission":
        res.update(opened, status=index_status, can_submit=True, can_edit=False)
        res["submission_state"] = "open"
        return ev, res

    try:
        if mod not in ("quiz", "assign"):
            return ev, res
        r, soup = open_activity(client, url, mod.title(), timeout=10)

        if mod == "quiz":
            info = _parse_quiz_view_html(r.text, 0, base_url=r.url)
            res["seb"] = info["requires_seb"]
            finished = any(
                (a.get("status") or "").lower().startswith("finished") for a in info["attempts"]
            )
            if info["has_in_progress_attempt"]:
                res["status"] = "In progress"
            elif finished:
                res["status"] = "Finished"
            elif info["start_button_text"]:
                res["status"] = info["start_button_text"]

        elif mod == "assign":
            sub_table = soup.find("table", class_="generaltable")
            if sub_table:
                t_str = sub_table.get_text()
                if "Submitted for grading" in t_str:
                    res["status"] = "Submitted (Graded)" if "Graded" in t_str else "Submitted"
                elif re.search(r"No submission|Nothing has been submitted", t_str):
                    res["status"] = "No submission"
                elif "Draft (not submitted)" in t_str:
                    res["status"] = "Draft (not submitted)"
                else:
                    res["status"] = "In progress"
            elif is_past:
                res["status"] = "Closed"

            state = parse_assign_page_state(soup)
            res["can_submit"] = state["can_submit"]
            res["can_edit"] = state["can_edit"]
            res["submission_state"] = state["submission_state"]
            res["opened_date"] = _format_moodle_date(state["dates"]["opened"])
            res["opens_date"] = _format_moodle_date(state["dates"]["opens"])
            dates = {key: res[key] for key in ("opened_date", "opens_date")}
            cache.put(("opened", _cmid(url)), dates, STATIC_TTL)

    except SessionExpired:
        raise
    except ToolError as exc:
        res["status"] = str(exc)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        # Optional enrichment can fail independently of the main result.
        pass

    return ev, res


def _enrich_undated_assignment(client, item):
    item.setdefault("can_submit", None)
    item.setdefault("can_edit", None)
    item.setdefault("submission_state", None)
    item.setdefault("opened_date", None)
    item.setdefault("opens_date", None)

    url = item.get("url", "")
    if not url or "/mod/assign/view.php" not in url:
        return item

    try:
        r = client.get(url, timeout=10)
        soup = BeautifulSoup(r.text, "html.parser")
        state = parse_assign_page_state(soup)
        item["can_submit"] = state["can_submit"]
        item["can_edit"] = state["can_edit"]
        item["submission_state"] = state["submission_state"]
        item["opened_date"] = _format_moodle_date(state["dates"]["opened"])
        item["opens_date"] = _format_moodle_date(state["dates"]["opens"])
    except SessionExpired:
        raise
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        # Optional enrichment can fail independently of the main result.
        pass

    return item


def _read_course_index(client, course, include_all):
    """Return the course's undated assignments and the live status of all its assignments."""
    cid = course["id"]
    undated = []
    statuses = {}
    has_undated = False
    try:
        r = client.get(f"/mod/assign/index.php?id={cid}", timeout=10)
        soup = BeautifulSoup(r.text, "html.parser")
        table = soup.select_one("#region-main table.generaltable") or soup.find(
            "table", class_="generaltable"
        )

        cur_section = ""
        for row in table.find_all("tr")[1:] if table else []:
            cols = [td.get_text(strip=True) for td in row.find_all("td")]
            if len(cols) < 4:
                continue

            # Format: [Section, Name, Due date, Submission, Grade] or [Name, Due date, Submission, Grade]
            if len(cols) >= 5:
                sec = cols[0]
                name = cols[1]
                due = cols[2]
                sub = cols[3]
                grade = cols[4]
            else:
                sec = ""
                name = cols[0]
                due = cols[1]
                sub = cols[2]
                grade = cols[3]

            if sec:
                cur_section = sec

            a_tag = row.find("a", href=True)
            if a_tag:
                statuses[_cmid(a_tag["href"])] = sub if sub != "-" else "No submission"

            # Check if assignment has no due date
            if due == "-":
                has_undated = True
                is_submitted = "Submitted" in sub
                if include_all or not is_submitted:
                    link = (
                        a_tag["href"] if a_tag else f"https://{LMS_DOMAIN}/course/view.php?id={cid}"
                    )
                    undated.append(
                        {
                            "course_id": cid,
                            "course_code": course.get("shortname", ""),
                            "course_name": course.get("fullname", ""),
                            "section": cur_section or "General",
                            "name": name,
                            "type": "assign",
                            "status": sub if sub != "-" else "No submission",
                            "grade": grade if grade != "-" else None,
                            "url": link,
                        }
                    )
        key = ("all dated", cid)
        cache.put(key, None if has_undated else frozenset(statuses), STATIC_TTL)
    except SessionExpired:
        raise
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        # Optional enrichment can fail independently of the main result.
        pass
    return undated, statuses


def _course_indexes(client, raw_courses, states, include_all):
    """Read each course's assignment index, except where every visible assignment is known to be dated."""

    def needs_reading(course):
        known = cache.get(("all dated", course["id"]))
        visible = _visible_assignments(states.get(course["id"]))
        return known is None or visible is None or not visible <= known

    with ThreadPoolExecutor(max_workers=8) as pool:
        pages = list(
            pool.map(
                lambda c: _read_course_index(client, c, include_all),
                filter(needs_reading, raw_courses),
            )
        )
    undated = [item for page, _ in pages for item in page]
    statuses = {cmid: status for _, page in pages for cmid, status in page.items()}
    return undated, statuses


def _group_dated_events(future_raw, past_raw):
    """Group and prioritize dated events by (modulename, instance).
    Prioritizes true deadlines (due, close) over action reminders (expectcompletionon).
    """
    events_by_instance = {}
    for ev in future_raw:
        key = (ev.get("modulename"), ev.get("instance"))
        if key not in events_by_instance:
            events_by_instance[key] = []
        events_by_instance[key].append((ev, False))

    for ev in past_raw:
        key = (ev.get("modulename"), ev.get("instance"))
        if key not in events_by_instance:
            events_by_instance[key] = []
        events_by_instance[key].append((ev, True))

    def _ev_priority(item):
        et = item[0].get("eventtype")
        if et == "due":
            return 0
        if et == "close":
            return 1
        if et == "expectcompletionon":
            return 2
        return 3

    dated_items = []
    for items in events_by_instance.values():
        sorted_items = sorted(items, key=_ev_priority)
        primary_ev, is_past = sorted_items[0]

        action_req_date = None
        action_req_ts = None
        expect_item = next(
            (item for item in items if item[0].get("eventtype") == "expectcompletionon"), None
        )
        if expect_item and expect_item[0] != primary_ev:
            exp_ev = expect_item[0]
            exp_ts = exp_ev.get("timesort") or exp_ev.get("timestart")
            prim_ts = primary_ev.get("timesort") or primary_ev.get("timestart")
            if exp_ts and exp_ts != prim_ts:
                action_req_ts = exp_ts
                action_req_date = _campus_time(exp_ts).strftime("%Y-%m-%d %H:%M")

        dated_items.append((primary_ev, is_past, action_req_date, action_req_ts))
    return dated_items


def _format_dated_events(enriched_results, now):
    dated_events = []
    for (ev, info), action_req_date, action_req_ts in enriched_results:
        ts = ev.get("timesort") or ev.get("timestart")
        dt_str = _campus_time(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"
        course_obj = ev.get("course") or {}

        mod = ev.get("modulename", "").lower()
        name = ev.get("activityname") or ev.get("name", "")
        for suffix in (" is due", " closes", " should be completed", " requires action"):
            if name.endswith(suffix):
                name = name[: -len(suffix)]
                break

        dated_events.append(
            {
                "id": ev.get("id"),
                "instance": ev.get("instance"),
                "name": name,
                "type": mod,
                "seb": info.get("seb"),
                "status": info.get("status"),
                "can_submit": info.get("can_submit"),
                "can_edit": info.get("can_edit"),
                "submission_state": info.get("submission_state"),
                "opened_date": info.get("opened_date"),
                "opens_date": info.get("opens_date"),
                "due_timestamp": ts,
                "due_date": dt_str,
                "action_required_date": action_req_date,
                "action_required_timestamp": action_req_ts,
                "is_past": ts < now if ts else False,
                "course_id": course_obj.get("id"),
                "course_code": course_obj.get("shortname", ""),
                "course_name": course_obj.get("fullname", ""),
                "url": ev.get("url", ""),
            }
        )

    dated_events.sort(key=lambda x: x["due_timestamp"] or 0)
    return dated_events


def _sort_undated_events(undated_events):
    def _undated_sort_key(u):
        if _is_submitted_status(u.get("status")):
            return 3
        st = u.get("submission_state")
        if st == "not_open":
            return 1
        if st == "closed":
            return 2
        return 0

    undated_events.sort(key=_undated_sort_key)
    return undated_events


def _timeline_response(days, past, past_limit, future_limit, dated_events, undated_events):
    return {
        "range": {
            "days_ahead": days,
            "days_past": past,
            "from_date": _campus_time(past_limit).strftime("%Y-%m-%d %H:%M"),
            "to_date": _campus_time(future_limit).strftime("%Y-%m-%d %H:%M"),
            "timezone": "Asia/Jakarta (WIB, UTC+7)",
        },
        "dated_events": dated_events,
        "undated_events": undated_events,
    }


def _open_dates(assign_meta, now):
    allow_from = assign_meta.get("allowsubmissionsfromdate") or 0
    if not allow_from:
        return None, None
    formatted = _campus_time(allow_from).strftime("%Y-%m-%d %H:%M")
    if allow_from > now:
        return None, formatted
    return formatted, None


def _assign_state_from_status(status_data, assign_meta, now):
    """Map mod_assign_get_submission_status to parse_assign_page_state's fields."""
    opened_date, opens_date = _open_dates(assign_meta, now)
    last = (status_data or {}).get("lastattempt")
    if not isinstance(last, dict):
        return {
            "can_submit": False,
            "can_edit": False,
            "submission_state": "not_open" if opens_date else "closed",
            "opened_date": opened_date,
            "opens_date": opens_date,
        }

    team = last.get("teamsubmission")
    own = last.get("submission")
    if isinstance(team, dict) and "status" in team:
        action_status = team["status"]
    elif isinstance(own, dict) and "status" in own:
        action_status = own["status"]
    else:
        action_status = "new"

    locked = bool(last.get("locked"))
    canedit = bool(last.get("canedit")) and not locked
    can_confirm = bool(last.get("cansubmit")) and not locked
    if canedit and action_status == "new":
        can_submit, can_edit = True, False
    elif canedit and action_status != "reopened":
        can_submit, can_edit = False, True
    else:
        # Reopened renders "Add a new attempt", which parse_assign_page_state treats as neither.
        can_submit, can_edit = False, False

    if can_submit or can_edit or can_confirm:
        submission_state = "open"
    elif opens_date:
        submission_state = "not_open"
    else:
        submission_state = "closed"

    return {
        "can_submit": can_submit,
        "can_edit": can_edit,
        "submission_state": submission_state,
        "opened_date": opened_date,
        "opens_date": opens_date,
    }


def _dated_assign_status(status_data, assign_meta, ev, is_past):
    """Match the dated status text parsed from /mod/assign/view.php."""
    last = (status_data or {}).get("lastattempt")
    if not isinstance(last, dict):
        return (ev.get("action") or {}).get("name", "Actionable") if not is_past else "Closed"

    is_team = bool(assign_meta.get("teamsubmission") or last.get("teamsubmission"))
    if is_team:
        team = last.get("teamsubmission")
        if not last.get("submissiongroup") and assign_meta.get("preventsubmissionnotingroup"):
            raw_status = "new"
        elif isinstance(team, dict) and team.get("status") not in (None, "", "new"):
            raw_status = team["status"]
        else:
            raw_status = "new" if last.get("submissionsenabled", True) else "noonlinesubmissions"
    else:
        own = last.get("submission")
        if isinstance(own, dict) and own.get("status") not in (None, "", "new"):
            raw_status = own["status"]
        else:
            raw_status = "new" if last.get("submissionsenabled", True) else "noonlinesubmissions"

    if raw_status == "submitted":
        gradingstatus = last.get("gradingstatus")
        graded = (
            gradingstatus == "graded" if gradingstatus is not None else bool(last.get("graded"))
        )
        return "Submitted (Graded)" if graded else "Submitted"
    if raw_status == "new":
        return "No submission"
    if raw_status == "draft":
        return "Draft (not submitted)"
    return "In progress"


def _undated_assign_status(status_data, assign_meta):
    """Match the undated status text rendered on /mod/assign/index.php."""
    last = (status_data or {}).get("lastattempt") or {}
    is_team = bool(assign_meta.get("teamsubmission") or last.get("teamsubmission"))
    sub = last.get("teamsubmission") if is_team else last.get("submission")
    raw_status = (sub or {}).get("status") or ""
    return _INDEX_STATUS.get(raw_status, raw_status or "No submission")


def _parse_index_grade(status_data, assign_meta):
    """Recover /mod/assign/index.php's grade text from feedback.gradefordisplay."""
    feedback = (status_data or {}).get("feedback") or {}
    raw = feedback.get("gradefordisplay")
    if not raw:
        return None
    text = str(raw)
    if "<" in text:
        text = BeautifulSoup(text, "html.parser").get_text(" ", strip=True)
    text = html.unescape(text).replace("\xa0", " ").strip()
    if not text or text == "-":
        return None
    max_grade = assign_meta.get("grade") or 0
    if max_grade > 0 and " / " in text:
        text = text.partition(" / ")[0].strip()
    return text or None


def _course_section_map(contents):
    sections = {}
    for sec in contents or []:
        if not isinstance(sec, dict):
            continue
        # mod/assign/locallib.php skips sectionnum == 0 so section 0 falls back to "General".
        raw_name = "" if sec.get("section") == 0 else html.unescape(sec.get("name") or "").strip()
        sec_name = raw_name or "General"
        for mod in sec.get("modules") or []:
            if isinstance(mod, dict) and mod.get("id") is not None:
                sections[mod["id"]] = sec_name
    return sections


def _needs_page(status_data, assign_meta):
    """Only the page shows whether an unstarted timed assignment offers "Begin assignment"."""
    last = (status_data or {}).get("lastattempt") or {}
    sub = last.get("teamsubmission") or last.get("submission") or {}
    return bool(assign_meta.get("timelimit")) and sub.get("status", "new") in ("", "new")


def _has_seb_rule(access_data):
    rules = (access_data or {}).get("activerulenames") or []
    return any(r == "quizaccess_seb" or "seb" in str(r).lower().split("_") for r in rules)


def _get_timeline_api(client, days, past, include_all, refresh, now, past_limit, future_limit):
    aborted = threading.Event()
    abort_lock = threading.Lock()
    first_error = None

    def record_abort(exc):
        nonlocal first_error
        with abort_lock:
            if first_error is None:
                first_error = exc
            aborted.set()

    def api_call(function, args=None):
        if aborted.is_set():
            raise first_error or MobileError("aborted", service=True)
        try:
            return mobile.call(client, function, args)
        except SessionExpired as exc:
            record_abort(exc)
            raise
        except (MobileError, requests.RequestException) as exc:
            if mobile.is_service_error(exc):
                record_abort(exc)
            raise

    def run_futures(pool, futures):
        results = {}
        try:
            for fut in as_completed(futures):
                key = futures[fut]
                results[key] = fut.result()
        except Exception:
            aborted.set()
            for f in futures:
                f.cancel()
            if first_error is not None:
                raise first_error from None
            raise
        if first_error is not None:
            raise first_error
        return results

    # 1. Fetch action events (with paging), past months, courses and assignments in parallel.
    month_calls = _month_calls(past_limit, now) if past > 0 else []

    def fetch_future():
        first_page = api_call(*_action_events_call(now, future_limit))
        return _fetch_more_action_events(api_call, first_page, now, future_limit)

    with ThreadPoolExecutor(max_workers=8) as pool:
        stage1 = {
            pool.submit(fetch_future): "future",
            pool.submit(
                api_call,
                "core_course_get_enrolled_courses_by_timeline_classification",
                {"classification": "all", "limit": 0},
            ): "courses",
            pool.submit(api_call, "mod_assign_get_assignments", {}): "assigns",
        }
        for idx, (fn, args) in enumerate(month_calls):
            stage1[pool.submit(api_call, fn, args)] = ("month", idx)
        s1 = run_futures(pool, stage1)

    future_raw = s1["future"]
    months = [s1[("month", i)] for i in range(len(month_calls))]
    past_raw = _past_events(months, past_limit, now)
    dated_items = _group_dated_events(future_raw, past_raw)

    raw_courses = (s1["courses"] or {}).get("courses", [])
    assigns_by_id = {}
    assigns_by_cmid = {}
    course_assigns = {}
    for c in (s1["assigns"] or {}).get("courses", []):
        alist = c.get("assignments") or []
        course_assigns[c.get("id")] = alist
        for a in alist:
            if a.get("id") is not None:
                assigns_by_id[a["id"]] = a
            if a.get("cmid") is not None:
                assigns_by_cmid[a["cmid"]] = a

    undated_candidates = [
        (course, a)
        for course in raw_courses
        for a in course_assigns.get(course["id"], [])
        if not a.get("duedate")
    ]

    # 2. Fetch live assignment statuses, quiz attempts/access and per-item web fallbacks in parallel.
    needed_assign_ids = set()
    dated_plan = []
    for ev, is_past, action_req_date, action_req_ts in dated_items:
        mod = (ev.get("modulename") or "").lower()
        url = ev.get("url", "")
        if not url or mod not in ("assign", "quiz"):
            dated_plan.append(("default", ev, is_past, action_req_date, action_req_ts, None))
        elif mod == "assign":
            meta = assigns_by_id.get(ev.get("instance")) or assigns_by_cmid.get(_cmid(url))
            if meta is not None:
                needed_assign_ids.add(meta["id"])
                dated_plan.append(("assign", ev, is_past, action_req_date, action_req_ts, meta))
            else:
                dated_plan.append(("web", ev, is_past, action_req_date, action_req_ts, None))
        else:
            dated_plan.append(("quiz", ev, is_past, action_req_date, action_req_ts, None))

    for _, a in undated_candidates:
        needed_assign_ids.add(a["id"])

    def fetch_assign_status(assignid):
        try:
            return api_call("mod_assign_get_submission_status", {"assignid": assignid})
        except (MobileError, requests.RequestException) as exc:
            if mobile.is_service_error(exc):
                raise
            return None

    def enrich_web(ev, is_past):
        if aborted.is_set():
            raise first_error or MobileError("aborted", service=True)
        try:
            return _enrich_single_event(client, ev, is_past)[1]
        except SessionExpired as exc:
            record_abort(exc)
            raise

    def enrich_quiz(ev, is_past):
        quizid = ev.get("instance")
        if not quizid:
            return enrich_web(ev, is_past)
        try:
            attempts_data = api_call(
                "mod_quiz_get_user_attempts", {"quizid": quizid, "status": "all"}
            )
            access_data = api_call("mod_quiz_get_quiz_access_information", {"quizid": quizid})
        except (MobileError, requests.RequestException) as exc:
            if mobile.is_service_error(exc):
                raise
            return enrich_web(ev, is_past)

        res = _default_event_info(ev, is_past)
        attempts = (attempts_data or {}).get("attempts") or []
        seb = _has_seb_rule(access_data)
        res["seb"] = seb
        if any(a.get("state") in ("inprogress", "overdue") for a in attempts):
            res["status"] = "In progress"
            return res
        if any(a.get("state") == "finished" for a in attempts):
            res["status"] = "Finished"
            return res
        if (
            seb
            or (access_data or {}).get("preventaccessreasons")
            or not (access_data or {}).get("canattempt", True)
        ):
            return res
        # Open non-SEB quiz with no attempts: start button label comes from the quiz page.
        return enrich_web(ev, is_past)

    with ThreadPoolExecutor(max_workers=8) as pool:
        stage2 = {}
        for aid in needed_assign_ids:
            stage2[pool.submit(fetch_assign_status, aid)] = ("assign", aid)
        for idx, (kind, ev, is_past, *_) in enumerate(dated_plan):
            if kind == "quiz":
                stage2[pool.submit(enrich_quiz, ev, is_past)] = ("dated", idx)
            elif kind == "web":
                stage2[pool.submit(enrich_web, ev, is_past)] = ("dated", idx)
        s2 = run_futures(pool, stage2)

    assign_statuses = {
        aid: None if _needs_page(s2[("assign", aid)], assigns_by_id[aid]) else s2[("assign", aid)]
        for aid in needed_assign_ids
    }

    # Build dated results; dated assignments whose status call failed fall back per item.
    dated_web_retries = []
    dated_infos = {}
    for idx, (kind, ev, is_past, _, _, meta) in enumerate(dated_plan):
        if kind == "default":
            dated_infos[idx] = _default_event_info(ev, is_past)
        elif kind in ("quiz", "web"):
            dated_infos[idx] = s2[("dated", idx)]
        else:
            status_data = assign_statuses.get(meta["id"])
            if status_data is None:
                dated_web_retries.append((idx, ev, is_past))
            else:
                info = _default_event_info(ev, is_past)
                info["status"] = _dated_assign_status(status_data, meta, ev, is_past)
                info.update(_assign_state_from_status(status_data, meta, now))
                dated_infos[idx] = info

    # 3. Filter undated assignments, then fetch section names only for courses with undated items to show.
    undated_api_items = []
    # A course the service left out (None) has its whole index page read instead.
    undated_failed_by_course = {
        c["id"]: (c, None) for c in raw_courses if c["id"] not in course_assigns
    }
    for course, a in undated_candidates:
        status_data = assign_statuses.get(a["id"])
        if status_data is None:
            undated_failed_by_course.setdefault(course["id"], (course, []))[1].append(a)
            continue
        status = _undated_assign_status(status_data, a)
        if not include_all and "Submitted" in status:
            continue
        state = _assign_state_from_status(status_data, a, now)
        cmid = a["cmid"]
        undated_api_items.append(
            {
                "course_id": course["id"],
                "course_code": course.get("shortname", ""),
                "course_name": course.get("fullname", ""),
                "section": None,
                "name": html.unescape(a.get("name") or "").strip(),
                "type": "assign",
                "status": status,
                "grade": _parse_index_grade(status_data, a),
                "url": f"https://{LMS_DOMAIN}/mod/assign/view.php?id={cmid}",
                **state,
                "_cmid": cmid,
            }
        )

    needed_cmids_by_course = {}
    for item in undated_api_items:
        needed_cmids_by_course.setdefault(item["course_id"], set()).add(item["_cmid"])

    section_maps = {}
    courses_needing_sections = []
    for cid, cmids in needed_cmids_by_course.items():
        cached = None if refresh else cache.get(("assign sections", cid))
        if cached is not None and cmids <= set(cached):
            section_maps[cid] = cached
        else:
            courses_needing_sections.append(cid)

    def fetch_sections(cid):
        try:
            contents = api_call(
                "core_course_get_contents",
                {"courseid": cid, "options": [{"name": "excludecontents", "value": 1}]},
            )
            sec_map = _course_section_map(contents)
            cache.put(("assign sections", cid), sec_map, STATIC_TTL)
            return sec_map
        except (MobileError, requests.RequestException) as exc:
            if mobile.is_service_error(exc):
                raise
            return {}

    def fallback_undated_course(course, failed_assigns):
        if aborted.is_set():
            raise first_error or MobileError("aborted", service=True)
        try:
            items, _ = _read_course_index(client, course, include_all)
            if failed_assigns is not None:
                failed_cmids = {a["cmid"] for a in failed_assigns}
                items = [it for it in items if _cmid(it.get("url")) in failed_cmids]
            return [_enrich_undated_assignment(client, it) for it in items]
        except SessionExpired as exc:
            record_abort(exc)
            raise

    if courses_needing_sections or dated_web_retries or undated_failed_by_course:
        with ThreadPoolExecutor(max_workers=8) as pool:
            stage3 = {}
            for cid in courses_needing_sections:
                stage3[pool.submit(fetch_sections, cid)] = ("sec", cid)
            for idx, ev, is_past in dated_web_retries:
                stage3[pool.submit(enrich_web, ev, is_past)] = ("dated", idx)
            for cid, (course, failed_assigns) in undated_failed_by_course.items():
                stage3[pool.submit(fallback_undated_course, course, failed_assigns)] = (
                    "undated",
                    cid,
                )
            s3 = run_futures(pool, stage3)

        for cid in courses_needing_sections:
            section_maps[cid] = s3[("sec", cid)]
        for idx, _, _ in dated_web_retries:
            dated_infos[idx] = s3[("dated", idx)]
        fallback_undated = [it for cid in undated_failed_by_course for it in s3[("undated", cid)]]
    else:
        fallback_undated = []

    enriched_results = [
        ((ev, dated_infos[idx]), action_req_date, action_req_ts)
        for idx, (_, ev, _, action_req_date, action_req_ts, _) in enumerate(dated_plan)
    ]
    dated_events = _format_dated_events(enriched_results, now)

    # The service lists assignments by ID. Put them in course page order, as the index does.
    page_order = {cid: {cmid: i for i, cmid in enumerate(m)} for cid, m in section_maps.items()}
    course_order = {course["id"]: i for i, course in enumerate(raw_courses)}
    undated_api_items.sort(
        key=lambda item: (
            course_order[item["course_id"]],
            page_order[item["course_id"]].get(item["_cmid"], len(page_order[item["course_id"]])),
        )
    )
    undated_events = []
    for item in undated_api_items:
        cmid = item.pop("_cmid")
        item["section"] = section_maps[item["course_id"]].get(cmid) or "General"
        undated_events.append(item)
    undated_events.extend(fallback_undated)
    if undated_events:
        _sort_undated_events(undated_events)

    return _timeline_response(days, past, past_limit, future_limit, dated_events, undated_events)


def _get_timeline_web(client, days, past, include_all, refresh, now, past_limit, future_limit):
    # 1. LMS answers one request per session at a time, so ask for everything it can batch.
    dated_courses = cache.ids("all dated")
    month_calls = _month_calls(past_limit, now) if past > 0 else []
    first_events, courses_data, *optional = client.call_ajax_batch(
        [
            _action_events_call(now, future_limit),
            (
                "core_course_get_enrolled_courses_by_timeline_classification",
                {"classification": "all", "limit": 0},
            ),
            *month_calls,
            *(("core_courseformat_get_state", {"courseid": cid}) for cid in dated_courses),
        ]
    )
    for required in (first_events, courses_data):
        if isinstance(required, RuntimeError):
            raise required
    states = dict(zip(dated_courses, optional[len(month_calls) :], strict=True))
    raw_courses = (courses_data or {}).get("courses", [])
    undated_events, index_statuses = _course_indexes(client, raw_courses, states, include_all)

    # 2. Split upcoming and past events
    future_raw = _fetch_more_action_events(
        lambda fn, args: client.call_ajax(fn, args), first_events, now, future_limit
    )
    past_raw = _past_events(optional[: len(month_calls)], past_limit, now)

    # 3. Group and prioritize dated events by (modulename, instance)
    dated_items = _group_dated_events(future_raw, past_raw)

    # 4. Enrich dated events concurrently (SEB check + Status)
    with ThreadPoolExecutor(max_workers=8) as pool:
        enriched_results = list(
            pool.map(
                lambda item: (
                    _enrich_single_event(
                        client, item[0], item[1], index_statuses.get(_cmid(item[0].get("url")))
                    ),
                    item[2],
                    item[3],
                ),
                dated_items,
            )
        )

    dated_events = _format_dated_events(enriched_results, now)

    # 5. Enrich undated assignments concurrently (can_submit / submission_state / opened date)
    if undated_events:
        with ThreadPoolExecutor(max_workers=8) as pool:
            undated_events = list(
                pool.map(lambda u: _enrich_undated_assignment(client, u), undated_events)
            )
        _sort_undated_events(undated_events)

    return _timeline_response(days, past, past_limit, future_limit, dated_events, undated_events)


def get_timeline(client, days=7, past=0, include_all=False, refresh=False):
    now = int(time.time())
    future_limit = now + max(days, 0) * 86400
    past_limit = now - max(past, 0) * 86400 if past > 0 else now
    if refresh:
        cache.forget("all dated", "opened", "assign sections")

    if protection() is None:
        try:
            return _get_timeline_api(
                client, days, past, include_all, refresh, now, past_limit, future_limit
            )
        except (MobileError, requests.RequestException) as exc:
            log.warning(
                "Mobile API failed for timeline (%s). Used the web session.", mobile.reason(exc)
            )
    return _get_timeline_web(
        client, days, past, include_all, refresh, now, past_limit, future_limit
    )
