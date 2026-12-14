# OAuth reference

wlanpi-core is the OAuth authorization server for WLAN Pi MCP clients. The WebUI serves the sign-in and consent pages; wlanpi-mcp and the core API are the protected resources. The generated [OpenAPI document](../openapi.json) has the full request and response schemas.

## Public endpoints

In the wlanpi-webui `feature/oauth` branch, nginx on port 443 forwards these paths to core. Errors are RFC 6749 bodies, `{"error": "...", "error_description": "..."}`, with `Cache-Control: no-store` and `Pragma: no-cache`. The status is 400, except 401 for `invalid_client`, 404 for an unknown path under `/oauth/`, 429 for a rate limit, and 503 with `Retry-After` when too many requests write at once. These endpoints never answer 422. On port 443 only the paths in this section reach core; the WebUI answers any other path under `/oauth/` itself, with a redirect to its sign-in page.

When the clock is not set yet after a reboot, `/oauth/token` answers `503 {"error": "AUTH_CLOCK_NOT_SET", "error_description": "NTP needs set; cannot proceed"}` with the same headers as every other error. Branch on `error`, and retry later. Bearer-authenticated API calls outside `/oauth/` keep core's shared form of that answer, which has `message` instead of `error_description`.

| Endpoint | Purpose | Limit |
|---|---|---|
| `GET /.well-known/oauth-authorization-server` | RFC 8414 server metadata | none |
| `POST /oauth/register` | RFC 7591 dynamic client registration, JSON body | 10 per hour per address |
| `POST /oauth/token` | Token endpoint, form-encoded | 30 per minute per address |
| `POST /oauth/revoke` | RFC 7009 revocation, form-encoded | 30 per minute per address |
| `GET, POST /oauth/authorize` | Sign-in and consent (served by wlanpi-webui) | set by wlanpi-webui |

### Server metadata

Every URL is built from `OAUTH_ISSUER`, never from the request's `Host` header.

```json
{
  "issuer": "https://wlanpi-<name>.local",
  "authorization_endpoint": "https://wlanpi-<name>.local/oauth/authorize",
  "token_endpoint": "https://wlanpi-<name>.local/oauth/token",
  "revocation_endpoint": "https://wlanpi-<name>.local/oauth/revoke",
  "registration_endpoint": "https://wlanpi-<name>.local/oauth/register",
  "response_types_supported": ["code"],
  "grant_types_supported": ["authorization_code", "refresh_token"],
  "code_challenge_methods_supported": ["S256"],
  "token_endpoint_auth_methods_supported": ["none"],
  "revocation_endpoint_auth_methods_supported": ["none"],
  "scopes_supported": ["wlanpi"],
  "authorization_response_iss_parameter_supported": true
}
```

`registration_endpoint` is present only while `OAUTH_DCR_ENABLED` is true.

### Client registration

- Public clients only: `token_endpoint_auth_method` must be `none` (the default).
- `redirect_uris`: 1 to 8 URIs. Each must be `http` on `127.0.0.1`, `[::1]` or `localhost` (any port), or `https` on an origin listed in `OAUTH_DCR_HTTPS_REDIRECT_ALLOWLIST`. User info and fragments are refused.
- `client_name`: optional, 1 to 64 printable characters, none of them `<`, `>`, `"`, `'`, `&` or a backtick.
- `scope`: `wlanpi` only. `grant_types`: a subset of `authorization_code` and `refresh_token`; core does not store the subset, every client gets a refresh token, and the registration response always lists both. `response_types`: `code`.
- At most 256 registered clients. At the cap, the least recently used client with no unrevoked grant is removed; if there is none, the answer is 429 with `Retry-After`. A client with a sign-in under way (a pending request or an unredeemed code) is passed over while another client can be removed.
- A preinstalled client, `wlanpi-mcp-cli` (redirect `http://127.0.0.1/callback`, any port), serves `wlanpi-mcp login` and does not count toward the cap.

### Authorization request

