from concurrent.futures import ThreadPoolExecutor

from bs4 import BeautifulSoup

from ..core.config import LMS_DOMAIN
from ..core.responses import SessionExpired


def fetch_lecturers_for_course(client, course_id):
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
        return course_id, teachers
    except SessionExpired:
        raise
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return course_id, []


def get_enrolled_courses(client, limit=48):
    data = client.call_ajax(
        "core_course_get_enrolled_courses_by_timeline_classification",
        {"offset": 0, "limit": limit, "classification": "all", "sort": "fullname"},
    )
    raw_courses = data.get("courses", []) if data else []

    with ThreadPoolExecutor(max_workers=5) as pool:
        lecturer_results = dict(
            pool.map(lambda c: fetch_lecturers_for_course(client, c["id"]), raw_courses)
        )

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
