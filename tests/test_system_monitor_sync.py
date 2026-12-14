import io
from threading import Event, Lock

import pytest

from wlanpi_core import app as app_module
from wlanpi_core.core import system

# Trimmed `iw phy <phy> info` output from a WLAN Pi R4 (#348).
MT7921_PHY_INFO = """Wiphy phy0
\twiphy index: 0
\tSupported interface modes:
\t\t * managed
\t\t * AP
\t\t * AP/VLAN
\t\t * monitor
\t\t * P2P-client
\t\t * P2P-GO
\t\t * P2P-device
\tBand 1:
\tsoftware interface modes (can always be added):
\t\t * AP/VLAN
\t\t * monitor
\tvalid interface combinations:
"""

BRCMFMAC_PHY_INFO = """Wiphy phy2
\twiphy index: 2
\tSupported interface modes:
\t\t * IBSS
\t\t * managed
\t\t * AP
\t\t * P2P-client
\t\t * P2P-GO
\t\t * P2P-device
\tBand 1:
\tsoftware interface modes (can always be added):
\tvalid interface combinations:
\t\t * managed: 0x00 0x10 0x20 0x30 0x40 0x50 0x60 0x70 0x80 0x90 0xa0 0xb0
"""


def _sync(mocker, layout, no_monitor=(), no_phy=(), ssids=None):
    """Run sync_monitor_interfaces against fake `iw dev` state."""
    ssid_lines = {name: f"\t\tssid {ssid}\n" for name, ssid in (ssids or {}).items()}
    iw_dev = "".join(
        f"phy#{phy}\n\tInterface {name}\n{ssid_lines.get(name, '')}\t\ttype {typ}\n"
        for name, (typ, phy) in layout.items()
    )
    calls = []

    def fake_run(cmd, capture_output=False, suppress_output=False):
        calls.append(cmd)
        if cmd[1:] == ["dev"]:
            return iw_dev
        if cmd[1] == "dev" and cmd[3:] == ["info"]:
            if cmd[2] in no_phy:
                return None
            return f"Interface {cmd[2]}\n{ssid_lines.get(cmd[2], '')}\twiphy {layout[cmd[2]][1]}\n"
        if cmd[1:2] == ["-i"]:
            return "driver: iwlwifi\nversion: 7.3.0\n"
        if cmd[1] == "phy" and cmd[3:] == ["info"]:
            phy = int(cmd[2].removeprefix("phy"))
            return BRCMFMAC_PHY_INFO if phy in no_monitor else MT7921_PHY_INFO
        return True

    manager = object.__new__(system.SystemManager)
    manager.iface_name = "wlanpi"
    manager.exclusions = []
    mocker.patch.object(manager, "_run", side_effect=fake_run)
    thread = mocker.patch.object(system, "Thread")
    manager.sync_monitor_interfaces()
    added = [cmd[4] for cmd in calls if cmd[2:4] == ["interface", "add"]]
    downs = [
        cmd[3] for cmd in calls if cmd[1:3] == ["link", "set"] and cmd[4:] == ["down"]
    ]
    deleted = [cmd[2] for cmd in calls if cmd[1] == "dev" and cmd[3:] == ["del"]]
    return added, thread, downs, deleted


def test_monitor_named_for_another_phy_is_not_duplicated(mocker):
    added, thread, _, _ = _sync(
        mocker, {"wlan0": ("managed", 2), "wlanpi0": ("monitor", 2)}
    )

    assert added == []
    thread.assert_not_called()


def test_missing_monitor_is_created_and_iwlwifi_scans(mocker):
    added, thread, _, _ = _sync(mocker, {"wlan0": ("managed", 2)})

    assert added == ["wlanpi2"]
    thread.return_value.start.assert_called_once()


def test_no_scan_when_phy_already_has_a_non_core_monitor(mocker):
    added, thread, downs, _ = _sync(
        mocker, {"wlan0": ("managed", 2), "mon0": ("monitor", 2)}
    )

    assert added == ["wlanpi2"]
    thread.assert_not_called()
    assert downs == ["wlan0"]


def test_one_monitor_per_phy_with_two_managed_interfaces(mocker):
    added, thread, _, _ = _sync(
        mocker, {"wlan0": ("managed", 2), "wlan1": ("managed", 2)}
    )

    assert added == ["wlanpi2"]
    thread.return_value.start.assert_called_once()


def test_phy_without_monitor_mode_is_skipped(mocker):
    added, thread, downs, _ = _sync(mocker, {"wlan0": ("managed", 2)}, no_monitor={2})

    assert added == []
    thread.assert_not_called()
    assert downs == []


