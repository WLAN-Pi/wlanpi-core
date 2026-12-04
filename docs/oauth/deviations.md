# OAuth design deviations

WLAN Pi's OAuth design follows OAuth 2.1 and the MCP authorization specification, with a few deliberate differences. Each one fits a single-owner appliance on a local network, and each has a planned way out. This page explains why they exist.

## The MCP server passes the client's token to core

The MCP specification forbids token passthrough: a resource server should not forward the token it received to another service. wlanpi-mcp forwards the client's access token to the core API anyway.

Core is both the issuer and the only service wlanpi-mcp calls, on the same device. The token's `aud` lists both the MCP resource and the core API, so the second use is stated in the token rather than hidden. Phase 2 replaces passthrough with token exchange (RFC 8693), where wlanpi-mcp trades the client's token for one meant only for core.

## Tokens name two audiences

A token for an MCP client carries `aud = [core API, MCP resource]`, including when the client sends no `resource`. One sign-in then serves both hops, which passthrough needs.

As a consequence of passthrough, the MCP resource implies the core API. A client that sends `resource=<MCP resource>`, as Claude Desktop (through `mcp-remote`) and opencode do per RFC 8707, still gets `aud = [core API, MCP resource]`, because wlanpi-mcp forwards that token to core and core rejects a token whose `aud` lacks the core API. The rule applies at authorization, at the code exchange and at every refresh. A client that asks for the core API alone gets `[core API]`. The implication ends with passthrough, when phase 2 brings token exchange.

## Anyone on the network can register a client

Dynamic client registration is open on the LAN, because the launch clients register themselves and there is no account system to gate it. Registration alone grants nothing. The protections are:

- A person must still sign in with a `sudo` account and approve the client.
- The consent screen marks self-registered clients as unverified.
- Redirects are limited to loopback addresses unless an administrator allows an `https` origin.
- Registration is limited to 10 per hour per address, and to 256 clients in total.
- `OAUTH_DCR_ENABLED=false` turns it off.

## The MCP server validates tokens through core

Access tokens are HS256 JWTs whose revocation lives in core's database, so wlanpi-mcp cannot check them on its own. Instead it asks core's `GET /api/v1/auth/whoami` and caches a good answer for up to 30 seconds. A token revoked within that window fails at its first call to core, and wlanpi-mcp still answers that request with HTTP 401. Clients therefore always see a 401 they can recover from, never a successful response carrying a tool error.

## DNS-rebinding protection is replaced by an Origin check

The MCP SDK's DNS-rebinding protection checks the `Host` header, but the device answers to several names. wlanpi-mcp checks the `Origin` header instead. Requests without `Origin` are allowed because the launch clients are not browsers; a browser origin needs an explicit allowlist entry.

## Additions recorded during implementation

- **Legacy tokens at the MCP edge.** `WLANPI_MCP_ACCEPT_LEGACY_TOKENS` (default true) lets wlanpi-mcp accept tokens without `aud`, from `getjwt`, while passthrough lasts. Set it to false to require OAuth audiences.
- **A settings file for core.** `/etc/wlanpi-core/config.env` holds optional overrides such as `OAUTH_ISSUER`. Environment variables win, and an unreadable file is reported once and ignored.
- **Tokens and grants are stored together.** An access token, its refresh token and its grant are written in one transaction, so a failure cannot leave a grant without its tokens.
- **Revocations survive errors.** When answering an error also revokes something (a replayed code, a reused refresh token, an account that changed), the revocation is saved even though the request fails.
- **Resource normalization drops a root slash.** `https://h/` and `https://h` are the same resource. Both sides of every comparison are normalized the same way.

## Known limits

- An access token keeps working for up to 1 hour after a password change over SSH, removal from `sudo`, or an account lock, because those are noticed at the next refresh. Password changes in the WebUI and revocation from Connected apps take effect at once.
- Sign-in by IP address is not supported, because the certificate and the issuer use the `.local` name.
