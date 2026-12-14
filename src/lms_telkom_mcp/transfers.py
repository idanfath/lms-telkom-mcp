"""One-use file transfers on a separate HTTP listener."""

import asyncio
import hashlib
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from ipaddress import ip_address
from pathlib import Path, PureWindowsPath
from threading import Lock
from time import monotonic, time
from unicodedata import category
from urllib.parse import quote, urlsplit

import anyio
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import PositiveInt
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route, Router

from . import files, runtime
from .auth.exam_mode import ExamBlocked
from .auth.oidc import LoginRequired
from .core.client import LMSClient, _sanitize_filename_component
from .core.responses import SessionExpired
from .drafts import Drafts
from .files import local_path
from .runtime import SAVE, Result
from .services import downloads

MAX_BYTES = 30 * 1024 * 1024
TTL = 600
MAX_LINKS = 100
HOST = "127.0.0.1"
MARKER = ".lms-transfer"
KEEP = 7 * 24 * 60 * 60
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def _error(message: str, status: int) -> Response:
    return PlainTextResponse(message, status, HEADERS)


NOT_FOUND = _error("Not found", 404)


def _base_url(value: str) -> str:
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        address = None
        with suppress(ValueError):
            address = ip_address(host)
        if url.netloc.startswith("["):
            valid_host = address and re.fullmatch(r"\[[^\]]+\](?::[0-9]+)?", url.netloc)
        else:
            labels = host.encode("idna").decode().removesuffix(".").split(".")
            valid_host = all(
                re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                for label in labels
            )
        loopback = host == "localhost" or (address is not None and address.is_loopback)
        if (
            not valid_host
            or url.netloc.endswith(":")
            or url.username is not None
            or url.port == 0
            or any(c.isspace() or category(c) in ("Cc", "Cs") or c in "\\?#" for c in value)
            or re.search(r"%(?![a-fA-F0-9]{2})", url.path)
            or not (url.scheme == "https" or (url.scheme == "http" and loopback))
        ):
            raise ValueError
    except ValueError:
        raise ValueError(
            "LMS_PUBLIC_URL must be a valid HTTPS base URL (HTTP is allowed on loopback)."
        ) from None
    return value.rstrip("/")


