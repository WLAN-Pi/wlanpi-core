"""Internal OAuth endpoints for the WebUI's /oauth/authorize pages.

Only the WebUI calls these: localhost plus its reserved bearer (or root's
HMAC), never an OAuth token. They are mounted outside the /api/v1 router so
the WebUI's calls, which all count against did=wlanpi-webui, do not share
the 90/minute API budget with its other pages; see INTERNAL_LIMIT.
"""

from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.exc import OperationalError

from wlanpi_core.core.auth import verify_local_auth
from wlanpi_core.core.oauth import (
    BUSY,
    AuthorizeError,
    consent_view,
    create_pending_request,
    database_is_busy,
    decide,
    list_user_grants,
    live_pending_request,
    require_oauth_enabled,
    revoke_user_grant,
)
from wlanpi_core.core.rate_limit import rate_limit
from wlanpi_core.core.repositories import OAuthRepository
from wlanpi_core.schemas.oauth import (
    AuthorizeErrorResponse,
    AuthorizeParams,
    ConsentView,
    DecisionRequest,
    DecisionResponse,
    GrantList,
    PendingAuthorization,
)

# Budget per route, shared by every caller: only localhost callers holding the
# WebUI token get past auth.
INTERNAL_LIMIT = "600/minute"


async def route_key(request: Request) -> str:
    """Count requests against the route they reached, not the caller."""
    endpoint = request.scope.get("endpoint")
    return f"route:{getattr(endpoint, '__name__', request.url.path)}"


def _error(exc: AuthorizeError) -> JSONResponse:
    return JSONResponse(status_code=400, content=exc.body())


class InternalOAuthRoute(APIRoute):
    """Answer a malformed body as a non-redirectable invalid_request, never 422."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """Wrap the default handler."""
        handler = super().get_route_handler()

        async def internal_handler(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError:
                return _error(AuthorizeError("invalid_request", "Malformed request"))
            except OperationalError as exc:
                if not database_is_busy(exc):
                    raise
                return JSONResponse(
                    status_code=BUSY.status_code,
                    content=AuthorizeError(BUSY.error, BUSY.description).body(),
                    headers=BUSY.headers,
                )

        return internal_handler


router = APIRouter(
    route_class=InternalOAuthRoute,
    tags=["oauth"],
    dependencies=[
        Depends(require_oauth_enabled),
        Depends(verify_local_auth),
        Depends(rate_limit(INTERNAL_LIMIT, scope="oauth_internal", key=route_key)),
    ],
    responses={
        400: {"model": AuthorizeErrorResponse},
        403: {"description": "Not localhost, or not the WebUI's token"},
    },
)


@router.post(
    "/authorize",
    response_model=PendingAuthorization,
    summary="Validate an authorize request and hold it for consent",
)
async def internal_authorize(
    request: Request, params: AuthorizeParams
) -> PendingAuthorization | JSONResponse:
    """
    Validate the /oauth/authorize query parameters, posted as JSON.

    Unknown parameters are ignored. Errors follow RFC 6749 section 4.1.2.1:
    an unknown client or redirect URI gives `redirectable: false` (show an
    error page); any later error gives `redirectable: true` and a
    `redirect_url` carrying `error` and `state`. On success the request is
    stored for 10 minutes on this boot under the returned `request_id`.
    """
    async with request.app.state.db_manager.session() as session:
        try:
            view = await create_pending_request(
                OAuthRepository(session), params.model_dump()
            )
        except AuthorizeError as exc:
            return _error(exc)
        await session.commit()
    return PendingAuthorization(**view)


@router.get(
    "/requests/{request_id}",
    response_model=ConsentView,
    summary="Show a pending authorize request for consent",
)
async def internal_pending_request(
    request: Request, request_id: str
) -> ConsentView | JSONResponse:
    """Return the consent details of a pending request that has not expired."""
    async with request.app.state.db_manager.session() as session:
        repo = OAuthRepository(session)
        try:
            row = await live_pending_request(repo, request_id, take=False)
            client = await repo.get_client(row.client_id)
            if client is None:
                raise AuthorizeError("invalid_request", "Unknown client")
        except AuthorizeError as exc:
            await session.commit()
            return _error(exc)
    return ConsentView(**consent_view(client, row))


@router.post(
    "/requests/{request_id}/decision",
    response_model=DecisionResponse,
    summary="Record the user's consent decision",
)
async def internal_decision(
    request: Request, request_id: str, body: DecisionRequest
) -> DecisionResponse | JSONResponse:
    """
    Approve or deny a pending request; the request id works once.

    Both answers are a `redirect_url` on the client's redirect URI: approval
    carries `code` (valid 60 seconds on this boot) and denial carries
    `error=access_denied`. Approval for an account that is missing, not in
    sudo, locked or expired is answered as a denial.
    """
    async with request.app.state.db_manager.session() as session:
        try:
            redirect_url = await decide(
                OAuthRepository(session), request_id, body.username, body.approve
            )
        except AuthorizeError as exc:
            await session.commit()
            return _error(exc)
        await session.commit()
    return DecisionResponse(redirect_url=redirect_url)


Username = Annotated[str, Query(min_length=1, max_length=64)]


@router.get(
    "/grants",
    response_model=GrantList,
    summary="List a user's connected apps",
)
async def internal_list_grants(request: Request, username: Username) -> GrantList:
    """
    Return the grants of `username` only, newest first, revoked ones included.

    `last_used` is when an access token was last issued under the grant
    (sign-in or refresh); `null` if none was.
    """
    grants = await list_user_grants(request.app.state.db_manager, username)
    return GrantList.model_validate({"grants": grants})


@router.delete(
    "/grants/{grant_id}",
    status_code=204,
    summary="Revoke one of a user's connected apps",
    responses={404: {"description": "No such grant for this username"}},
)
async def internal_revoke_grant(
    request: Request, grant_id: int, username: Username
) -> Response:
    """
    Revoke a grant of `username` with its access and refresh tokens.

    Idempotent: a grant that is already revoked answers 204 again. A grant
    that does not exist, or belongs to another user, answers 404, so one
    user cannot revoke or probe another's grants.
    """
    if not await revoke_user_grant(request.app.state.db_manager, username, grant_id):
        raise HTTPException(status_code=404, detail="Grant not found")
    return Response(status_code=204)
