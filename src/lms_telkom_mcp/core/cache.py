"""Remember slow-changing LMS facts in memory. Never store submission status, grades or deadlines."""

import threading
import time

HOUR = 3600
DAY = 24 * HOUR

_lock = threading.Lock()
_entries = {}
_owner = None


def get(key):
    with _lock:
        value, expires = _entries.get(key, (None, 0))
        if expires > time.monotonic():
            return value
        _entries.pop(key, None)
        return None


def put(key, value, ttl):
    with _lock:
        now = time.monotonic()
        for old in [k for k, (_, expires) in _entries.items() if expires <= now]:
            del _entries[old]
        _entries[key] = (value, now + ttl)


def ids(kind):
    """The IDs stored under keys (kind, id)."""
    with _lock:
        now = time.monotonic()
        return [
            k[1]
            for k, (value, expires) in _entries.items()
            if k[0] == kind and expires > now and value is not None
        ]


def forget(*kinds):
    with _lock:
        for key in [k for k in _entries if k[0] in kinds]:
            del _entries[key]


def clear():
    global _owner
    with _lock:
        _entries.clear()
        _owner = None


def owner():
    with _lock:
        return _owner


def set_owner(user):
    """Start empty when the signed-in LMS account changes."""
    global _owner
    with _lock:
        if _owner not in (None, user):
            _entries.clear()
        _owner = user
