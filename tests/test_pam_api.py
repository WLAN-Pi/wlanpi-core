import hashlib
import logging
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, mock_open, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from wlanpi_core.api.api_v1.endpoints.auth_api import (
    pam_authenticate,
    pam_change_password,
)
from wlanpi_core.asgi import app
from wlanpi_core.core.auth import verify_local_auth
from wlanpi_core.schemas.auth import (
    PAMAccountResponse,
    PAMAuthRequest,
    PAMAuthResponse,
    PAMChangePasswordRequest,
)
from wlanpi_core.services import pam_service
from wlanpi_core.services.pam_service import (
    _account_status,
    _is_administrator,
    _pam_change_password,
)


@pytest.fixture(autouse=True)
def no_fail_delay(monkeypatch):
    """Keep the non-administrator timing pad out of the test run time."""
    monkeypatch.setattr("wlanpi_core.services.pam_service._PAM_FAIL_DELAY", 0)


SUCCESS = 0
AUTH_ERR = 7
NEW_AUTHTOK_REQD = 12
AUTHTOK_ERR = 20
MODULE_UNKNOWN = 28

TEST_FAIL_DELAY = 0.05
MIN_FAIL_DELAY_FACTOR = 0.5


async def _verify(username, password, code, admin=True):
    with (
        patch(
            "wlanpi_core.api.api_v1.endpoints.auth_api._pam_authenticate",
            return_value=code,
        ),
        patch(
            "wlanpi_core.api.api_v1.endpoints.auth_api._is_administrator",
            return_value=admin,
        ),
    ):
        return await pam_authenticate(
            PAMAuthRequest(username=username, password=password)
        )


# The endpoint only reads app.state.db_manager, for revoke_user_grants.
REQUEST = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_manager=None)))


async def _change(
    username, current, new, old_code, change_code, admin=True, revoke=None
):
    revoke = revoke or AsyncMock(return_value=0)
    with (
        patch("wlanpi_core.api.api_v1.endpoints.auth_api.revoke_user_grants", revoke),
        patch(
            "wlanpi_core.api.api_v1.endpoints.auth_api._pam_authenticate",
            side_effect=[old_code, SUCCESS],
        ),
        patch(
            "wlanpi_core.api.api_v1.endpoints.auth_api._pam_change_password",
            return_value=change_code,
        ),
        patch(
            "wlanpi_core.api.api_v1.endpoints.auth_api._is_administrator",
            return_value=admin,
        ),
    ):
        return await pam_change_password(
            REQUEST,
            PAMChangePasswordRequest(
                username=username,
                current_password=current,
                new_password=new,
            ),
        )


@pytest.mark.asyncio
async def test_verify_success_for_administrator():
    resp = await _verify("wlanpi", "secret", SUCCESS)
    assert resp.status == "success"


@pytest.mark.asyncio
async def test_verify_non_administrator_is_failure():
    resp = await _verify("alice", "secret", SUCCESS, admin=False)
    assert resp.status == "failure"


@pytest.mark.asyncio
async def test_verify_wrong_password_is_failure():
    resp = await _verify("wlanpi", "wrong", AUTH_ERR)
    assert resp.status == "failure"


@pytest.mark.asyncio
async def test_verify_expired_password_is_password_change_required():
    resp = await _verify("wlanpi", "secret", NEW_AUTHTOK_REQD)
    assert resp.status == "password_change_required"


@pytest.mark.asyncio
async def test_verify_expired_non_administrator_is_failure():
    """An expired password must not reveal that a non-admin's guess was right."""
    resp = await _verify("alice", "secret", NEW_AUTHTOK_REQD, admin=False)
    assert resp.status == "failure"


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [SUCCESS, NEW_AUTHTOK_REQD])
async def test_non_administrator_refusal_waits_like_a_wrong_password(monkeypatch, code):
    """A fast refusal would confirm a non-admin's password was right."""
    monkeypatch.setattr(
        "wlanpi_core.services.pam_service._PAM_FAIL_DELAY", TEST_FAIL_DELAY
    )
    started = time.monotonic()
    resp = await _verify("alice", "secret", code, admin=False)
    assert resp.status == "failure"
    assert time.monotonic() - started >= TEST_FAIL_DELAY * MIN_FAIL_DELAY_FACTOR


@pytest.mark.parametrize("draw,factor", [(0.0, 0.5), (0.5, 1.0), (1.0, 1.5)])
def test_fail_delay_spreads_like_libpam(monkeypatch, draw, factor):
    """A fixed sleep would stand out from pam_unix's randomized delay."""
    monkeypatch.setattr("wlanpi_core.services.pam_service._PAM_FAIL_DELAY", 2.0)
    monkeypatch.setattr(
        "wlanpi_core.services.pam_service._RNG",
        MagicMock(random=lambda: draw),
    )
    assert pam_service._fail_delay() == pytest.approx(2.0 * factor)


def test_is_administrator_fails_closed_on_embedded_nul():
    assert _is_administrator("wlanpi\x00x") is False


