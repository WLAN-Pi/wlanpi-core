"""OAuth authorization server: errors, metadata, and client registration.

Core owns the protocol endpoints; the WebUI owns login and consent. Every URL
published here is built from settings.OAUTH_ISSUER, never from the request's
Host header.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from urllib.parse import (
    SplitResult,
    parse_qs,
    parse_qsl,
    urlencode,
    urlsplit,
    urlunsplit,
)

from fastapi import HTTPException, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException

from wlanpi_core.core.auth import AUTH_CLOCK_MESSAGE, AuthClockNotSetError
from wlanpi_core.core.config import settings
from wlanpi_core.core.database import DatabaseManager
from wlanpi_core.core.logging import get_logger
from wlanpi_core.core.models import (
    OAuthAuthorizationCode,
    OAuthClient,
    OAuthGrant,
    OAuthPendingRequest,
)
from wlanpi_core.core.repositories import OAuthRepository
from wlanpi_core.core.token import AUTH_CLOCK_NOT_SET, BootDeadline, JWTError
from wlanpi_core.schemas.auth import PAMAccountResponse
from wlanpi_core.services.pam_service import _account_status

log = get_logger(__name__)

SCOPE = "wlanpi"
GRANT_TYPES = ("authorization_code", "refresh_token")
RESPONSE_TYPES = ("code",)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
MAX_DCR_CLIENTS = 256
CAP_RETRY_AFTER_S = 300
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
        # RFC 6749 section 5.2 allows 401 for invalid_client; here every
        # invalid_client answers 401, and no other error does.
        self.status_code = 401 if error == "invalid_client" else status_code
        self.headers = headers or {}


# SQLite gave up waiting for the write lock: too many writers at once.
BUSY = OAuthError(
    "temporarily_unavailable",
    "The server is busy; try again",
    status_code=503,
    headers={"Retry-After": "1"},
)


def database_is_busy(exc: OperationalError) -> bool:
    """Return whether exc is SQLite's lock wait timing out, not a real fault."""
    return "database is locked" in str(exc.orig)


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


async def require_oauth_enabled() -> None:
    """Answer 404, as for an unknown path, while OAUTH_ENABLED is false.

    Read per request, and run before authentication and rate limits, so a
    disabled server reveals nothing and spends no budget.
    """
    if not settings.OAUTH_ENABLED:
        raise HTTPException(status_code=404, detail="Not Found")


async def require_dcr_enabled() -> None:
    """Answer 404 while OAUTH_DCR_ENABLED is false, before the rate limit counts."""
    if not settings.OAUTH_DCR_ENABLED:
        raise HTTPException(status_code=404, detail="Not Found")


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
            except OperationalError as exc:
                if not database_is_busy(exc):
                    raise
                return oauth_error_response(BUSY)
            except AuthClockNotSetError:
                return oauth_error_response(
                    OAuthError(AUTH_CLOCK_NOT_SET, AUTH_CLOCK_MESSAGE, status_code=503)
                )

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
        # RFC 9207 section 3: every authorization response carries iss
        # (client_redirect_url), equal to the issuer above.
        "authorization_response_iss_parameter_supported": True,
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
    # "#" in uri, not parts.fragment: an empty fragment ("...#") is still one.
    if parts.username is not None or parts.password is not None or "#" in uri:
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


def _issued_grant_types(metadata: dict[str, Any]) -> list[str]:
    """Validate the requested grant_types and return the ones the server issues.

    Core stores no per-client grant types, so every client receives a refresh
    token at code exchange and can use it. RFC 7591 section 3.2.1 lets the
    server replace requested metadata, so the response reports both types.
    """
    _validate_subset(metadata, "grant_types", GRANT_TYPES, list(GRANT_TYPES))
    return list(GRANT_TYPES)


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
        "grant_types": _issued_grant_types(metadata),
        "response_types": _validate_subset(
            metadata, "response_types", RESPONSE_TYPES, ["code"]
        ),
    }


