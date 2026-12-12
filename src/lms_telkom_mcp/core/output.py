"""Track file side effects within one synchronous operation."""

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_started = ContextVar("file_started", default=False)


@contextmanager
def track_writes():
    marker = _started.set(False)
    try:
        yield _started.get
    finally:
        _started.reset(marker)


def open_output(path: Path):
    stream = path.open("wb")
    _started.set(True)
    return stream


def save_output(path: Path, data: bytes | str) -> None:
    with open_output(path) as stream:
        stream.write(data.encode() if isinstance(data, str) else data)