@pytest.mark.parametrize("username", ["wlanpi\x00x", "wlanpi\n", "a\x7fb"])
def test_schema_rejects_control_characters_in_username(username):
    with pytest.raises(ValidationError):
        PAMAuthRequest(username=username, password="secret")
    with pytest.raises(ValidationError):
        PAMChangePasswordRequest(
            username=username, current_password="a", new_password="b"
        )


@pytest.mark.asyncio
async def test_change_password_same_as_current_is_rejected_before_pam():
    with patch(
        "wlanpi_core.api.api_v1.endpoints.auth_api._pam_authenticate"
    ) as authenticate:
        resp = await pam_change_password(
            REQUEST,
            PAMChangePasswordRequest(
                username="wlanpi", current_password="same", new_password="same"
            ),
        )
    assert resp.status == "password_rejected"
    authenticate.assert_not_called()


@pytest.mark.asyncio
async def test_verify_pam_config_error_is_503():
    with pytest.raises(HTTPException) as exc:
        await _verify("wlanpi", "secret", MODULE_UNKNOWN)
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_change_password_success():
    revoke = AsyncMock(return_value=2)
    resp = await _change(
        "wlanpi", "old", "new", NEW_AUTHTOK_REQD, SUCCESS, revoke=revoke
    )
    assert resp.status == "success"
    revoke.assert_awaited_once_with(None, "wlanpi")


@pytest.mark.asyncio
async def test_change_password_success_survives_a_revocation_failure():
    revoke = AsyncMock(side_effect=OSError("database is locked"))
    resp = await _change(
        "wlanpi", "old", "new", NEW_AUTHTOK_REQD, SUCCESS, revoke=revoke
    )
    assert resp.status == "success"


@pytest.mark.asyncio
async def test_failed_change_revokes_nothing():
    revoke = AsyncMock(return_value=0)
    await _change("wlanpi", "bad", "new", AUTH_ERR, SUCCESS, revoke=revoke)
    revoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_change_password_with_non_expired_current_is_failure():
    resp = await _change("wlanpi", "current", "new", SUCCESS, SUCCESS)
    assert resp.status == "failure"


@pytest.mark.asyncio
async def test_change_password_non_expired_refusal_waits_like_a_wrong_password(
    monkeypatch,
):
    """A fast "failure" would confirm the current password was right."""
    monkeypatch.setattr(
        "wlanpi_core.services.pam_service._PAM_FAIL_DELAY", TEST_FAIL_DELAY
    )
    started = time.monotonic()
    resp = await _change("alice", "current", "new", SUCCESS, SUCCESS, admin=False)
    assert resp.status == "failure"
    assert time.monotonic() - started >= TEST_FAIL_DELAY * MIN_FAIL_DELAY_FACTOR


@pytest.mark.asyncio
async def test_change_password_wrong_current_is_failure():
    resp = await _change("wlanpi", "wrong", "new", AUTH_ERR, SUCCESS)
    assert resp.status == "failure"


@pytest.mark.asyncio
async def test_change_password_non_administrator_is_failure():
    resp = await _change("alice", "old", "new", NEW_AUTHTOK_REQD, SUCCESS, admin=False)
    assert resp.status == "failure"


@pytest.mark.asyncio
async def test_change_password_weak_new_password_is_rejected():
    resp = await _change("wlanpi", "old", "weak", NEW_AUTHTOK_REQD, AUTHTOK_ERR)
    assert resp.status == "password_rejected"


def test_change_password_runs_pam_as_an_expired_token_change():
    """Root with no flags makes pam_unix skip the password policy (audit #1)."""
    pamela = MagicMock()
    pamela.PAMError = type("PAMError", (Exception,), {})
    pamela.PAM_CHAUTHTOK.return_value = 0
    with patch.dict(sys.modules, {"pamela": pamela}):
        assert _pam_change_password("wlanpi", "old", "new") == 0

    pamela.new_simple_password_conv.assert_called_once_with(
        ("old", "new", "new"), "utf-8"
    )
    handle = pamela.pam_start.return_value
    pamela.PAM_CHAUTHTOK.assert_called_once_with(handle, 0x0020)
    pamela.change_password.assert_not_called()


def test_change_password_returns_pam_error_code():
    pamela = MagicMock()
    pamela.PAMError = type("PAMError", (Exception,), {"errno": AUTHTOK_ERR})
    pamela.pam_end.side_effect = pamela.PAMError()
    with patch.dict(sys.modules, {"pamela": pamela}):
        assert _pam_change_password("wlanpi", "old", "weak") == AUTHTOK_ERR


@pytest.mark.asyncio
async def test_change_password_pam_config_error_is_503():
    with pytest.raises(HTTPException) as exc:
        await _change("wlanpi", "old", "new", NEW_AUTHTOK_REQD, MODULE_UNKNOWN)
    assert exc.value.status_code == 503


def test_schema_rejects_empty_password():
    with pytest.raises(ValidationError):
        PAMAuthRequest(username="wlanpi", password="")


def test_schema_rejects_missing_username():
    with pytest.raises(ValidationError):
        PAMAuthRequest(username="", password="secret")


