"""OAuth 2.1 authorization server endpoints, mounted at the app root.

nginx on :443 proxies these paths to core; the WebUI serves /oauth/authorize.
Every error is an RFC 6749 JSON body (see core.oauth.OAuthRoute).
"""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from wlanpi_core.core.config import settings
from wlanpi_core.core.oauth import (
    NO_STORE,
    OAuthRoute,
    authorization_server_metadata,
    parse_registration,
    register_client,
    registration_response,
)
from wlanpi_core.core.rate_limit import address_key, rate_limit
from wlanpi_core.core.repositories import OAuthRepository

router = APIRouter(route_class=OAuthRoute, tags=["oauth"])

OAUTH_ERROR_RESPONSE = {
    "description": 'RFC 6749 error: `{"error": "...", "error_description": "..."}`'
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
        Depends(rate_limit("10/hour", scope="oauth_register", key=address_key))
    ],
    responses={
        400: OAUTH_ERROR_RESPONSE,
        404: {"description": "Dynamic client registration is disabled"},
        429: {
            "description": "Rate limit (10 per hour per address) or client cap reached"
        },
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
    if not settings.OAUTH_DCR_ENABLED:
        raise HTTPException(status_code=404, detail="Not Found")
    metadata = parse_registration(await request.body())
    async with request.app.state.db_manager.session() as session:
        client_id = await register_client(OAuthRepository(session), metadata)
        await session.commit()
    return JSONResponse(
        status_code=201,
        content=registration_response(client_id, metadata),
        headers=NO_STORE,
    )
