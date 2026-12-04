# Connect an MCP client with OAuth

This guide connects an MCP client to a WLAN Pi with OAuth 2.1 sign-in, so the client never holds a static token. It covers Claude Desktop (through `mcp-remote`), opencode, and the `wlanpi-mcp login` command for stdio use.

Replace `wlanpi-<name>` with your device's name, for example `wlanpi-a1b`.

Tested client versions: `mcp-remote` 0.17.2 (Node 22) and opencode 2.4.3. The examples pin them; newer versions may work but are not yet verified.

## Before you start

You need:

- A WLAN Pi running the OAuth releases of `wlanpi-core`, `wlanpi-webui` and `wlanpi-mcp`.
- A local account on the WLAN Pi that is in the `sudo` group. You sign in with its username and password.
- The device's TLS certificate on your computer:

  ```bash
  scp wlanpi@wlanpi-<name>.local:/etc/nginx/ssl/self-signed-wlanpi.cert ~/.config/wlanpi/self-signed-wlanpi.cert
  ```

  Also trust it in your operating system's certificate store, so your browser accepts the sign-in page at `https://wlanpi-<name>.local/oauth/authorize`.

Always use the `.local` name, never the device's IP address. The certificate and the OAuth issuer (`https://wlanpi-<name>.local`) are tied to that name, so sign-in fails by IP address.

Never set `NODE_TLS_REJECT_UNAUTHORIZED=0`. Point `NODE_EXTRA_CA_CERTS` at the certificate instead.

## Claude Desktop (mcp-remote)

1. Add this entry to `claude_desktop_config.json`:

   ```json
   {
     "mcpServers": {
       "wlanpi": {
         "command": "npx",
         "args": ["-y", "mcp-remote@0.17.2", "https://wlanpi-<name>.local:8767/mcp"],
         "env": {
           "NODE_EXTRA_CA_CERTS": "/path/to/self-signed-wlanpi.cert"
         }
       }
     }
   }
   ```

2. Restart Claude Desktop. Your browser opens the WLAN Pi sign-in page.
3. Sign in, check the client and the device on the consent screen, and click **Approve**.
4. Claude Desktop lists the WLAN Pi tools.

`mcp-remote` registers itself as a client the first time (dynamic client registration), so the consent screen marks it as unverified. That is expected. Its callback is `http://localhost:<port>/oauth/callback` (`127.0.0.1` on Windows), with a port derived from the server URL.

## opencode

1. With opencode 2.4.3, add a remote MCP server to `~/.config/opencode/opencode.json` (or a project `opencode.json`). If you use `opencode mcp add` instead, it writes the project file unless you pass `--global`.

   ```json
   {
     "$schema": "https://opencode.ai/config.json",
     "mcp": {
       "wlanpi": {
         "type": "remote",
         "url": "https://wlanpi-<name>.local:8767/mcp",
         "enabled": true
       }
     }
   }
   ```

2. Sign in:

   ```bash
   export NODE_EXTRA_CA_CERTS="$HOME/.config/wlanpi/self-signed-wlanpi.cert"
   opencode mcp auth wlanpi
   ```

3. Approve in the browser, then start opencode with the same `NODE_EXTRA_CA_CERTS`.

## wlanpi-mcp login (stdio)

For `python -m wlanpi_mcp --transport stdio` on your own computer:

```bash
wlanpi-mcp login --core https://wlanpi-<name>.local --ca ~/.config/wlanpi/self-signed-wlanpi.cert
```

The command opens your browser, waits for the approval on a loopback port, and stores the tokens in `$XDG_CONFIG_HOME/wlanpi-mcp/credentials.json` (readable by you only). It uses the preinstalled client `wlanpi-mcp-cli`, so it does not register a new client.

To sign out and revoke the stored refresh token:

```bash
wlanpi-mcp logout --core https://wlanpi-<name>.local
```

## What happens later

- Access tokens last 1 hour. Clients refresh them without asking you.
- A sign-in lasts up to 90 days, and lapses after 30 days without use.
- Changing your password in the WebUI signs out every client at once. Changing it over SSH, removing the account from `sudo`, or locking the account signs clients out at their next refresh, within 1 hour.
- To disconnect one client, revoke it on the WebUI's **Connected apps** page.
- Just after a reboot, before the clock is set by NTP, token requests answer 503. Clients keep their sign-in and succeed once the clock is set.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Certificate errors in the client | `NODE_EXTRA_CA_CERTS` is unset or points at the wrong file. |
| Certificate warning in the browser | The certificate is not trusted in the OS store. |
| Sign-in page refuses to load by IP | Use `https://wlanpi-<name>.local`. |
| "access_denied" after Approve | The account is not in the `sudo` group, or is locked or expired. |
| Client reports `temporarily_unavailable` (429) | Too many registrations (10 per hour per address) or token requests (30 per minute). Wait and retry. |
| Registration returns 404 | Dynamic client registration is turned off on this device (`OAUTH_DCR_ENABLED=false`). |
| Every `/oauth/` URL and the metadata return 404 | OAuth is turned off on this device (`OAUTH_ENABLED=false`), for example while it waits for a wlanpi-mcp update. |

The endpoints and settings are listed in the [OAuth reference](reference.md). Why the design differs from the MCP specification in places is explained in [OAuth design deviations](deviations.md).
