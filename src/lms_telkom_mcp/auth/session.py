"""Serialize authentication and share only a validated token across calls."""

import os
from threading import Lock
from time import monotonic

from filelock import Timeout

from ..core.client import LMSClient
from ..core.responses import AccessDenied, SessionExpired
from .cache import SessionCache, valid_token
from .exam_mode import require_unblocked
from .oidc import LoginRequired, sign_in


def validate(token: str) -> bool:
    client = LMSClient(token)
    with client.session:
        try:
            client.get_sesskey()
        except SessionExpired:
            return False
    return True


class SessionManager:
    def __init__(self, cache: SessionCache | None = None):
        self.cache = cache or SessionCache()
        self._lock = Lock()
        self._token: str | None = None
        self._rejected: str | None = None
        self._next_attempt = 0.0
        self._warmed = False

    def _sign_in(self) -> str:
        require_unblocked()
        token = sign_in()
        if not valid_token(token) or not validate(token):
            raise LoginRequired
        self.cache.write(token)
        return token

    def validated_for_sync(self) -> str | None:
        """Check the latest on-disk session. Never start an OIDC exchange."""
        with self._lock, self.cache.lock():
            require_unblocked()
            saved = self.cache.read()
            if not saved or not validate(saved):
                return None
            require_unblocked()
            return saved

    def warm_up(self) -> None:
        """A process restart must never sign the browser out."""
        with self._lock:
            # Over HTTP this runs for every client, so only the first one checks LMS.
            if self._warmed or self._token or os.getenv("LMS_MOODLE_SESSION") is not None:
                return
            self._warmed = True
            try:
                with self.cache.lock():
                    saved = self.cache.read()
                    if saved and validate(saved):
                        self._token = saved
            except (OSError, AccessDenied, ValueError):
                # The next tool call can retry validation with normal error reporting.
                return

    def get(self, expired: str | None = None) -> str:
        with self._lock:
            if self._token and self._token != expired:
                return self._token
            if expired:
                self._rejected = expired
                self._token = None
            # Explicit env injection is isolated from local accounts and never persisted.
            override = os.getenv("LMS_MOODLE_SESSION")
            if override is not None:
                if not valid_token(override) or override == self._rejected:
                    raise LoginRequired
                self._token = override
                return override
            try:
                with self.cache.lock():
                    saved = self.cache.read()
                    if saved and saved != self._rejected and validate(saved):
                        self._token = saved
                    else:
                        # A burst of expired calls must not repeat SSO for each caller.
                        if monotonic() < self._next_attempt:
                            raise LoginRequired
                        try:
                            self._token = self._sign_in()
                        except LoginRequired:
                            self._next_attempt = monotonic() + 30
                            raise
            except (Timeout, AccessDenied, OSError, ValueError) as exc:
                raise LoginRequired from exc
            return self._token

    def invalidate(self, token: str) -> None:
        with self._lock:
            if self._token == token:
                self._token = None
                self._rejected = token
