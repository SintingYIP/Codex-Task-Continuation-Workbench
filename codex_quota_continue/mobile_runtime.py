"""Start the password-protected mobile endpoint once the WLAN address is ready.

At Windows logon a scheduled task can run before DHCP/WLAN has assigned an IPv4
address.  Binding that not-yet-existing address fails with WinError 10049.
This supervisor retries in the background and also follows a DHCP address
change inside the same /24 subnet.
"""

from __future__ import annotations

import ipaddress
import logging
import socket
import threading
import time
from pathlib import Path
from typing import Callable, Iterable

from .store import Store
from .webui import DashboardServer


log = logging.getLogger(__name__)


def _system_ipv4_addresses() -> list[str]:
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        return []
    return sorted({str(info[4][0]) for info in infos if info[4]})


def candidate_hosts(configured: str, addresses: Iterable[str] | None = None) -> list[str]:
    """Prefer the configured IP; otherwise find its replacement in the same /24."""

    supplied = list(addresses) if addresses is not None else _system_ipv4_addresses()
    try:
        wanted = ipaddress.IPv4Address(configured)
    except ValueError:
        return [configured]
    parsed: list[ipaddress.IPv4Address] = []
    for value in supplied:
        try:
            address = ipaddress.IPv4Address(value)
        except ValueError:
            continue
        if address.is_loopback or address.is_link_local or address.is_multicast or address.is_unspecified:
            continue
        if address not in parsed:
            parsed.append(address)
    if wanted in parsed:
        return [configured]
    network = ipaddress.ip_network(f"{configured}/24", strict=False)
    replacements = sorted(str(address) for address in parsed if address in network)
    return replacements or [configured]


class MobileDashboardSupervisor(threading.Thread):
    def __init__(
        self,
        data_dir: str | Path,
        executable: str,
        *,
        clock: Callable[[], float] = time.time,
        addresses: Callable[[], Iterable[str]] = _system_ipv4_addresses,
        server_factory: Callable[..., DashboardServer] = DashboardServer,
        retry_initial: float = 2.0,
        retry_max: float = 15.0,
    ) -> None:
        super().__init__(name="cqc-mobile-supervisor", daemon=True)
        self.data_dir = Path(data_dir)
        self.executable = executable
        self.clock = clock
        self.addresses = addresses
        self.server_factory = server_factory
        self.retry_initial = retry_initial
        self.retry_max = retry_max
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._dashboard: DashboardServer | None = None
        self.url: str | None = None

    def _runtime(self, status: str, **fields: object) -> None:
        try:
            store = Store(self.data_dir)
            try:
                payload = {"status": status, "updated_at": int(self.clock())}
                payload.update(fields)
                store.set_json("mobile_runtime", payload)
            finally:
                store.close()
        except Exception:
            log.debug("could not persist mobile runtime status", exc_info=True)

    def _settings(self) -> tuple[bool, str, int, str]:
        store = Store(self.data_dir)
        try:
            enabled = store.get_setting("mobile_enabled", "0") == "1"
            host = store.get_setting("mobile_bind_host", "") or ""
            password_hash = store.get_setting("mobile_password_hash", "") or ""
            try:
                port = int(store.get_setting("mobile_port", "17890") or "17890")
            except ValueError:
                port = 17890
            return enabled, host, port, password_hash
        finally:
            store.close()

    def _update_bound_host(self, previous: str, actual: str, port: int) -> None:
        if previous == actual:
            return
        store = Store(self.data_dir)
        try:
            store.set_setting("mobile_bind_host", actual)
            store.set_setting("mobile_url", f"http://{actual}:{port}/")
        finally:
            store.close()
        log.warning("mobile WLAN IP changed from %s to %s; listener follows the new address", previous, actual)

    def run(self) -> None:
        # A stale announcement may survive an abrupt shutdown/reboot.
        try:
            (self.data_dir / "mobile-dashboard.json").unlink(missing_ok=True)
        except OSError:
            pass
        delay = self.retry_initial
        attempt = 0
        while not self._stop_event.is_set():
            enabled, configured_host, port, password_hash = self._settings()
            if not enabled or not configured_host or not password_hash:
                self._runtime("disabled", reason="mobile settings incomplete or disabled")
                return
            attempt += 1
            self._runtime("starting", host=configured_host, port=port, attempt=attempt)
            last_error = ""
            for host in candidate_hosts(configured_host, self.addresses()):
                if self._stop_event.is_set():
                    return
                dashboard: DashboardServer | None = None
                try:
                    dashboard = self.server_factory(
                        self.data_dir,
                        self.executable,
                        host=host,
                        port=port,
                        auth_mode="password",
                        password_hash=password_hash,
                        announce_name="mobile-dashboard.json",
                        allow_port_fallback=False,
                    )
                    url = dashboard.start()
                except OSError as exc:
                    if dashboard is not None:
                        try:
                            dashboard.close()
                        except Exception:
                            pass
                    last_error = f"{type(exc).__name__}: {exc}"
                    log.warning("mobile endpoint cannot bind %s:%s yet: %s", host, port, last_error)
                    continue
                self._update_bound_host(configured_host, host, port)
                with self._lock:
                    self._dashboard = dashboard
                    self.url = url
                self._runtime(
                    "running",
                    host=host,
                    port=port,
                    url=url,
                    attempt=attempt,
                    last_error=None,
                )
                log.info("password-protected mobile endpoint is listening at %s", url)
                self._stop_event.wait()
                return
            retry_at = int(self.clock() + delay)
            self._runtime(
                "retrying",
                host=configured_host,
                port=port,
                attempt=attempt,
                last_error=last_error or "WLAN address not available yet",
                next_retry_at=retry_at,
            )
            log.info("mobile endpoint not ready; retrying in %.1f seconds", delay)
            if self._stop_event.wait(delay):
                return
            delay = min(delay * 2, self.retry_max)

    def close(self) -> None:
        self._stop_event.set()
        if self.is_alive() and threading.current_thread() is not self:
            self.join(timeout=5)
        with self._lock:
            dashboard, self._dashboard = self._dashboard, None
        if dashboard is not None:
            try:
                dashboard.close()
            except Exception:
                log.debug("error closing mobile dashboard", exc_info=True)
        self._runtime("stopped", url=self.url)

