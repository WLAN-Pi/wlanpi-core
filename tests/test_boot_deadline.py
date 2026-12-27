from unittest.mock import Mock

import pytest

import wlanpi_core.core.token as token_module
from wlanpi_core.core.token import AUTH_CLOCK_NOT_SET, BootDeadline, JWTError

BOOT_ID = "boot-a"
BOOTTIME = 1_000.0
WALL_TIME = 1_000_000.0
LIFETIME = 60.0


@pytest.fixture
def clocks(monkeypatch):
    """Pin the three clock sources; tests move them instead of sleeping."""
    state = {"boot_id": BOOT_ID, "boottime": BOOTTIME, "wall": WALL_TIME}
    monkeypatch.setattr(token_module, "current_boot_id", lambda: state["boot_id"])
    monkeypatch.setattr(token_module, "current_boottime", lambda: state["boottime"])
    monkeypatch.setattr(token_module, "current_wall_time", lambda: state["wall"])
    return state


def test_after_binds_to_the_current_boot(clocks):
    deadline = BootDeadline.after(LIFETIME)

    assert deadline == BootDeadline(
        boot_id=BOOT_ID,
        boottime_deadline=BOOTTIME + LIFETIME,
        wall_start=WALL_TIME,
        wall_deadline=WALL_TIME + LIFETIME,
    )


@pytest.mark.parametrize(
    ("elapsed", "expired"), [(LIFETIME - 0.1, False), (LIFETIME, True), (61, True)]
)
def test_same_boot_expires_on_boottime(clocks, elapsed, expired):
    deadline = BootDeadline.after(LIFETIME)
    clocks["boottime"] = BOOTTIME + elapsed

    assert deadline.expired() is expired


@pytest.mark.parametrize("wall", [1.0, WALL_TIME + 30 * 86400])
def test_same_boot_ignores_wall_clock_jumps(clocks, wall):
    deadline = BootDeadline.after(LIFETIME)
    clocks["wall"] = wall

    assert deadline.expired() is False


@pytest.mark.parametrize(
    ("elapsed", "expired"), [(LIFETIME - 1, False), (LIFETIME, True)]
)
def test_reboot_with_good_clock_uses_wall_deadline(clocks, elapsed, expired):
    deadline = BootDeadline.after(LIFETIME)
    clocks.update(boot_id="boot-b", boottime=5.0, wall=WALL_TIME + elapsed)

    assert deadline.expired() is expired


def test_reboot_with_clock_behind_is_clock_not_set(clocks):
    deadline = BootDeadline.after(LIFETIME)
    clocks.update(
        boot_id="boot-b",
        boottime=5.0,
        wall=WALL_TIME - token_module.CLOCK_SKEW_TOLERANCE_SEC - 1,
    )

    with pytest.raises(JWTError, match=AUTH_CLOCK_NOT_SET):
        deadline.expired()

    clocks["wall"] = WALL_TIME
    assert deadline.expired() is False


def test_reboot_clock_skew_boundary_is_not_clock_error(clocks):
    deadline = BootDeadline.after(LIFETIME)
    clocks.update(
        boot_id="boot-b",
        boottime=5.0,
        wall=WALL_TIME - token_module.CLOCK_SKEW_TOLERANCE_SEC,
    )

    assert deadline.expired() is False


def test_reboot_with_clock_jumped_forward_expires_never_extends(clocks):
    """A clock ahead before NTP can only shorten the lifetime."""
    deadline = BootDeadline.after(LIFETIME)
    clocks.update(boot_id="boot-b", boottime=5.0, wall=WALL_TIME + 365 * 86400)
    assert deadline.expired() is True

    # NTP then corrects the clock back: the deadline is judged afresh, never later.
    clocks["wall"] = WALL_TIME + LIFETIME
    assert deadline.expired() is True


def test_unbound_deadline_never_reads_boot_clocks(monkeypatch):
    boot = Mock(side_effect=AssertionError("boot clock must not be read"))
    monkeypatch.setattr(token_module, "current_boot_id", boot)
    monkeypatch.setattr(token_module, "current_boottime", boot)
    monkeypatch.setattr(token_module, "current_wall_time", lambda: WALL_TIME)
    deadline = BootDeadline(None, 0, WALL_TIME, WALL_TIME + LIFETIME)

    assert deadline.expired() is False
    boot.assert_not_called()
