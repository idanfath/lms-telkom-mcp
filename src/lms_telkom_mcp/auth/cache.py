"""Private, atomic cache for one LMS account per local user."""

import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from filelock import FileLock

from ..core.config import CACHE_DIR


def valid_token(value: str) -> bool:
    return bool(
        value and value.isascii() and value.isprintable() and not set(value) & set(' ;,"\\')
    )


class SessionCache:
    def __init__(self, root: Path = CACHE_DIR, name: str = "session"):
        self.root = root
        self.path = root / name

    def lock(self) -> FileLock:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.chmod(0o700)
        return FileLock(self.root / "auth.lock", timeout=35)

    def read(self) -> str | None:
        try:
            value = self.path.read_text(encoding="ascii").strip()
        except (FileNotFoundError, UnicodeError):
            return None
        return value if valid_token(value) else None

    def write(self, token: str) -> None:
        if not valid_token(token):
            raise ValueError("Invalid LMS session.")
        with NamedTemporaryFile(dir=self.root, delete=False) as tmp:
            try:
                tmp.write(token.encode("ascii"))
                tmp.close()
                os.replace(tmp.name, self.path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
