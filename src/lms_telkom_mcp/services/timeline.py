import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from ..core.config import LMS_DOMAIN
from ..core.responses import SessionExpired
from .assign import parse_assign_page_state

# LMS pages show campus time. The server may run in UTC.
CAMPUS_TZ = ZoneInfo("Asia/Jakarta")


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


def _fetch_action_events(client, timesortfrom, timesortto, limit=50):
    events = []
    after_id = 0
    while True:
        params = {
            "timesortfrom": timesortfrom,
            "timesortto": timesortto,
            "limitnum": min(limit, 50),
        }
        if after_id > 0:
            params["aftereventid"] = after_id

        res = client.call_ajax("core_calendar_get_action_events_by_timesort", params)
        batch = res.get("events", []) if res else []
        if not batch:
            break
        events.extend(batch)
        if len(batch) < 50:
            break
        after_id = batch[-1].get("id", 0)
        if not after_id:
            break
    return events


def _fetch_monthly_events(client, past_limit, now):
    # Determine which months overlap [past_limit, now]
    start_dt = _campus_time(past_limit)
    end_dt = _campus_time(now)

    year_months = set()
    cur_y, cur_m = start_dt.year, start_dt.month
    while (cur_y < end_dt.year) or (cur_y == end_dt.year and cur_m <= end_dt.month):
        year_months.add((cur_y, cur_m))
        cur_m += 1
        if cur_m > 12:
            cur_m = 1
            cur_y += 1

    events = []
    for y, m in sorted(year_months):
        try:
            res = client.call_ajax(
                "core_calendar_get_calendar_monthly_view", {"year": y, "month": m}
            )
            for w in res.get("weeks", []):
                for d in w.get("days", []):
                    for ev in d.get("events", []):
                        t = ev.get("timestart")
                        # Only keep relevant deadline event types
                        if t and past_limit <= t <= now and ev.get("eventtype") in ("due", "close"):
                            events.append(ev)
        except SessionExpired:
            raise
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            # Optional enrichment can fail independently of the main result.
            continue
    return events


def _enrich_single_event(client, ev, is_past):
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

    try:
        r = client.get(url, timeout=10)
        text = r.text
        soup = BeautifulSoup(text, "html.parser")

        if mod == "quiz":
            is_seb = bool(
                "quizaccess_seb" in text
                or "Safe Exam Browser" in text
                or soup.find("a", href=re.compile(r"(\.seb|seb://)"))
            )
            res["seb"] = is_seb

            # Check status
            table = soup.find("table", class_="generaltable")
            if table and "Finished" in table.get_text():
                grade_match = re.search(
                    r"Grade\s*\|\s*([\d\.]+\s*out of\s*[\d\.]+)", table.get_text()
                )
                if grade_match:
                    res["status"] = f"Finished ({grade_match.group(1)})"
                else:
                    res["status"] = "Finished"
            elif "re-attempt" in text.lower():
                res["status"] = "Finished"
            elif soup.find("button", string=re.compile(r"Attempt quiz", re.IGNORECASE)):
                res["status"] = "Attempt quiz"
            elif is_past:
                res["status"] = "Closed"

        elif mod == "assign":
            sub_table = soup.find("table", class_="generaltable")
            if sub_table:
                t_str = sub_table.get_text()
                if "Submitted for grading" in t_str:
                    res["status"] = "Submitted (Graded)" if "Graded" in t_str else "Submitted"
                elif "No submission" in t_str or "No submissions have been made yet" in t_str:
                    res["status"] = "No submission"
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

    except SessionExpired:
        raise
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


def _fetch_undated_course_assignments(client, course, include_all):
    cid = course["id"]
    undated = []
    try:
        r = client.get(f"/mod/assign/index.php?id={cid}", timeout=10)
        soup = BeautifulSoup(r.text, "html.parser")
        table = soup.find("table", class_="generaltable")
        if not table:
            return undated

        cur_section = ""
        for row in table.find_all("tr")[1:]:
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

            # Check if assignment has no due date
            if due == "-":
                is_submitted = "Submitted" in sub
                if include_all or not is_submitted:
                    a_tag = row.find("a")
                    link = (
                        a_tag["href"]
                        if a_tag and "href" in a_tag.attrs
                        else f"https://{LMS_DOMAIN}/course/view.php?id={cid}"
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
    except SessionExpired:
        raise
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        # Optional enrichment can fail independently of the main result.
        pass
    return undated


def get_timeline(client, days=7, past=0, include_all=False):
    now = int(time.time())
    future_limit = now + max(days, 0) * 86400
    past_limit = now - max(past, 0) * 86400 if past > 0 else now

    # 1. Fetch future action events
    future_raw = _fetch_action_events(client, now, future_limit)

    # 2. Fetch past monthly events if past > 0
    past_raw = _fetch_monthly_events(client, past_limit, now) if past > 0 else []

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
                lambda item: (_enrich_single_event(client, item[0], item[1]), item[2], item[3]),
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

    # 5. Fetch undated assignments from enrolled courses concurrently
    courses_data = client.call_ajax(
        "core_course_get_enrolled_courses_by_timeline_classification",
        {"classification": "all", "limit": 0},
    )
    raw_courses = courses_data.get("courses", []) if courses_data else []

    with ThreadPoolExecutor(max_workers=8) as pool:
        undated_nested = list(
            pool.map(
                lambda c: _fetch_undated_course_assignments(client, c, include_all), raw_courses
            )
        )

    undated_events = [item for sublist in undated_nested for item in sublist]

    # 6. Enrich undated assignments concurrently (can_submit / submission_state / opened date)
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