def test_other_phys_still_get_monitors_when_one_has_no_monitor_mode(mocker):
    added, _, _, _ = _sync(
        mocker,
        {"wlan0": ("managed", 2), "wlan1": ("managed", 0), "wlan2": ("managed", 1)},
        no_monitor={2},
    )

    assert added == ["wlanpi0", "wlanpi1"]


def test_foreign_wlanpi_prefixed_monitor_is_not_cores(mocker):
    added, thread, downs, deleted = _sync(
        mocker, {"wlan0": ("managed", 2), "wlanpi-prof": ("monitor", 2)}
    )

    assert added == ["wlanpi2"]
    thread.assert_not_called()
    assert downs == ["wlan0"]
    assert deleted == []


@pytest.mark.parametrize("ssid", ["Prototype Lab", "wiphy5"])
def test_ssid_text_is_not_read_as_the_type_or_the_phy(mocker, ssid):
    added, _, _, _ = _sync(mocker, {"wlan0": ("managed", 2)}, ssids={"wlan0": ssid})

    assert added == ["wlanpi2"]


@pytest.mark.parametrize("radio_type", ["AP", "monitor"])
def test_core_monitor_is_kept_while_its_radio_is_not_managed(mocker, radio_type):
    added, _, _, deleted = _sync(
        mocker, {"wlan0": (radio_type, 0), "wlanpi0": ("monitor", 0)}
    )

    assert deleted == []
    assert added == []


def test_failed_phy_lookup_stops_deletion_but_not_creation(mocker):
    added, _, _, deleted = _sync(
        mocker,
        {"wlan0": ("managed", 0), "wlan1": ("AP", 1), "wlanpi3": ("monitor", 3)},
        no_phy=("wlan1",),
    )

    assert deleted == []
    assert added == ["wlanpi0"]


def test_orphan_core_monitor_is_deleted_but_foreign_one_is_kept(mocker):
    *_, deleted = _sync(
        mocker, {"wlanpi3": ("monitor", 3), "wlanpi-prof": ("monitor", 4)}
    )

    assert deleted == ["wlanpi3"]


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (MT7921_PHY_INFO, True),
        (BRCMFMAC_PHY_INFO, False),
        ("\tsoftware interface modes (can always be added):\n\t\t * monitor\n", True),
        ("Wiphy phy9\n\twiphy index: 9\n", True),
        (None, True),
    ],
    ids=["mt7921", "brcmfmac", "software-modes-only", "no-mode-list", "no-output"],
)
def test_supports_monitor_reads_iw_phy_interface_modes(mocker, output, expected):
    manager = object.__new__(system.SystemManager)
    mocker.patch.object(manager, "_run", return_value=output)

    assert manager._supports_monitor("2") is expected


def _make_manager():
    manager = object.__new__(system.SystemManager)
    manager.iface_name = "wlanpi"
    manager.exclusions = []
    manager._watcher_lock = Lock()
    manager._watchers = {}
    manager._netns_watcher = None
    manager._stopped = Event()
    return manager


def _watch_with_calls(
    mocker,
    events,
    driver="iwlwifi",
    mon_up=True,
    wlan0_type="managed",
    namespace=None,
    *,
    snapshot=True,
    iw_dev_output=None,
):
    links = {
        "wlan0": "3: wlan0: <BROADCAST,MULTICAST> mtu 1500",
        "wlanpi0": "5: wlanpi0: <BROADCAST,MULTICAST%s> mtu 1500"
        % (",UP,LOWER_UP" if mon_up else ""),
    }
    calls = []

    def fake_run(cmd, capture_output=False, suppress_output=False):
        calls.append(cmd)
        if namespace is not None:
            assert cmd[:4] == [system.IP_FILE, "netns", "exec", namespace]
            cmd = cmd[4:]
        if cmd[1:] == ["-o", "link", "show"]:
            return "\n".join(links.values())
        if cmd[1:] == ["dev"]:
            if iw_dev_output is not None:
                return iw_dev_output
            return f"phy#0\n\tInterface wlanpi0\n\t\ttype monitor\n\tInterface wlan0\n\t\ttype {wlan0_type}\n"
        if cmd[1] == "dev" and cmd[3:] == ["info"]:
            raise AssertionError(f"unexpected per-interface iw info call: {cmd}")
        if cmd[1:2] == ["-i"]:
            return f"driver: {driver}\n"
        return True

    manager = _make_manager()
    mocker.patch.object(manager, "_run", side_effect=fake_run)
    proc = mocker.Mock(stdout=iter(events))
    manager._reopen_on_link_events(proc, namespace, snapshot=snapshot)
    link_sets = [c[-5:] for c in calls if c[-5:-2] == [system.IP_FILE, "link", "set"]]
    return [c[3:5] for c in link_sets], calls


def _watch(
    mocker, events, driver="iwlwifi", mon_up=True, wlan0_type="managed", namespace=None
):
    sets, _ = _watch_with_calls(
        mocker,
        events,
        driver=driver,
        mon_up=mon_up,
        wlan0_type=wlan0_type,
        namespace=namespace,
    )
    return sets


