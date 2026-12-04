"""OAuth 2.1 authorization server: errors, metadata, and client registration.

Core owns the protocol endpoints; the WebUI owns login and consent. Every URL
published here is built from settings.OAUTH_ISSUER, never from the request's
Host header.
"""

import asyncio
import json
import re
import secrets
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import SplitResult, parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import HTTPException, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException

from wlanpi_core.core.auth import AuthClockNotSetError
from wlanpi_core.core.config import settings
from wlanpi_core.core.database import DatabaseManager
from wlanpi_core.core.logging import get_logger
from wlanpi_core.core.models import OAuthClient, OAuthPendingRequest
from wlanpi_core.core.repositories import OAuthRepository
from wlanpi_core.core.token import BootDeadline, JWTError
from wlanpi_core.services.pam_service import _account_status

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


# --- Authorization endpoint backend (CORE-6) -------------------------------

PENDING_REQUEST_LIFETIME_S = 600
CODE_LIFETIME_S = 60
MAX_STATE_LENGTH = 1024
_PKCE_CHALLENGE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
_DEFAULT_PORTS = {"http": 80, "https": 443}


@dataclass
class AuthorizeError(Exception):
    """An authorize-request error; redirect_uri is set only when it may redirect.

    RFC 6749 section 4.1.2.1: an unknown client or a bad redirect URI is shown
    to the user and never redirected; any later error goes back to the client.
    """

    error: str
    description: str
    redirect_uri: str | None = None
    state: str | None = None

    def body(self) -> dict[str, Any]:
        """Return the internal API error body the WebUI reads."""
        body: dict[str, Any] = {
            "error": self.error,
            "error_description": self.description,
            "redirectable": self.redirect_uri is not None,
        }
        if self.redirect_uri is not None:
            body["redirect_url"] = client_redirect_url(
                self.redirect_uri,
                {"error": self.error, "error_description": self.description},
                self.state,
            )
        return body


