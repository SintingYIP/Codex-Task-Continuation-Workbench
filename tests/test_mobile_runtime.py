from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from codex_quota_continue.mobile_runtime import MobileDashboardSupervisor, candidate_hosts
from codex_quota_continue.store import Store


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name)
        store = Store(self.data)
        try:
            store.set_setting("mobile_enabled", "1")
            store.set_setting("mobile_bind_host", "10.20.30.40")
            store.set_setting("mobile_port", "17890")
            store.set_setting("mobile_url", "http://10.20.30.40:17890/")
            store.set_setting("mobile_password_hash", "test-hash-not-used")
        finally:
            store.close()

    def tearDown(self):
        self.temp.cleanup()

    def runtime(self):
        store = Store(self.data)
        try:
            return store.get_json("mobile_runtime") or {}
        finally:
            store.close()

    def wait_for(self, predicate, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return False

    def test_candidate_hosts_prefers_configured_then_same_subnet_replacement(self):
        self.assertEqual(candidate_hosts("10.20.30.40", ["10.2.0.2"]), ["10.20.30.40"])
        self.assertEqual(candidate_hosts("10.20.30.40", ["10.2.0.2", "10.20.30.40"]), ["10.20.30.40"])
        self.assertEqual(
            candidate_hosts("10.20.30.40", ["10.2.0.2", "10.20.30.41", "10.20.31.5"]),
            ["10.20.30.41"],
        )

    def test_retries_while_wlan_address_is_not_ready_then_starts_and_stops(self):
        attempts = []
        closed = []

        class FakeDashboard:
            def __init__(self, data_dir, executable, **kwargs):
                self.kwargs = kwargs

            def start(self):
                attempts.append(self.kwargs["host"])
                if len(attempts) < 3:
                    raise OSError(10049, "The requested address is not valid in its context")
                return f"http://{self.kwargs['host']}:{self.kwargs['port']}/"

            def close(self):
                closed.append(True)

        supervisor = MobileDashboardSupervisor(
            self.data,
            "fake-codex.exe",
            addresses=lambda: ["10.2.0.2"],
            server_factory=FakeDashboard,
            retry_initial=0.01,
            retry_max=0.02,
        )
        supervisor.start()
        self.assertTrue(self.wait_for(lambda: self.runtime().get("status") == "running"), self.runtime())
        self.assertEqual(attempts, ["10.20.30.40"] * 3)
        self.assertEqual(supervisor.url, "http://10.20.30.40:17890/")
        runtime = self.runtime()
        self.assertEqual(runtime["attempt"], 3)
        self.assertEqual(runtime["host"], "10.20.30.40")
        supervisor.close()
        # Failed bind attempts and the successful listener are all cleaned up.
        self.assertEqual(len(closed), 3)
        self.assertEqual(self.runtime().get("status"), "stopped")

    def test_follows_dhcp_change_inside_same_24_and_updates_phone_url(self):
        class FakeDashboard:
            def __init__(self, data_dir, executable, **kwargs):
                self.kwargs = kwargs

            def start(self):
                return f"http://{self.kwargs['host']}:{self.kwargs['port']}/"

            def close(self):
                pass

        supervisor = MobileDashboardSupervisor(
            self.data,
            "fake-codex.exe",
            addresses=lambda: ["10.2.0.2", "10.20.30.41"],
            server_factory=FakeDashboard,
            retry_initial=0.01,
        )
        supervisor.start()
        self.assertTrue(self.wait_for(lambda: self.runtime().get("status") == "running"), self.runtime())
        self.assertEqual(supervisor.url, "http://10.20.30.41:17890/")
        store = Store(self.data)
        try:
            self.assertEqual(store.get_setting("mobile_bind_host"), "10.20.30.41")
            self.assertEqual(store.get_setting("mobile_url"), "http://10.20.30.41:17890/")
        finally:
            store.close()
        supervisor.close()


if __name__ == "__main__":
    unittest.main()
