import asyncio
import hashlib
import os
import re
import shlex
import socket
import stat
import subprocess
import sys
import time
from contextlib import ExitStack
from datetime import UTC, datetime
from unittest.mock import patch

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp.exceptions import ToolError
from starlette.testclient import TestClient

from lms_telkom_mcp import files, server, transfers
from lms_telkom_mcp.server import mcp
from lms_telkom_mcp.services import assign, course

BASE = "https://files.example.org"
UPLOAD = "lms_create_upload_link"


@pytest.fixture
def links():
    return transfers.Transfers(BASE)


def assert_private(response):
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "no-referrer"


def test_roundtrip_and_submit(links, tmp_path):
    filename = "résumé de cours.pdf"
    payload = b"fake coursework"
    upload = links.lms_create_upload_link(filename)
    path = tmp_path / upload["path"]
    assert path.parts[-3] == "uploads"
    assert path.name == filename
    assert upload["method"] == "PUT"
    assert upload["max_bytes"] == 30 * 1024 * 1024
    assert shlex.split(upload["curl"])[-3:] == ["-T", "./" + filename, upload["url"]]
    assert (datetime.fromisoformat(upload["expires_at"]) - datetime.now(UTC)).total_seconds() == (
        pytest.approx(600, abs=5)
    )
    assert not path.exists()

    with TestClient(links.app) as client:
        result = client.put(upload["url"], content=payload)
        assert result.status_code == 200
        assert result.json() == {
            "path": upload["path"],
            "size": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
        }
        assert_private(result)
        assert client.put(upload["url"], content=b"another").status_code == 404
        assert path.read_bytes() == payload
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(path.parent.parent.stat().st_mode) == 0o700

        download = links.download_link(str(path))
        assert download["filename"] == filename
        assert download["size"] == len(payload)
        *_, output, target, url = shlex.split(download["curl"])
        assert (output, url) == ("--output", download["url"])
        assert re.fullmatch(r"\./lms-[0-9a-f]{8}/" + re.escape(filename), target)
        head = client.head(download["url"])
        assert head.status_code == 200 and head.content == b""
        result = client.get(download["url"])
        assert result.status_code == 200 and result.content == payload
        assert head.headers == result.headers
        assert head.headers["Content-Length"] == str(len(payload))
        assert (
            head.headers["Content-Disposition"]
            == "attachment; filename*=UTF-8''r%C3%A9sum%C3%A9%20de%20cours.pdf"
        )
        assert_private(result)
        assert client.get(download["url"]).status_code == 404
        assert client.head(download["url"]).status_code == 404

    with patch.object(assign, "submit_assignment", return_value={"status": "submitted"}) as submit:
        _, result = asyncio.run(
            mcp.call_tool("lms_submit_assignment", {"cmid": 42, "file_paths": [upload["path"]]})
        )
    assert result == {"status": "submitted"}
    assert submit.call_args.args[1:] == (42, [path])


@pytest.mark.parametrize(
    ("module", "function", "tool", "args"),
    [
        (course, "download_course_files", "lms_download_course_files", {"course_id": 7}),
        (server, "download_assignment", "lms_download_assignment_files", {"cmid": 42}),
    ],
)
def test_download_tools_return_links(monkeypatch, links, tmp_path, module, function, tool, args):
    saved, gone = tmp_path / "notes.pdf", tmp_path / "gone.pdf"
    saved.write_bytes(b"fake notes")
    result = {"status": "downloaded", "downloaded": [str(saved), str(gone)]}
    monkeypatch.setattr(module, function, lambda *_, **__: dict(result))

    def call():
        return asyncio.run(mcp.call_tool(tool, {**args, "download_all": True}))[1]

    assert call() == result
    monkeypatch.setattr(files, "make_links", links.make_links)
    link, missing = call()["links"]
    assert missing["filename"] == "gone.pdf" and "url" not in missing
    with TestClient(links.app) as client:
        assert client.get(link["url"]).content == b"fake notes"

    monkeypatch.setattr(transfers, "MAX_LINKS", 0)
    assert all("error" in item for item in call()["links"])


