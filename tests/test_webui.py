from __future__ import annotations

import http.client
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_quota_continue.detector import detect
from codex_quota_continue.store import Store
from codex_quota_continue.webui import (
    ApiError,
    DashboardServer,
    build_state,
    normalize_thread_reference,
)
from tests.test_quota_detector import H, T0, snap


TARGET = "42627973-76fd-4d81-ace4-1c41440e73d6"
TARGET2 = "cd54a629-a548-437d-ac02-2950d66da085"


class ReferenceTests(unittest.TestCase):
    def test_accepts_raw_uuid_and_codex_link(self):
        self.assertEqual(normalize_thread_reference(TARGET), TARGET)
        self.assertEqual(normalize_thread_reference(f"  codex://threads/{TARGET}  "), TARGET)
        self.assertEqual(normalize_thread_reference(TARGET.upper()), TARGET)

    def test_rejects_garbage(self):
        for value in ("", "继续", "codex://threads/not-a-uuid"):
            with self.assertRaises(ApiError):
                normalize_thread_reference(value)


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name)
        self.clock_now = T0
        self.dashboard = DashboardServer(
            self.data,
            "fake-codex.exe",
            port=0,
            clock=lambda: self.clock_now,
        )
        self.url = self.dashboard.start()
        self.port = self.dashboard.httpd.server_address[1]
        self.headers = {"X-CQC-Token": self.dashboard.token}

    def tearDown(self):
        self.dashboard.close()
        self.temp.cleanup()

    def request(self, method, path, body=None, token=True, content_type=True):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {}
        if token:
            headers["X-CQC-Token"] = self.dashboard.token
        raw = None
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            if content_type:
                headers["Content-Type"] = "application/json"
        connection.request(method, path, body=raw, headers=headers)
        response = connection.getresponse()
        content = response.read()
        response_headers = dict(response.getheaders())
        connection.close()
        return response.status, content, response_headers

    def state(self):
        status, body, _ = self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        return json.loads(body)

    def test_index_injects_token_and_sets_restrictive_headers(self):
        status, body, headers = self.request("GET", "/", token=False)
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertIn(self.dashboard.token, html)
        self.assertNotIn("__CQC_TOKEN__", html)
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        status, _, _ = self.request("GET", "/assets/app.js", token=False)
        self.assertEqual(status, 200)

    def test_api_requires_page_token_and_json(self):
        status, _, _ = self.request("GET", "/api/state", token=False)
        self.assertEqual(status, 403)
        status, _, _ = self.request("POST", "/api/pause", {"paused": True}, token=False)
        self.assertEqual(status, 403)
        status, _, _ = self.request("POST", "/api/pause", {"paused": True}, content_type=False)
        self.assertEqual(status, 415)
        status, body, _ = self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["paused"])

    def test_pause_is_persisted_and_visible(self):
        status, body, _ = self.request("POST", "/api/pause", {"paused": True})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["paused"])
        state = self.state()
        self.assertTrue(state["paused"])
        status, _, _ = self.request("POST", "/api/pause", {"paused": False})
        self.assertEqual(status, 200)
        self.assertFalse(self.state()["paused"])

    def test_add_rename_and_remove_uuid_using_automatic_or_custom_chinese_name(self):
        fake_info = {
            "thread_id": TARGET,
            "name": "文档整理_v0.3.0→v0.3.1",
            "server_name": "文档整理_v0.3.0→v0.3.1",
            "cwd": r"X:\Projects\Sample",
        }
        with patch("codex_quota_continue.webui.validate_local_thread", return_value=fake_info) as validator:
            status, body, _ = self.request(
                "POST",
                "/api/targets",
                {"thread": f"codex://threads/{TARGET}", "name": ""},
            )
        self.assertEqual(status, 200, body)
        validator.assert_called_once()
        self.assertEqual(validator.call_args.args[1], TARGET)
        state = self.state()
        self.assertEqual([t["thread_id"] for t in state["targets"]], [TARGET])
        self.assertEqual(state["targets"][0]["name"], "文档整理_v0.3.0→v0.3.1")
        self.assertEqual(state["targets"][0]["state_label"], "等待重置")

        status, _, _ = self.request("POST", "/api/targets", {"thread": TARGET, "name": ""})
        self.assertEqual(status, 409)

        status, _, _ = self.request("PATCH", f"/api/targets/{TARGET}", {"name": "文档整理"})
        self.assertEqual(status, 200)
        self.assertEqual(self.state()["targets"][0]["name"], "文档整理")

        status, _, _ = self.request("DELETE", f"/api/targets/{TARGET}")
        self.assertEqual(status, 200)
        self.assertEqual(self.state()["targets"], [])
        store = Store(self.data)
        try:
            self.assertIsNotNone(store.get_target(TARGET))
            self.assertFalse(store.get_target(TARGET)["armed"])
        finally:
            store.close()

    def test_add_accepts_custom_chinese_name_and_rejects_invalid_uuid(self):
        info = {"thread_id": TARGET2, "name": "我的中文任务", "server_name": "raw", "cwd": "D:/x"}
        with patch("codex_quota_continue.webui.validate_local_thread", return_value=info) as validator:
            status, _, _ = self.request("POST", "/api/targets", {"thread": TARGET2, "name": "我的中文任务"})
        self.assertEqual(status, 200)
        self.assertEqual(validator.call_args.args[2], "我的中文任务")
        self.assertEqual(self.state()["targets"][0]["name"], "我的中文任务")
        status, body, _ = self.request("POST", "/api/targets", {"thread": "bad", "name": ""})
        self.assertEqual(status, 400)
        self.assertIn("UUID", json.loads(body)["error"])

    def test_state_shows_reset_times_target_names_linked_deliveries_and_history(self):
        store = Store(self.data)
        try:
            store.upsert_target(TARGET, now=T0, name="文档整理", cwd="X:/Sample", armed=True)
            store.upsert_target(TARGET2, now=T0, name="示例任务乙", cwd="X:/Other", armed=True)
            initial = snap(T0, five_used=100, ordinary=False, reached="rate_limit_reached")
            store.apply_detection(initial, detect(None, initial), now=T0)
            ready = snap(T0 + H + 1, five_used=0, five_reset=T0 + 2 * H)
            applied = store.apply_detection(
                ready, detect(store.get_baseline(), ready), now=T0 + H + 1
            )
            self.assertEqual(len(applied.delivery_ids), 2)
            store.set_health(status="running", heartbeat_at=T0 + H + 2)
            state = build_state(store, T0 + H + 2)
        finally:
            store.close()
        self.assertEqual(state["snapshot"]["windows"]["five_hour"]["resets_at"], T0 + 2 * H)
        self.assertEqual(state["snapshot"]["windows"]["weekly"]["resets_at"], T0 + 7 * 86400)
        self.assertEqual(state["snapshot"]["windows"]["five_hour"]["used_percent"], 0)
        self.assertEqual(state["watcher"]["effective_status"], "running")
        self.assertEqual(state["watcher"]["label"], "后台监视中")
        self.assertEqual([t["name"] for t in state["targets"]], ["文档整理", "示例任务乙"])
        self.assertTrue(all(t["state_code"] == "pending_add" for t in state["targets"]))
        self.assertEqual(len(state["events"]), 1)
        event = state["events"][0]
        self.assertEqual(event["kind_label"], "5 小时")
        self.assertEqual(event["scheduled_at"], T0 + H)
        self.assertEqual(event["confirmed_at"], T0 + H + 1)
        self.assertEqual(event["used_before"], 100)
        self.assertEqual(event["used_after"], 0)
        self.assertEqual(len(event["deliveries"]), 2)
        self.assertEqual({d["target_name"] for d in event["deliveries"]}, {"文档整理", "示例任务乙"})


if __name__ == "__main__":
    unittest.main()