async def register_client(repo: OAuthRepository, metadata: dict[str, Any]) -> str:
    """Store a DCR client and return its client_id.

    At MAX_DCR_CLIENTS the least recently used client with no unrevoked grant
    is evicted first (see least_recently_used_idle_client for which one);
    when every client has such a grant, registration is refused.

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
                # The next cleanup run can free a client by revoking expired grants.
                headers={"Retry-After": str(CAP_RETRY_AFTER_S)},
            )
        log.info("Evicting idle OAuth client %s to register another", idle.client_id)
        await repo.delete_client(idle)
    client_id = f"dcr-{secrets.token_urlsafe(18)}"
    await repo.add_client(
        client_id, metadata["redirect_uris"], client_name=metadata["client_name"]
    )
    return client_id


async def register_dynamic_client(
    db_manager: DatabaseManager, metadata: dict[str, Any]
) -> str:
    """Run register_client in one write transaction and return the client_id.

    The cap check, the eviction and the insert hold the write lock together,
    so concurrent registrations cannot each pass the check and overshoot.
    """

    async def _register(session: AsyncSession) -> dict[str, Any]:
        return {"client_id": await register_client(OAuthRepository(session), metadata)}

    return str((await _write_transaction(db_manager, _register))["client_id"])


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


# --- Authorization endpoint backend ----------------------------------------

PENDING_REQUEST_LIFETIME_S = 600
MAX_PENDING_PER_CLIENT = 50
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

    wlanpi-mcp forwards the client's token to core, and core rejects a token
    whose aud lacks the core audience (TokenManager._validate_audience). So
    the MCP resource implies core: [MCP] becomes [core, MCP], while [core]
    alone stays [core]. Returns the set in configured order.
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
    """Match exactly, except that a loopback URI may use any port.

    RFC 8252 section 7.3 requires the any-port rule for 127.0.0.1 and [::1];
    localhost gets the same rule here.
    """
    if requested in registered:
        return True
    try:
        want = urlsplit(requested)
        if want.port is not None and not _loopback(want):
            return False
    except ValueError:
        return False
    if want.username is not None or want.password is not None or "#" in requested:
        return False
    for candidate in registered:
        have = urlsplit(candidate)
        if (
            _loopback(want)
            and _loopback(have)
            and (want.hostname or "").lower() == (have.hostname or "").lower()
            and (want.path, want.query) == (have.path, have.query)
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
    """Validate authorize query parameters; client and redirect URI come first.

    Returns the client and the fields to store as a pending request.

    Raises:
        AuthorizeError: redirectable only once client and redirect URI are valid
            (RFC 6749 section 4.1.2.1 forbids redirecting before then).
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
    if state is not None and not isinstance(state, str):
        raise AuthorizeError(
            "invalid_request", "state must be a string", redirect_uri=redirect_uri
        )
    state = state or None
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
    await purge_expired_for_client(repo, client.client_id)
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
    await purge_expired_for_client(repo, request.client_id)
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


# --- Token endpoint ----------------------------------------------------------

ACCESS_TOKEN_LIFETIME_S = 3600
REFRESH_TOKEN_LIFETIME_S = 30 * 24 * 3600
GRANT_LIFETIME_S = 90 * 24 * 3600
_PKCE_VERIFIER = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
FORM_CONTENT_TYPE = "application/x-www-form-urlencoded"


def parse_token_form(content_type: str | None, body: bytes) -> dict[str, str]:
    """Parse a form-encoded token request; any repeated parameter is refused.

    python-multipart is not installed, so the body is parsed with parse_qs.

    Raises:
        OAuthError: invalid_request for another content type, an undecodable
            body, or a repeated parameter (RFC 6749 section 3.2).
    """
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    if media_type != FORM_CONTENT_TYPE:
        raise OAuthError("invalid_request", f"Content-Type must be {FORM_CONTENT_TYPE}")
    try:
        parsed = parse_qs(body.decode("utf-8"), keep_blank_values=True)
    except (UnicodeDecodeError, ValueError):
        raise OAuthError("invalid_request", "Malformed form body") from None
    repeated = sorted(name for name, values in parsed.items() if len(values) > 1)
    if repeated:
        raise OAuthError("invalid_request", f"Repeated parameter: {repeated[0]}")
    return {name: values[0] for name, values in parsed.items() if values[0] != ""}