def test_linked_downloads_use_expiring_folders(monkeypatch, links, tmp_path):
    used = []

    def fake(*_, out_dir, **__):
        used.append(out_dir)
        return {"status": "list", "downloaded": []}

    def call(**args):
        asyncio.run(mcp.call_tool("lms_download_course_files", {"course_id": 7, **args}))
        return used[-1]

    monkeypatch.setattr(course, "download_course_files", fake)
    assert call(download_all=True) == tmp_path
    monkeypatch.setattr(files, "make_folder", links.make_folder)
    assert call() == tmp_path
    assert call(files=["a.pdf"], out_dir="TBA") == tmp_path / "TBA"
    assert not (tmp_path / "downloads").exists()
    first, second = call(files=["a.pdf"]), call(download_all=True)
    assert first != second
    assert first.parent == second.parent == tmp_path / "downloads"

    chosen = tmp_path / "TBA"
    chosen.mkdir()
    six_days, expired = time.time() - 6 * 86400, time.time() - 7 * 86400 - 60
    os.utime(first / transfers.MARKER, (expired, expired))
    os.utime(second / transfers.MARKER, (six_days, six_days))
    os.utime(chosen, (expired, expired))
    transfers._clean_old(tmp_path)
    assert not first.exists()
    assert second.is_dir() and chosen.is_dir()


def test_concurrent_claims(links, tmp_path):
    (tmp_path / "notes.txt").write_bytes(b"notes")
    download = links.download_link("notes.txt")
    upload = links.lms_create_upload_link("upload.txt")

    async def check():
        started, release = asyncio.Event(), asyncio.Event()

        async def body():
            yield b"first "
            started.set()
            await release.wait()
            yield b"upload"

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=links.app)) as client:
            downloads = await asyncio.gather(
                client.get(download["url"]), client.get(download["url"])
            )
            assert sorted(response.status_code for response in downloads) == [200, 404]
            active = asyncio.create_task(client.put(upload["url"], content=body()))
            await asyncio.wait_for(started.wait(), 5)
            try:
                assert (await client.put(upload["url"], content=b"second")).status_code == 404
            finally:
                release.set()
            assert (await active).status_code == 200

    asyncio.run(check())
    assert (tmp_path / upload["path"]).read_bytes() == b"first upload"


def test_expiry_purges_links_and_404s_match(monkeypatch, links, tmp_path):
    (tmp_path / "notes.txt").touch()
    monkeypatch.setattr(transfers, "MAX_LINKS", 2)
    monkeypatch.setattr(transfers, "monotonic", lambda: 0)
    expired = links.download_link("notes.txt")["url"]
    expired_upload = links.lms_create_upload_link("expired.txt")["url"]
    with pytest.raises(ToolError, match="Too many"):
        links.download_link("notes.txt")
    monkeypatch.setattr(transfers, "monotonic", lambda: 600)
    download = links.download_link("notes.txt")["url"]
    upload = links.lms_create_upload_link("notes.txt")["url"]
    assert len(links.links) == 2
    with TestClient(links.app) as client:
        missing = client.get(BASE + "/files/unknown")
        assert missing.status_code == 404
        assert_private(missing)
        assert client.get(download).status_code == 200
        for response in (
            client.get(expired),
            client.put(expired_upload, content=b"x"),
            client.get(download),
            client.get(upload),
            client.put(download, content=b"x"),
            client.request("OPTIONS", upload),
            client.post(BASE + "/mcp"),
            client.get(BASE + "/docs"),
            client.get(BASE + "/openapi.json"),
        ):
            assert (response.status_code, response.content, response.headers) == (
                missing.status_code,
                missing.content,
                missing.headers,
            )


def test_size_limit_and_failed_upload_retry(monkeypatch, links, tmp_path):
    monkeypatch.setattr(transfers, "MAX_BYTES", 8)
    upload = links.lms_create_upload_link("notes.txt")
    path = tmp_path / upload["path"]

    async def body():
        yield b"abcde"
        yield b"fghij"

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=links.app)) as client:
            for kwargs in (
                {"content": b"x", "headers": {"Content-Length": "9"}},
                {"content": body()},
                {"content": body(), "headers": {"Content-Length": "1"}},
            ):
                result = await client.put(upload["url"], **kwargs)
                assert result.status_code == 413
                assert_private(result)
                assert not list(path.parent.glob(".partial-*"))
                assert not path.exists()
            assert (await client.put(upload["url"], content=b"")).status_code == 400
            path.write_bytes(b"existing")
            assert (await client.put(upload["url"], content=b"replacement"[:8])).status_code == 409
            assert path.read_bytes() == b"existing"
            path.unlink()
            assert (await client.put(upload["url"], content=b"12345678")).status_code == 200

    asyncio.run(check())
    assert path.read_bytes() == b"12345678"
    assert not list(path.parent.glob(".partial-*"))


