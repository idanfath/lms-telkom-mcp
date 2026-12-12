# Building and releasing

Use Python 3.11+, uv, Node 24 and Docker. From a clean checkout run

```sh
uv sync --locked
uv run --locked pytest -q
node --test tests/*.mjs
uv run --locked python scripts/package_extension.py
uv build --no-sources
docker build -t lms-telkom-mcp:local .
```

The ZIP in `dist/` contains the extension at its root. Extract it before using
Load unpacked. The wheel and source archive contain the Python package with
both console scripts. The image defaults to stdio. Compose starts the sync API.

## Extension only

The extension has its own tags, such as `extension-v2.1.0`. They do not start
the PyPI and Docker release, which only runs for tags starting with `v`. Push
main first, then run

```sh
uv run --locked python scripts/package_extension.py
gh release create extension-v2.1.0 dist/lms-telkom-extension-2.1.0.zip \
  --target main --title "Browser extension 2.1.0"
```

## First publication

1. Review git history for personal deployment details before publishing a
   previously private checkout. Use a clean export if necessary.
2. Configure a GitHub environment named `release` with approval and tag
   restrictions. Allow Actions to publish packages. Configure PyPI Trusted
   Publishing for the `lms-telkom-mcp` project with your owner, repository,
   workflow `release.yml` and environment `release`. Confirm project ownership
   before pushing a release tag.
3. Match the version in `pyproject.toml` and `extension/manifest.json`.
   Run `uv lock` and commit the lockfile. Test on a pull request or main.
4. Push a matching tag such as `v2.1.0` when ready to publish. The workflow
   validates versions, runs tests, builds the archives and checks image imports.
   The release job publishes to PyPI, pushes the tested Linux amd64 image to
   `ghcr.io/<owner>/<repository>:2.1.0`, and creates a GitHub Release with
   generated notes, the extension ZIP, wheel and source archive.
5. Check package visibility on GHCR and verify all downloads. Publication
   across registries is sequential. If a step fails, check which artifacts
   already exist before retrying. Never reuse a version for changed code.