@contextmanager
def _directory(path, *parts: str, dir_fd: int | None = None):
    fd = os.open(path, DIRECTORY_FLAGS, dir_fd=dir_fd)
    try:
        for part in parts:
            child = os.open(part, DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _download(root: Path, path: Path):
    with _directory(root, *path.parts[:-1]) as folder:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("Expected a regular file.")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream, info.st_size
    finally:
        os.close(fd)


@contextmanager
def _transfer_root(root: Path, kind: str):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _directory(root) as base:
        with suppress(FileExistsError):
            os.mkdir(kind, 0o700, dir_fd=base)
        with _directory(kind, dir_fd=base) as parent:
            yield parent


def _clean_old(root: Path) -> None:
    """Remove expired transfer folders, and only those carrying our marker."""
    cutoff = time() - KEEP
    for kind in ("uploads", "downloads"):
        with suppress(OSError), _transfer_root(root, kind) as parent:
            for name in os.listdir(parent):
                if re.fullmatch(r"[a-f0-9]{32}", name):
                    with suppress(OSError), _directory(name, dir_fd=parent) as folder:
                        marker = os.stat(MARKER, dir_fd=folder, follow_symlinks=False)
                        if stat.S_ISREG(marker.st_mode) and marker.st_mtime < cutoff:
                            shutil.rmtree(name, dir_fd=parent)


def _make_folder(root: Path, kind: str) -> Path:
    _clean_old(root)
    name = secrets.token_hex(16)
    try:
        with _transfer_root(root, kind) as parent:
            os.mkdir(name, 0o700, dir_fd=parent)
            with _directory(name, dir_fd=parent) as folder:
                os.close(
                    os.open(MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder)
                )
    except OSError:
        raise ToolError(f"Check permissions and symlinks under LMS_FILES_DIR/{kind}.") from None
    return Path(kind, name)


@dataclass
class Link:
    path: Path
    expires: float
    upload: bool
    busy: bool = False
    item: dict | None = None
    cmid: int | None = None
    draft_ref: str | None = None


class Transfers:
    def __init__(self, public_url: str):
        self.base_url = _base_url(public_url)
        self.root = local_path(".")
        self.drafts = Drafts()
        self.links: dict[str, Link] = {}
        self.lock = Lock()
        self.app = Router(
            [Route("/files/{token}", self)], redirect_slashes=False, default=NOT_FOUND
        )

    def _purge(self, now: float) -> None:
        for token, link in list(self.links.items()):
            if link.expires <= now and not link.busy:
                del self.links[token]

    def _issue(
        self, path: Path, *, upload: bool = False, item=None, cmid=None, draft_ref=None
    ) -> tuple[Path, str, str]:
        with self.lock:
            self._purge(monotonic())
            if len(self.links) >= MAX_LINKS:
                raise ToolError("Too many active transfer links. Wait for one to expire.")
            if upload and not cmid:
                path = _make_folder(self.root, "uploads") / path.name
            token = secrets.token_urlsafe(32)
            self.links[token] = Link(
                path, monotonic() + TTL, upload, item=item, cmid=cmid, draft_ref=draft_ref
            )
            expires_at = datetime.fromtimestamp(time() + TTL, UTC).isoformat()
        return path, f"{self.base_url}/files/{token}", expires_at

    def stream_link(self, item):
        name = _sanitize_filename_component(item["name"])
        try:
            _, url, expires = self._issue(Path(name), item=item.copy())
        except ToolError as exc:
            raise downloads.FileError(
                "Transfer link limit reached. Retry after using existing links."
            ) from exc
        target = shlex.quote(f"./lms-{secrets.token_hex(4)}/{name}")
        return {
            "url": url,
            "filename": name,
            "expires_at": expires,
            "curl": f"curl --fail-with-body --remove-on-error --globoff --create-dirs --output {target} {shlex.quote(url)}",
        }

    def download_link(self, file_path: str) -> Result:
        try:
            path = (self.root / file_path).relative_to(self.root)
            local_path(file_path)
            if not path.parts or any(part.startswith(".") for part in path.parts):
                raise ValueError
            path.name.encode()
            with _download(self.root, path) as (_, size):
                pass
        except (OSError, RuntimeError, ValueError, ToolError):
            raise ToolError(
                "Choose an existing regular file inside LMS_FILES_DIR without hidden components or symlinks."
            ) from None
        _, url, expires_at = self._issue(path)
        # LMS users choose the filename, so a new folder keeps it from replacing a client's file.
        target = shlex.quote(f"./lms-{secrets.token_hex(4)}/{path.name}")
        curl = f"curl --fail --globoff --create-dirs --output {target} {shlex.quote(url)}"
        return {
            "url": url,
            "filename": path.name,
            "size": size,
            "expires_at": expires_at,
            "curl": curl,
        }

    def make_folder(self) -> Path:
        return self.root / _make_folder(self.root, "downloads")

    def make_links(self, paths: list[str]) -> list[Result]:
        links = []
        for path in paths:
            try:
                links.append(self.download_link(path))
            except ToolError as exc:
                # The files are saved, so a missing link must not fail the download.
                links.append({"filename": Path(path).name, "error": str(exc)})
        return links

    def lms_create_upload_link(
        self, filename: str, cmid: PositiveInt | None = None, draft_ref: str | None = None
    ) -> Result:
        """Create a one-use PUT link. Supply cmid to stream to a Moodle draft without submitting.
        Use the PUT response's latest draft_ref to append a file or submit separately.
        Omit cmid for a server path retained for seven days.
        """
        if draft_ref is not None and (not cmid or not draft_ref):
            raise ToolError("Appending to a draft requires cmid and a nonempty draft_ref.")
        if (
            not filename
            or filename.startswith(".")
            or "/" in filename
            or "\\" in filename
            or PureWindowsPath(filename).drive
            or any(category(c) in ("Cc", "Cs") for c in filename)
        ):
            raise ToolError(
                "Provide a plain filename without path separators, control characters or a leading dot."
            )
        path, url, expires_at = self._issue(
            Path(filename), upload=True, cmid=cmid, draft_ref=draft_ref
        )
        curl = f"curl --fail --globoff -T {shlex.quote('./' + filename)} {shlex.quote(url)}"
        return {
            "url": url,
            "method": "PUT",
            "max_bytes": MAX_BYTES,
            "expires_at": expires_at,
            "curl": curl,
            **({"cmid": cmid} if cmid else {"path": path.as_posix()}),
        }

    def _claim(self, token: str, method: str) -> Link | None:
        with self.lock:
            now = monotonic()
            self._purge(now)
            link = self.links.get(token)
            if link is None or link.expires <= now or link.busy:
                return None
            if method not in (("PUT",) if link.upload else ("GET", "HEAD")):
                return None
            if method == "GET":
                del self.links[token]
            elif method == "PUT":
                link.busy = True
            return link

    async def __call__(self, scope, receive, send) -> None:
        token = scope["path_params"]["token"]
        request = Request(scope, receive)
        link = self._claim(token, request.method)
        if link is None:
            await NOT_FOUND(scope, receive, send)
        elif link.upload:
            response = None
            try:
                with anyio.move_on_after(link.expires - monotonic()):
                    if link.cmid:
                        response = await self._draft_upload(request, link)
                    else:
                        response = await self._upload(request, link.path)
            finally:
                with self.lock:
                    if response is not None and response.status_code == 200:
                        del self.links[token]
                    else:
                        link.busy = False
            await (response or NOT_FOUND)(scope, receive, send)
        elif link.item:
            await self._relay(link, request, scope, receive, send)
        else:
            with ExitStack() as stack:
                try:
                    stream, size = stack.enter_context(_download(self.root, link.path))
                except OSError:
                    await NOT_FOUND(scope, receive, send)
                    return
                headers = {
                    **HEADERS,
                    "Content-Length": str(size),
                    "Content-Disposition": f"attachment; filename*=UTF-8''{quote(link.path.name, safe='')}",
                }
                if request.method == "GET":
                    response = StreamingResponse(
                        _chunks(stream), headers=headers, media_type="application/octet-stream"
                    )
                else:
                    response = Response(headers=headers, media_type="application/octet-stream")
                await response(scope, receive, send)

    async def _draft_upload(self, request, link):
        try:
            length = int(request.headers.get("content-length", "0"))
            if length <= 0:
                return _error("A positive Content-Length is required", 411)
            if length > MAX_BYTES:
                return _error("File too large", 413)
            result = await runtime.run(
                self.drafts.upload, request, link.cmid, link.path.name, length, link.draft_ref
            )
            return JSONResponse(result, headers=HEADERS)
        except (ValueError, ClientDisconnect):
            return _error("Invalid upload", 400)
        except ToolError:
            return _error(
                "Draft upload failed. Check session, assignment limits and draft reference. No submission made.",
                502,
            )

    async def _relay(self, link, request, scope, receive, send):
        headers = {
            **HEADERS,
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(link.path.name, safe='')}",
        }
        if request.method == "HEAD":
            response = Response(headers=headers, media_type="application/octet-stream")
            del response.headers["content-length"]
            await response(scope, receive, send)
            return
        with ExitStack() as stack:

            def open_remote():
                token = runtime.sessions.get()
                for attempt in range(2):
                    client = LMSClient(token)
                    stack.enter_context(client.session)
                    try:
                        return stack.enter_context(downloads.open_file(client, link.item))
                    except SessionExpired:
                        if attempt:
                            runtime.sessions.invalidate(token)
                            raise
                        token = runtime.sessions.get(expired=token)

            def restore():
                # Nothing was sent, so the same link may be tried again until it expires.
                with self.lock:
                    self.links[request.path_params["token"]] = link

            try:
                upstream = await anyio.to_thread.run_sync(open_remote)
            except (LoginRequired, SessionExpired, ExamBlocked):
                restore()
                await _error("LMS session unavailable", 403)(scope, receive, send)
                return
            except (downloads.AccessDenied, downloads.FileError, OSError, ValueError) as exc:
                restore()
                await _error(downloads.failure(exc), 502)(scope, receive, send)
                return
            size = upstream.headers.get("Content-Length", "")
            if size.isascii() and size.isdecimal() and not upstream.headers.get("Content-Encoding"):
                headers["Content-Length"] = size
            response = StreamingResponse(
                upstream.iter_content(65536), headers=headers, media_type="application/octet-stream"
            )
            await response(scope, receive, send)

    async def _upload(self, request: Request, path: Path) -> Response:
        try:
            declared = request.headers.get("content-length")
            length = int(declared) if declared is not None else None
            if length is not None and length > MAX_BYTES:
                return _error("File too large", 413)
            if length is not None and length <= 0:
                return _error("Empty or incomplete upload", 400)
            with _directory(self.root, *path.parts[:-1]) as folder:
                temp = ".partial-" + secrets.token_hex(16)
                fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder)
                try:
                    size, digest = 0, hashlib.sha256()
                    with os.fdopen(fd, "wb") as stream:
                        async for chunk in request.stream():
                            size += len(chunk)
                            if size > MAX_BYTES:
                                return _error("File too large", 413)
                            await anyio.to_thread.run_sync(stream.write, chunk)
                            digest.update(chunk)
                    if not size or (length is not None and size != length):
                        return _error("Empty or incomplete upload", 400)
                    # Publish atomically without replacing an existing destination.
                    os.link(
                        temp, path.name, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False
                    )
                finally:
                    with suppress(FileNotFoundError):
                        os.unlink(temp, dir_fd=folder)
            return JSONResponse(
                {"path": path.as_posix(), "size": size, "sha256": digest.hexdigest()},
                headers=HEADERS,
            )
        except (ValueError, ClientDisconnect):
            return _error("Invalid or incomplete upload", 400)
        except FileExistsError:
            return _error("Upload destination already exists", 409)
        except OSError:
            return _error("Could not save upload", 500)


