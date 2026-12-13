"""Run synchronous LMS operations off the event loop with bounded retries."""

import json
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from functools import partial
from typing import Any

import anyio
import requests
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from .auth.exam_mode import ExamBlocked
from .auth.session import LoginRequired, SessionManager
from .core import client
from .core.output import track_writes
from .core.responses import AccessDenied, SessionExpired

Result = dict[str, Any]
READ = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True
)
SAVE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
)
CHANGE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True
)
SESSION_HELP = "Check ESTSAUTHPERSISTENT in your private config or environment. If using LMS_MOODLE_SESSION, replace it and restart."
sessions = SessionManager()


@asynccontextmanager
async def lifespan(server):
    # Tool discovery stays available even if a new login is required.
    async def warm_up():
        await anyio.to_thread.run_sync(sessions.warm_up)

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(warm_up)
        yield
        tasks.cancel_scope.cancel()


def _clean(value: Any, token: str) -> Any:
    if isinstance(value, str):
        return client.redact_html_secrets(value.replace(token, "[REDACTED]"))
    if isinstance(value, list):
        return [_clean(item, token) for item in value]
    if isinstance(value, dict):
        return {
            _clean(key, token): _clean(item, token)
            for key, item in value.items()
            if str(key).lower() not in {"sesskey", "moodlesession"}
        }
    return value


def _invoke(operation: Callable[..., Any], *args: Any, retry_safe: bool, **kwargs: Any) -> Any:
    token = sessions.get()
    for attempt in range(2):
        lms = client.LMSClient(token)
        with lms.session, track_writes() as wrote_files:
            try:
                result = operation(lms, *args, **kwargs)
            except SessionExpired:
                if attempt:
                    sessions.invalidate(token)
                    raise LoginRequired from None
                try:
                    token = sessions.get(expired=token)
                except ExamBlocked as exc:
                    detail = asdict(exc.block)
                    if not retry_safe or wrote_files():
                        detail["outcome"] = "Unknown. Check state before retrying."
                    raise ToolError(json.dumps(detail)) from None
                except LoginRequired:
                    if not retry_safe or wrote_files():
                        raise ToolError(
                            f"Outcome unknown. Check state before retrying. {SESSION_HELP}"
                        ) from None
                    raise
                if not retry_safe or wrote_files():
                    raise ToolError(
                        "Session renewed. Operation was not repeated. Check LMS and local files before retrying."
                    ) from None
                continue
            if isinstance(result, dict) and result.get("error"):
                raise ToolError("Moodle rejected the request. Check access and verify the result.")
            return _clean(result, token)


async def run(
    operation: Callable[..., Any], *args: Any, retry_safe: bool = False, **kwargs: Any
) -> Any:
    try:
        return await anyio.to_thread.run_sync(
            partial(_invoke, operation, *args, retry_safe=retry_safe, **kwargs)
        )
    except ExamBlocked as exc:
        raise ToolError(json.dumps(asdict(exc.block))) from None
    except LoginRequired:
        raise ToolError(SESSION_HELP) from None
    except AccessDenied:
        raise ToolError("Check course enrollment and access permissions.") from None
    except ToolError:
        raise
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "unknown"
        raise ToolError(
            f"LMS HTTP {status}. Check the activity or section ID and access. Verify state before retrying a write."
        ) from None
    except requests.RequestException:
        raise ToolError(
            "LMS request failed. Check connectivity and verify state before retrying."
        ) from None
    except OSError:
        raise ToolError("Check file paths and permissions inside LMS_FILES_DIR.") from None
    except Exception as exc:  # noqa: BLE001
        # Raw library exceptions can include authenticated URLs, HTML or AJAX bodies.
        if str(exc).startswith("No finished attempts"):
            raise ToolError("No finished quiz attempts to review.") from None
        if str(exc).startswith("Notification with ID"):
            raise ToolError("Notification not found among the latest 200 notifications.") from None
        if str(exc).startswith("Submission form not found"):
            raise ToolError(
                "Submission form unavailable. Check whether the assignment is open."
            ) from None
        raise ToolError(
            "LMS operation failed. Check the ID, session and access. Verify state before retrying a write."
        ) from None
