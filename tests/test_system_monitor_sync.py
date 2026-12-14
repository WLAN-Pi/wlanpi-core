import pytest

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


def _sync(mocker, layout, no_monitor=()):
    """Run sync_monitor_interfaces against fake `iw dev` state."""
    iw_dev = "".join(
        f"phy#{phy}\n\tInterface {name}\n\t\ttype {typ}\n"
        for name, (typ, phy) in layout.items()
    )
    calls = []

    def fake_run(cmd, capture_output=False, suppress_output=False):
        calls.append(cmd)
        if cmd[1:] == ["dev"]:
            return iw_dev
        if cmd[1] == "dev" and cmd[3:] == ["info"]:
            return f"Interface {cmd[2]}\n\twiphy {layout[cmd[2]][1]}\n"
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


def _watch(
    mocker, events, driver="iwlwifi", mon_up=True, wlan0_type="managed", namespace=None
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
            return f"phy#0\n\tInterface wlanpi0\n\t\ttype monitor\n\tInterface wlan0\n\t\ttype {wlan0_type}\n"
        if cmd[1] == "dev" and cmd[3:] == ["info"]:
            return f"Interface {cmd[2]}\n\twiphy 0\n"
        if cmd[1:2] == ["-i"]:
            return f"driver: {driver}\n"
        return True

    manager = object.__new__(system.SystemManager)
    manager.iface_name = "wlanpi"
    manager.exclusions = []
    mocker.patch.object(manager, "_run", side_effect=fake_run)
    proc = mocker.Mock(stdout=iter(events))
    manager._reopen_on_link_events(proc, namespace)
    link_sets = [c[-5:] for c in calls if c[-5:-2] == [system.IP_FILE, "link", "set"]]
    return [c[3:5] for c in link_sets]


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
    assert _watch(mocker, [WLANPI0_DOWN, WLANPI0_UP]) == []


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


def _follow(mocker, listing, events):
    procs = {}

    def fake_popen(cmd, **kwargs):
        proc = mocker.Mock()
        proc.stdout = iter(events) if "netns" in cmd and "monitor" in cmd else iter([])
        procs[tuple(cmd)] = proc
        return proc

    manager = object.__new__(system.SystemManager)
    mocker.patch.object(manager, "_run", return_value=listing)
    mocker.patch.object(system.subprocess, "Popen", side_effect=fake_popen)
    mocker.patch.object(system, "Thread")
    manager._follow_namespaces()
    return procs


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
    procs = _follow(mocker, "ns1 (id: 0)\nns2", [])

    assert _link_monitor("ns1") in procs
    assert _link_monitor("ns2") in procs


def test_namespace_added_later_gets_a_link_watcher(mocker):
    procs = _follow(mocker, "", ["add ns3\n"])

    assert _link_monitor("ns3") in procs


def test_deleted_namespace_releases_its_link_watcher(mocker):
    procs = _follow(mocker, "", ["add ns3\n", "delete ns3\n"])

    procs[_link_monitor("ns3")].terminate.assert_called_once()
