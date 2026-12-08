"""Internal Connected apps endpoints: list and revoke a user's grants."""

from functools import partial
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from fastapi.testclient import TestClient

from tests import test_oauth_refresh_revoke as core8
from tests.conftest import store_oauth_grant
from wlanpi_core.asgi import app
from wlanpi_core.core.auth import PAM_CLIENT_DEVICE_ID

# Reuse the live app, clocks and account fixtures of test_oauth_refresh_revoke.
clocks = core8.clocks
account = core8.account
live = core8.live
_api = core8._api
_error = core8._error
_refresh = core8._refresh

INTERNAL = "/api/v1/oauth/internal"
GRANTS = f"{INTERNAL}/grants"


def _login(live, username="wlanpi", client_id="dcr-1"):
    """Sign username in through authorize, consent and the token endpoint."""
    request_id = core8._authorize(live, client_id)
    decision = live.client.post(
        f"{INTERNAL}/requests/{request_id}/decision",
        json={"username": username, "approve": True},
        headers=live.webui,
    )
    code = parse_qs(urlsplit(decision.json()["redirect_url"]).query)["code"][0]
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": core8.CALLBACK,
        "client_id": client_id,
        "code_verifier": core8.VERIFIER,
    }
    resp = live.client.post("/oauth/token", content=urlencode(form), headers=core8.FORM)
    assert resp.status_code == 200
    return resp.json()


def _list(live, username="wlanpi", headers=None):
    return live.client.get(
        GRANTS,
        params={"username": username},
        headers=live.webui if headers is None else headers,
    )


def _delete(live, grant_id, username="wlanpi", headers=None):
    return live.client.delete(
        f"{GRANTS}/{grant_id}",
        params={"username": username},
        headers=live.webui if headers is None else headers,
    )


def _grant_id(live, username="wlanpi"):
    (grant,) = _list(live, username).json()["grants"]
    return grant["grant_id"]


def test_list_returns_only_the_given_users_grants(live):
    _login(live, "wlanpi", "dcr-1")
    _login(live, "alice", "dcr-2")

    resp = _list(live, "wlanpi")

    assert resp.status_code == 200
    (grant,) = resp.json()["grants"]
    assert set(grant) == {
        "grant_id",
        "client_id",
        "client_name",
        "is_dynamic",
        "scope",
        "resources",
        "created_at",
        "last_used",
        "revoked",
    }
    assert grant["client_id"] == "dcr-1"
    assert grant["client_name"] == "opencode"
    assert grant["is_dynamic"] is True
    assert grant["scope"] == "wlanpi"
    assert grant["resources"] == [core8.CORE, core8.MCP]
    assert grant["last_used"] is not None
    assert grant["revoked"] is False
    assert [g["client_id"] for g in _list(live, "alice").json()["grants"]] == ["dcr-2"]
    assert _list(live, "nobody").json() == {"grants": []}


def test_list_shows_revoked_grants_newest_first(live):
    first = _login(live)
    _login(live, client_id="dcr-2")
    core8._revoke(live, first["refresh_token"])

    grants = _list(live).json()["grants"]

    assert [(g["client_id"], g["revoked"]) for g in grants] == [
        ("dcr-2", False),
        ("dcr-1", True),
    ]


def test_list_without_username_is_400_not_422(live):
    resp = live.client.get(GRANTS, headers=live.webui)

    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_request"
    assert resp.json()["redirectable"] is False


def test_revoke_kills_access_and_refresh_tokens(live):
    tokens = _login(live)
    assert _api(live, tokens["access_token"]) == 200

    resp = _delete(live, _grant_id(live))

    assert resp.status_code == 204
    assert resp.content == b""
    assert _api(live, tokens["access_token"]) == 401
    _error(_refresh(live, tokens["refresh_token"]), "invalid_grant")
    assert _list(live).json()["grants"][0]["revoked"] is True


def test_revoke_is_idempotent(live):
    _login(live)
    grant_id = _grant_id(live)

    assert _delete(live, grant_id).status_code == 204
    assert _delete(live, grant_id).status_code == 204


def test_revoke_of_another_users_or_unknown_grant_is_404(live):
    tokens = _login(live, "alice")
    grant_id = _grant_id(live, "alice")

    assert _delete(live, grant_id, username="wlanpi").status_code == 404
    assert _delete(live, 999_999).status_code == 404
    assert _api(live, tokens["access_token"]) == 200


def _forbidden_callers(live):
    other = live.client.portal.call(app.state.token_manager.create_token, "some-app")
    oauth = _login(live)["access_token"]
    return {"other-device": f"Bearer {other}", "oauth-cid": f"Bearer {oauth}"}


@pytest.mark.parametrize("caller", ["other-device", "oauth-cid"])
def test_wrong_bearer_is_403(live, caller):
    headers = {"Authorization": _forbidden_callers(live)[caller]}

    assert _list(live, headers=headers).status_code == 403
    assert _delete(live, 1, headers=headers).status_code == 403


def test_oauth_token_minted_for_the_webui_device_is_403(live):
    live.client.portal.call(partial(store_oauth_grant, live.db, 1, "dcr-1"))
    token = live.client.portal.call(
        lambda: app.state.token_manager.create_token(
            PAM_CLIENT_DEVICE_ID,
            audience=[core8.CORE],
            scope="wlanpi",
            user="wlanpi",
            client_id="dcr-1",
            grant_id=1,
        )
    )
    headers = {"Authorization": f"Bearer {token}"}

    assert _list(live, headers=headers).status_code == 403


def test_non_localhost_is_403(live):
    remote = TestClient(app, client=("192.0.2.7", 50000))

    assert (
        remote.get(
            GRANTS, params={"username": "wlanpi"}, headers=live.webui
        ).status_code
        == 403
    )
    assert (
        remote.delete(
            f"{GRANTS}/1", params={"username": "wlanpi"}, headers=live.webui
        ).status_code
        == 403
    )


def test_webui_api_calls_do_not_use_up_the_grants_routes(live):
    for _ in range(95):
        assert (
            live.client.get("/api/v1/auth/whoami", headers=live.webui).status_code
            == 200
        )

    assert _list(live).status_code == 200
