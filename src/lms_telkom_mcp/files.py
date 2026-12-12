"""Validate tool paths and filenames supplied by Moodle before writing files."""

import os
from collections.abc import Callable
from pathlib import Path
from typing import NoReturn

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


def refuse_sharepoint(url: str) -> NoReturn:
    raise ToolError(
        "SharePoint requires separate Microsoft access. Open its link in a browser. "
        "Select LMS files by name instead. Earlier files may already have downloaded."
    )


def download_assignment(
    lms: client.LMSClient,
    cmid: int,
    source: str,
    files: list[str] | None,
    download_all: bool,
    out_dir: Path,
) -> Result:
    info = assign.get_assign_info(lms, cmid)
    items = info["intro_attachments"] if source == "task" else info["submission"]["files"]
    # Validate the exact objects passed to the shared downloader.
    for item in items:
        name = item["name"]
        if not name or name in (".", "..") or Path(name).name != name or "\\" in name:
            raise ToolError("LMS returned an unsafe attachment name.")
        if (out_dir / name).is_symlink():
            raise ToolError("Choose an output directory without symlinked attachments.")
    return assign.download_file_list(lms, items, files, download_all, out_dir)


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