def pkce_s256_matches(verifier: str, challenge: str) -> bool:
    """Return whether verifier hashes to challenge (RFC 7636 S256), in constant time."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return hmac.compare_digest(computed, challenge)


def _required(form: dict[str, str], name: str) -> str:
    value = form.get(name)
    if value is None:
        raise OAuthError("invalid_request", f"Missing {name}")
    return value


def _expired(deadline: BootDeadline) -> bool:
    try:
        return deadline.expired()
    except JWTError:
        raise AuthClockNotSetError from None


def _token_resources(raw: str | None, granted: list[str]) -> list[str]:
    """Return the audiences for the token: a subset of the grant's, by default all.

    The MCP resource implies the core audience (with_implied_audiences), so
    resource=<MCP> gives [core, MCP]. _resources applies the same rule when
    a grant is requested, so a grant that holds MCP also holds core.
    """
    if raw is None:
        return with_implied_audiences(list(granted))
    by_normalized = {normalize_resource(uri): uri for uri in granted}
    normalized = normalize_resource(raw)
    if normalized is None or normalized not in by_normalized:
        raise OAuthError("invalid_target", "resource was not granted")
    return with_implied_audiences([by_normalized[normalized]])


async def _redeem_code(
    repo: OAuthRepository, form: dict[str, str]
) -> tuple[OAuthGrant, list[str]]:
    """Validate an authorization_code request and store its grant.

    Returns the grant and the audiences for the access token.
    """
    code_value = _required(form, "code")
    client_id = _required(form, "client_id")
    redirect_uri = _required(form, "redirect_uri")
    verifier = _required(form, "code_verifier")
    if await repo.get_client(client_id) is None:
        raise OAuthError("invalid_client", "Unknown client")
    if not _PKCE_VERIFIER.match(verifier):
        raise OAuthError("invalid_request", "Malformed code_verifier")

    code = await repo.get_code(code_value)
    if code is None:
        raise OAuthError("invalid_grant", "Unknown authorization code")
    if code.used_at is not None:
        # RFC 6749 section 4.1.2: a replayed code revokes what it issued.
        if code.grant_id is not None:
            await repo.revoke_grant(code.grant_id)
        log.warning("Authorization code replayed; grant %s revoked", code.grant_id)
        raise OAuthError("invalid_grant", "Authorization code already used")
    if _expired(code.deadline):
        raise OAuthError("invalid_grant", "Authorization code expired")
    if code.client_id != client_id or code.redirect_uri != redirect_uri:
        raise OAuthError("invalid_grant", "Code was issued to another client or URI")
    if not pkce_s256_matches(verifier, code.code_challenge):
        raise OAuthError("invalid_grant", "PKCE verification failed")
    resources = _token_resources(form.get("resource"), list(code.resources))

    account = await asyncio.to_thread(_account_status, code.username)
    if (
        not account.active
        or not account.password_fingerprint
        or account.password_fingerprint != code.password_fingerprint
    ):
        raise OAuthError("invalid_grant", "The account can no longer authorize")
    grant = await repo.add_grant(
        code.username,
        client_id,
        code.scope,
        list(code.resources),
        account.password_fingerprint,
        BootDeadline.after(GRANT_LIFETIME_S),
    )
    await repo.mark_code_used(code, grant)
    return grant, resources


async def _write_transaction(
    db_manager: DatabaseManager,
    work: Callable[[AsyncSession], Coroutine[Any, Any, dict[str, Any]]],
) -> dict[str, Any]:
    """Run work in one BEGIN IMMEDIATE transaction and return its result.

    An OAuthError still commits, so a revocation decided on the way to the
    error (code replay, refresh reuse, account change) is kept. Any other
    exception, AuthClockNotSetError included, rolls everything back.
    """
    error: OAuthError | None = None
    async with db_manager.session() as session:
        async with session.begin():
            # One writer at a time; also serializes with signing-key rotation.
            await session.execute(text("BEGIN IMMEDIATE"))
            try:
                return await work(session)
            except OAuthError as exc:
                error = exc
    raise error


async def _issue_tokens(
    session: AsyncSession,
    token_manager: Any,
    grant: OAuthGrant,
    resources: list[str],
    refresh_token: str,
) -> dict[str, Any]:
    """Mint the access token and return the RFC 6749 section 5.1 response."""
    access_token, token_row = await token_manager.mint_token(
        session,
        f"oauth:{grant.client_id}",
        timedelta(seconds=ACCESS_TOKEN_LIFETIME_S),
        audience=resources,
        scope=grant.scope,
        user=grant.username,
        client_id=grant.client_id,
        grant_id=grant.id,
    )
    repo = OAuthRepository(session)
    await repo.link_access_token(grant, token_row)
    client = await repo.get_client(grant.client_id)
    if client is not None:
        client.last_used_at = datetime.now(UTC)
    return {
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": ACCESS_TOKEN_LIFETIME_S,
        "refresh_token": refresh_token,
        "scope": grant.scope,
    }


def _check_scope(raw: str | None, granted: str) -> None:
    """Refuse a refresh scope other than the grant's (RFC 6749 section 6)."""
    if raw is not None and raw.split() != granted.split():
        raise OAuthError("invalid_scope", "scope exceeds the grant")


