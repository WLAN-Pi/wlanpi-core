"""Rate limits: per client address behind nginx, per device id for bearers."""

import hashlib
import hmac
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from starlette.requests import Request

from wlanpi_core.app import create_app
from wlanpi_core.core.rate_limit import caller_key, rate_limit_key
from wlanpi_core.core.token import TokenValidationResult


def _request(client: tuple[str, int] | None, real_ip: str | None = None) -> Request:
    headers = [(b"x-real-ip", real_ip.encode())] if real_ip else []
    return Request({"type": "http", "headers": headers, "client": client})


def test_unix_socket_uses_the_address_nginx_saw():
    assert rate_limit_key(_request(None, "192.0.2.7")) == "192.0.2.7"


def test_unix_socket_without_header_is_local():
    assert rate_limit_key(_request(None)) == "127.0.0.1"


def test_loopback_peer_uses_the_address_nginx_saw():
    assert rate_limit_key(_request(("127.0.0.1", 50000), "192.0.2.7")) == "192.0.2.7"


def test_direct_client_cannot_choose_its_key():
    assert rate_limit_key(_request(("192.0.2.9", 50000), "192.0.2.7")) == "192.0.2.9"


USB = "/api/v1/utils/usb"
LIMIT = 90
SECRET = b"rate-limit-secret"
TOKENS = {
    "token-a": "device-a",
    "token-b": "device-b",
    "token-c": "device-a",
    "token-webui": "wlanpi-webui",
}


async def _verify_token(token):
    if token not in TOKENS:
        return TokenValidationResult(is_valid=False, error="Token not found")
    return TokenValidationResult(
        is_valid=True, token=token, payload={"did": TOKENS[token]}
    )


@pytest.fixture
def api():
    """Return an app with stubbed auth whose /utils/usb answers 200 offline."""
    app = create_app(debug=False)
    app.state.token_manager = SimpleNamespace(verify_token=_verify_token)
    app.state.security_manager = SimpleNamespace(shared_secret=SECRET)
    with patch(
        "wlanpi_core.api.api_v1.endpoints.utils_api.utils_service.show_usb",
        AsyncMock(return_value={"interfaces": []}),
    ):
        yield app


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _signature(method, path):
    canonical = f"{method}\n{path}\n\n"
    return hmac.new(SECRET, canonical.encode(), hashlib.sha256).hexdigest()


def _spend(client, headers, count=LIMIT):
    statuses = {client.get(USB, headers=headers).status_code for _ in range(count)}
    assert statuses == {200}


def test_call_over_the_api_limit_is_429_with_retry_after(api):
    client = TestClient(api)
    _spend(client, _bearer("token-a"))

    resp = client.get(USB, headers=_bearer("token-a"))

    assert resp.status_code == 429
    assert 1 <= int(resp.headers["Retry-After"]) <= 60


def test_unauthenticated_calls_count_against_the_address(api):
    client = TestClient(api, client=("192.0.2.7", 50000))
    statuses = [client.get(USB).status_code for _ in range(LIMIT + 1)]

    assert set(statuses[:LIMIT]) == {401}
    assert statuses[LIMIT] == 429


def test_bearer_tokens_from_one_host_have_separate_budgets(api):
    """MCP passthrough and the WebUI both call from 127.0.0.1."""
    client = TestClient(api, client=("127.0.0.1", 50000))
    _spend(client, _bearer("token-a"))
    assert client.get(USB, headers=_bearer("token-a")).status_code == 429

    assert client.get(USB, headers=_bearer("token-b")).status_code == 200


def test_bearer_budget_follows_the_device_id_not_the_token(api):
    client = TestClient(api)
    _spend(client, _bearer("token-a"))

    assert client.get(USB, headers=_bearer("token-c")).status_code == 429


def test_invalid_bearer_counts_against_the_address(api):
    client = TestClient(api, client=("192.0.2.7", 50000))
    for _ in range(LIMIT):
        assert client.get(USB, headers=_bearer("forged")).status_code == 401

    assert client.get(USB, headers=_bearer("forged")).status_code == 429
    other = TestClient(api, client=("192.0.2.8", 50000))
    assert other.get(USB, headers=_bearer("forged")).status_code == 401


def test_localhost_hmac_caller_is_not_limited(api):
    client = TestClient(api, client=("127.0.0.1", 50000))
    headers = {"X-Request-Signature": _signature("GET", USB)}

    _spend(client, headers, count=LIMIT * 2)


def test_webui_token_from_localhost_is_not_limited(api):
    """Every WebUI user and tab shares this token; one budget would starve them."""
    client = TestClient(api, client=("127.0.0.1", 50000))

    _spend(client, _bearer("token-webui"), count=LIMIT * 2)


def test_webui_token_from_another_host_is_limited(api):
    client = TestClient(api, client=("192.0.2.7", 50000))
    _spend(client, _bearer("token-webui"))

    assert client.get(USB, headers=_bearer("token-webui")).status_code == 429


def test_bad_hmac_signature_is_limited(api):
    client = TestClient(api, client=("127.0.0.1", 50000))
    headers = {"X-Request-Signature": "0" * 64}
    for _ in range(LIMIT):
        assert client.get(USB, headers=headers).status_code == 401

    assert client.get(USB, headers=headers).status_code == 429


def test_routes_outside_the_api_are_not_limited(api):
    client = TestClient(api)
    _spend(client, _bearer("token-a"))

    assert client.get("/").status_code != 429


def test_each_app_counts_separately():
    assert create_app().state.rate_limiter is not create_app().state.rate_limiter


def test_limit_and_auth_share_one_token_validation(api):
    verify = AsyncMock(side_effect=_verify_token)
    api.state.token_manager = SimpleNamespace(verify_token=verify)

    assert TestClient(api).get(USB, headers=_bearer("token-a")).status_code == 200

    verify.assert_awaited_once_with("token-a")


def _bearer_request(verify_token):
    app = SimpleNamespace(
        state=SimpleNamespace(token_manager=SimpleNamespace(verify_token=verify_token))
    )
    return Request(
        {
            "type": "http",
            "app": app,
            "headers": [(b"authorization", b"Bearer token-a")],
            "client": ("192.0.2.7", 50000),
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", [OSError("no boot id"), OperationalError("", {}, None)]
)
async def test_operational_validation_fault_counts_against_the_address(fault):
    """A clock or database fault must not let one caller skip the limit."""
    request = _bearer_request(AsyncMock(side_effect=fault))

    assert await caller_key(request) == "ip:192.0.2.7"


@pytest.mark.asyncio
async def test_programming_error_in_validation_is_not_swallowed():
    request = _bearer_request(AsyncMock(side_effect=AttributeError("bug")))

    with pytest.raises(AttributeError, match="bug"):
        await caller_key(request)
