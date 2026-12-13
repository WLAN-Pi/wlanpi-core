import pytest

from wlanpi_core.adapters import interface
from wlanpi_core.models.runcommand_error import RunCommandError


def _bring_up(mocker, driver, monitors, fail_on=None):
    sets = []

    def run(cmd, raise_on_fail=True):
        sets.append(cmd[3:5])
        if cmd[3:5] == fail_on:
            raise RunCommandError("failed", 2)

    mocker.patch.object(interface, "run_command", side_effect=run)
    mocker.patch.object(interface.discovery, "interface_driver", return_value=driver)
    mocker.patch.object(interface, "up_sibling_monitors", return_value=monitors)
    return sets


def test_iwlwifi_is_brought_up_with_its_monitors_down(mocker):
    sets = _bring_up(mocker, "iwlwifi", ["wlanpi0"])

    interface.bring_interface_up("wlan0")

    assert sets == [["wlanpi0", "down"], ["wlan0", "up"], ["wlanpi0", "up"]]


def test_monitors_come_back_up_when_bring_up_fails(mocker):
    sets = _bring_up(mocker, "iwlwifi", ["wlanpi0"], fail_on=["wlan0", "up"])

    with pytest.raises(RunCommandError):
        interface.bring_interface_up("wlan0")

    assert sets[-1] == ["wlanpi0", "up"]


def test_other_drivers_leave_monitors_alone(mocker):
    sets = _bring_up(mocker, "mt7921u", ["wlanpi0"])

    interface.bring_interface_up("wlan0")

    assert sets == [["wlan0", "up"]]
