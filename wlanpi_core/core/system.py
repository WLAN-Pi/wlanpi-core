"""System-level helpers for interface monitoring."""

import os
import re
import subprocess
import time
from threading import Event, Lock, Thread
from typing import Any

from wlanpi_core.adapters import discovery
from wlanpi_core.constants import (
    ETHTOOL_FILE,
    IP_FILE,
    IW_FILE,
    NETNS_RUN_DIR,
    STDBUF_FILE,
)
from wlanpi_core.core.logging import get_logger
from wlanpi_core.utils.general import terminate_process

log = get_logger(__name__)
_SYSTEM_COMMAND_TIMEOUT_SEC = 10
_NETNS_MOUNT_POLL_SEC = 0.005
_NETNS_MOUNT_TIMEOUT_SEC = 1.0


class SystemManager:
    """Manage system processes and monitor interfaces."""

    def __init__(
        self, iface_name: str = "wlanpi", exclusions: list[str] | None = None
    ) -> None:
        self.iface_name = iface_name
        self.exclusions = exclusions if exclusions is not None else []
        self._watcher_lock = Lock()
        self._watchers: dict[str | None, subprocess.Popen[str]] = {}
        self._netns_watcher: subprocess.Popen[str] | None = None
        self._stopped = Event()
        self.sync_monitor_interfaces()
        Thread(target=self._watch_iwlwifi_links, daemon=True).start()

    def stop(self) -> None:
        """Stop and reap all link and namespace watcher subprocesses."""
        with self._watcher_lock:
            self._stopped.set()
            procs = list(self._watchers.values())
            self._watchers.clear()
            if self._netns_watcher is not None:
                procs.append(self._netns_watcher)
                self._netns_watcher = None
        for proc in procs:
            terminate_process(proc)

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
                if line.strip().startswith("wiphy "):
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
            elif line.strip().startswith("type ") and current_iface:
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
        output = self._run(_in_netns(namespace, [IW_FILE, "dev"]), capture_output=True)
        if not output:
            return []
        interfaces = [
            entry
            for entry in discovery._parse_iw_dev(output, namespace)
            if entry.name not in self.exclusions
        ]
        target = next(
            (
                entry
                for entry in interfaces
                if entry.name == iface and entry.type == "managed"
            ),
            None,
        )
        if target is None:
            return []
        monitors = [
            entry.name
            for entry in interfaces
            if entry.type == "monitor"
            and entry.phy_index == target.phy_index
            and self._is_core_monitor(entry.name)
            and up.get(entry.name, False)
        ]
        if not monitors or self._get_driver(iface, namespace) != "iwlwifi":
            return []
        return monitors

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
        self._start_link_watcher(None, snapshot=True)
        self._follow_namespaces()

    def _open_link_monitor(self, namespace: str | None) -> subprocess.Popen[str] | None:
        try:
            return subprocess.Popen(
                _in_netns(namespace, [IP_FILE, "-o", "monitor", "link"]),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except OSError as e:
            log.warning(f"Not watching links in {namespace or 'root'}: {e}")
            return None

    def _start_link_watcher(self, namespace: str | None, *, snapshot: bool) -> None:
        with self._watcher_lock:
            if self._stopped.is_set() or namespace in self._watchers:
                return
        proc = self._open_link_monitor(namespace)
        if proc is None:
            return
        with self._watcher_lock:
            if self._stopped.is_set() or namespace in self._watchers:
                should_stop = True
            else:
                self._watchers[namespace] = proc
                should_stop = False
        if should_stop:
            terminate_process(proc)
            return
        Thread(
            target=self._reopen_on_link_events,
            args=(proc, namespace),
            kwargs={"snapshot": snapshot},
            daemon=True,
        ).start()

    def _wait_for_netns_mount(self, namespace: str) -> bool:
        # ip netns monitor prints add on file creation, before ip netns add bind-mounts the namespace.
        path = os.path.join(NETNS_RUN_DIR, namespace)
        deadline = time.monotonic() + _NETNS_MOUNT_TIMEOUT_SEC
        while not self._stopped.is_set():
            if os.path.ismount(path):
                return True
            if not os.path.exists(path) or time.monotonic() >= deadline:
                return False
            self._stopped.wait(_NETNS_MOUNT_POLL_SEC)
        return False

    def _watch_added_namespace(self, namespace: str) -> None:
        with self._watcher_lock:
            if self._stopped.is_set() or namespace in self._watchers:
                return
        if not self._wait_for_netns_mount(namespace):
            if not self._stopped.is_set() and os.path.exists(
                os.path.join(NETNS_RUN_DIR, namespace)
            ):
                log.warning(
                    f"Namespace {namespace} was not mounted in time; not watching links"
                )
            return
        self._start_link_watcher(namespace, snapshot=False)

    def _reap_unexpected_exit(self, proc: subprocess.Popen[str], label: str) -> None:
        err = proc.stderr.read().strip() if proc.stderr is not None else ""
        rc = proc.wait()
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        if rc != 0:
            detail = f": {err}" if err else ""
            log.warning(f"{label} exited with {rc}{detail}")

    def _follow_namespaces(self) -> None:
        if self._stopped.is_set():
            return
        try:
            # ip netns monitor does not flush stdout, so a pipe gets no event lines without stdbuf.
            events: subprocess.Popen[str] | None = subprocess.Popen(
                [STDBUF_FILE, "-oL", IP_FILE, "netns", "monitor"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except OSError as e:
            log.warning(f"Not watching links in new namespaces: {e}")
            events = None
        if events is not None:
            with self._watcher_lock:
                if self._stopped.is_set():
                    stop_events = True
                else:
                    self._netns_watcher = events
                    stop_events = False
            if stop_events:
                terminate_process(events)
                return
        listing = self._run([IP_FILE, "netns", "list"], capture_output=True)
        for line in (listing or "").splitlines():
            if line.strip():
                self._start_link_watcher(line.split()[0], snapshot=True)
        if events is None or events.stdout is None:
            return
        try:
            for line in events.stdout:
                if self._stopped.is_set():
                    break
                action, _, namespace = line.strip().partition(" ")
                if action == "add" and namespace:
                    self._watch_added_namespace(namespace)
                elif action == "delete" and namespace:
                    with self._watcher_lock:
                        watcher = self._watchers.pop(namespace, None)
                    if watcher is not None:
                        # The link monitor holds the namespace open, which would keep its phy from returning to root.
                        terminate_process(watcher)
        except ValueError:
            return
        with self._watcher_lock:
            expected = self._stopped.is_set() or self._netns_watcher is not events
            if self._netns_watcher is events:
                self._netns_watcher = None
        if not expected:
            self._reap_unexpected_exit(events, "Namespace monitor")

    def _reopen_on_link_events(
        self,
        proc: subprocess.Popen[str],
        namespace: str | None,
        *,
        snapshot: bool = True,
    ) -> None:
        up: dict[str, bool] = {}
        if snapshot:
            listing = self._run(
                _in_netns(namespace, [IP_FILE, "-o", "link", "show"]),
                capture_output=True,
            )
            for line in (listing or "").splitlines():
                name, flags = _link_name_flags(line)
                if name:
                    up[name] = "UP" in flags
        quiet_until: dict[str, float] = {}
        if proc.stdout is not None:
            try:
                for line in proc.stdout:
                    if self._stopped.is_set():
                        break
                    name, flags = _link_name_flags(line)
                    if not name:
                        continue
                    now_up = "UP" in flags
                    came_up = now_up and not up.get(name, False)
                    up[name] = now_up
                    if (
                        not came_up
                        or self._is_core_monitor(name)
                        or time.monotonic() < quiet_until.get(name, 0.0)
                    ):
                        continue
                    monitors = self._up_core_monitors_beside(name, up, namespace)
                    if monitors:
                        self._reopen_with_monitors_down(name, monitors, namespace)
                        quiet_until[name] = time.monotonic() + 2
            except ValueError:
                return
        with self._watcher_lock:
            expected = (
                self._stopped.is_set() or self._watchers.get(namespace) is not proc
            )
            if self._watchers.get(namespace) is proc:
                self._watchers.pop(namespace, None)
        if not expected:
            self._reap_unexpected_exit(proc, f"Link monitor in {namespace or 'root'}")

    def _is_core_monitor(self, name: str) -> bool:
        # Only <iface_name><digits>: another tool may name a monitor wlanpi-prof (#372).
        return (
            name.startswith(self.iface_name)
            and name.removeprefix(self.iface_name).isdigit()
        )

    def sync_monitor_interfaces(self) -> None:
        """Sync monitor interfaces with their managed counterparts."""
        interfaces = self._get_interfaces_by_type()
        phys: dict[str, str] = {}
        for name in interfaces:
            index = self._get_wiphy_index(name)
            if index is not None:
                phys[name] = index
        managed = {n: i for n, i in phys.items() if interfaces[n] == "managed"}
        monitor = {n: i for n, i in phys.items() if interfaces[n] == "monitor"}
        # A radio in AP or monitor mode still holds its phy (#467).
        in_use = {
            i
            for n, i in phys.items()
            if n not in monitor or not self._is_core_monitor(n)
        }

        all_phys_known = len(phys) == len(interfaces)
        for mon_name, mon_index in monitor.items():
            if (
                all_phys_known
                and self._is_core_monitor(mon_name)
                and mon_index not in in_use
            ):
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
