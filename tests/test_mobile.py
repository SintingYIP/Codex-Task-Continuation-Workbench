from __future__ import annotations

import http.client
import json
import re
import tempfile
import unittest
from pathlib import Path

from codex_quota_continue.mobile_auth import (
    generate_mobile_password,
    hash_password,
    verify_password,
)
from codex_quota_continue.store import Store
from codex_quota_continue.webui import (
    LOGIN_FAILURE_WINDOW_SECONDS,
    MOBILE_SESSION_SECONDS,
    DashboardServer,
)
from tests.test_quota_detector import T0


PASSWORD = "Q7mK-9xFP-2vRt-Ab3d"


class PasswordHashTests(unittest.TestCase):
    def test_generated_password_is_strong_and_round_trips(self):
        first = generate_mobile_password()
        second = generate_mobile_password()
        self.assertNotEqual(first, second)
        self.assertRegex(first, r"^[A-Za-z2-9]{4}(?:-[A-Za-z2-9]{4}){3}$")
        encoded = hash_password(first)
        self.assertTrue(encoded.startswith("scrypt$"))
        self.assertNotIn(first, encoded)
        self.assertTrue(verify_password(first, encoded))
        self.assertFalse(verify_password(first + "x", encoded))
        self.assertNotEqual(hash_password(first), encoded)

    def test_malformed_stored_hash_never_authenticates(self):
        self.assertFalse(verify_password("anything", ""))
        self.assertFalse(verify_password("anything", "scrypt$bad$data"))
        self.assertFalse(verify_password("anything", "plain-text-password"))


class MobileDashboardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name)
        store = Store(self.data)
        try:
            store.set_setting("mobile_password_hash", hash_password(PASSWORD))
            store.upsert_target(
                "42627973-76fd-4d81-ace4-1c41440e73d6",
                now=T0,
                name="私有项目任务名",
                cwd="D:/private-workdir",
                armed=True,
            )
        finally:
            store.close()
        self.now = T0
        self.dashboard = DashboardServer(
            self.data,
            "fake-codex.exe",
            host="127.0.0.1",
            port=0,
            clock=lambda: self.now,
            auth_mode="password",
            password_hash=hash_password(PASSWORD),
            announce_name="mobile-dashboard.json",
        )
        self.dashboard.start()
        self.port = self.dashboard.httpd.server_address[1]
        self.cookie = ""
        self.csrf = ""

    def tearDown(self):
        self.dashboard.close()
        self.temp.cleanup()

    def request(self, method, path, body=None, *, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=12)
        all_headers = dict(headers or {})
        raw = None
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            all_headers["Content-Type"] = "application/json"
        connection.request(method, path, body=raw, headers=all_headers)
        response = connection.getresponse()
        content = response.read()
        response_headers = dict(response.getheaders())
        connection.close()
        return response.status, content, response_headers

    def login(self, password=PASSWORD):
        return self.request("POST", "/api/mobile/login", {"password": password})

    def authenticated(self):
        return {"Cookie": self.cookie, "X-CQC-Token": self.csrf}

    def establish_session(self):
        status, _, headers = self.login()
        self.assertEqual(status, 200)
        cookie = headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn("Secure", cookie)  # LAN HTTP must be able to set it
        self.cookie = cookie.split(";", 1)[0]
        status, body, _ = self.request("GET", "/", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.csrf = re.search(r'name="cqc-token" content="([^"]+)"', html).group(1)
        self.assertIn('name="cqc-mobile" content="true"', html)

    def test_unauthenticated_visitor_only_gets_login_page_and_no_data(self):
        status, body, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertIn("手机访问密码", html)
        self.assertNotIn("私有项目任务名", html)
        self.assertNotIn("42627973-76fd-4d81-ace4-1c41440e73d6", html)
        self.assertNotIn("cqc-token", html)
        for method, path, body_data in (
            ("GET", "/api/state", None),
            ("POST", "/api/pause", {"paused": True}),
            ("DELETE", "/api/targets/42627973-76fd-4d81-ace4-1c41440e73d6", None),
        ):
            status, payload, _ = self.request(method, path, body_data)
            self.assertEqual(status, 401, (method, path, payload))
        store = Store(self.data)
        try:
            self.assertFalse(store.paused())
            self.assertEqual(len(store.list_targets()), 1)
        finally:
            store.close()

    def test_wrong_passwords_are_rate_limited_then_correct_login_works(self):
        for _ in range(5):
            status, body, _ = self.login("definitely-wrong")
            self.assertEqual(status, 401)
            self.assertIn("不正确", json.loads(body)["error"])
        status, body, headers = self.login()
        self.assertEqual(status, 429)
        self.assertIn("Retry-After", headers)
        self.assertGreater(int(headers["Retry-After"]), 0)
        self.now += LOGIN_FAILURE_WINDOW_SECONDS + 1
        status, _, _ = self.login()
        self.assertEqual(status, 200)

    def test_authenticated_cookie_and_csrf_allow_read_and_pause_only_with_both(self):
        self.establish_session()
        status, body, _ = self.request("GET", "/api/state", headers={"Cookie": self.cookie})
        self.assertEqual(status, 403)
        status, body, _ = self.request(
            "POST", "/api/pause", {"paused": True}, headers={"Cookie": self.cookie}
        )
        self.assertEqual(status, 403)
        status, body, _ = self.request("GET", "/api/state", headers=self.authenticated())
        self.assertEqual(status, 200)
        state = json.loads(body)
        self.assertEqual(state["targets"][0]["name"], "私有项目任务名")
        self.assertEqual(state["targets"][0]["thread_id"], "42627973-76fd-4d81-ace4-1c41440e73d6")
        status, _, _ = self.request("POST", "/api/pause", {"paused": True}, headers=self.authenticated())
        self.assertEqual(status, 200)
        store = Store(self.data)
        try:
            self.assertTrue(store.paused())
        finally:
            store.close()

    def test_logout_and_absolute_expiry_invalidate_session(self):
        self.establish_session()
        status, _, headers = self.request("POST", "/api/mobile/logout", {}, headers=self.authenticated())
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", headers["Set-Cookie"])
        status, _, _ = self.request("GET", "/api/state", headers=self.authenticated())
        self.assertEqual(status, 401)
        status, body, _ = self.request("GET", "/", headers={"Cookie": self.cookie})
        self.assertIn("手机访问密码", body.decode("utf-8"))

        self.establish_session()
        self.now += MOBILE_SESSION_SECONDS + 1
        status, _, _ = self.request("GET", "/api/state", headers=self.authenticated())
        self.assertEqual(status, 401)

    def test_mobile_session_csrf_is_not_the_loopback_control_token(self):
        self.establish_session()
        self.assertGreaterEqual(len(self.csrf), 24)
        self.assertNotEqual(self.csrf, self.dashboard.token)


if __name__ == "__main__":
    unittest.main()
