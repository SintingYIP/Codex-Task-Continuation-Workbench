from __future__ import annotations

import json
import http.client
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

from codex_quota_continue import launcher, paths
from codex_quota_continue.client import CodexNotFoundError
from codex_quota_continue.store import Store
from codex_quota_continue.watcher import Watcher
from codex_quota_continue.webui import DashboardServer


class FrozenPathTests(unittest.TestCase):
    def test_source_assets_are_found_without_the_original_docs(self):
        web = paths.web_assets_dir()
        self.assertTrue((web / "index.html").is_file())
        self.assertFalse((web.parent.parent / "docs").exists())

    def test_frozen_data_is_kept_outside_the_installation_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(paths, "is_frozen", return_value=True), patch.dict(
                os.environ, {"LOCALAPPDATA": temp}, clear=False
            ):
                result = paths.default_data_dir()
            self.assertEqual(result, Path(temp) / "CodexQuotaContinue" / "data")
            self.assertNotIn(str(result), str(Path(temp) / "Programs"))

    def test_frozen_assets_use_the_bundle_directory(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(
            paths, "is_frozen", return_value=True
        ), patch("sys._MEIPASS", temp, create=True):
            self.assertEqual(
                paths.web_assets_dir(),
                Path(temp) / "codex_quota_continue" / "web",
            )

    def test_explicit_data_directory_wins_over_environment(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            with patch.dict(os.environ, {"CODEX_QUOTA_CONTINUE_DATA": first}, clear=False):
                self.assertEqual(paths.configured_data_dir(second), Path(second))
                self.assertEqual(paths.configured_data_dir(), Path(first))


class BrandingTests(unittest.TestCase):
    def test_workbench_and_login_show_chinese_name_author_and_notice(self):
        web = paths.web_assets_dir()
        index = (web / "index.html").read_text(encoding="utf-8")
        login = (web / "login.html").read_text(encoding="utf-8")
        for page in (index, login):
            self.assertIn("任务续跑工作台", page)
            self.assertNotIn("额度续跑工作台", page)
            self.assertIn("SintingYip", page)
            self.assertIn("MIT", page)
            self.assertNotIn("禁止售卖", page)
        self.assertIn('class="maker-badge"', index)
        self.assertIn('class="hero-side"', index)

    def test_capability_limits_are_visible_in_ui_installer_and_docs(self):
        root = Path(__file__).resolve().parents[2]
        index = (paths.web_assets_dir() / "index.html").read_text(encoding="utf-8")
        notice = (root / "assets" / "notice.txt").read_text(encoding="utf-8")
        usage = (root / "assets" / "usage.txt").read_text(encoding="utf-8")
        manual = (root / "docs" / "使用说明书.md").read_text(encoding="utf-8")
        promo = (root / "docs" / "宣传文案_中英双语.md").read_text(encoding="utf-8")
        chinese_limits = [
            "不会新建任务或对话",
            "不会在 Codex 提问时替你选择选项",
            "不会替你点击 Plan 的「是，执行计划」",
        ]
        english_limits = [
            "will not create a new task or conversation",
            "will not choose an option for you when Codex asks a question",
            'will not click "Yes, execute the plan" for you',
        ]
        for marker in chinese_limits:
            self.assertIn(marker, index)
            self.assertIn(marker, notice)
            self.assertIn(marker, manual)
        for marker in english_limits:
            self.assertIn(marker, manual)
        self.assertIn("只续跑已有任务", index)
        self.assertIn("不代表任务已经完成或已获得审批", index)
        self.assertIn("只适合给已有任务发「继续」", usage)
        self.assertIn("不代表任务已经完成或已获得审批", usage)
        self.assertIn("Plan", promo)
        self.assertIn("does not create new tasks", promo)

    def test_missing_codex_has_a_specific_workbench_state(self):
        web = paths.web_assets_dir()
        index = (web / "index.html").read_text(encoding="utf-8")
        script = (web / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="codex-availability"', index)
        self.assertIn("CodexNotFoundError", script)
        self.assertIn("尚未检测到 Codex", script)

    def test_occupied_port_falls_back_to_a_distinct_loopback_port(self):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        occupied = int(blocker.getsockname()[1])
        try:
            with tempfile.TemporaryDirectory() as temp:
                dashboard = DashboardServer(Path(temp), "fake-codex.exe", port=occupied)
                url = dashboard.start()
                try:
                    self.assertNotEqual(int(urlparse(url).port), occupied)
                finally:
                    dashboard.close()
        finally:
            blocker.close()


class LauncherTests(unittest.TestCase):
    def test_running_url_requires_this_workbench_not_just_a_json_file(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            dashboard = DashboardServer(data, "fake-codex.exe", port=0)
            url = dashboard.start()
            try:
                self.assertEqual(launcher.running_url(data), url)
            finally:
                dashboard.close()
            self.assertIsNone(launcher.running_url(data))

    def test_open_uses_existing_workbench_without_starting_another_process(self):
        calls = []
        code = launcher.open_workbench(
            Path("unused"),
            probe=lambda _data: "http://127.0.0.1:17890/",
            spawn=lambda _data: calls.append("spawn"),
            opener=lambda url: calls.append(url) or True,
        )
        self.assertEqual(code, 0)
        self.assertEqual(calls, ["http://127.0.0.1:17890/"])

    def test_open_starts_background_then_opens_the_actual_url(self):
        events = []
        probes = iter([None, "http://127.0.0.1:17901/"])
        ticks = iter(float(value) for value in range(100))
        code = launcher.open_workbench(
            Path("unused"),
            probe=lambda _data: next(probes),
            spawn=lambda _data: events.append("spawn"),
            opener=lambda url: events.append(url) or True,
            sleep=lambda _seconds: None,
            monotonic=lambda: next(ticks),
            startup_timeout=3,
        )
        self.assertEqual(code, 0)
        self.assertEqual(events, ["spawn", "http://127.0.0.1:17901/"])

    def test_open_reports_a_startup_failure_without_opening_a_browser(self):
        errors = []
        opened = []
        ticks = iter(float(value) for value in range(100))
        code = launcher.open_workbench(
            Path("unused"),
            probe=lambda _data: None,
            spawn=lambda _data: None,
            opener=lambda url: opened.append(url) or True,
            error=lambda title, message: errors.append((title, message)),
            sleep=lambda _seconds: None,
            monotonic=lambda: next(ticks),
            startup_timeout=0.1,
        )
        self.assertEqual(code, 1)
        self.assertEqual(opened, [])
        self.assertEqual(len(errors), 1)
        self.assertIn("工作台未能启动", errors[0][1])
        self.assertNotIn("Codex", errors[0][1])
        self.assertEqual(errors[0][0], paths.APP_NAME)

    def test_open_handles_spawn_error_without_leaking_exception(self):
        errors = []

        def fail(_data):
            raise OSError("not allowed")

        code = launcher.open_workbench(
            Path("unused"),
            probe=lambda _data: None,
            spawn=fail,
            error=lambda title, message: errors.append(message),
        )
        self.assertEqual(code, 1)
        self.assertIn("not allowed", errors[0])

    def test_background_command_uses_frozen_executable_not_python(self):
        with patch.object(launcher, "is_frozen", return_value=True), patch.object(
            launcher.sys, "executable", r"C:\Apps\CodexQuotaContinue\CodexQuotaContinue.exe"
        ):
            command = launcher._entry_command(["--background"])
        self.assertEqual(
            command,
            [r"C:\Apps\CodexQuotaContinue\CodexQuotaContinue.exe", "--background"],
        )

    def test_supervisor_retries_an_abnormal_exit_with_backoff(self):
        class Child:
            pid = 4242
            restart = True

            def poll(self):
                return 7

        class StopAfterBackoff:
            def __init__(self):
                self.stopped = False

            def __call__(self):
                self.stopped = True

        state = StopAfterBackoff()
        spawned = []
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            code = launcher.run_supervisor(
                data,
                spawn=lambda _data: spawned.append(Child()) or spawned[-1],
                sleep=lambda _seconds: state(),
                stop_requested=lambda: state.stopped,
            )
            self.assertEqual(code, 0)
            self.assertEqual(len(spawned), 1)
            self.assertFalse((data / "supervisor.json").exists())
            self.assertFalse((data / "supervisor.stop").exists())
            self.assertTrue((data / "launcher.log").is_file())

    def test_shutdown_without_recorded_processes_is_a_no_op(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            self.assertTrue(launcher.shutdown_background(data))
            self.assertFalse((data / "supervisor.stop").exists())

    def test_shutdown_writes_stop_request_and_honours_dead_processes(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            (data / "supervisor.json").write_text(
                json.dumps({"supervisor_pid": 100, "worker_pid": 101}), encoding="utf-8"
            )
            self.assertTrue(
                launcher.shutdown_background(
                    data,
                    alive=lambda _pid: False,
                    sleep=lambda _seconds: None,
                    monotonic=iter([0.0, 30.0, 31.0, 32.0]).__next__,
                )
            )
            self.assertTrue((data / "supervisor.stop").exists())


class MissingCodexTests(unittest.TestCase):
    @staticmethod
    def missing() -> str:
        raise CodexNotFoundError("找不到 codex CLI")

    def test_watcher_stays_degraded_instead_of_exiting_without_codex(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Store(Path(temp))
            try:
                watcher = Watcher(store, rpc_factory=self.missing)
                delay = watcher.run_once()
                health = store.get_health()
                self.assertGreaterEqual(delay, 1)
                self.assertEqual(health["status"], "degraded")
                self.assertEqual(health["last_error_code"], "CodexNotFoundError")
            finally:
                store.close()

    def test_workbench_starts_and_add_target_reports_codex_not_ready(self):
        with tempfile.TemporaryDirectory() as temp:
            dashboard = DashboardServer(Path(temp), self.missing, port=0)
            url = dashboard.start()
            port = int(urlparse(url).port)
            try:
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                body = json.dumps({"thread": "42627973-76fd-4d81-ace4-1c41440e73d6", "name": ""})
                connection.request(
                    "POST",
                    "/api/targets",
                    body=body.encode("utf-8"),
                    headers={"X-CQC-Token": dashboard.token, "Content-Type": "application/json"},
                )
                response = connection.getresponse()
                payload = response.read().decode("utf-8")
                connection.close()
                self.assertEqual(response.status, 503)
                self.assertIn("Codex 尚未就绪", payload)
            finally:
                dashboard.close()


if __name__ == "__main__":
    unittest.main()