def _account_allows(account: PAMAccountResponse, grant: OAuthGrant) -> bool:
    return bool(
        account.active
        and account.password_fingerprint
        and account.password_fingerprint == grant.password_fingerprint
    )


async def _account_still_allowed(grant: OAuthGrant) -> bool:
    account = await asyncio.to_thread(_account_status, grant.username)
    return _account_allows(account, grant)


# An access token is checked against its account on use, so a deleted, locked
# or de-sudoed account loses access within this many seconds, not at the next
# refresh. The cache keeps /etc/shadow from being read on every request.
ACCOUNT_CHECK_TTL_S = 30
_account_checks: dict[str, tuple[float, PAMAccountResponse]] = {}


async def grant_still_allowed(session: AsyncSession, grant_id: int) -> bool:
    """Return whether an access token of this grant may still be used.

    TokenManager.verify_token calls this for every OAuth access token. A
    grant whose account no longer passes (see _account_still_allowed) is
    revoked here, with its tokens, as a failed refresh would do.
    """
    repo = OAuthRepository(session)
    grant = await repo.get_grant(grant_id)
    if grant is None or grant.revoked or _deadline_passed(grant):
        return False
    checked = _account_checks.get(grant.username)
    # A cached answer that refuses this grant may predate it (a sign-in right
    # after a password change), so a refusal always comes from a fresh read.
    if (
        checked is not None
        and time.monotonic() - checked[0] < ACCOUNT_CHECK_TTL_S
        and _account_allows(checked[1], grant)
    ):
        return True
    account = await asyncio.to_thread(_account_status, grant.username)
    _account_checks[grant.username] = (time.monotonic(), account)
    if _account_allows(account, grant):
        return True
    log.info("OAuth grant %s revoked: account changed", grant.id)
    await repo.revoke_grant(grant.id)
    await session.commit()
    return False


async def _refresh(
    session: AsyncSession, token_manager: Any, form: dict[str, str]
) -> dict[str, Any]:
    """Rotate a refresh token (RFC 6749 section 6); reuse of a rotated one revokes the grant."""
    repo = OAuthRepository(session)
    presented = _required(form, "refresh_token")
    client_id = _required(form, "client_id")
    if await repo.get_client(client_id) is None:
        raise OAuthError("invalid_client", "Unknown client")
    old = await repo.get_refresh_token(presented)
    if old is None:
        raise OAuthError("invalid_grant", "Unknown refresh token")
    grant = await repo.get_grant(old.grant_id)
    if grant is None or grant.client_id != client_id:
        raise OAuthError("invalid_grant", "Refresh token was issued to another client")
    if old.rotated_at is not None:
        # A rotated refresh token was presented again.
        if not grant.revoked:
            log.warning("Refresh token reused; revoking grant %s", grant.id)
            await repo.revoke_grant(grant.id)
        raise OAuthError("invalid_grant", "Refresh token already used")
    if grant.revoked:
        raise OAuthError("invalid_grant", "Grant revoked")
    # A clock fault raises AuthClockNotSetError here, before any revocation.
    if _expired(grant.deadline) or _expired(old.deadline):
        raise OAuthError("invalid_grant", "Refresh token expired")
    if not await _account_still_allowed(grant):
        log.info("OAuth grant %s revoked: account changed", grant.id)
        await repo.revoke_grant(grant.id)
        raise OAuthError("invalid_grant", "The account can no longer authorize")
    _check_scope(form.get("scope"), grant.scope)
    resources = _token_resources(form.get("resource"), list(grant.resources))

    new_refresh = secrets.token_urlsafe(32)
    await repo.rotate_refresh_token(
        old, new_refresh, BootDeadline.after(REFRESH_TOKEN_LIFETIME_S)
    )
    return await _issue_tokens(session, token_manager, grant, resources, new_refresh)


