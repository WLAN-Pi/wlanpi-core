"""OAuth 2.1 authorization server: errors, metadata, and client registration.

Core owns the protocol endpoints; the WebUI owns login and consent. Every URL
published here is built from settings.OAUTH_ISSUER, never from the request's
Host header.
"""

import json
import secrets
import time
from collections.abc import Callable, Coroutine
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException

from wlanpi_core.core.config import settings
from wlanpi_core.core.database import DatabaseManager
from wlanpi_core.core.logging import get_logger
from wlanpi_core.core.repositories import OAuthRepository

log = get_logger(__name__)

SCOPE = "wlanpi"
GRANT_TYPES = ("authorization_code", "refresh_token")
RESPONSE_TYPES = ("code",)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
MAX_DCR_CLIENTS = 256
MAX_REDIRECT_URIS = 8
MAX_CLIENT_NAME_LENGTH = 64
MAX_REGISTRATION_BYTES = 8192
# Preseeded first-party client for `wlanpi-mcp login` (loopback, any port).
MCP_CLI_CLIENT_ID = "wlanpi-mcp-cli"
MCP_CLI_REDIRECT_URI = "http://127.0.0.1/callback"

NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


class OAuthError(Exception):
    """An RFC 6749 / RFC 7591 error answered as JSON `error`/`error_description`."""

    def __init__(
        self,
        error: str,
        description: str,
        status_code: int = 400,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(description)
        self.error = error
        self.description = description
        # RFC 6749 section 5.2: 401 only for invalid_client.
        self.status_code = 401 if error == "invalid_client" else status_code
        self.headers = headers or {}


def oauth_error_response(exc: OAuthError) -> JSONResponse:
    """Render exc with the no-store headers every OAuth response carries."""
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.error, "error_description": exc.description},
        headers={**NO_STORE, **exc.headers},
    )


def _from_http_exception(exc: StarletteHTTPException) -> OAuthError:
    error = {
        401: "invalid_client",
        404: "not_found",
        429: "temporarily_unavailable",
        503: "temporarily_unavailable",
    }.get(exc.status_code, "invalid_request")
    return OAuthError(error, str(exc.detail), exc.status_code, dict(exc.headers or {}))


async def oauth_http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> Response:
    """Answer unmatched paths under /oauth/ in RFC 6749 form, not FastAPI's.

    A request that matches no route never reaches OAuthRoute, so without
    this handler /oauth/introspect would return a bare `{"detail": ...}`
    body without the no-store headers. Everything outside /oauth/ keeps
    FastAPI's default handling.
    """
    if request.url.path.startswith("/oauth/"):
        return oauth_error_response(_from_http_exception(exc))
    return await http_exception_handler(request, exc)


