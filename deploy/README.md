# Server and Brave setup

The MCP process and the sync API must run as the same user **on the same
machine**. Only the sync API is reachable via Cloudflare. The MCP server uses
stdio. A separate laptop MCP would use its own exam schedule and cache.

## Server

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

## Brave

1. Disable the legacy native-host extension. The new extension keeps its ID.
2. Open `brave://extensions`, enable Developer mode and select **Load unpacked**.
   Select the `extension` directory containing the manifest. If updating an
   existing unpacked installation, reload the new directory.
3. In the popup, click **Login Cloudflare**, complete the owner login, then
   reopen the popup and click **Hubungkan**. The server pins the first public
   key registered by the authorized owner. A non-exportable private key
   stays in this Brave profile. Access sign-in may need repeating when the
   Access session expires.
4. Open LMS. The extension checks on page load, on popup request and about
   once per minute while a regular LMS tab is open. Browser alarm scheduling
   can be delayed during sleep. It never transmits the browser's Moodle cookie.
   If the local session is invalid, the API validates the shared cache and
   returns a short-lived encrypted reply. The extension rechecks the local
   session and exam status before applying it, then verifies locally.
   It does not reload coursework tabs or report results back to the API.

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