async def _authorization_code(
    session: AsyncSession, token_manager: Any, form: dict[str, str]
) -> dict[str, Any]:
    repo = OAuthRepository(session)
    grant, resources = await _redeem_code(repo, form)
    refresh_token = secrets.token_urlsafe(32)
    await repo.add_refresh_token(
        refresh_token, grant, BootDeadline.after(REFRESH_TOKEN_LIFETIME_S)
    )
    return await _issue_tokens(session, token_manager, grant, resources, refresh_token)


async def exchange_token(
    db_manager: DatabaseManager, token_manager: Any, form: dict[str, str]
) -> dict[str, Any]:
    """Handle a token request and return the RFC 6749 section 5.1 response.

    Each grant runs in one BEGIN IMMEDIATE transaction that also mints the
    access token, so a grant, its refresh token and its access token are
    stored together or not at all.

    Raises:
        OAuthError: any RFC 6749 section 5.2 error.
        AuthClockNotSetError: a code or refresh token checked after reboot
            before NTP sync; nothing is revoked.
    """
    grant_type = _required(form, "grant_type")
    if grant_type == "authorization_code":
        handler = _authorization_code
    elif grant_type == "refresh_token":
        handler = _refresh
    else:
        raise OAuthError("unsupported_grant_type", "Unsupported grant_type")
    return await _write_transaction(
        db_manager, partial(handler, token_manager=token_manager, form=form)
    )


async def revoke_token(db_manager: DatabaseManager, form: dict[str, str]) -> None:
    """Revoke a refresh or access token (RFC 7009); unknown tokens are ignored.

    A refresh token revokes its whole grant; an OAuth access token revokes
    only itself. The client must identify itself (RFC 7009 section 2.1): a
    token that belongs to another client is left alone. Legacy (non-OAuth)
    tokens are not touched.

    Raises:
        OAuthError: invalid_request when token or client_id is missing,
            invalid_client when client_id is not registered.
    """
    token = _required(form, "token")
    client_id = _required(form, "client_id")

    async def _revoke(session: AsyncSession) -> dict[str, Any]:
        repo = OAuthRepository(session)
        if await repo.get_client(client_id) is None:
            raise OAuthError("invalid_client", "Unknown client")
        refresh = await repo.get_refresh_token(token)
        if refresh is not None:
            grant = await repo.get_grant(refresh.grant_id)
            if grant is not None and grant.client_id == client_id:
                await repo.revoke_grant(grant.id)
            return {}
        link = await repo.get_access_token_link(token)
        if link is not None:
            token_row, grant = link
            if grant.client_id == client_id:
                token_row.revoked = True
        return {}

    await _write_transaction(db_manager, _revoke)


async def revoke_user_grants(db_manager: DatabaseManager, username: str) -> int:
    """Revoke every live grant of username, with its tokens; return how many."""
    async with db_manager.session() as session:
        count = await OAuthRepository(session).revoke_user_grants(username)
        await session.commit()
    return count


# --- Connected apps ----------------------------------------------------------