def test_aborted_upload_can_retry(links, tmp_path):
    upload = links.lms_create_upload_link("notes.txt")
    path = tmp_path / upload["path"]

    async def abort():
        events = iter(
            [
                {"type": "http.request", "body": b"partial", "more_body": True},
                {"type": "http.disconnect"},
            ]
        )
        sent = []

        async def receive():
            return next(events)

        async def send(event):
            sent.append(event)

        await links.app(
            {"type": "http", "method": "PUT", "path": httpx.URL(upload["url"]).path, "headers": []},
            receive,
            send,
        )
        assert sent[0]["status"] == 400

    asyncio.run(abort())
    assert not path.exists()
    assert not list(path.parent.glob(".partial-*"))
    with TestClient(links.app) as client:
        assert client.put(upload["url"], content=b"retry").status_code == 200


def test_download_rejects_traversal_symlinks_hidden_and_nonregular(links, tmp_path):
    outside = tmp_path.parent / "outside.txt"
    outside.write_bytes(b"private")
    target = tmp_path / "regular.txt"
    target.write_bytes(b"coursework")
    (tmp_path / "outside-link").symlink_to(outside)
    (tmp_path / "inside-link").symlink_to(target)
    (tmp_path / "dir-link").symlink_to(tmp_path, target_is_directory=True)
    hidden = tmp_path / ".quiz-cache"
    hidden.mkdir()
    (hidden / "quiz.html").touch()
    os.mkfifo(tmp_path / "pipe")

    for path in (
        "../outside.txt",
        str(outside),
        "outside-link",
        "inside-link",
        "dir-link/regular.txt",
        ".quiz-cache/quiz.html",
        ".quiz-cache/../regular.txt",
        ".",
        "missing",
        "pipe",
    ):
        with pytest.raises(ToolError, match="existing regular file"):
            links.download_link(path)

    download = links.download_link("regular.txt")
    target.unlink()
    target.symlink_to(outside)
    with TestClient(links.app) as client:
        assert client.head(download["url"]).status_code == 404
        assert client.get(download["url"]).status_code == 404


@pytest.mark.parametrize(
    "filename",
    ["", ".", "..", ".env", "../notes", "a/b", "a\\b", "C:notes", "a\x00b", "a\nb", "a\x85b"],
)
def test_invalid_upload_filenames(links, filename):
    with pytest.raises(ToolError, match="plain filename"):
        links.lms_create_upload_link(filename)


def test_upload_symlinks_and_cleanup(links, tmp_path):
    base = tmp_path / "uploads"
    target = tmp_path / "other"
    target.mkdir()
    base.symlink_to(target, target_is_directory=True)
    with pytest.raises(ToolError, match="symlinks"):
        links.lms_create_upload_link("notes.txt")
    base.unlink()

    upload = links.lms_create_upload_link("old.txt")
    owned = (tmp_path / upload["path"]).parent
    old = time.time() - transfers.KEEP - 60
    os.utime(owned / transfers.MARKER, (old, old))
    (owned / "link").symlink_to(target, target_is_directory=True)
    unused = base / ("f" * 32)
    unused.mkdir()
    foreign_marker = target / transfers.MARKER
    foreign_marker.touch()
    os.utime(foreign_marker, (old, old))
    (unused / transfers.MARKER).symlink_to(foreign_marker)
    os.utime(unused, (old, old))
    (base / ("e" * 32)).symlink_to(target, target_is_directory=True)

    fresh = links.lms_create_upload_link("new.txt")
    assert not owned.exists()
    assert unused.is_dir()
    assert target.is_dir()
    assert (base / ("e" * 32)).is_symlink()

    folder = (tmp_path / fresh["path"]).parent
    folder.rename(folder.with_name("moved"))
    folder.symlink_to(target, target_is_directory=True)
    with TestClient(links.app) as client:
        assert client.put(fresh["url"], content=b"x").status_code == 500
    assert list(target.iterdir()) == [foreign_marker]