Sent to the WebUI. A signed-out browser signs in first: the WebUI keeps the query for up to 10 minutes on this boot and posts it to core after sign-in. While the browser is signed out, a query longer than 2048 bytes (URL-encoded) gets a 400 error page. A signed-in browser has no such limit.

An unknown client or an unregistered redirect URI shows an error page, because RFC 6749 section 4.1.2.1 forbids redirecting there. Every later error is redirected to the client with `error`, `state` and `iss`. Both kinds of error appear after sign-in.

Each consent page decides the request that it shows, so two requests open in one browser stay separate. Every response from `/oauth/authorize` carries `Cache-Control: no-store`.

| Parameter | Rule |
|---|---|
| `response_type` | `code` (else `unsupported_response_type`) |
| `client_id`, `redirect_uri` | Must match a registered client. A loopback redirect may use any port (RFC 8252 section 7.3 for `127.0.0.1` and `[::1]`; `localhost` gets the same rule). |
| `code_challenge`, `code_challenge_method` | Required; method `S256` only (else `invalid_request`) |
| `scope` | Omitted or `wlanpi` (else `invalid_scope`) |
| `resource` | None, or one of the two audiences below (else `invalid_target`). The WebUI refuses a parameter that appears twice with `invalid_request`, so send `resource` at most once. Omitted means both, and the MCP resource implies the core API, so only `resource=<core API>` alone narrows the grant ([deviations](deviations.md)). |
| `state` | Returned unchanged; up to 1024 characters |

Resources are compared after normalizing: scheme and host lowercased, default port dropped, trailing slashes removed. A successful redirect carries `code`, `state` and `iss`. `authorization_response_iss_parameter_supported: true` in the metadata tells clients that every redirect, error redirects and denials included, carries `iss` equal to the metadata `issuer` (RFC 9207 sections 2 and 3).

### Token endpoint

Body: `application/x-www-form-urlencoded`. A repeated parameter is `invalid_request`.

`grant_type=authorization_code`: `code`, `redirect_uri`, `client_id`, `code_verifier`, optional `resource`. The code works once; presenting it again revokes the grant it issued. The account is checked again, and a password changed since consent is `invalid_grant`.

`grant_type=refresh_token`: `refresh_token`, `client_id`, optional `resource` and `scope` within the grant. Each refresh returns a new refresh token. Presenting a replaced refresh token again revokes the whole grant. The grant is also revoked when the account is no longer an active `sudo` user or its password changed.

Response:

```json
{
  "access_token": "<JWT>",
  "token_type": "Bearer",
  "expires_in": 3600,
  "refresh_token": "<opaque>",
  "scope": "wlanpi"
}
```

### Revocation

Body: `token` and `client_id`, optional `token_type_hint`. A refresh token revokes its grant with every token issued under it; an access token revokes only itself. Unknown tokens, tokens of another `client_id` and legacy (non-OAuth) tokens are left alone, and the answer is 200. A missing `client_id` is 400 `invalid_request`; an unregistered one is 401 `invalid_client`.

## Tokens

| Item | Lifetime | Storage |
|---|---|---|
| Pending authorization request | 10 minutes, single use | `oauth_pending_requests`, by sha256 |
| Authorization code | 60 seconds, single use | `oauth_authorization_codes`, by sha256 |
| Access token | 1 hour | `tokens`, linked to its grant in `oauth_access_tokens` |
| Refresh token | 30 days, replaced on each use | `oauth_refresh_tokens`, by sha256 |
| Grant | 90 days from sign-in | `oauth_grants` |

Lifetimes run on the boot clock during the boot that issued them and fall back to the wall clock after a reboot. If the wall clock is behind after a reboot, the answer is 503 `AUTH_CLOCK_NOT_SET` and nothing is revoked.

Signing keys are stored encrypted with `fernet_key.b64` in the secrets directory. If that file is lost or replaced, core issues a new signing key the next time it mints a token, and every access token and legacy token issued before then answers 401. Grants and refresh tokens survive, so an OAuth client gets a new access token with its refresh token; legacy tokens must be minted again.

