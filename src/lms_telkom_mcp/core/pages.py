"""Reuse recently fetched LMS pages that change slowly. Deadlines and status pages don't belong here."""

import zlib
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from . import cache


@dataclass
class Page:
    """The parts of a response that page parsers read."""

    text: str
    url: str
    status_code: int = 200
    headers: dict = field(default_factory=dict)
    history: tuple = ()


def load(key):
    from ..auth.exam_mode import protection

    # During an exam the cache must not reveal more than the LMS itself would.
    if (saved := cache.get(key)) is None or protection():
        return None
    body, url = saved
    return Page(zlib.decompress(body).decode(), url)


def save(key, response, ttl):
    cache.put(key, (zlib.compress(response.text.encode()), response.url), ttl)


def get(client, path, ttl, refresh=False):
    key = ("page", path)
    if not refresh and (page := load(key)):
        return page
    response = client.get(path)
    # A redirect means Moodle answered with something else, such as a notice.
    if response.status_code == 200 and urlsplit(response.url).path == urlsplit(path).path:
        save(key, response, ttl)
    return response
