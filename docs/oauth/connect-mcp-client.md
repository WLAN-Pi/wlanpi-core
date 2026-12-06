# Connect an MCP client with OAuth

This guide connects an MCP client to a WLAN Pi with OAuth sign-in, so the client never holds a static token. It covers Claude Desktop (through `mcp-remote`), opencode, and the `wlanpi-mcp login` command for stdio use.

Replace `wlanpi-<name>` with your device's name, for example `wlanpi-a1b`.

## Before you start

You need:

- A WLAN Pi running the OAuth releases of `wlanpi-core`, `wlanpi-webui` and `wlanpi-mcp`.
- A local account on the WLAN Pi that is in the `sudo` group. You sign in with its username and password.
- The device's TLS certificate on your computer:

  ```bash
  scp wlanpi@wlanpi-<name>.local:/etc/nginx/ssl/self-signed-wlanpi.cert ~/.config/wlanpi/self-signed-wlanpi.cert
  ```

  Also trust it in your operating system's certificate store, so your browser accepts the sign-in page at `https://wlanpi-<name>.local/oauth/authorize`.

Use the `.local` name, not the device's IP address. The OAuth issuer is `https://wlanpi-<name>.local`, and the device certificate's subject alternative names do not include the address the device has on your network.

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

A client that registers itself (dynamic client registration) is marked as unverified on the consent screen.

## opencode

1. Add a remote MCP server to `~/.config/opencode/opencode.json` (or a project `opencode.json`).

   ```json
   {
     "$schema": "https://opencode.ai/config.json",
     "mcp": {
       "servers": {
         "wlanpi": {
           "type": "remote",
           "url": "https://wlanpi-<name>.local:8767/mcp"
         }
       }
     }
   }
   ```

   This is the opencode 2 layout. opencode 1 puts `"wlanpi": {...}` directly under `"mcp"`.

2. Sign in:

   ```bash
   export NODE_EXTRA_CA_CERTS="$HOME/.config/wlanpi/self-signed-wlanpi.cert"
   opencode mcp auth wlanpi
   ```

3. Approve in the browser, then start opencode with the same `NODE_EXTRA_CA_CERTS`.

opencode 2 connects to the WLAN Pi from its background server process. If that process is already running, stop it and start it again with `NODE_EXTRA_CA_CERTS` set, or the connection fails with a certificate error.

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

- Access tokens last 1 hour. A client that sends its refresh token gets a new access token without asking you.
- A sign-in lasts up to 90 days. A refresh token lasts 30 days from its last use.
- Changing your password in the WebUI revokes your grants at once. Changing it over SSH, removing the account from `sudo`, locking it or deleting it revokes the grant the next time the client uses its access token or refresh token. Core checks the account at most every 30 seconds, so an access token can work for up to 30 seconds after the change.
- To disconnect one client, revoke it on the WebUI's **Connected apps** page.
- After a reboot, while the clock is behind the time recorded at sign-in, token requests answer 503 `AUTH_CLOCK_NOT_SET` and nothing is revoked.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `access_denied` after Approve | The account is not in the `sudo` group, or is locked or expired (`decide` in `wlanpi_core/core/oauth.py`). |
| Client reports `temporarily_unavailable` (429) | Too many registrations (10 per hour per address) or token requests (30 per minute). Wait and retry. |
| Registration returns 404 | Dynamic client registration is turned off on this device (`OAUTH_DCR_ENABLED=false`). |
| Every `/oauth/` URL and the metadata return 404 | OAuth is turned off on this device (`OAUTH_ENABLED=false`). |

The endpoints and settings are listed in the [OAuth reference](reference.md). Why the design differs from the MCP specification in places is explained in [OAuth design deviations](deviations.md).