def test_passwords_are_secret():
    req = PAMAuthRequest(username="wlanpi", password="hunter2")
    assert "hunter2" not in repr(req)
    assert str(req.password) == "**********"


def test_response_model_status_examples():
    assert PAMAuthResponse(status="success").status == "success"


AUTH_API = "wlanpi_core.api.api_v1.endpoints.auth_api"
PAM_SERVICE = "wlanpi_core.services.pam_service"
SUDO_GID = 27
HASH = "$y$j9T$salt$hash"


def _shadow(password=HASH, expire=""):
    return f"root:*:20000:0:99999:7:::\nwlanpi:{password}:20000:0:99999:7::{expire}:\n"


def _account(shadow=None, groups=(1000, SUDO_GID), exists=True, read_error=None):
    opener = mock_open(read_data=_shadow() if shadow is None else shadow)
    if read_error:
        opener.side_effect = read_error
    with (
        patch(f"{PAM_SERVICE}.open", opener, create=True),
        patch(
            f"{PAM_SERVICE}.pwd.getpwnam",
            return_value=MagicMock(pw_gid=1000),
            side_effect=None if exists else KeyError("wlanpi"),
        ),
        patch(f"{PAM_SERVICE}.grp.getgrnam", return_value=MagicMock(gr_gid=SUDO_GID)),
        patch(f"{PAM_SERVICE}.os.getgrouplist", return_value=list(groups)),
    ):
        return _account_status("wlanpi")


def test_account_active_administrator():
    resp = _account()
    assert resp.active is True
    assert resp.password_fingerprint == hashlib.sha256(HASH.encode()).hexdigest()[:16]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"groups": (1000,)},
        {"shadow": _shadow(password="!" + HASH)},
        {"shadow": _shadow(password="*")},
        {"shadow": _shadow(expire="1")},
        {"shadow": _shadow(expire="0")},
        {"exists": False},
    ],
    ids=["not-sudo", "locked-bang", "locked-star", "expired", "expiry-zero", "no-user"],
)
def test_account_inactive_keeps_fingerprint(kwargs):
    resp = _account(**kwargs)
    assert resp.active is False
    assert resp.password_fingerprint is not None


def test_account_expiring_today_is_inactive():
    # The clock only moves forward between here and the check, so no race.
    today = int(time.time() // 86400)
    assert _account(shadow=_shadow(expire=str(today))).active is False


@pytest.mark.parametrize("expire", ["", "-1", "99999"])
def test_account_unset_or_future_expiry_is_active(expire):
    assert _account(shadow=_shadow(expire=expire)).active is True


@pytest.mark.parametrize(
    "kwargs",
    [
        {"shadow": "root:*:20000:0:99999:7:::\n"},
        {"shadow": "wlanpix:" + HASH + ":20000:0:99999:7:::\n"},
        {"shadow": _shadow(expire="never")},
        {"shadow": "wlanpi:" + HASH + "\n"},
        {"read_error": PermissionError(13, "denied")},
    ],
    ids=["missing", "prefix-only", "bad-expiry", "short-line", "unreadable"],
)
def test_account_without_usable_shadow_entry_is_inactive(kwargs):
    resp = _account(**kwargs)
    assert resp == PAMAccountResponse(active=False, password_fingerprint=None)


def test_fingerprint_tracks_only_the_password_field():
    first = _account().password_fingerprint
    other_aging = _shadow().replace(":20000:", ":20001:")
    assert _account(shadow=other_aging).password_fingerprint == first
    changed = _account(shadow=_shadow(password=HASH + "x")).password_fingerprint
    assert changed != first
    assert len(changed) == 16


def test_account_check_never_logs_the_username_or_password_field(caplog):
    with caplog.at_level(logging.DEBUG):
        _account(read_error=OSError("boom"))
        fingerprint = _account().password_fingerprint
    messages = " ".join(record.getMessage() for record in caplog.records)
    assert "/etc/shadow" in messages
    for secret in ("wlanpi", HASH, fingerprint):
        assert secret not in messages


def test_account_route_requires_local_auth():
    off_device = TestClient(app, client=("203.0.113.5", 50000))
    resp = off_device.post("/api/v1/auth/pam/account", json={"username": "wlanpi"})
    assert resp.status_code == 403


def test_account_route_returns_the_response_model():
    async def _allow():
        return True

    app.dependency_overrides[verify_local_auth] = _allow
    try:
        with patch(
            f"{AUTH_API}._account_status",
            return_value=PAMAccountResponse(active=True, password_fingerprint="ab"),
        ) as status:
            resp = TestClient(app).post(
                "/api/v1/auth/pam/account", json={"username": "wlanpi"}
            )
            bad = TestClient(app).post(
                "/api/v1/auth/pam/account", json={"username": "a\x00b"}
            )
    finally:
        app.dependency_overrides.pop(verify_local_auth, None)
    assert resp.status_code == 200
    assert resp.json() == {"active": True, "password_fingerprint": "ab"}
    status.assert_called_once_with("wlanpi")
    assert bad.status_code == 422
