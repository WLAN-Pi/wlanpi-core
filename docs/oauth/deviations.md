# OAuth design deviations

wlanpi-core implements the pieces the MCP authorization specification (revision 2025-06-18) names for the authorization server: RFC 8414 metadata, RFC 7591 dynamic client registration, the authorization code grant with PKCE `S256`, and the RFC 8707 `resource` parameter. This page lists where the implementation differs from that specification or leaves a behavior open. Statements about wlanpi-mcp and wlanpi-webui describe their `feature/oauth` branches; wlanpi-core does not run or test that code.

## The MCP server passes the client's token to core

The specification says the MCP server "MUST NOT pass through the token it received from the MCP client" when it calls an upstream API. wlanpi-mcp forwards the client's access token to the core API (its `CoreClient` sends the token it received).

The token's `aud` lists both the MCP resource and the core API. Core rejects a token whose `aud` lacks the core API (`TokenManager._validate_audience`).

## Tokens name two audiences

A token for an MCP client carries `aud = [core API, MCP resource]`, including when the client sends no `resource`. The code adds the core API to every set that contains the MCP resource (`with_implied_audiences`), at authorization, at the code exchange and at every refresh. A request for the core API alone gets `[core API]`.

## Anyone on the network can register a client

`POST /oauth/register` needs no credentials. Registration alone issues no token. The limits in code are:

- A token is issued only after a local account in the `sudo` group approves the request (`decide` in `wlanpi_core/core/oauth.py`).
- Redirects are limited to `http` loopback addresses unless `OAUTH_DCR_HTTPS_REDIRECT_ALLOWLIST` lists an `https` origin.
- Registration is limited to 10 per hour per address, and to 256 clients in total.
- `OAUTH_DCR_ENABLED=false` turns registration off.
- The consent view carries `is_dynamic`. The wlanpi-webui consent page labels such clients "Self-registered, unverified".

## The MCP server validates tokens through core

Access tokens are HS256 JWTs and their revocation is stored in core's database. wlanpi-mcp calls `GET /api/v1/auth/whoami` and caches a good answer for at most 30 seconds. When a cached token is revoked inside that window, the next call from wlanpi-mcp to core gets a 401, and wlanpi-mcp then answers its client with HTTP 401 (wlanpi-mcp `docs/auth-flow.md`).

## DNS-rebinding protection is replaced by an Origin check

wlanpi-mcp leaves the MCP SDK's DNS-rebinding protection off and checks the `Origin` header on `/mcp` instead. A request without `Origin` passes. A request with `Origin` must match `WLANPI_MCP_ALLOWED_ORIGINS`, which is empty by default (wlanpi-mcp `docs/auth-flow.md`).

## Additions recorded during implementation

- **Legacy tokens at the MCP edge.** `WLANPI_MCP_ACCEPT_LEGACY_TOKENS` (default true) lets wlanpi-mcp accept tokens without `aud`, such as those from `getjwt`.
- **A settings file for core.** `/etc/wlanpi-core/config.env` holds optional overrides such as `OAUTH_ISSUER`. Environment variables win, and an unreadable file is reported once and ignored. No package installs this file.
- **Tokens and grants are stored together.** An access token, its refresh token and its grant are written in one transaction.
- **Revocations survive errors.** When answering an error also revokes something (a replayed code, a reused refresh token, an account that changed), the revocation is saved even though the request fails.
- **Resource normalization drops a trailing slash.** `https://h/` and `https://h` are the same resource. Both sides of every comparison are normalized the same way.

## Known limits

- A refresh checks the account. After a password change over SSH, removal from `sudo`, or an account lock, an access token that was already issued stays valid (up to 1 hour) until the client's next refresh attempt fails; that failure revokes the grant and its access tokens (run on a WLAN Pi M4: whoami 200 after `chpasswd`, `invalid_grant` on refresh, whoami 401 after that). A password change through the WebUI (`POST /api/v1/auth/pam/change`) revokes the user's grants, and revocation from Connected apps revokes the grant.
- The certificate on the device lists `localhost`, the `.local` names and fixed addresses in its subject alternative names, not the address a client reaches the device on, and the issuer is a `.local` URL. Use the `.local` name.
