"""Cached facts expire, can be bypassed and never hide a dead session."""

from unittest.mock import Mock

import pytest

from lms_telkom_mcp.core import cache
from lms_telkom_mcp.core.client import LMSClient
from lms_telkom_mcp.core.responses import SessionExpired
from lms_telkom_mcp.services import courses

from .test_course import FakeResponse

BODY = '<ul class="teachers"><a>A LECTURER</a></ul>'


def test_entries_expire(monkeypatch):
    now = 100.0
    monkeypatch.setattr(cache.time, "monotonic", lambda: now)
    cache.put(("kind", 1), "value", 10)
    assert (cache.get(("kind", 1)), cache.ids("kind")) == ("value", [1])
    now = 110.0
    assert (cache.get(("kind", 1)), cache.ids("kind")) == (None, [])


def test_lecturers_are_reused_until_refresh_and_failures_are_not_kept():
    lms = Mock()
    lms.get.side_effect = OSError
    assert courses.fetch_lecturers_for_course(lms, 1) == (1, [])
    lms.get.side_effect = None
    lms.get.return_value = FakeResponse(status_code=200, url="", text=BODY)
    for _ in range(2):
        assert courses.fetch_lecturers_for_course(lms, 1) == (1, ["A LECTURER"])
    assert lms.get.call_count == 2
    courses.fetch_lecturers_for_course(lms, 1, refresh=True)
    assert lms.get.call_count == 3


def test_sesskey_is_shared_between_clients_and_dropped_when_rejected(monkeypatch):
    dashboard = Mock(return_value=FakeResponse(status_code=200, url="", text='"sesskey":"k1"'))
    monkeypatch.setattr(LMSClient, "get", dashboard)
    reply = FakeResponse(status_code=200, url="", text="")
    reply.json = lambda: [{"error": False, "data": 1}]
    monkeypatch.setattr(LMSClient, "post", Mock(return_value=reply))
    assert [LMSClient("token").call_ajax("read") for _ in range(2)] == [1, 1]
    assert dashboard.call_count == 1
    LMSClient("other").call_ajax("read")
    assert dashboard.call_count == 2
    # Validation and writes must ask Moodle, never the cache.
    LMSClient("token").get_sesskey()
    assert dashboard.call_count == 3
    monkeypatch.setattr(LMSClient, "post", Mock(side_effect=SessionExpired))
    with pytest.raises(SessionExpired):
        LMSClient("token").call_ajax("read")
    assert cache.ids("sesskey") == []


def test_switching_accounts_empties_the_cache(monkeypatch):
    def sign_in(token, user):
        page = f'"sesskey":"k" "userId":{user}'
        monkeypatch.setattr(
            LMSClient, "get", lambda *a, **k: FakeResponse(status_code=200, url="", text=page)
        )
        LMSClient(token).get_sesskey()

    sign_in("first", 1)
    cache.put(("review", 7, 90), "private", 60)
    sign_in("renewed", 1)
    assert cache.get(("review", 7, 90)) == "private"
    sign_in("other", 2)
    assert cache.get(("review", 7, 90)) is None
