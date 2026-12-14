import logging
from concurrent.futures import ThreadPoolExecutor

import requests
from bs4 import BeautifulSoup

from ..auth.exam_mode import protection
from ..core import cache, mobile
from ..core.config import LMS_DOMAIN
from ..core.mobile import MobileError
from ..core.responses import SessionExpired

log = logging.getLogger(__name__)
LECTURERS_TTL = 3 * cache.DAY


def fetch_lecturers_for_course(client, course_id, refresh=False):
    key = ("lecturers", course_id)
    if not refresh and (known := cache.get(key)) is not None:
        return course_id, known
    try:
        r_info = client.get(f"/course/info.php?id={course_id}", timeout=10)
        soup = BeautifulSoup(r_info.text, "html.parser")
        ul = soup.find("ul", class_="teachers")
        teachers = []
        if ul:
            for a in ul.find_all("a"):
                name = a.get_text(strip=True)
                if name:
                    teachers.append(name)
        cache.put(key, teachers, LECTURERS_TTL)
        return course_id, teachers
    except SessionExpired:
        raise
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return course_id, []


def _format_courses(raw_courses, lecturer_results):
    course_list = []
    for c in raw_courses:
        cid = c["id"]
        lecturers = lecturer_results.get(cid, [])
        course_list.append(
            {
                "id": cid,
                "code": c.get("shortname", ""),
                "name": c.get("fullname", ""),
                "category": c.get("coursecategory", ""),
                "url": f"https://{LMS_DOMAIN}/course/view.php?id={cid}",
                "lecturers": lecturers,
            }
        )
    return course_list


def _get_enrolled_courses_api(client, limit=48, refresh=False):
    data = mobile.call(
        client,
        "core_course_get_enrolled_courses_by_timeline_classification",
        {"offset": 0, "limit": limit, "classification": "all", "sort": "fullname"},
    )
    raw_courses = data.get("courses", []) if data else []

    lecturer_results = {}
    missing = []
    for c in raw_courses:
        cid = c["id"]
        known = None if refresh else cache.get(("lecturers", cid))
        if known is not None:
            lecturer_results[cid] = known
        else:
            missing.append(cid)

    if missing:
        fields_data = mobile.call(
            client,
            "core_course_get_courses_by_field",
            {"field": "ids", "value": ",".join(str(cid) for cid in missing)},
        )
        # Only cache courses Moodle actually answered with a contacts list;
        # omitted or partial courses stay uncached and fall back to [].
        for course in (fields_data or {}).get("courses", []):
            cid = course.get("id")
            if cid is None or "contacts" not in course:
                continue
            teachers = [
                name
                for contact in (course.get("contacts") or [])
                if (name := (contact.get("fullname") or "").strip())
            ]
            lecturer_results[cid] = teachers
            cache.put(("lecturers", cid), teachers, LECTURERS_TTL)

    return _format_courses(raw_courses, lecturer_results)


def _get_enrolled_courses_web(client, limit=48, refresh=False):
    data = client.call_ajax(
        "core_course_get_enrolled_courses_by_timeline_classification",
        {"offset": 0, "limit": limit, "classification": "all", "sort": "fullname"},
    )
    raw_courses = data.get("courses", []) if data else []

    with ThreadPoolExecutor(max_workers=5) as pool:
        lecturer_results = dict(
            pool.map(lambda c: fetch_lecturers_for_course(client, c["id"], refresh), raw_courses)
        )

    return _format_courses(raw_courses, lecturer_results)


def get_enrolled_courses(client, limit=48, refresh=False):
    if protection() is None:
        try:
            return _get_enrolled_courses_api(client, limit=limit, refresh=refresh)
        except (MobileError, requests.RequestException) as exc:
            log.warning(
                "Mobile API failed for courses (%s). Used the web session.", mobile.reason(exc)
            )
    return _get_enrolled_courses_web(client, limit=limit, refresh=refresh)
