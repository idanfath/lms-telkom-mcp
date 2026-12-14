"""Validate tool paths and filenames supplied by Moodle before writing files."""

import os
from collections.abc import Callable
from pathlib import Path

from mcp.server.fastmcp.exceptions import ToolError

from .core import client
from .runtime import Result
from .services import assign

# Set by the HTTP server when file links are enabled.
make_links: Callable[[list[str]], list[Result]] | None = None
make_folder: Callable[[], Path] | None = None


def with_links(result: Result) -> Result:
    if make_links and result.get("downloaded"):
        result["links"] = make_links(result["downloaded"])
    return result


def download_dir(name: str, saving: bool) -> Path:
    """Give each linked download its own expiring folder unless the caller chose one."""
    path = local_path(name)
    return make_folder() if make_folder and saving and path == local_path(".") else path


def local_path(name: str) -> Path:
    root = Path(os.getenv("LMS_FILES_DIR") or Path.home() / "Downloads" / "lms-telkom")
    root = root.expanduser().resolve()
    path = (root / name).resolve()
    if not path.is_relative_to(root):
        raise ToolError("Use a path inside LMS_FILES_DIR.")
    return path


def uploads(paths: list[str]) -> list[Path]:
    resolved = [local_path(name) for name in paths]
    if not all(path.is_file() for path in resolved):
        raise ToolError("Each upload must be an existing file inside LMS_FILES_DIR.")
    return resolved


def validate_selection(files: list[str] | None, download_all: bool) -> None:
    if files and download_all:
        raise ToolError("Choose files or download_all, never both.")


transfers = None


def destination(out_dir, saving, storage):
    stream = storage == "stream" or (storage == "auto" and transfers and out_dir == ".")
    if stream and saving:
        if not transfers or out_dir != ".":
            raise ToolError("Streaming requires HTTP file links and no output directory.")
        return local_path("."), transfers.stream_link
    return download_dir(out_dir, saving), None


def download_assignment(
    lms: client.LMSClient,
    cmid: int,
    source: str,
    files: list[str] | None,
    download_all: bool,
    out_dir: Path,
    stream_link=None,
) -> Result:
    info = assign.get_assign_info(lms, cmid)
    if source == "task":
        items = list(info["intro_attachments"])
        names = {item["name"] for item in items}
        for image in info.get("images", []):
            if not image.get("external"):
                name = image["name"]
                while name in names:
                    name = "image_" + name
                names.add(name)
                items.append({"name": name, "url": image["url"]})
    else:
        items = info["submission"]["files"]
    # Validate the exact objects passed to the shared downloader.
    for item in items:
        name = item["name"]
        if not name or name in (".", "..") or Path(name).name != name or "\\" in name:
            raise ToolError("LMS returned an unsafe attachment name.")
        if not stream_link and (out_dir / name).is_symlink():
            raise ToolError("Choose an output directory without symlinked attachments.")
    return assign.download_file_list(lms, items, files, download_all, out_dir, stream_link)


def quiz_cache(cmid: int) -> Path:
    """Reject links below the cache root before creating private attempt directories."""
    root = local_path(".quiz-cache")
    quiz_dir = root / "quiz"
    module_dir = quiz_dir / f"quiz-{cmid}"
    if (
        quiz_dir.is_symlink()
        or module_dir.is_symlink()
        or any(path.is_symlink() for path in module_dir.glob("attempt-*"))
    ):
        raise ToolError("Remove symlinks under .quiz-cache before reviewing a quiz.")
    return root
