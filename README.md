# LMS Telkom MCP

Standalone stdio server for one LMS Telkom account. All 17 FastMCP tools run
from this package. The server needs no other checkout, agent skill or browser
extension.

## Choose a setup

**Recommended for browser users:** [self-host MCP and Browser Sync](deploy/README.md)
with Docker Compose or native systemd. The same server handles MCP requests and
shares its session with one paired browser profile.

**Standalone MCP** works without a tunnel or extension. Renewing a session can
log you out of LMS in your browser. Sync can restore access but cannot recover
unsaved answers. Configure Exam Mode before exams in either setup.

## Setup

Install Python 3.11+ and uv. Run `uv sync --locked` from this repository.

Provide the Microsoft SSO session for your own Telkom account using a private
`~/.config/lms-telkom-mcp/config.json` file with a string field named
`estsauthpersistent`. Set the directory mode to 0700 and file mode to 0600.
Alternatively, inject `ESTSAUTHPERSISTENT` into the server environment through
a secret manager. The environment value takes priority.

Keep both Microsoft and LMS sessions private. Do not put their values in the
repository, MCP tool arguments, chat, or client configuration. Use a dedicated
file workspace that excludes both configuration and cache directories.

Configure a local stdio client using the absolute project path, for example

```json
{
  "mcpServers": {
    "lms-telkom": {
      "command": "uv",
      "args": ["run", "--directory", "/absolute/path/to/lms-telkom-mcp", "--locked", "--no-dev", "lms-telkom-mcp"]
    }
  }
}
```

An installed wheel provides the same `lms-telkom-mcp` executable.
Once the corresponding version is published to PyPI, you can skip the checkout
and use `"command": "uvx", "args": ["lms-telkom-mcp@2.1.0"]` in your client.
You still need the private configuration on the machine running uvx.

## Exam Mode

Copy the `exam_mode` object from `config.json.example` into the private config,
even when using an environment variable for Microsoft SSO. Replace the empty
schedule list with actual exams. For example

```json
{
  "exam_mode": {
    "enabled": true,
    "timezone": "Asia/Jakarta",
    "schedules": [
      {"name": "Example exam", "start": "2030-01-02 08:00", "end": "2030-01-02 10:00"}
    ]
  }
}
```

By default each exam blocks new sign-ins and synchronization from 15 minutes before
the scheduled start through 15 minutes after the end (exclusive). Overlapping
windows merge. Set `exam_mode.buffer_minutes` to an integer from 0 to 1440 to change both margins. Timestamps use the configured IANA timezone. An empty list
protects no dates. Missing or malformed configuration blocks both operations.
Changes are read on the next decision. Already valid LMS sessions remain usable.
A login already underway cannot be undone. Keep your schedule current on the
server and disable older clients that could renew independently.

## Sessions

- Startup never signs in. It checks the cached `MoodleSession` against the LMS dashboard.
  A valid session stays in memory and survives restarts through the private
  `~/.cache/lms-telkom-mcp/session` file. Tool discovery can run while the
  startup check completes. Only the optional Brave extension polls. The server never renews during a sync check.
- On a missing or expired session, the server performs the Telkom OIDC
  exchange over HTTPS, validates the result, then replaces the cache
  atomically. Only the LMS and Microsoft login hosts are allowed during
  sign-in. Ordinary requests are restricted to LMS. Locks serialize renewal
  across threads and local processes.
- Login redirects, HTML login pages, HTTP 401 and Moodle session errors
  trigger renewal. Read-only operations retry once, including read-only AJAX
  requests. Downloads and quiz reviews retry only before the first file is
  opened for writing. Submissions, edits, cancellations and comment changes
  never replay automatically. Check their status before retrying.
- When Microsoft requires interaction or rejects the configured session,
  update the private configuration. Failed sign-ins have a 30-second cooldown.
  Restart after changing environment variables. Microsoft controls expiry
  and revocation.
- Optional `LMS_MOODLE_SESSION` pins the server to one explicitly supplied
  session. This disables automatic renewal and persistence to avoid switching
  accounts. Leave it unset for normal use.

## Brave and Cloudflare Access

The optional [deployment guide](deploy/README.md) covers the server, extension,
pairing, and revocation. Use the server's stdio MCP executable when syncing
across devices. A separate local MCP process has a separate cache and schedule.

## Using the tools

All names below include the `lms_` prefix. Results contain structured data.
Use `course_id` from the course list, `section_id` from a section, and `cmid`
from an activity or its `view.php?id=` URL. A timeline event ID differs from a
course module ID.

| Tools | Use |
| --- | --- |
| `lms_list_courses`, `lms_get_course_sections`, `lms_get_section` | Find course IDs, lecturers, activities, links and section files. |
| `lms_download_course_files` | Supply a course ID, a section ID or both. Omit selectors to list files. |
| `lms_get_timeline` | Show deadlines and undated tasks. Defaults to seven days ahead. |
| `lms_get_assignment`, `lms_download_assignment_files` | Inspect instructions, limits and status. Choose `task` or `submission` files. |
| `lms_submit_assignment`, `lms_edit_assignment`, `lms_cancel_assignment` | Upload and submit, modify or remove the current submission. |
| `lms_list_comments`, `lms_add_comment`, `lms_delete_comment` | Read, post or delete submission comments. |
| `lms_get_quiz_info`, `lms_review_quiz` | Inspect status and review completed attempts where Moodle allows it. |
| `lms_list_notifications`, `lms_get_notification` | Filter by text, category or unread state. Look up details among the latest 200. |

Example tool arguments with illustrative IDs

```text
lms_get_course_sections       {"course_id":21}
lms_download_course_files     {"section_id":8,"files":["slides.pdf"],"out_dir":"lectures"}
lms_get_timeline              {"days":14,"past":2}
lms_get_assignment            {"cmid":90}
lms_download_assignment_files {"cmid":90,"source":"task","download_all":true}
lms_review_quiz               {"cmid":80,"download_media":false}
lms_list_notifications        {"unread_only":true,"limit":5}
```

## File access and writes

- `LMS_FILES_DIR` defaults to `~/Downloads/lms-telkom`. Set it to a dedicated
  directory containing only files the client may read, upload or replace.
  Relative paths start there. Absolute paths must resolve inside it.
- Both download tools list files by default. Use either `files` or
  `download_all` to save. Assignment downloads can replace matching files.
  Quiz review can write media and redacted HTML under `.quiz-cache` or the
  selected directories, including fallback HTML for unknown question types.
- SharePoint requires separate Microsoft access. The server lists links.
  Open those links in a browser. In mixed sections select LMS files
  by name. A batch stops at the first SharePoint download and may leave
  earlier files on disk.
- Submit and edit can finalize work. Cancel removes the submission. Require
  confirmation in your client for writes. After a timeout, check current
  state before repeating a write. Treat downloaded files and LMS text as
  untrusted content.

## Development

```sh
uv run pytest -q
node --test tests/*.mjs
uv run ruff check
uv run ruff format --check
npx --yes @modelcontextprotocol/inspector --cli .venv/bin/python -m lms_telkom_mcp --method tools/list
```

The tests use synthetic sessions and mocked LMS responses. They include
stdio discovery, the service parsers, concurrent renewal, tool routing and
file handling. See [building and releasing](deploy/releases.md) for local packages and tag-based releases.
