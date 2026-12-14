import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from mcp.server.fastmcp.exceptions import ToolError

from ..core import cache
from ..core.config import LMS_DOMAIN
from ..core.content import open_activity
from ..core.responses import SessionExpired
from .assign import parse_assign_page_state
from .quiz import _parse_quiz_view_html

# LMS pages show campus time. The server may run in UTC.
CAMPUS_TZ = ZoneInfo("Asia/Jakarta")

# How long to trust which courses have undated work, and when assignments opened.
STATIC_TTL = 3 * cache.HOUR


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


def _fetch_more_action_events(client, first_page, timesortfrom, timesortto):
    batch = (first_page or {}).get("events", [])
    events = list(batch)
    while len(batch) == 50 and batch[-1].get("id"):
        page = client.call_ajax(*_action_events_call(timesortfrom, timesortto, batch[-1]["id"]))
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


def _enrich_single_event(client, ev, is_past, index_status=None):
    mod = ev.get("modulename", "").lower()
    url = ev.get("url", "")
    res = {
        "seb": None,
        "status": ev.get("action", {}).get("name", "Actionable") if not is_past else "Closed",
        "can_submit": None,
        "can_edit": None,
        "submission_state": None,
        "opened_date": None,
        "opens_date": None,
    }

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


def get_timeline(client, days=7, past=0, include_all=False, refresh=False):
    now = int(time.time())
    future_limit = now + max(days, 0) * 86400
    past_limit = now - max(past, 0) * 86400 if past > 0 else now

    # 1. LMS answers one request per session at a time, so ask for everything it can batch.
    if refresh:
        cache.forget("all dated", "opened")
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
    future_raw = _fetch_more_action_events(client, first_events, now, future_limit)
    past_raw = _past_events(optional[: len(month_calls)], past_limit, now)

    # 3. Group and prioritize dated events by (modulename, instance)
    # Prioritizes true deadlines (due, close) over action reminders (expectcompletionon)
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

    dated_items = []
    for key, items in events_by_instance.items():

        def _ev_priority(item):
            et = item[0].get("eventtype")
            if et == "due":
                return 0
            if et == "close":
                return 1
            if et == "expectcompletionon":
                return 2
            return 3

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

    dated_events = []
    for (ev, info), action_req_date, action_req_ts in enriched_results:
        ts = ev.get("timesort") or ev.get("timestart")
        dt_str = _campus_time(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"
        course_obj = ev.get("course", {})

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

    # Sort dated events chronologically
    dated_events.sort(key=lambda x: x["due_timestamp"] or 0)

    # 5. Enrich undated assignments concurrently (can_submit / submission_state / opened date)
    if undated_events:
        with ThreadPoolExecutor(max_workers=8) as pool:
            undated_events = list(
                pool.map(lambda u: _enrich_undated_assignment(client, u), undated_events)
            )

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