@pytest.mark.parametrize(
    "base",
    [
        "",
        "files.example.org",
        "http://files.example.org",
        "file:///tmp",
        "https:///files.example.org",
        "https://files..example.org",
        "https://[::1]extra",
        "https://user@files.example.org",
        "https://files.example.org:65536",
        "https://files.example.org:bad",
        "https://files.example.org/?",
        "https://files.example.org/#",
        "https://files.example.org/bad%path",
        " https://files.example.org",
    ],
)
def test_invalid_public_url(links, base):
    with pytest.raises(ValueError, match="LMS_PUBLIC_URL"):
        transfers.Transfers(base)


@pytest.mark.parametrize("public_url", [None, BASE])
def test_stdio_tools_unchanged(tmp_path, public_url):
    async def check():
        env = {"LMS_MOODLE_SESSION": "", "LMS_FILES_DIR": str(tmp_path)}
        if public_url is not None:
            env["LMS_PUBLIC_URL"] = public_url
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "lms_telkom_mcp"],
            env=env,
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            names = {tool.name for tool in (await session.list_tools()).tools}
            assert UPLOAD not in names
            assert len(names) == 17

    asyncio.run(check())


def free_port(stack):
    sock = stack.enter_context(socket.socket())
    sock.bind(("127.0.0.1", 0))
    return sock.getsockname()[1]


def server_args(mcp_port, files_port):
    return [
        sys.executable,
        "-m",
        "lms_telkom_mcp",
        "--http",
        "--port",
        str(mcp_port),
        "--files-port",
        str(files_port),
    ]


def test_http_subprocess_roundtrip(tmp_path):
    with ExitStack() as stack:
        mcp_port, files_port = free_port(stack), free_port(stack)
    public_url = f"http://127.0.0.1:{files_port}"
    env = {"LMS_MOODLE_SESSION": "", "LMS_FILES_DIR": str(tmp_path), "LMS_PUBLIC_URL": public_url}
    with subprocess.Popen(
        server_args(mcp_port, files_port),
        env=env,
        stderr=subprocess.STDOUT,
        stdout=subprocess.PIPE,
        text=True,
    ) as server:

        async def check():
            async with (
                streamable_http_client(f"http://127.0.0.1:{mcp_port}/mcp") as (read, write, _),
                ClientSession(read, write) as session,
                httpx.AsyncClient(trust_env=False) as client,
            ):
                await session.initialize()
                names = {tool.name for tool in (await session.list_tools()).tools}
                assert UPLOAD in names
                assert (await client.post(public_url + "/mcp")).status_code == 404
                upload = await session.call_tool(UPLOAD, {"filename": "notes.txt"})
                assert not upload.isError
                upload_url = upload.structuredContent["url"]
                result = await client.put(upload_url, content=b"new file")
                assert result.status_code == 200
                assert (tmp_path / upload.structuredContent["path"]).read_bytes() == b"new file"
                return (upload_url,)

        try:
            deadline = time.monotonic() + 10
            for port in (mcp_port, files_port):
                while True:
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                            break
                    except OSError:
                        assert server.poll() is None, server.communicate()[0]
                        assert time.monotonic() < deadline
                        time.sleep(0.05)
            urls = asyncio.run(check())
        finally:
            if server.poll() is None:
                server.terminate()
            try:
                logs, _ = server.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.communicate()
                raise
        assert server.returncode == 0, logs
    assert all(url.rsplit("/", 1)[-1] not in logs for url in urls)


@pytest.mark.parametrize("occupied", [0, 1])
def test_http_subprocess_both_ports_required(tmp_path, occupied):
    with ExitStack() as stack:
        ports = [free_port(stack), free_port(stack)]
        requested = [0, 0]
        requested[occupied] = ports[occupied]
        result = subprocess.run(
            server_args(*requested),
            check=False,
            env={
                "LMS_MOODLE_SESSION": "",
                "LMS_FILES_DIR": str(tmp_path),
                "LMS_PUBLIC_URL": BASE,
            },
            capture_output=True,
            text=True,
            timeout=10,
        )
    assert result.returncode != 0
    assert f"Could not bind 127.0.0.1:{ports[occupied]}" in result.stderr
