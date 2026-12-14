# OAuth design deviations

The three OAuth pull requests (`wlanpi-core`, `wlanpi-webui`, and `wlanpi-mcp`) target the MCP authorization specification revision `2025-06-18`: RFC 8414 metadata, RFC 7591 dynamic client registration, the authorization code grant with PKCE `S256`, and the RFC 8707 `resource` parameter. Two newer revisions exist (`2025-11-25` and the current revision `2026-07-28`); the MUST and MUST NOT rules quoted in the token-passthrough and legacy-token deviations below read the same across all three revisions (`2025-06-18`, `2025-11-25`, and `2026-07-28`). This page lists where the implementation differs from that specification or leaves a behavior open. Statements about wlanpi-mcp and wlanpi-webui describe their `feature/oauth` branches; wlanpi-core does not run or test that code.

## The MCP server passes the client's token to core

In section "Access Token Privilege Restriction" ([2025-06-18 `authorization.mdx` line 368](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/1df64b25288f208a4a5f82558f968197053e2cf2/docs/specification/2025-06-18/basic/authorization.mdx#L368), [2026-07-28 `authorization/security-considerations.mdx` line 126](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/1df64b25288f208a4a5f82558f968197053e2cf2/docs/specification/2026-07-28/basic/authorization/security-considerations.mdx#L126)), the specification states:

> If the MCP server makes requests to upstream APIs, it may act as an OAuth client to them. The access token used at the upstream API is a separate token, issued by the upstream authorization server. The MCP server **MUST NOT** pass through the token it received from the MCP client.

wlanpi-mcp forwards the client's access token to the core API (its `CoreClient` sends the token it received). The token's `aud` lists both the MCP resource and the core API, and core rejects a token whose `aud` lacks the core API (`TokenManager._validate_audience`).

## The MCP server accepts tokens with no `aud`

In the same section, "Access Token Privilege Restriction" ([2025-06-18 `authorization.mdx` line 366](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/1df64b25288f208a4a5f82558f968197053e2cf2/docs/specification/2025-06-18/basic/authorization.mdx#L366), [2026-07-28 `authorization/security-considerations.mdx` line 124](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/1df64b25288f208a4a5f82558f968197053e2cf2/docs/specification/2026-07-28/basic/authorization/security-considerations.mdx#L124)), the specification states:

> MCP servers **MUST** only accept tokens specifically intended for themselves and **MUST** reject tokens that do not include them in the audience claim or otherwise verify that they are the intended recipient of the token.

`WLANPI_MCP_ACCEPT_LEGACY_TOKENS` defaults to `true` in phase 1 (an owner decision so existing `getjwt` setups keep working after an upgrade), which lets wlanpi-mcp accept legacy wlanpi-core JWTs that carry no `aud` claim. Setting `WLANPI_MCP_ACCEPT_LEGACY_TOKENS=false` enforces the rule and rejects tokens without an `aud` claim.

## Tokens name two audiences

A token for an MCP client carries `aud = [core API, MCP resource]`, including when the client sends no `resource`. The code adds the core API to every set that contains the MCP resource (`with_implied_audiences`), at authorization, at the code exchange and at every refresh. A request for the core API alone gets `[core API]`.

## Anyone on the network can register a client

`POST /oauth/register` needs no credentials. Registration alone issues no token. The limits in code are:

- A token is issued only after a local account in the `sudo` group approves the request (`decide` in `wlanpi_core/core/oauth.py`).
- Redirects are limited to `http` loopback addresses unless `OAUTH_DCR_HTTPS_REDIRECT_ALLOWLIST` lists an `https` origin.
- Registration is limited to 10 per hour per address, and to 256 clients in total.
- `OAUTH_DCR_ENABLED=false` turns registration off.
- The consent view carries `is_dynamic`. The wlanpi-webui consent page labels such clients "Self-registered, unverified".

Specification status in later revisions:

- Revision `2025-11-25` downgraded dynamic client registration to **MAY** ("included for backwards compatibility with earlier versions of the MCP authorization spec") and made Client ID Metadata Documents a **SHOULD**.
- Revision `2026-07-28` deprecates dynamic client registration ([`client-registration.mdx` lines 138 to 151](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/1df64b25288f208a4a5f82558f968197053e2cf2/docs/specification/2026-07-28/basic/authorization/client-registration.mdx#L138-L151)), and the [deprecated features registry](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/1df64b25288f208a4a5f82558f968197053e2cf2/docs/specification/2026-07-28/deprecated.mdx) schedules removal for the first revision released on or after `2027-07-28`.
- Core does not support Client ID Metadata Documents; `WLAN-Pi/wlanpi-core#516` tracks that decision.
- Revision `2026-07-28` requires clients to send `application_type` when they register; core ignores `application_type` and registers the client.

## The MCP server validates tokens through core

Access tokens are HS256 JWTs and their revocation is stored in core's database. wlanpi-mcp calls `GET /api/v1/auth/whoami` and caches a good answer for at most 30 seconds.

This 30-second cache window is a permitted propagation delay under [RFC 7009 section 2.2](https://www.rfc-editor.org/rfc/rfc7009#section-2.2), not a specification deviation (MCP "Token Handling", [2025-06-18 `authorization.mdx` line 267](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/1df64b25288f208a4a5f82558f968197053e2cf2/docs/specification/2025-06-18/basic/authorization.mdx#L267), sets no revocation deadline and RFC 7009 allows a propagation delay while implementations minimize the window). When a cached token is revoked inside that window, `tools/call` (and any request that hits core) receives HTTP 401 immediately and evicts the cache entry, while session operations that do not call core (`initialize`, `tools/list`) can lag up to the 30-second cache TTL before returning HTTP 401 (wlanpi-mcp `docs/auth-flow.md`).

## DNS-rebinding protection is replaced by an Origin check

wlanpi-mcp leaves the MCP SDK's DNS-rebinding protection off and checks the `Origin` header on `/mcp` instead. A request without `Origin` passes. A request with `Origin` must match `WLANPI_MCP_ALLOWED_ORIGINS`, which is empty by default (wlanpi-mcp `docs/auth-flow.md`).

## `OAUTH_ENABLED=false` does not disable MCP protected resource metadata

`OAUTH_ENABLED=false` in `/etc/wlanpi-core/config.env` is core's emergency kill switch and staged-rollout toggle; it does not propagate to wlanpi-mcp (which runs as the separate `wlanpi-mcp` user and does not read core's config or make unauthenticated probes to core). While `OAUTH_ENABLED=false`, `:8767` continues serving its static RFC 9728 protected resource metadata (`200`) and `WWW-Authenticate: Bearer resource_metadata="..."` on `401`, pointing at an authorization server whose metadata endpoint returns `404`. Core still blocks all OAuth endpoints (`404`) and rejects every OAuth access token (`401`), so no OAuth flow or OAuth tool call can succeed and clients stop at the `404` authorization server metadata; legacy `getjwt` tokens continue working when `WLANPI_MCP_ACCEPT_LEGACY_TOKENS=true`.

## Additions recorded during implementation

- **A settings file for core.** `/etc/wlanpi-core/config.env` holds optional overrides such as `OAUTH_ISSUER`. Environment variables win, and an unreadable file is reported once and ignored. No package installs this file.
- **Tokens and grants are stored together.** An access token, its refresh token and its grant are written in one transaction.
- **Revocations survive errors.** When answering an error also revokes something (a replayed code, a reused refresh token, an account that changed), the revocation is saved even though the request fails.
- **Resource normalization drops a trailing slash.** `https://h/` and `https://h` are the same resource. Both sides of every comparison are normalized the same way.

## Known limits

- A refresh checks the account, and so does every use of an access token (the account status is read at most every 30 seconds). After a password change over SSH, removal from `sudo`, an account lock or deletion, the next refresh fails with `invalid_grant`, and an access token already issued is refused within 30 seconds; either one revokes the grant and its access tokens. A password change through the WebUI (`POST /api/v1/auth/pam/change`) revokes the user's grants, and revocation from Connected apps revokes the grant.
- The certificate on the device lists `localhost`, the `.local` names and fixed addresses in its subject alternative names, not the address a client reaches the device on, and the issuer is a `.local` URL. Use the `.local` name.
