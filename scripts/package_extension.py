"""Build the unpacked extension archive and check release versions."""

import json
import os
import tomllib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

root = Path(__file__).resolve().parents[1]
extension = root / "extension"
version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
manifest = json.loads((extension / "manifest.json").read_text())
if version != manifest["version"]:
    raise SystemExit("Python and extension versions must match")
if os.getenv("GITHUB_REF_TYPE") == "tag" and os.getenv("GITHUB_REF_NAME") != f"v{version}":
    raise SystemExit("Tag must match package version")

output = root / "dist" / f"lms-telkom-extension-{version}.zip"
output.parent.mkdir(exist_ok=True)
with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
    for pattern in ("manifest.json", "*.js", "*.html", "*.css", "*.svg", "icons/*.png"):
        for path in sorted(extension.glob(pattern)):
            archive.write(path, path.relative_to(extension))
print(output)