An access token is a core JWT with these extra claims: `aud` (the requested resources, with the core API added whenever the MCP resource is present), `scope`, `usr` (the account), `cid` (the client) and `gid` (the grant). Its `did` is `oauth:<client_id>`. The core API accepts it only when `aud` contains the core audience. `POST /api/v1/auth/token` refuses tokens that carry `cid`, so they cannot be traded for long-lived tokens.

`GET /api/v1/auth/whoami` returns `{did, usr, cid, aud, scope, exp}` for the presented token. wlanpi-mcp uses it to validate tokens.

## Internal endpoints

Only the WebUI calls these. They require a localhost caller with the WebUI's reserved `wlanpi-webui` bearer (or root's HMAC); tokens that carry `cid` are refused. The WebUI's nginx on port 443 has no location for them. Core's own nginx on port 31415 forwards every path, so the localhost check and the token are the guard there. They share a budget of 600 requests per minute per route, separate from the 90 per minute API limit. A malformed request is `400 {"error": "invalid_request", "redirectable": false}`, never 422.

| Endpoint | Purpose |
|---|---|
| `POST /api/v1/oauth/internal/authorize` | Validate the raw authorize parameters (JSON; unknown ones ignored) and hold the request. Returns `request_id`, `client_id`, `client_name`, `is_dynamic`, `redirect_uri`, `scope`, `resources`, or an error with `redirectable` and, when true, `redirect_url`. |
| `GET /api/v1/oauth/internal/requests/{id}` | The consent details of a pending request. |
| `POST /api/v1/oauth/internal/requests/{id}/decision` | `{username, approve}`. Returns `{redirect_url}` for approval (with `code`) and denial (with `error=access_denied`) alike. |
| `GET /api/v1/oauth/internal/grants?username=X` | That user's grants, newest first: `grant_id`, `client_id`, `client_name`, `is_dynamic`, `scope`, `resources`, `created_at`, `last_used`, `revoked`. |
| `DELETE /api/v1/oauth/internal/grants/{id}?username=X` | Revoke one of that user's grants with its tokens. 204, also when already revoked; 404 for an unknown grant or another user's. |

A successful `POST /api/v1/auth/pam/change` revokes every grant of that user.

## Settings

Set in `/etc/wlanpi-core/config.env` as `KEY=value` lines. Environment variables override the file. An unreadable file is reported once in the log and ignored.

| Setting | Default | Meaning |
|---|---|---|
| `OAUTH_ISSUER` | `https://wlanpi-<last 3 hex digits of the eth0 MAC>.local`; without an eth0 MAC, `https://<system hostname>.local` | Issuer and base of every published URL |
| `OAUTH_CORE_AUDIENCE` | issuer host on port 31415 | Audience the core API accepts |
| `OAUTH_MCP_RESOURCE` | issuer host on port 8767, path `/mcp` | Audience for wlanpi-mcp |
| `OAUTH_ENABLED` | `true` | Master switch. When `false`, the metadata document, `/oauth/register`, `/oauth/token`, `/oauth/revoke` and every `/api/v1/oauth/internal/*` endpoint answer 404 like an unknown path, before authentication or rate limits. OAuth access tokens already issued are refused with 401 while it is `false`; other bearer tokens keep working. |
| `OAUTH_DCR_ENABLED` | `true` | Allow dynamic client registration |
| `OAUTH_DCR_HTTPS_REDIRECT_ALLOWLIST` | `[]` | JSON list of `https://host[:port]` origins allowed as redirects |

## Cleanup

Expired pending requests and codes of a client are deleted when that client starts or completes another sign-in. A client keeps at most 50 pending requests; when it starts another, its oldest ones are deleted, and a consent page for a deleted request answers `invalid_request`. Every 5 minutes the health check also deletes expired pending requests, codes and refresh tokens, and registered clients unused for 30 days that have no unrevoked grant. Rows are kept while the clock is unset.