async def list_user_grants(
    db_manager: DatabaseManager, username: str
) -> list[dict[str, Any]]:
    """Return username's grants for the Connected apps page (field names are its contract)."""
    async with db_manager.session() as session:
        rows = await OAuthRepository(session).user_grants(username)
    return [
        {
            "grant_id": grant.id,
            "client_id": grant.client_id,
            "client_name": client.client_name if client is not None else None,
            "is_dynamic": client.dynamic if client is not None else True,
            "scope": grant.scope,
            "resources": list(grant.resources),
            "created_at": grant.created_at,
            "last_used": last_used,
            "revoked": grant.revoked,
        }
        for grant, client, last_used in rows
    ]


async def revoke_user_grant(
    db_manager: DatabaseManager, username: str, grant_id: int
) -> bool:
    """Revoke one of username's grants with its tokens; False if it is not theirs.

    Revoking an already revoked grant succeeds again (idempotent).
    """
    async with db_manager.session() as session:
        repo = OAuthRepository(session)
        grant = await repo.get_grant(grant_id)
        if grant is None or grant.username != username:
            return False
        await repo.revoke_grant(grant.id)
        await session.commit()
    return True


# --- Cleanup -----------------------------------------------------------------

DCR_IDLE_LIFETIME = timedelta(days=30)


def _deadline_passed(row: Any) -> bool:
    """Return whether a boot-bound row has expired; keep it when the clock is unset."""
    try:
        return bool(row.deadline.expired())
    except JWTError:
        return False


def _used_code(row: Any) -> bool:
    return isinstance(row, OAuthAuthorizationCode) and row.used_at is not None


async def purge_expired_for_client(repo: OAuthRepository, client_id: str) -> int:
    """Delete this client's expired pending requests and unused codes (lazy cleanup).

    A used code stays until cleanup_expired removes the code with its expired
    grant, so a replay still finds the row and revokes the grant. Pending
    requests past MAX_PENDING_PER_CLIENT go too, oldest first: one needs no
    sign-in to create, and every authorize call reads them all.
    """
    rows = await repo.pending_requests_and_codes(client_id)
    expired = [row for row in rows if _deadline_passed(row) and not _used_code(row)]
    waiting = sorted(
        (
            row
            for row in rows
            if isinstance(row, OAuthPendingRequest) and row not in expired
        ),
        key=lambda row: row.wall_start,
    )
    surplus = waiting[: max(0, len(waiting) - MAX_PENDING_PER_CLIENT)]
    for row in expired + surplus:
        await repo.delete(row)
    return len(expired) + len(surplus)


async def cleanup_expired(db_manager: DatabaseManager) -> dict[str, int]:
    """Delete expired OAuth rows and long-idle DCR clients; return counts.

    Pending requests, codes and refresh tokens go once their boot-bound
    deadline passes (rows are kept while the clock is unset). A used code goes
    only after its grant expired, because a replay of the code revokes the
    grant. A grant whose deadline passed is revoked with its access tokens,
    the same way a user revocation does, so the grant stops counting as live.
    A DCR client unused for 30 days with no unrevoked grant goes with its rows.
    """
    async with db_manager.session() as session:
        repo = OAuthRepository(session)
        counts = {"pending": 0, "codes": 0, "refresh": 0, "grants": 0, "clients": 0}
        grants = await repo.all_grants()
        expired_grant_ids = {grant.id for grant in grants if _deadline_passed(grant)}
        codes = [
            code
            for code in await repo.all_codes()
            if not _used_code(code) or code.grant_id in expired_grant_ids
        ]
        for kind, rows in (
            ("pending", await repo.all_pending_requests()),
            ("codes", codes),
            ("refresh", await repo.all_refresh_tokens()),
        ):
            for row in rows:
                if _deadline_passed(row):
                    await repo.delete(row)
                    counts[kind] += 1
        for grant in grants:
            if grant.id in expired_grant_ids and not grant.revoked:
                await repo.revoke_grant(grant.id)
                counts["grants"] += 1
        idle_before = datetime.now(UTC).replace(tzinfo=None) - DCR_IDLE_LIFETIME
        for client in await repo.idle_dynamic_clients(idle_before):
            await repo.delete_client(client)
            counts["clients"] += 1
        await session.commit()
    return counts
