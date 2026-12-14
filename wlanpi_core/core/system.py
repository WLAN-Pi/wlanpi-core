"""System-level helpers for interface monitoring."""

import re
import subprocess
import time
from threading import Thread
from typing import Any

from wlanpi_core.constants import ETHTOOL_FILE, IP_FILE, IW_FILE, STDBUF_FILE
from wlanpi_core.core.logging import get_logger

log = get_logger(__name__)
_SYSTEM_COMMAND_TIMEOUT_SEC = 10


class SystemManager:
    """Manage system processes and monitor interfaces."""

    def __init__(
        self, iface_name: str = "wlanpi", exclusions: list[str] | None = None
    ) -> None:
        self.iface_name = iface_name
        self.exclusions = exclusions if exclusions is not None else []
        self.sync_monitor_interfaces()
        Thread(target=self._watch_iwlwifi_links, daemon=True).start()

    def _run(
        self,
        cmd: list[str],
        capture_output: bool = False,
        suppress_output: bool = False,
    ) -> Any | None:
        try:
            if capture_output:
                return (
                    subprocess.check_output(
                        cmd,
                        stderr=subprocess.DEVNULL,
                        timeout=_SYSTEM_COMMAND_TIMEOUT_SEC,
                    )
                    .decode()
                    .strip()
                )
            elif suppress_output:
                subprocess.check_call(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=_SYSTEM_COMMAND_TIMEOUT_SEC,
                )
            else:
                subprocess.check_call(cmd, timeout=_SYSTEM_COMMAND_TIMEOUT_SEC)
            return True
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            if isinstance(error, subprocess.TimeoutExpired):
                log.warning("System command timed out")
            return None if capture_output else False

    def _iface_up(self, name: str, namespace: str | None = None) -> Any | None:
        return self._run(_in_netns(namespace, [IP_FILE, "link", "set", name, "up"]))

    def _iface_down(self, name: str, namespace: str | None = None) -> Any | None:
        return self._run(_in_netns(namespace, [IP_FILE, "link", "set", name, "down"]))

    def _get_driver(self, name: str, namespace: str | None = None) -> str | None:
        output = self._run(
            _in_netns(namespace, [ETHTOOL_FILE, "-i", name]), capture_output=True
        )
        if output:
            for line in output.splitlines():
                if line.lower().startswith("driver:"):
                    return line.split(":")[1].strip()
        return None

    def _get_wiphy_index(self, name: str, namespace: str | None = None) -> str | None:
        output = self._run(
            _in_netns(namespace, [IW_FILE, "dev", name, "info"]), capture_output=True
        )
        if output:
            for line in output.splitlines():
                if "wiphy" in line:
                    return "".join(filter(str.isdigit, line))
        return None

    def _supports_monitor(self, index: str) -> bool:
        """Whether phy<index> lists monitor mode; True when ``iw phy`` gives no mode list."""
        output = self._run([IW_FILE, "phy", f"phy{index}", "info"], capture_output=True)
        if not output:
            return True
        found_modes = False
        in_modes = False
        for line in output.splitlines():
            text = line.strip()
            if text.lower().startswith(
                ("supported interface modes", "software interface modes")
            ):
                found_modes = True
                in_modes = True
            elif in_modes and text.startswith("*"):
                if text.lstrip("* ") == "monitor":
                    return True
            else:
                in_modes = False
        return not found_modes

    def _get_interfaces_by_type(self, namespace: str | None = None) -> dict[str, str]:
        output = self._run(_in_netns(namespace, [IW_FILE, "dev"]), capture_output=True)
        interfaces: dict[str, str] = {}
        current_iface: str | None = None
        if not output:
            return interfaces

        for line in output.splitlines():
            if line.strip().startswith("Interface"):
                current_iface = line.strip().split()[1]
            elif "type" in line and current_iface:
                iface_type = line.strip().split()[1]
                if current_iface not in self.exclusions:
                    interfaces[current_iface] = iface_type
                    current_iface = None

        return interfaces

    def _create_monitor(self, name: str, index: str) -> str | None:
        mon = f"{self.iface_name}{index}"
        self._run(
            [
                IW_FILE,
                name,
                "interface",
                "add",
                mon,
                "type",
                "monitor",
                "flags",
                "control",
                "otherbss",
            ]
        )
        if self._iface_up(mon):
            return mon
        else:
            log.error(f"Failed to create monitor interface {mon}")
            return None

    def _up_core_monitors_beside(
        self, iface: str, up: dict[str, bool], namespace: str | None
    ) -> list[str]:
        types = self._get_interfaces_by_type(namespace)
        if (
            types.get(iface) != "managed"
            or self._get_driver(iface, namespace) != "iwlwifi"
        ):
            return []
        index = self._get_wiphy_index(iface, namespace)
        return [
            name
            for name, typ in types.items()
            if typ == "monitor"
            and self._is_core_monitor(name)
            and self._get_wiphy_index(name, namespace) == index
            and up.get(name, False)
        ]

    def _reopen_with_monitors_down(
        self, iface: str, monitors: list[str], namespace: str | None
    ) -> None:
        log.info(
            f"{iface} came up while {', '.join(monitors)} was up in "
            f"{namespace or 'root'}; reopening it"
        )
        for mon in monitors:
            self._iface_down(mon, namespace)
        self._iface_down(iface, namespace)
        self._iface_up(iface, namespace)
        for mon in monitors:
            self._iface_up(mon, namespace)

    def _watch_iwlwifi_links(self) -> None:
        """BE200 firmware asserts on a scan of a wlanN opened while its monitor is up."""
        root = self._open_link_monitor(None)
        if root is not None:
            Thread(
                target=self._reopen_on_link_events, args=(root, None), daemon=True
            ).start()
        self._follow_namespaces()

    def _open_link_monitor(self, namespace: str | None) -> subprocess.Popen[str] | None:
        try:
            return subprocess.Popen(
                _in_netns(namespace, [IP_FILE, "-o", "monitor", "link"]),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
        except OSError as e:
            log.warning(f"Not watching links in {namespace or 'root'}: {e}")
            return None

    def _follow_namespaces(self) -> None:
        try:
            # ip netns monitor does not flush stdout, so a pipe gets no event lines without stdbuf.
            events = subprocess.Popen(
                [STDBUF_FILE, "-oL", IP_FILE, "netns", "monitor"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
        except OSError as e:
            log.warning(f"Not watching links in new namespaces: {e}")
            events = None
        watchers: dict[str, subprocess.Popen[str]] = {}
        listing = self._run([IP_FILE, "netns", "list"], capture_output=True)
        for line in (listing or "").splitlines():
            if line.strip():
                self._watch_namespace(line.split()[0], watchers)
        if events is None or events.stdout is None:
            return
        for line in events.stdout:
            action, _, namespace = line.strip().partition(" ")
            if action == "add":
                self._watch_namespace(namespace, watchers)
            elif action == "delete" and namespace in watchers:
                # The link monitor holds the namespace open, which would keep its phy from returning to root.
                watchers.pop(namespace).terminate()

    def _watch_namespace(
        self, namespace: str, watchers: dict[str, subprocess.Popen[str]]
    ) -> None:
        if namespace in watchers:
            return
        proc = self._open_link_monitor(namespace)
        if proc is None:
            return
        watchers[namespace] = proc
        Thread(
            target=self._reopen_on_link_events, args=(proc, namespace), daemon=True
        ).start()

    def _reopen_on_link_events(
        self, proc: subprocess.Popen[str], namespace: str | None
    ) -> None:
        listing = self._run(
            _in_netns(namespace, [IP_FILE, "-o", "link", "show"]), capture_output=True
        )
        up: dict[str, bool] = {}
        for line in (listing or "").splitlines():
            name, flags = _link_name_flags(line)
            if name:
                up[name] = "UP" in flags
        quiet_until: dict[str, float] = {}
        if proc.stdout is None:
            return
        for line in proc.stdout:
            name, flags = _link_name_flags(line)
            if not name:
                continue
            now_up = "UP" in flags
            came_up = now_up and not up.get(name, False)
            up[name] = now_up
            if not came_up or time.monotonic() < quiet_until.get(name, 0.0):
                continue
            monitors = self._up_core_monitors_beside(name, up, namespace)
            if monitors:
                self._reopen_with_monitors_down(name, monitors, namespace)
                quiet_until[name] = time.monotonic() + 2

    def _is_core_monitor(self, name: str) -> bool:
        # Only <iface_name><digits>: another tool may name a monitor wlanpi-prof (#372).
        return (
            name.startswith(self.iface_name)
            and name.removeprefix(self.iface_name).isdigit()
        )

    def sync_monitor_interfaces(self) -> None:
        """Sync monitor interfaces with their managed counterparts."""
        interfaces = self._get_interfaces_by_type()
        managed: dict[str, str] = {}
        for name, typ in interfaces.items():
            if typ == "managed":
                index = self._get_wiphy_index(name)
                if index is not None:
                    managed[name] = index
        monitor: dict[str, str] = {}
        for name, typ in interfaces.items():
            if typ == "monitor":
                index = self._get_wiphy_index(name)
                if index is not None:
                    monitor[name] = index

        for mon_name, mon_index in monitor.items():
            if self._is_core_monitor(mon_name) and mon_index not in managed.values():
                log.info(f"Deleting unused monitor interface: {mon_name}")
                self._run([IW_FILE, "dev", mon_name, "del"], suppress_output=True)

        # Match by phy: names can lag the phy index (#365); a second monitor plus a scan crashes BE200 firmware (#314).
        core_monitor_phys = {
            index for name, index in monitor.items() if self._is_core_monitor(name)
        }
        for iface, index in managed.items():
            expected_mon = f"{self.iface_name}{index}"
            if index not in core_monitor_phys:
                if not self._supports_monitor(index):
                    log.info(
                        f"Not creating {expected_mon}: phy{index} ({iface}) has no monitor mode"
                    )
                    continue
                core_monitor_phys.add(index)
                log.info(f"Creating monitor interface for {iface} → {expected_mon}")
                self._iface_up(iface)
                self._create_monitor(iface, index)
                driver = self._get_driver(iface)
                if driver == "iwlwifi" and index in monitor.values():
                    log.info(
                        f"Not scanning on {iface}: phy {index} has another monitor"
                    )
                    self._iface_down(iface)
                elif driver == "iwlwifi":
                    self._iface_up(expected_mon)
                    log.info(f"Bringing up and scanning on {iface}...")

                    def background_scan_with_timeout(iface: str = iface) -> None:
                        time.sleep(1)
                        try:
                            subprocess.run(
                                [IW_FILE, iface, "scan"],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=10,
                            )
                            log.info(f"Scan on {iface} done")

                            self._iface_down(iface)
                        except subprocess.TimeoutExpired:
                            log.warning(f"Scan on {iface} timed out after 10s")

                    Thread(target=background_scan_with_timeout, daemon=True).start()
                else:
                    self._iface_down(iface)


_LINK_RE = re.compile(r"^\d+:\s+([^:@\s]+)[^<]*<([^>]*)>")


def _in_netns(namespace: str | None, cmd: list[str]) -> list[str]:
    if namespace is None:
        return cmd
    return [IP_FILE, "netns", "exec", namespace, *cmd]


def _link_name_flags(line: str) -> tuple[str, set[str]]:
    match = _LINK_RE.match(line)
    if not match:
        return "", set()
    return match[1], set(match[2].split(","))