WLAN0_UP = "3: wlan0: <NO-CARRIER,BROADCAST,MULTICAST,UP> mtu 1500\n"
WLAN0_DOWN = "3: wlan0: <BROADCAST,MULTICAST> mtu 1500\n"


def test_iwlwifi_up_beside_up_monitor_is_reopened_with_monitor_down(mocker):
    sets = _watch(mocker, [WLAN0_UP])

    assert sets == [
        ["wlanpi0", "down"],
        ["wlan0", "down"],
        ["wlan0", "up"],
        ["wlanpi0", "up"],
    ]


def test_events_from_the_reopen_do_not_reopen_again(mocker):
    sets = _watch(mocker, [WLAN0_UP, WLAN0_DOWN, WLAN0_UP])

    assert len(sets) == 4


def test_up_beside_down_monitor_is_left_alone(mocker):
    assert _watch(mocker, [WLAN0_UP], mon_up=False) == []


def test_other_drivers_are_left_alone(mocker):
    assert _watch(mocker, [WLAN0_UP], driver="mt7921e") == []


WLANPI0_DOWN = "5: wlanpi0: <BROADCAST,MULTICAST> mtu 1500\n"
WLANPI0_UP = "5: wlanpi0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500\n"


def test_core_monitor_coming_up_is_left_alone(mocker):
    sets, calls = _watch_with_calls(mocker, [WLANPI0_DOWN, WLANPI0_UP])

    assert sets == []
    assert [c for c in calls if system.IW_FILE in c or system.ETHTOOL_FILE in c] == []


def test_up_while_monitor_was_down_is_left_alone(mocker):
    assert _watch(mocker, [WLANPI0_DOWN, WLAN0_UP, WLANPI0_UP]) == []


def test_access_point_is_left_alone(mocker):
    assert _watch(mocker, [WLAN0_UP], wlan0_type="AP") == []


def test_iwlwifi_up_in_a_namespace_is_reopened_in_that_namespace(mocker):
    sets = _watch(mocker, [WLAN0_UP], namespace="ns1")

    assert sets == [
        ["wlanpi0", "down"],
        ["wlan0", "down"],
        ["wlan0", "up"],
        ["wlanpi0", "up"],
    ]


def test_reopen_parses_phy_from_single_iw_dev_and_matches_same_phy_only(mocker):
    iw_dev = (
        "phy#0\n\tInterface wlanpi0\n\t\ttype monitor\n\tInterface wlan0\n\t\ttype managed\n"
        "phy#1\n\tInterface wlanpi1\n\t\ttype monitor\n\tInterface wlan1\n\t\ttype managed\n"
    )
    wlanpi1_up = "6: wlanpi1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500\n"
    sets, calls = _watch_with_calls(
        mocker, [wlanpi1_up, WLAN0_UP], iw_dev_output=iw_dev
    )

    assert sets == [
        ["wlanpi0", "down"],
        ["wlan0", "down"],
        ["wlan0", "up"],
        ["wlanpi0", "up"],
    ]
    assert [c for c in calls if c == [system.IW_FILE, "dev"]] == [
        [system.IW_FILE, "dev"]
    ]


def test_added_namespace_skips_initial_link_snapshot(mocker):
    sets, calls = _watch_with_calls(
        mocker, [WLANPI0_UP, WLAN0_UP], namespace="ns1", snapshot=False
    )

    assert not any(c[-3:] == ["-o", "link", "show"] for c in calls)
    assert sets == [
        ["wlanpi0", "down"],
        ["wlan0", "down"],
        ["wlan0", "up"],
        ["wlanpi0", "up"],
    ]


def test_unexpected_nonzero_watcher_exit_logs_stderr_and_reaps(mocker):
    manager = _make_manager()
    proc = mocker.Mock()
    proc.stdout = io.StringIO("")
    proc.stderr = io.StringIO(
        "setting the network namespace failed: Invalid argument\n"
    )
    proc.wait.return_value = 255
    manager._watchers["ns1"] = proc
    warn = mocker.patch.object(system.log, "warning")

    manager._reopen_on_link_events(proc, "ns1", snapshot=False)

    proc.wait.assert_called_once()
    assert "ns1" not in manager._watchers
    warn.assert_called_once()
    assert "255" in warn.call_args.args[0]
    assert "Invalid argument" in warn.call_args.args[0]


