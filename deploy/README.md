# Server and Brave setup

The MCP process and the sync API must run as the same user **on the same
machine**. Cloudflare Access protects the sync API. MCP clients use stdio by
default. A separate laptop MCP would use its own exam schedule and cache.

## Server

For Docker, follow steps 2 through 4, then use the Compose instructions below
instead of the systemd service. Both installations use the same private paths.
Run only one sync service. Replace all example hostnames and paths.

1. Install the checkout in `~/.local/share/lms-telkom-mcp` and run
   `uv sync --locked --no-dev`. Use Python 3.11 or later.
2. Set up the [private configuration](../README.md#exam-mode) on the server.
   Enter actual exam dates in `~/.config/lms-telkom-mcp/config.json`. The
   template has no dates. An empty schedule leaves renewal enabled at all times.
3. Create a Cloudflare Access self-hosted application for the exact hostname
   `sync.example.org`. Allow only the account owner's email. Require Access
   for all paths. Use an HTTP-only, SameSite=None Access cookie. No bypass
   rules or service tokens are needed.
4. Set the following environment variables in
   `~/.config/lms-telkom-mcp/access.env`, mode 0600. The audience is the
   application AUD tag, and the team is the subdomain before
   `.cloudflareaccess.com`.

```ini
CF_ACCESS_TEAM=your-team
CF_ACCESS_AUD=your-access-application-audience
CF_ACCESS_EMAIL=you@example.org
```

Optional settings in `access.env` are `LMS_SYNC_PORT` (default 8793) and
`LMS_EXTENSION_ID` (only override for a custom Chromium extension build).
The bundled public manifest key keeps the extension ID stable. Never put
private keys or session values in the extension.

5. Install the systemd user service and start it.

```sh
mkdir -p ~/.config/systemd/user
install -m 644 deploy/lms-telkom-sync.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now lms-telkom-sync
systemctl --user is-active lms-telkom-sync
```

6. Map the tunnel's public hostname to `http://127.0.0.1:8793` and use a proxied
   CNAME to the tunnel. Unauthenticated requests to the hostname must redirect
   to Access. Direct requests to the loopback origin must return 401.
7. For a laptop MCP client with SSH access to the server, use this stdio
   configuration. Replace the SSH alias and account path on other machines.

```json
{
  "mcpServers": {
    "lms-telkom": {
      "command": "ssh",
      "args": ["-T", "your-ssh-host", "/home/your-user/.local/share/lms-telkom-mcp/.venv/bin/lms-telkom-mcp"]
    }
  }
}
```

All upload and download paths resolve on the server. The default directory
is `~/Downloads/lms-telkom`. Starting the process and discovering tools will
never regenerate a session. A real tool call can trigger sign-in and displace
an existing browser session outside protected windows.

## HTTP for MCP gateways

MCP clients start the server over stdio by default. A gateway such as LiteLLM
can connect over HTTP instead. Install the second service after the steps above:

```sh
install -m 644 deploy/lms-telkom-mcp.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now lms-telkom-mcp
```

It runs `lms-telkom-mcp --http` on `http://127.0.0.1:8768/mcp` and shares the
session, config and exam schedule with the sync service. Add `--port` to the
service file to use another port.

> [!WARNING]
> This endpoint has no login. Any program on the machine can use it to read
> and submit coursework. It only listens on loopback, so do not point a tunnel
> or reverse proxy straight at it. Let the gateway handle access.

For LiteLLM running on the host network, add this to `config.yaml` and restart it:

```yaml
mcp_servers:
  lms_telkom:
    url: "http://127.0.0.1:8768/mcp"
    transport: "http"
    description: "Telkom University LMS: courses, deadlines, files, assignments, quiz reviews"
```

Set `allowed_tools` on that entry to hide tools that submit or change work.

### File transfer links

Set `LMS_PUBLIC_URL=https://files.example.org` in the HTTP service environment
and restart it to enable the curl upload and download tools. The file server
listens at `127.0.0.1:8769`. Use `--files-port` to change that port.

Point the public tunnel only at port 8769 (or your chosen file port). Never
point it at the MCP port, 8768. The public URL must use HTTPS. HTTP is allowed
for loopback URLs during local testing. Anyone with a link can use it within
10 minutes, so keep transfer URLs out of tunnel access logs.

Default linked downloads and assignment uploads with a `cmid` stream
through this listener without writing file bodies to the MCP filesystem.
Disable request and response buffering on any reverse proxy where supported.
Preserve Content-Length for draft PUT requests (30 MiB maximum). Keep one
process for both listeners. Pending links and draft references live in its
memory and become invalid on restart. Moodle manages its own draft storage.

Uploads without a `cmid` and downloads with `storage: "server"` use
`uploads/` and `downloads/` under `LMS_FILES_DIR`. Marked folders older
than 7 days are removed at startup and when creating new transfer folders.
Files saved to a chosen `out_dir` are kept.

## Updating

```sh
cd ~/.local/share/lms-telkom-mcp
git pull --ff-only
uv sync --locked --no-dev
systemctl --user restart lms-telkom-sync lms-telkom-mcp
```

Leave out `lms-telkom-mcp` if you did not install the HTTP service.

## Docker Compose on Linux

Use the checkout root. Use your own UID and GID for the private bind mounts.
Add `LMS_UID` and `LMS_GID` to the env file if they differ from 1000.
Create the private config and Access file first. Keep the files outside the checkout.

```sh
install -d -m 700 ~/.cache/lms-telkom-mcp ~/Downloads/lms-telkom
docker compose --env-file ~/.config/lms-telkom-mcp/access.env up -d --build
```

For a published image, set `LMS_IMAGE=ghcr.io/owner/repository:2.1.0`
in that file using the actual repository name. Replace `--build` with
`--no-build --pull always`. The service publishes only the loopback port.
Point the tunnel at that port as in step 6. The container runs the API and
each client starts a separate stdio process in it. Use this SSH client
configuration, replacing the checkout path and SSH host.

```json
{
  "mcpServers": {
    "lms-telkom": {
      "command": "ssh",
      "args": ["-T", "your-ssh-host", "cd /absolute/path/to/lms-telkom-mcp && docker compose --env-file ~/.config/lms-telkom-mcp/access.env exec -T sync lms-telkom-mcp"]
    }
  }
}
```

For a local client, run the same Compose command directly from the checkout.
Use paths under `/home/lms/Downloads/lms-telkom` inside the container.
Changing env settings requires recreating the container. Config file changes
are picked up on the next decision.

## Brave

1. Disable the legacy native-host extension. The new extension keeps its ID.
2. Open `brave://extensions`, enable Developer mode and select **Load unpacked**.
   Select the `extension` directory or the extracted release ZIP containing the manifest. If updating an
   existing unpacked installation, reload the new directory.
3. Open **Pengaturan server**. Enter your own HTTPS origin, e.g.
   `https://sync.example.org`, without a path or custom port. Save and grant
   access to that host. On upgrade from 2.0, save the original server first
   to reuse the existing pairing. Until configured, sync is paused.
4. If the popup shows **Login Cloudflare**, complete the owner login and
   reopen it. Click **Hubungkan** if prompted. The server pins the first public
   key registered by the authorized owner. A non-exportable private key
   stays in this Brave profile. Access sign-in may need repeating when the
   Access session expires.
5. Open LMS. The extension checks on page load, on popup request and about
   once per minute by default (adjustable from 1 to 60 minutes) while a regular LMS tab is open. Browser alarm scheduling
   can be delayed during sleep. It never transmits the browser's Moodle cookie.
   If the local session is invalid, the API validates the shared cache and
   returns a short-lived encrypted reply. The extension rechecks the local
   session and exam status before applying it, then verifies locally.
   It does not reload coursework tabs or report results back to the API.

To switch servers, choose **Pengaturan server**, then **Putuskan**.
This stops local sync and removes the old host permission. It leaves LMS and
Cloudflare logins untouched and keeps the previous pairing for reconnection.
Only enter a server you control. Each new host has its own device key.
Sign in and pair on the new server as prompted.

If both sessions are expired, polling leaves them alone. Outside exam time
an ordinary MCP operation can renew the server session. If the popup says
**Perangkat berbeda**, check which profile is paired. To revoke a device,
remove `~/.config/lms-telkom-mcp/device.pub` on the server and revoke that
profile's Cloudflare Access session before pairing a replacement. A restored
Moodle session stays valid until LMS invalidates it.

## Verification

Run `uv run pytest -q` and `node --test tests/*.mjs` from the project root.
The tests use synthetic credentials and device keys. Do not use a live
sign-in as a health check. Disable the sync service with
`systemctl --user disable --now lms-telkom-sync` before removing the tunnel
route and DNS record. Remove the Access policy last.
