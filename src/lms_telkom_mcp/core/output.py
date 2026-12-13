"""Track file side effects within one synchronous operation."""

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from tempfile import NamedTemporaryFile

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


@contextmanager
def atomic_download(path: Path):
    """Preserve any previous file if an upstream stream ends in an error."""
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            yield stream
            stream.close()
            temp.replace(path)
            _started.set(True)
        finally:
            temp.unlink(missing_ok=True)
