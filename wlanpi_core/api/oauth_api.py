"""OAuth authorization server endpoints, mounted at the app root.

The WebUI serves /oauth/authorize. Every error is an RFC 6749 JSON body (see
core.oauth.OAuthRoute).
"""

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

from wlanpi_core.core.oauth import (
    NO_STORE,
    OAuthRoute,
    authorization_server_metadata,
    exchange_token,
    parse_registration,
    parse_token_form,
    register_dynamic_client,
    registration_response,
    require_dcr_enabled,
    require_oauth_enabled,
    revoke_token,
)
from wlanpi_core.core.rate_limit import address_key, rate_limit

router = APIRouter(
    route_class=OAuthRoute,
    tags=["oauth"],
    dependencies=[Depends(require_oauth_enabled)],
)

OAUTH_ERROR_RESPONSE = {
    "description": 'RFC 6749 error: `{"error": "...", "error_description": "..."}`'
}
BUSY_RESPONSE = {
    "description": "temporarily_unavailable: too many requests are writing; "
    "retry after `Retry-After` seconds"
}


@router.get(
    "/.well-known/oauth-authorization-server",
    summary="OAuth authorization server metadata",
)
async def oauth_metadata() -> dict[str, Any]:
    """
    Return RFC 8414 authorization server metadata.

    Every endpoint URL is built from the configured issuer (`OAUTH_ISSUER`),
    never from the request's Host header. `registration_endpoint` is present
    only while dynamic client registration is enabled.
    """
    return authorization_server_metadata()


@router.post(
    "/oauth/register",
    status_code=201,
    summary="Register an OAuth public client (RFC 7591)",
    dependencies=[
        Depends(require_dcr_enabled),
        Depends(rate_limit("10/hour", scope="oauth_register", key=address_key)),
    ],
    responses={
        400: OAUTH_ERROR_RESPONSE,
        404: {"description": "Dynamic client registration is disabled"},
        429: {
            "description": "Rate limit (10 per hour per address) or client cap reached"
        },
        503: BUSY_RESPONSE,
    },
)
async def oauth_register(request: Request) -> JSONResponse:
    """
    Register a public OAuth client and return its `client_id`.

    Send a JSON object with `redirect_uris` and optionally `client_name`,
    `grant_types`, `response_types`, `token_endpoint_auth_method` (`none`
    only) and `scope` (`wlanpi` only). Redirect URIs must be `http` on
    `127.0.0.1`, `[::1]` or `localhost`, any port; `https` is accepted only
    for origins in `OAUTH_DCR_HTTPS_REDIRECT_ALLOWLIST`. At 256 registered
    clients the least recently used client with no live grant is removed;
    when there is none the answer is 429.
    """
    metadata = parse_registration(await request.body())
    client_id = await register_dynamic_client(request.app.state.db_manager, metadata)
    return JSONResponse(
        status_code=201,
        content=registration_response(client_id, metadata),
        headers=NO_STORE,
    )


@router.post(
    "/oauth/token",
    summary="Exchange an authorization code or refresh token for tokens",
    dependencies=[
        Depends(rate_limit("30/minute", scope="oauth_token", key=address_key))
    ],
    responses={
        400: OAUTH_ERROR_RESPONSE,
        401: {"description": "invalid_client: unknown client_id"},
        429: {"description": "Rate limit (30 per minute per address)"},
        503: {
            "description": "AUTH_CLOCK_NOT_SET: rebooted and the clock is not set; "
            "or temporarily_unavailable with `Retry-After`: too many requests are writing"
        },
    },
)
async def oauth_token(request: Request) -> JSONResponse:
    """
    Redeem an authorization code (RFC 6749 section 4.1.3, PKCE S256).

    Send `application/x-www-form-urlencoded` with `grant_type`, `code`,
    `redirect_uri`, `client_id`, `code_verifier` and optionally one
    `resource` (one of the audiences the code was issued for; omitted means
    all of them). Any repeated parameter is `invalid_request`. The code
    works once; a replay revokes the grant it issued. The access token lasts
    1 hour.

    `grant_type=refresh_token` with `refresh_token` and `client_id` (and an
    optional `resource` or `scope` within the grant) rotates the refresh
    token. Presenting a rotated refresh token again revokes the whole grant.
    The grant is also revoked when the account is no longer an active sudo
    user or its password changed since consent.
    """
    form = parse_token_form(request.headers.get("Content-Type"), await request.body())
    tokens = await exchange_token(
        request.app.state.db_manager, request.app.state.token_manager, form
    )
    return JSONResponse(content=tokens, headers=NO_STORE)


@router.post(
    "/oauth/revoke",
    summary="Revoke a refresh or access token (RFC 7009)",
    dependencies=[
        Depends(rate_limit("30/minute", scope="oauth_revoke", key=address_key))
    ],
    responses={
        400: OAUTH_ERROR_RESPONSE,
        401: {"description": "invalid_client: unknown client_id"},
        429: {"description": "Rate limit (30 per minute per address)"},
        503: BUSY_RESPONSE,
    },
)
async def oauth_revoke(request: Request) -> Response:
    """
    Revoke a token; the answer is 200 whether or not the token was known.

    Send `application/x-www-form-urlencoded` with `token` and `client_id`,
    and optionally `token_type_hint`. A refresh token revokes its whole
    grant, with every access token issued under it. An access token revokes
    only itself. A token belonging to another `client_id` is left alone. A
    missing `client_id` is `invalid_request` and an unregistered one is
    `invalid_client`.
    """
    form = parse_token_form(request.headers.get("Content-Type"), await request.body())
    await revoke_token(request.app.state.db_manager, form)
    return Response(status_code=200, headers=NO_STORE)