def _follow(mocker, listing, events, *, ismount=True, exists=True):
    procs = {}

    def fake_popen(cmd, **kwargs):
        proc = mocker.Mock()
        proc.stdout = (
            io.StringIO("".join(events))
            if "netns" in cmd and "monitor" in cmd
            else io.StringIO("")
        )
        proc.stderr = io.StringIO("")
        proc.wait.return_value = 0
        procs[tuple(cmd)] = proc
        return proc

    manager = _make_manager()
    mocker.patch.object(manager, "_run", return_value=listing)
    mocker.patch.object(system.subprocess, "Popen", side_effect=fake_popen)
    thread_mock = mocker.patch.object(system, "Thread")
    terminate_mock = mocker.patch.object(system, "terminate_process")
    if callable(ismount):
        mocker.patch.object(system.os.path, "ismount", side_effect=ismount)
    else:
        mocker.patch.object(system.os.path, "ismount", return_value=ismount)
    if callable(exists):
        mocker.patch.object(system.os.path, "exists", side_effect=exists)
    else:
        mocker.patch.object(system.os.path, "exists", return_value=exists)
    manager._follow_namespaces()
    return manager, procs, thread_mock, terminate_mock


def _link_monitor(namespace):
    return (
        system.IP_FILE,
        "netns",
        "exec",
        namespace,
        system.IP_FILE,
        "-o",
        "monitor",
        "link",
    )


def test_namespaces_present_at_start_get_a_link_watcher(mocker):
    _, procs, thread_mock, _ = _follow(mocker, "ns1 (id: 0)\nns2", [])

    assert _link_monitor("ns1") in procs
    assert _link_monitor("ns2") in procs
    for call in thread_mock.call_args_list:
        assert call.kwargs["kwargs"] == {"snapshot": True}


def test_namespace_added_later_gets_a_link_watcher(mocker):
    checks = iter([False, False, True])
    _, procs, thread_mock, _ = _follow(
        mocker, "", ["add ns3\n"], ismount=lambda _path: next(checks)
    )

    assert _link_monitor("ns3") in procs
    thread_mock.assert_called_once()
    assert thread_mock.call_args.kwargs["kwargs"] == {"snapshot": False}


def test_added_namespace_that_disappears_before_mount_is_skipped(mocker):
    _, procs, thread_mock, _ = _follow(
        mocker, "", ["add ns3\n"], ismount=False, exists=False
    )

    assert _link_monitor("ns3") not in procs
    thread_mock.assert_not_called()


def test_added_namespace_mount_timeout_logs_warning_and_skips(mocker):
    times = iter([0.0, 2.0])
    mocker.patch.object(system.time, "monotonic", side_effect=lambda: next(times))
    warn = mocker.patch.object(system.log, "warning")

    _, procs, thread_mock, _ = _follow(
        mocker, "", ["add ns3\n"], ismount=False, exists=True
    )

    assert _link_monitor("ns3") not in procs
    thread_mock.assert_not_called()
    warn.assert_called_once()
    assert "ns3" in warn.call_args.args[0]


def test_deleted_namespace_releases_its_link_watcher(mocker):
    _, procs, _, terminate_mock = _follow(mocker, "", ["add ns3\n", "delete ns3\n"])

    terminate_mock.assert_called_once_with(procs[_link_monitor("ns3")])


def test_stop_terminates_and_reaps_all_watchers(mocker):
    procs = {}

    def fake_popen(cmd, **kwargs):
        proc = mocker.Mock()
        proc.stdout = iter([])
        proc.stderr = io.StringIO("")
        proc.wait.return_value = 0
        procs[tuple(cmd)] = proc
        return proc

    manager = _make_manager()
    mocker.patch.object(manager, "_run", return_value="ns1 (id: 0)\nns2\n")
    mocker.patch.object(system.subprocess, "Popen", side_effect=fake_popen)
    mocker.patch.object(system, "Thread")
    terminate_mock = mocker.patch.object(system, "terminate_process")

    manager._start_link_watcher(None, snapshot=True)
    manager._start_link_watcher("ns1", snapshot=True)
    manager._start_link_watcher("ns2", snapshot=True)
    netns_proc = mocker.Mock()
    manager._netns_watcher = netns_proc

    manager.stop()

    terminated = [call.args[0] for call in terminate_mock.call_args_list]
    assert set(terminated) == {
        procs[(system.IP_FILE, "-o", "monitor", "link")],
        procs[_link_monitor("ns1")],
        procs[_link_monitor("ns2")],
        netns_proc,
    }
    assert manager._watchers == {}
    assert manager._netns_watcher is None
    assert manager._stopped.is_set()


async def test_app_lifespan_shutdown_stops_system_manager(mocker):
    app = app_module.create_app()
    fake_system_manager = mocker.Mock()
    mocker.patch(
        "wlanpi_core.api.api_v1.endpoints.streaming_api.manager.shutdown_all",
        new_callable=mocker.AsyncMock,
    )

    async with app.router.lifespan_context(app):
        app.state.system_manager = fake_system_manager

    fake_system_manager.stop.assert_called_once()
