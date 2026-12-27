"""Request rate limiting for the API.

slowapi's middleware cannot see routes added with include_router under the
current FastAPI, so limits run as route dependencies instead, on the same
`limits` storage and strategy slowapi used (in-memory, fixed window).
"""

import ipaddress
import math
import time
from collections.abc import Awaitable, Callable

from fastapi import HTTPException
from fastapi.security.utils import get_authorization_scheme_param
from limits import RateLimitItem, parse
from limits.storage import MemoryStorage
from limits.strategies import FixedWindowRateLimiter
from slowapi.util import get_remote_address
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import HTTPConnection, Request

from wlanpi_core.core.auth import (
    PAM_CLIENT_DEVICE_ID,
    is_localhost_request,
    validate_bearer,
    verify_hmac,
)
from wlanpi_core.core.logging import get_logger

log = get_logger(__name__)

API_LIMIT = "90/minute"

KeyFunc = Callable[[Request], Awaitable[str | None]]


def rate_limit_key(request: Request) -> str:
    """Return the client address a request's rate limit counts against.

    gunicorn listens on a unix socket behind nginx, so requests carry no peer
    address and every caller would share one budget. nginx sets X-Real-IP from
    the connection, replacing any value the client sent.
    """
    peer = get_remote_address(request)
    try:
        behind_nginx = ipaddress.ip_address(peer).is_loopback
    except ValueError:
        behind_nginx = False
    if not behind_nginx:
        return peer
    return request.headers.get("X-Real-IP") or peer


def new_rate_limiter() -> FixedWindowRateLimiter:
    """Return a limiter with its own counters, one per app.

    ponytail: in-memory, so each gunicorn worker counts separately (as with
    slowapi before); move to a shared `limits` storage if workers must agree.
    """
    return FixedWindowRateLimiter(MemoryStorage())


async def caller_key(request: Request) -> str | None:
    """Return the budget a request counts against, or None when it is exempt.

    A valid bearer token counts against its device id, so MCP passthrough
    calls, which all arrive from 127.0.0.1, get a budget per client. A valid
    localhost HMAC caller is exempt, and so is the WebUI's reserved token
    from localhost: only root's HMAC can mint it, and every WebUI user and
    browser tab shares it, so one budget would starve them all. Anything
    else, including an invalid token or signature, counts against the
    client address.
    """
    scheme, token = get_authorization_scheme_param(request.headers.get("Authorization"))
    if scheme.lower() == "bearer" and token:
        try:
            result = await validate_bearer(request, token)
        except (OSError, SQLAlchemyError):
            # Clock or database fault: count by address; auth reports the fault.
            log.warning("Rate limit could not validate a bearer token", exc_info=True)
        else:
            if result.is_valid and result.device_id:
                if result.device_id == PAM_CLIENT_DEVICE_ID and is_localhost_request(
                    request
                ):
                    return None
                return f"did:{result.device_id}"
    elif request.headers.get("X-Request-Signature") and is_localhost_request(request):
        try:
            await verify_hmac(request)
        except HTTPException:
            pass
        else:
            return None
    return f"ip:{rate_limit_key(request)}"


async def address_key(request: Request) -> str:
    """Count every request against its client address, bearer or not."""
    return f"ip:{rate_limit_key(request)}"


def rate_limit(
    limit: str, scope: str, key: KeyFunc = caller_key
) -> Callable[[HTTPConnection], Awaitable[None]]:
    """Return a dependency that allows `limit` requests per key within `scope`.

    Requests over the limit get 429 with Retry-After. WebSocket connections
    are not counted: the capture socket has no HTTP response to carry a 429.
    """
    item: RateLimitItem = parse(limit)

    async def dependency(connection: HTTPConnection) -> None:
        # FastAPI passes its own Request here, so a body read is shared with auth.
        if not isinstance(connection, Request):
            return
        request = connection
        budget = await key(request)
        if budget is None:
            return
        limiter: FixedWindowRateLimiter = request.app.state.rate_limiter
        if limiter.hit(item, scope, budget):
            return
        reset_at = limiter.get_window_stats(item, scope, budget).reset_time
        retry_after = max(1, math.ceil(reset_at - time.time()))
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded: {item}",
            headers={"Retry-After": str(retry_after)},
        )

    return dependency