class OAuthRoute(APIRoute):
    """Route class for /oauth/*: every error is an RFC 6749 JSON body, never 422.

    Errors from dependencies (such as the rate limit) and from FastAPI's own
    request validation are converted too, keeping the status and headers.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """Wrap the default handler so errors leave in OAuth form."""
        handler = super().get_route_handler()

        async def oauth_handler(request: Request) -> Response:
            try:
                return await handler(request)
            except OAuthError as exc:
                return oauth_error_response(exc)
            except RequestValidationError:
                return oauth_error_response(
                    OAuthError("invalid_request", "Malformed request")
                )
            except HTTPException as exc:
                return oauth_error_response(_from_http_exception(exc))

        return oauth_handler


def authorization_server_metadata() -> dict[str, Any]:
    """Return RFC 8414 metadata, built only from settings.OAUTH_ISSUER."""
    issuer = settings.OAUTH_ISSUER.rstrip("/")
    metadata: dict[str, Any] = {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/oauth/authorize",
        "token_endpoint": f"{issuer}/oauth/token",
        "revocation_endpoint": f"{issuer}/oauth/revoke",
        "response_types_supported": list(RESPONSE_TYPES),
        "grant_types_supported": list(GRANT_TYPES),
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "revocation_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": [SCOPE],
    }
    if settings.OAUTH_DCR_ENABLED:
        metadata["registration_endpoint"] = f"{issuer}/oauth/register"
    return metadata


def _metadata_error(description: str) -> OAuthError:
    return OAuthError("invalid_client_metadata", description)


def _origin(scheme: str, host: str, port: int | None) -> str:
    host = f"[{host}]" if ":" in host else host
    return f"{scheme}://{host}" + (f":{port}" if port is not None else "")


def validate_redirect_uri(uri: Any) -> str:
    """Accept loopback http URIs on any port, or https on an allowlisted origin.

    Raises:
        OAuthError: invalid_redirect_uri for anything else.
    """
    if not isinstance(uri, str) or not uri or len(uri) > 2048:
        raise OAuthError("invalid_redirect_uri", "redirect_uris must be URL strings")
    try:
        parts = urlsplit(uri)
        port = parts.port
    except ValueError:
        raise OAuthError("invalid_redirect_uri", "Malformed redirect URI") from None
    host = (parts.hostname or "").lower()
    if parts.username is not None or parts.password is not None or parts.fragment:
        raise OAuthError(
            "invalid_redirect_uri", "Redirect URIs may not carry userinfo or a fragment"
        )
    if parts.scheme == "http" and host in LOOPBACK_HOSTS:
        return uri
    if parts.scheme == "https" and host:
        allowed = {
            origin.rstrip("/").lower()
            for origin in settings.OAUTH_DCR_HTTPS_REDIRECT_ALLOWLIST
        }
        if _origin("https", host, port) in allowed:
            return uri
    raise OAuthError(
        "invalid_redirect_uri",
        "Redirect URIs must be http on 127.0.0.1, [::1] or localhost",
    )


def _validate_client_name(name: Any) -> str | None:
    if name is None:
        return None
    if not isinstance(name, str):
        raise _metadata_error("client_name must be a string")
    name = name.strip()
    if not name or len(name) > MAX_CLIENT_NAME_LENGTH:
        raise _metadata_error(
            f"client_name must be 1 to {MAX_CLIENT_NAME_LENGTH} characters"
        )
    # Shown on the consent screen: printable text only, no markup characters.
    if not name.isprintable() or any(c in name for c in "<>\"'`&"):
        raise _metadata_error("client_name contains characters that are not allowed")
    return name


def _validate_subset(
    metadata: dict[str, Any], field: str, allowed: tuple[str, ...], default: list[str]
) -> list[str]:
    value = metadata.get(field, default)
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(item, str) and item in allowed for item in value)
    ):
        raise _metadata_error(f"{field} must be a non-empty subset of {list(allowed)}")
    return list(dict.fromkeys(value))


def parse_registration(body: bytes) -> dict[str, Any]:
    """Validate an RFC 7591 registration body for a public client.

    Returns the client metadata to store and echo back.

    Raises:
        OAuthError: invalid_client_metadata or invalid_redirect_uri.
    """
    if len(body) > MAX_REGISTRATION_BYTES:
        raise _metadata_error("Registration request is too large")
    try:
        metadata = json.loads(body)
    except (UnicodeDecodeError, ValueError):
        raise _metadata_error("Body must be a JSON object") from None
    if not isinstance(metadata, dict):
        raise _metadata_error("Body must be a JSON object")

    auth_method = metadata.get("token_endpoint_auth_method", "none")
    if auth_method != "none":
        raise _metadata_error("Only public clients (token_endpoint_auth_method=none)")
    scope = metadata.get("scope", SCOPE)
    if scope != SCOPE:
        raise _metadata_error(f"scope must be {SCOPE!r}")

    redirect_uris = metadata.get("redirect_uris")
    if (
        not isinstance(redirect_uris, list)
        or not redirect_uris
        or len(redirect_uris) > MAX_REDIRECT_URIS
    ):
        raise OAuthError(
            "invalid_redirect_uri",
            f"redirect_uris must list 1 to {MAX_REDIRECT_URIS} URIs",
        )
    return {
        "redirect_uris": [validate_redirect_uri(uri) for uri in redirect_uris],
        "client_name": _validate_client_name(metadata.get("client_name")),
        "grant_types": _validate_subset(
            metadata, "grant_types", GRANT_TYPES, ["authorization_code"]
        ),
        "response_types": _validate_subset(
            metadata, "response_types", RESPONSE_TYPES, ["code"]
        ),
    }


async def register_client(repo: OAuthRepository, metadata: dict[str, Any]) -> str:
    """Store a DCR client and return its client_id.

    At MAX_DCR_CLIENTS the least recently used client with no unrevoked grant
    is evicted first; when every client has one, registration is refused.

    Raises:
        OAuthError: 429 temporarily_unavailable when no client can be evicted.
    """
    if await repo.count_dynamic_clients() >= MAX_DCR_CLIENTS:
        idle = await repo.least_recently_used_idle_client()
        if idle is None:
            raise OAuthError(
                "temporarily_unavailable",
                "Client registration limit reached",
                status_code=429,
            )
        log.info("Evicting idle OAuth client %s to register another", idle.client_id)
        await repo.delete_client(idle)
    client_id = f"dcr-{secrets.token_urlsafe(18)}"
    await repo.add_client(
        client_id, metadata["redirect_uris"], client_name=metadata["client_name"]
    )
    return client_id


def registration_response(client_id: str, metadata: dict[str, Any]) -> dict[str, Any]:
    """Return the RFC 7591 client information response."""
    response = {
        "client_id": client_id,
        "client_id_issued_at": int(time.time()),
        "redirect_uris": metadata["redirect_uris"],
        "grant_types": metadata["grant_types"],
        "response_types": metadata["response_types"],
        "token_endpoint_auth_method": "none",
        "scope": SCOPE,
    }
    if metadata["client_name"] is not None:
        response["client_name"] = metadata["client_name"]
    return response


async def ensure_first_party_clients(db_manager: DatabaseManager) -> None:
    """Create the preseeded wlanpi-mcp-cli client if it is missing."""
    async with db_manager.session() as session:
        repo = OAuthRepository(session)
        if await repo.get_client(MCP_CLI_CLIENT_ID) is None:
            await repo.add_client(
                MCP_CLI_CLIENT_ID,
                [MCP_CLI_REDIRECT_URI],
                client_name="wlanpi-mcp CLI",
                dynamic=False,
            )
            await session.commit()