async def _chunks(stream):
    while chunk := await anyio.to_thread.run_sync(stream.read, 64 * 1024):
        yield chunk


class _Server(uvicorn.Server):
    # One signal handler covers both listeners.
    capture_signals = staticmethod(nullcontext)


def serve_http(mcp: FastMCP, transfers: Transfers, mcp_port: int, files_port: int) -> None:
    files.transfers = transfers
    files.make_links, files.make_folder = transfers.make_links, transfers.make_folder
    _clean_old(transfers.root)
    mcp.add_tool(transfers.lms_create_upload_link, annotations=SAVE)
    apps = (mcp.streamable_http_app(), transfers.app)
    servers = [
        _Server(
            uvicorn.Config(
                app, access_log=False, proxy_headers=False, ws="none", timeout_graceful_shutdown=5
            )
        )
        for app in apps
    ]

    def stop(*_):
        for server in servers:
            server.should_exit = True

    async def run(sockets):
        tasks = [
            asyncio.create_task(server.serve([sock]))
            for server, sock in zip(servers, sockets, strict=True)
        ]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        stop()
        await asyncio.gather(*tasks)

    with ExitStack() as stack:
        sockets = []
        for port in (mcp_port, files_port):
            sock = stack.enter_context(socket.socket())
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((HOST, port))
                sock.listen()
            except OSError as exc:
                raise OSError(f"Could not bind {HOST}:{port}: {exc.strerror}") from None
            sockets.append(sock)
        for sig in (signal.SIGINT, signal.SIGTERM):
            stack.callback(signal.signal, sig, signal.signal(sig, stop))
        asyncio.run(run(sockets))
