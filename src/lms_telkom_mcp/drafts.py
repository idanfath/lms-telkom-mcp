"""Relay a bounded PUT into a Moodle draft. Only an explicit MCP call may finalize it."""

import hashlib
import mimetypes
import secrets
from dataclasses import dataclass
from threading import Lock
from time import monotonic

import anyio
import requests
from mcp.server.fastmcp.exceptions import ToolError

from .core.config import LMS_DOMAIN
from .services import assign


class Multipart:
    def __init__(self, request, filename, length, fields):
        mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        prepared = requests.Request(
            "POST",
            f"https://{LMS_DOMAIN}/",
            data=fields,
            files={"repo_upload_file": (filename, b"", mime)},
        ).prepare()
        self.content_type = prepared.headers["Content-Type"]
        self.prefix, end = prepared.body.rsplit(b"\r\n--", 1)
        self.suffix = b"\r\n--" + end
        self.stream = request.stream()
        self.length = length
        self.digest = hashlib.sha256()
        self.complete = False

    def __len__(self):
        return len(self.prefix) + self.length + len(self.suffix)

    def __iter__(self):
        yield self.prefix
        remaining = self.length
        while remaining:
            chunk = anyio.from_thread.run(anext, self.stream)
            if not chunk or len(chunk) > remaining:
                raise ValueError("Incomplete upload")
            remaining -= len(chunk)
            self.digest.update(chunk)
            yield chunk
        if anyio.from_thread.run(anext, self.stream):
            raise ValueError("Oversized upload")
        self.complete = True
        yield self.suffix


@dataclass
class Draft:
    cmid: int
    context: dict
    names: list[str]
    expires: float


class Drafts:
    def __init__(self):
        self.lock = Lock()
        self.entries = {}

    def take(self, cmid, ref):
        with self.lock:
            draft = self.entries.get(ref)
            if not draft or draft.cmid != cmid or draft.expires <= monotonic():
                raise ToolError("Unknown, expired or already used assignment draft.")
            return self.entries.pop(ref)

    def upload(self, client, request, cmid, filename, length, ref):
        if ref:
            draft = self.take(cmid, ref)
        else:
            draft = Draft(cmid, assign._get_draft_context(client, cmid), [], monotonic() + 1800)
        ctx = draft.context
        if ctx["form_data"].get("sesskey") != client.get_sesskey():
            raise ToolError("Assignment session changed. Recreate the draft.")
        if (
            0 < ctx["maxbytes"] < length
            or 0 < ctx["maxfiles"] <= len(draft.names)
            or filename in draft.names
        ):
            raise ToolError("Check file limits and duplicate names.")
        body = Multipart(request, filename, length, assign.draft_fields(client, ctx, filename))
        response = client.post(
            "/repository/repository_ajax.php?action=upload",
            data=body,
            headers={"Content-Type": body.content_type},
            allow_redirects=False,
            timeout=60,
        )
        if response.status_code != 200 or not body.complete:
            raise ToolError("Incomplete draft upload.")
        data = response.json()
        if (
            not isinstance(data, dict)
            or data.get("error")
            or data.get("event")
            or not data.get("file")
        ):
            raise ToolError("Moodle rejected the draft file.")
        draft.names.append(data["file"])
        new_ref = secrets.token_urlsafe(32)
        with self.lock:
            self.entries = {k: v for k, v in self.entries.items() if v.expires > monotonic()}
            if len(self.entries) >= 100:
                raise ToolError("Too many pending drafts.")
            self.entries[new_ref] = draft
        return {
            "draft_ref": new_ref,
            "cmid": cmid,
            "files": draft.names,
            "size": length,
            "sha256": body.digest.hexdigest(),
            "submitted": False,
        }

    def submit(self, client, cmid, ref):
        draft = self.take(cmid, ref)
        if draft.context["form_data"].get("sesskey") != client.get_sesskey():
            raise ToolError("Assignment session changed. Recreate the draft.")
        status = assign._finalize_submission(client, cmid, draft.context)
        return {"cmid": cmid, "files": draft.names, "status": status}