def normalize_resource(uri: str) -> str | None:
    """Normalize an RFC 8707 resource for comparison; None if malformed.

    Scheme and host are lowercased, a default port is dropped, and trailing
    slashes are removed from the path (so `https://h/` equals `https://h`).
    """
    try:
        parts = urlsplit(uri.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in _DEFAULT_PORTS or not host or parts.fragment:
        return None
    if ":" in host:
        host = f"[{host}]"
    netloc = host if port in (None, _DEFAULT_PORTS[scheme]) else f"{host}:{port}"
    return urlunsplit((scheme, netloc, parts.path.rstrip("/"), parts.query, ""))


def known_resources() -> dict[str, str]:
    """Map each normalized audience this server issues for to its configured form."""
    resources = {}
    for configured in (settings.OAUTH_CORE_AUDIENCE, settings.OAUTH_MCP_RESOURCE):
        normalized = normalize_resource(configured)
        if normalized is not None:
            resources[normalized] = configured
    return resources


def with_implied_audiences(resources: list[str]) -> list[str]:
    """Add the core audience to any set that names the MCP resource.

    During phase-1 passthrough (deviation 1) the MCP server forwards the
    client's token to core, and core rejects a token whose aud lacks the core
    audience. So the MCP resource implies core: [MCP] becomes [core, MCP],
    while [core] alone stays [core]. Returns the set in configured order.
    """
    known = known_resources()
    core = known.get(normalize_resource(settings.OAUTH_CORE_AUDIENCE) or "")
    mcp = known.get(normalize_resource(settings.OAUTH_MCP_RESOURCE) or "")
    chosen = set(resources)
    if mcp is not None and core is not None and mcp in chosen:
        chosen.add(core)
    ordered = [uri for uri in known.values() if uri in chosen]
    return ordered + [uri for uri in resources if uri not in ordered]


def _loopback(parts: SplitResult) -> bool:
    return parts.scheme == "http" and (parts.hostname or "").lower() in LOOPBACK_HOSTS


def redirect_uri_matches(requested: str, registered: list[str]) -> bool:
    """Match exactly, except that a loopback URI may use any port (RFC 8252 7.3)."""
    if requested in registered:
        return True
    try:
        want = urlsplit(requested)
        if want.port is not None and not _loopback(want):
            return False
    except ValueError:
        return False
    for candidate in registered:
        have = urlsplit(candidate)
        if (
            _loopback(want)
            and _loopback(have)
            and (want.hostname or "").lower() == (have.hostname or "").lower()
            and (want.path, want.query) == (have.path, have.query)
            and not want.fragment
        ):
            return True
    return False


def client_redirect_url(
    redirect_uri: str, params: dict[str, str], state: str | None
) -> str:
    """Append params, state and iss (RFC 9207) to the client's redirect URI."""
    parts = urlsplit(redirect_uri)
    query = parse_qsl(parts.query, keep_blank_values=True)
    query.extend(params.items())
    if state is not None:
        query.append(("state", state))
    query.append(("iss", settings.OAUTH_ISSUER.rstrip("/")))
    return urlunsplit(parts._replace(query=urlencode(query)))


def _string_param(params: dict[str, Any], name: str) -> str | None:
    value = params.get(name)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise AuthorizeError("invalid_request", f"{name} must be a string")
    return value


def _resources(raw: Any, redirect: dict[str, Any]) -> list[str]:
    known = known_resources()
    if raw is None or raw == "" or raw == []:
        return list(dict.fromkeys(known.values()))
    values = raw if isinstance(raw, list) else [raw]
    resources = []
    for value in values:
        normalized = normalize_resource(value) if isinstance(value, str) else None
        if normalized not in known:
            raise AuthorizeError("invalid_target", "Unknown resource", **redirect)
        resources.append(known[normalized])
    return with_implied_audiences(list(dict.fromkeys(resources)))


async def validate_authorize_request(
    repo: OAuthRepository, params: dict[str, Any]
) -> tuple[OAuthClient, dict[str, Any]]:
    """Validate authorize query parameters in RFC 6749 section 4.1.2.1 order.

    Returns the client and the fields to store as a pending request.

    Raises:
        AuthorizeError: redirectable only once client and redirect URI are valid.
    """
    client_id = _string_param(params, "client_id")
    client = await repo.get_client(client_id) if client_id else None
    if client is None:
        raise AuthorizeError("invalid_request", "Unknown or missing client_id")
    redirect_uri = _string_param(params, "redirect_uri")
    if redirect_uri is None or not redirect_uri_matches(
        redirect_uri, list(client.redirect_uris)
    ):
        raise AuthorizeError("invalid_request", "Missing or unregistered redirect_uri")

    state = params.get("state")
    state = state if isinstance(state, str) and state else None
    redirect: dict[str, Any] = {"redirect_uri": redirect_uri, "state": state}
    if state is not None and len(state) > MAX_STATE_LENGTH:
        raise AuthorizeError(
            "invalid_request", "state is too long", redirect_uri=redirect_uri
        )
    try:
        response_type = _string_param(params, "response_type")
        if response_type != "code":
            raise AuthorizeError(
                "unsupported_response_type", "response_type must be code", **redirect
            )
        challenge = _string_param(params, "code_challenge")
        method = _string_param(params, "code_challenge_method")
        if challenge is None:
            raise AuthorizeError(
                "invalid_request", "PKCE code_challenge is required", **redirect
            )
        if method != "S256":
            raise AuthorizeError(
                "invalid_request", "code_challenge_method must be S256", **redirect
            )
        if not _PKCE_CHALLENGE.match(challenge):
            raise AuthorizeError(
                "invalid_request", "Malformed code_challenge", **redirect
            )
        scope = _string_param(params, "scope") or SCOPE
        if scope.split() != [SCOPE]:
            raise AuthorizeError("invalid_scope", f"scope must be {SCOPE}", **redirect)
        resources = _resources(params.get("resource"), redirect)
    except AuthorizeError as exc:
        if exc.redirect_uri is None:
            # A wrong type on a parameter after the redirect URI is still redirectable.
            raise AuthorizeError(exc.error, exc.description, **redirect) from None
        raise
    return client, {
        "client_id": client.client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": challenge,
        "scope": SCOPE,
        "resources": resources,
    }


def consent_view(client: OAuthClient, request: OAuthPendingRequest) -> dict[str, Any]:
    """Return what the WebUI shows on the consent screen (field names are its contract)."""
    return {
        "client_id": client.client_id,
        "client_name": client.client_name,
        "is_dynamic": client.dynamic,
        "redirect_uri": request.redirect_uri,
        "scope": request.scope,
        "resources": list(request.resources),
    }


async def create_pending_request(
    repo: OAuthRepository, params: dict[str, Any]
) -> dict[str, Any]:
    """Validate params, store a pending request, and return the WebUI view with request_id."""
    client, fields = await validate_authorize_request(repo, params)
    request_id = secrets.token_urlsafe(32)
    row = await repo.add_pending_request(
        request_id, deadline=BootDeadline.after(PENDING_REQUEST_LIFETIME_S), **fields
    )
    return {"request_id": request_id, **consent_view(client, row)}


async def live_pending_request(
    repo: OAuthRepository, request_id: str, take: bool
) -> OAuthPendingRequest:
    """Return an unexpired pending request; take=True also consumes it.

    Raises:
        AuthorizeError: not redirectable, when missing or expired.
        JWTError: AUTH_CLOCK_NOT_SET after a reboot before NTP sync.
    """
    if take:
        row = await repo.take_pending_request(request_id)
    else:
        row = await repo.get_pending_request(request_id)
    if row is None:
        raise AuthorizeError("invalid_request", "Unknown or completed request")
    try:
        expired = row.deadline.expired()
    except JWTError:
        raise AuthClockNotSetError from None
    if expired:
        if not take:
            await repo.delete(row)
        raise AuthorizeError("invalid_request", "The authorization request expired")
    return row


async def decide(
    repo: OAuthRepository, request_id: str, username: str, approve: bool
) -> str:
    """Record the user's decision and return the client redirect URL.

    Approval issues a code only while the account passes _account_status
    (exists, in sudo, not locked or expired); otherwise, and on denial, the
    redirect carries error=access_denied.
    """
    request = await live_pending_request(repo, request_id, take=True)
    denied = client_redirect_url(
        request.redirect_uri, {"error": "access_denied"}, request.state
    )
    if not approve:
        return denied
    account = await asyncio.to_thread(_account_status, username)
    if not account.active or not account.password_fingerprint:
        log.info("OAuth approval refused for an inactive or non-sudo account")
        return denied
    code = secrets.token_urlsafe(32)
    await repo.add_code(
        code,
        request,
        username,
        account.password_fingerprint,
        BootDeadline.after(CODE_LIFETIME_S),
    )
    client = await repo.get_client(request.client_id)
    if client is not None:
        client.last_used_at = datetime.now(UTC)
    return client_redirect_url(request.redirect_uri, {"code": code}, request.state)
