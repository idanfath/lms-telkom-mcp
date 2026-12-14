"""Keep course files on disk, named by the content hash that Moodle sends as their ETag.

Every download still asks LMS first, so a replaced file has a new hash and is fetched again.
"""

import hashlib
import os
import re
import time
from contextlib import suppress
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from requests.structures import CaseInsensitiveDict

from ..core import cache
from ..core.config import CACHE_DIR

ROOT = CACHE_DIR / "files"
KEEP = 10 * cache.DAY
MAX_TOTAL = 2 * 1024**3
MAX_FILE = MAX_TOTAL // 4
# Course materials only, never submissions, feedback files or quiz media.
_MATERIAL = re.compile(
    r"/pluginfile\.php/\d+/(?:mod_resource|mod_folder|mod_page|mod_label|course|mod_assign/intro(?:attachment)?)/"
)


def _digest(response):
    match = re.fullmatch(r'(?:W/)?"([0-9a-f]{40})"', (response.headers or {}).get("ETag") or "")
    return match[1] if match and _MATERIAL.match(urlsplit(response.url).path) else None


def reuse(response):
    """Swap in the saved copy of this file, or save it while it streams to the caller."""
    digest = _digest(response)
    if not digest:
        return response
    path = ROOT / digest
    try:
        stream = path.open("rb")
    except OSError:
        return _Saving(response, digest)
    response.close()
    with suppress(OSError):
        os.utime(path)
    return _Saved(response, stream)


class _Saved:
    status_code = 200

    def __init__(self, response, stream):
        self.url = response.url
        self.headers = CaseInsensitiveDict(response.headers)
        self.headers.pop("Content-Encoding", None)
        self.headers["Content-Length"] = str(os.fstat(stream.fileno()).st_size)
        self._stream = stream

    def iter_content(self, chunk_size=65536):
        while chunk := self._stream.read(chunk_size):
            yield chunk

    def close(self):
        self._stream.close()


class _Saving:
    def __init__(self, response, digest):
        self._response = response
        self._digest = digest
        self._temp = None

    def __getattr__(self, name):
        return getattr(self._response, name)

    def _drop(self):
        temp, self._temp = self._temp, None
        if temp:
            with suppress(OSError):
                temp.close()
            with suppress(OSError):
                os.unlink(temp.name)

    def iter_content(self, chunk_size=65536):
        size, check = 0, hashlib.sha1(usedforsecurity=False)
        # A full or read-only disk must never break the download itself.
        with suppress(OSError):
            ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._temp = NamedTemporaryFile(  # noqa: SIM115 - closed by _drop
                dir=ROOT, prefix="partial-", delete=False
            )
        for chunk in self._response.iter_content(chunk_size):
            size += len(chunk)
            if self._temp:
                try:
                    if size > MAX_FILE:
                        raise OSError("Too large to keep.")
                    self._temp.write(chunk)
                    check.update(chunk)
                except OSError:
                    self._drop()
            yield chunk
        if self._temp and check.hexdigest() == self._digest:
            with suppress(OSError):
                self._temp.close()
                os.replace(self._temp.name, ROOT / self._digest)
                self._temp = None
                _evict()
        self._drop()

    def close(self):
        self._drop()
        self._response.close()


def _evict():
    """Drop files unused for ten days, then the least recently used ones above the size limit."""
    entries = []
    for path in ROOT.iterdir():
        with suppress(OSError):
            info = path.stat()
            entries.append((info.st_mtime, info.st_size, path))
    total = sum(size for _, size, _ in entries)
    for used, size, path in sorted(entries, key=lambda entry: entry[0]):
        if used >= time.time() - KEEP and total <= MAX_TOTAL:
            break
        with suppress(OSError):
            path.unlink()
            total -= size
