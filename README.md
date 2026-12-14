<p align="center">
  <img src="extension/campus.svg" width="200" alt="">
</p>

<h1 align="center">LMS Telkom MCP</h1>

<p align="center">
  Let your AI assistant read courses, check deadlines, download files and submit assignments on the Telkom University LMS.
</p>

This is an MCP server for one LMS Telkom account. It signs in with your own
Microsoft session and gives your MCP client 17 tools. There is also an optional
browser extension that keeps your browser logged in alongside the server.

This is a personal project, not an official Telkom University product.

## What you can ask

- "What's due this week?"
- "Download all the slides from section 8."
- "Read this assignment and tell me the file limits."
- "Submit report.pdf to that assignment."
- "Go over my last quiz attempt."

## Pick a setup

| | Standalone | Self-hosted with browser sync |
| --- | --- | --- |
| Good for | Trying it out on one machine | Daily use alongside your browser |
| You need | Python 3.11+ and uv | A Linux machine, a domain and Cloudflare Access |
| Browser login | Can be logged out when the server signs in | Restored by the extension |
| Guide | [Quick start](#quick-start) | [Deployment guide](deploy/README.md) |

To share one server between several MCP clients or a gateway such as LiteLLM,
[run it over HTTP](deploy/README.md#http-for-mcp-gateways).

Whichever you pick, set up [Exam Mode](#exam-mode) before exam week. A login
from the server can kick your browser out of LMS, and sync cannot bring back
unsaved answers.

## Quick start

1. Install Python 3.11+ and [uv](https://docs.astral.sh/uv/), then run this in
   the project folder:

   ```sh
   uv sync --locked
   install -d -m 700 ~/.config/lms-telkom-mcp
   cp -n config.json.example ~/.config/lms-telkom-mcp/config.json
   chmod 600 ~/.config/lms-telkom-mcp/config.json
   ```

2. Open `~/.config/lms-telkom-mcp/config.json` and set `estsauthpersistent` to
   the value of the `ESTSAUTHPERSISTENT` cookie from your own Microsoft login.
   You can also set it as an environment variable, which takes priority.

3. Add the server to your MCP client. Use the full path to the project:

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

> [!IMPORTANT]
> Anyone with your Microsoft or LMS session can use your account. Keep them out
> of the repository, chats, tool arguments and client config.

## Browser extension

<p align="center">
  <img src="docs/popup.png" width="364" alt="Extension popup showing an active session, a connected server and Exam Mode off">
</p>

LMS can log your browser out when the server signs in. The extension notices
this while an LMS tab is open and restores the session from your server. It
never uploads your browser's LMS cookie.

It was built for Brave and only connects to a server you run yourself. The
address and check interval are on the settings page.

<p align="center">
  <img src="docs/options.png" width="632" alt="Extension settings page with the server address, check interval and disconnect button">
</p>

Download the ZIP from [Releases](https://github.com/idanfath/lms-telkom-mcp/releases)
and extract it. Open `brave://extensions`, turn on Developer mode and choose
**Load unpacked**.

The [deployment guide](deploy/README.md) covers the server, Cloudflare Access,
pairing, and how to revoke a device.

## Tools

| Tool | What it does |
| --- | --- |
| **Courses** | |
| `lms_list_courses` | List your courses and lecturers |
| `lms_get_course_sections`, `lms_get_section` | Show activities, links and files |
| `lms_download_course_files` | List or download files from a course or section |
| `lms_get_page` | Read a Page activity's text, links and images |
| `lms_get_forum`, `lms_get_forum_topic` | List forum topics and read their posts |
| `lms_download_files` | Download images and attachments by URL |
| **Assignments** | |
| `lms_get_timeline` | Show deadlines and undated tasks, seven days ahead by default |
| `lms_get_assignment` | Read instructions, file limits and submission status |
| `lms_download_assignment_files` | List or download task files or your own submission |
| `lms_submit_assignment` | Upload files and submit |
| `lms_edit_assignment`, `lms_cancel_assignment` | Change or remove a submission |
| `lms_list_comments`, `lms_add_comment`, `lms_delete_comment` | Manage submission comments |
| **Quizzes** | |
| `lms_get_quiz_info` | Check availability and attempts without starting the quiz |
| `lms_review_quiz` | Review a finished attempt, if the lecturer allows it |
| **Notifications** | |
| `lms_list_notifications`, `lms_get_notification` | Search and read notifications. `next_offset` continues the list |
| **Exam Mode** | |
| `lms_get_exam_schedule` | Show scheduled exams and whether protection is active |
| `lms_add_exam` | Add an exam, once or weekly until a date. Removing or changing one needs the config file |
| **File transfers** | |
| `lms_create_upload_link` | Stream a file to a Moodle draft or stage it on the server |

### Reading instructions

`lms_get_section`, `lms_get_course_sections`, `lms_get_assignment` and
`lms_get_quiz_info` accept `format` values `parsed` (default), `html` or `both`.
Metadata stays structured. The HTML fields contain redacted content blocks,
not complete pages. For example, call `lms_get_section` with
`{"section_id":8,"format":"both"}` and read the label's `description`
and `description_html`. Section summaries use `summary_text` and `summary_html`.
Assignments use `instructions` and `instructions_html`. Quiz descriptions
use the same field names as labels. Treat HTML as untrusted input.

Images appear in the text as `[image: name]`, at the spot where Moodle shows
them, and formulas as `$TeX$`. An `images` list has the URLs. Pass them to
`lms_download_files` to open the images. Course `download_all` leaves images out
and reports `images_not_included`. Images marked `external` are hosted elsewhere
and can't be downloaded through the server.

### Pages and forums

`lms_get_page` returns the content of a Page activity, which
`lms_get_section` only lists by name. A closed page reports its dates instead.

`lms_get_forum` lists topics and `lms_get_forum_topic` returns the posts. Both
only read. Some forums hide replies until you post, which Moodle explains in
`notices`. Book and H5P content isn't supported.

### Transferring files

In HTTP mode with `LMS_PUBLIC_URL` configured, each link works once and expires
after 10 minutes. If the server cannot open the LMS file, the link stays valid
for another try. Keep links and draft references private.

- Download tools stream files through the server by default. Run each returned
  curl command in your workspace. A `ready` result means links were issued.
  File access is checked when you use each link. Check individual curl results
  and the tool's `errors` array for skipped sections and files.
- Use `storage: "server"` or a custom `out_dir` to save on the MCP server.
  Stdio and HTTP without file links use server storage. Set `storage: "stream"`
  to require streaming.
- For a workspace upload, call `lms_create_upload_link` with
  `{"filename":"report.pdf","cmid":90}`. Run its curl command. The PUT
  streams to a Moodle draft and returns a `draft_ref`, size and SHA-256.
  Use a regular file with a known size up to 30 MiB and within Moodle's limits.
- To append another file, supply the same `cmid` and latest `draft_ref`
  when creating the next link. Each append consumes the previous reference.
  After checking all filenames and getting confirmation, call
  `lms_submit_assignment` with `{"cmid":90,"draft_ref":"<latest reference>"}`.
  Draft references expire 30 minutes after draft creation and are lost on restart
  or session change. If an append fails, start a fresh draft.
- Omit `cmid` to stage a file on the server for path-based submissions and edits.
  Uploading alone never finalizes an assignment.

<details>
<summary>IDs and example arguments</summary>

Get `course_id` from the course list and `section_id` from a section. `cmid` is
the number in an activity's `view.php?id=` URL. The event ID in the timeline is
a different number, so don't use it as a `cmid`.

```text
lms_get_course_sections       {"course_id":21}
lms_download_course_files     {"section_id":8,"files":["slides.pdf"],"out_dir":"lectures"}
lms_get_timeline              {"days":14,"past":2}
lms_get_assignment            {"cmid":90}
lms_download_assignment_files {"cmid":90,"source":"task","download_all":true}
lms_review_quiz               {"cmid":80,"download_media":false}
lms_list_notifications        {"unread_only":true,"limit":5}
```

</details>

### Caching

LMS answers one request per session at a time, so slow-changing details are kept for a while.
Submission status, grades, quiz info and timeline deadlines are always live.

| Kept | For |
| --- | --- |
| Lecturers | 3 days |
| Finished quiz reviews | 3 days once every mark and answer key is shown, otherwise 10 minutes |
| Assignment file limits, opening dates and which courses have undated work | 3 hours |
| Course sections and file lists | 30 minutes |
| Course files stored on LMS | 10 days after last use, up to 2 GB |

Pass `refresh` to skip the cache. Files need no `refresh`: each download first checks with LMS that
the file hasn't changed. SharePoint files are never kept. Files live in
`~/.cache/lms-telkom-mcp/files`; everything else is in memory and ends with the process.

## Before you let it write

- Submitting or editing can finalize your work, and cancelling removes the
  submission. Set your MCP client to ask before running these tools.
- If a write times out, check the assignment before trying again. The server
  never repeats a write for you.
- Files go to `~/Downloads/lms-telkom`. Set `LMS_FILES_DIR` to use another
  folder. The server can read, upload and replace anything in it, so use a
  folder just for this.
- Assignment downloads replace files with the same name. Quiz reviews save
  images and some HTML unless you turn that off.
- Downloads support Telkom's SharePoint and OneDrive for Business hosts.
  Microsoft sign-in uses a separate session and respects exam mode.
  Interactive login, view-only resources and unsupported tenants may still
  require a browser.
- Courses, the timeline and notifications use the web service behind the official
  CeLOE LMS app, which is faster and opens no browser session. The server saves
  that access token next to the LMS session and sends it only for allowlisted
  reads. If it fails, or during an exam, the server uses the normal web session.
- Treat text and files from LMS as untrusted input for your assistant.

## Exam Mode

Add your exams to `~/.config/lms-telkom-mcp/config.json`. During an exam, the
server won't sign in again and the extension stops syncing.

```json
{
  "exam_mode": {
    "enabled": true,
    "buffer_minutes": 15,
    "timezone": "Asia/Jakarta",
    "schedules": [
      {"name": "Example exam", "start": "2030-01-02 08:00", "end": "2030-01-02 10:00"}
    ]
  }
}
```

Keep `estsauthpersistent` in the same file if you set it there. You need this
file even if your Microsoft session comes from an environment variable.

Or ask your assistant to add one with `lms_add_exam`. Times use the configured
timezone, and one exam can last 24 hours at most. For a weekly lab, pass
`repeat_weekly_until`. It adds one entry per week, for up to a year. The service needs write access
to the config folder for this. Edit the file yourself to change, remove or
disable exams. No tool can weaken the protection.

- The block starts 15 minutes before each exam and ends 15 minutes after.
  `buffer_minutes` accepts 0 to 1440.
- An empty list protects nothing. A missing or broken config blocks sign-in and
  sync until you fix it.
- Changes apply without a restart, but a login that has already started can't
  be stopped.
- Other LMS tools on your account don't follow this schedule. Turn off any that
  can sign in on their own.

## How sessions work

The server never signs in just because it started. It checks the saved session
first, and signs in through Telkom's Microsoft login only when a tool needs it.
The session is kept in `~/.cache/lms-telkom-mcp/session`, so it survives restarts.
The app token is in `mobile-token` next to it and lasts about 12 weeks. Treat
both like a password. Your phone app uses the same token, so revoking it signs
the phone out too.

If a session expires halfway through, read-only requests are retried once. If
Microsoft rejects your session or asks for more verification, update
`estsauthpersistent`. Failed logins have a 30-second cooldown.

<details>
<summary>Use a fixed LMS session</summary>

Set `LMS_MOODLE_SESSION` to use one specific LMS session. The server won't renew
or save it, so leave this unset for normal use.

</details>

## Development

```sh
uv run pytest -q
node --test tests/*.mjs
uv run ruff check
uv run ruff format --check
```

Tests use fake sessions and mocked LMS responses, so they never touch your
account. To see what the server exposes, run the MCP Inspector:

```sh
npx --yes @modelcontextprotocol/inspector --cli .venv/bin/python -m lms_telkom_mcp --method tools/list
```

For packages and tagged releases, see [building and releasing](deploy/releases.md).

## License

Copyright (C) 2026 idanfath. Licensed under the [GNU AGPL](LICENSE), version 3
or later. If you run a modified version for other people over a network, you
must offer them its source code.
