"""Request rate limiting for the API."""

import ipaddress

from fastapi import Request
from slowapi.util import get_remote_address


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
