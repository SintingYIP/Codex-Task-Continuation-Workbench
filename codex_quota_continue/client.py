"""Small JSONL client for the Codex CLI's app-server protocol."""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any


_MISSING = object()


class CodexClientError(RuntimeError):
    pass


class CodexNotFoundError(CodexClientError):
    """The installed Codex CLI executable could not be located yet."""


class RpcTransportError(CodexClientError):
    """The request may or may not have reached its target."""


class RpcError(CodexClientError):
    """A JSON-RPC error response: the server rejected this request."""

    def __init__(self, code: Any, message: str):
        self.code = code
        self.rpc_message = message
        super().__init__(f"Codex RPC {code}: {message}")


def redact_text(value: str, limit: int = 500) -> str:
    value = re.sub(r"(?i)(bearer\s+|sk-)[A-Za-z0-9._~+/=-]+", r"\1<redacted>", value)
    value = re.sub(r"[\r\n\t]+", " ", value)
    return value[:limit]


def resolve_codex_executable(explicit: str | None = None) -> str:
    candidates: list[str | None] = [
        explicit,
        os.environ.get("CODEX_QUOTA_CODEX"),
        shutil.which("codex"),
    ]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(str(Path(local) / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe"))
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).resolve())
    raise CodexNotFoundError("找不到 codex CLI；请设置 CODEX_QUOTA_CODEX 或使用 --codex 指定")


class CodexRpcClient:
    """One child process and one synchronous JSON-RPC session.

    ``proxy=True`` connects to Codex's shared local daemon instead of creating
    a private app-server.  The proxy is used for queued messages so it shares
    thread ownership with other normal Codex clients.
    """

    def __init__(
        self,
        executable: str,
        *,
        proxy: bool = False,
        cwd: str | None = None,
        client_name: str = "codex-quota-continue",
        client_version: str = "0.1.0",
        default_timeout: float = 20.0,
    ) -> None:
        self.executable = executable
        self.proxy = proxy
        self.cwd = cwd or str(Path.home())
        self.client_name = client_name
        self.client_version = client_version
        self.default_timeout = default_timeout
        self._request_lock = threading.Lock()
        self._next_id = 0
        self._proc: subprocess.Popen[str] | None = None
        self._messages: queue.Queue[dict[str, Any] | BaseException | None] = queue.Queue()
        self._stderr: deque[str] = deque(maxlen=40)
        self._threads: list[threading.Thread] = []
        self.wakeup = threading.Event()
        self.last_notification: str | None = None

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> "CodexRpcClient":
        if self.alive:
            return self
        if self.proxy:
            args = [self.executable, "app-server", "proxy"]
        else:
            args = [self.executable, "app-server", "--listen", "stdio://"]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        self._messages = queue.Queue()
        self._stderr.clear()
        try:
            self._proc = subprocess.Popen(
                args,
                cwd=self.cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=flags,
            )
        except OSError as exc:
            raise RpcTransportError(f"无法启动 Codex: {type(exc).__name__}: {redact_text(str(exc), 180)}") from exc
        self._threads = [
            threading.Thread(target=self._pump_stdout, name="codex-rpc-stdout", daemon=True),
            threading.Thread(target=self._pump_stderr, name="codex-rpc-stderr", daemon=True),
        ]
        for thread in self._threads:
            thread.start()
        self._next_id = 0
        try:
            self.request(
                "initialize",
                {
                    "clientInfo": {
                        "name": self.client_name,
                        "title": "Codex Task Continuation Workbench",
                        "version": self.client_version,
                    },
                    "capabilities": {"experimentalApi": True},
                },
                timeout=25,
            )
            self.notify("initialized", {})
        except Exception:
            self.close()
            raise
        return self

    def _pump_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            self._messages.put(None)
            return
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    self._stderr.append("unexpected stdout: " + redact_text(line, 160))
                    continue
                if isinstance(message, dict):
                    self._messages.put(message)
            self._messages.put(None)
        except Exception as exc:  # a broken pipe while the child exits
            self._messages.put(RpcTransportError(f"Codex 输出读取失败: {type(exc).__name__}"))

    def _pump_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                line = line.strip()
                if line:
                    self._stderr.append(redact_text(line, 300))
        except Exception:
            pass

    def _diagnostic_tail(self) -> str:
        if not self._stderr:
            return ""
        tail = " | ".join(list(self._stderr)[-2:])
        return ": " + redact_text(tail, 260)

    def _write(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise RpcTransportError("Codex 连接已退出" + self._diagnostic_tail())
        try:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
            proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise RpcTransportError(
                f"无法写入 Codex: {type(exc).__name__}" + self._diagnostic_tail()
            ) from exc

    def notify(self, method: str, params: Any = _MISSING) -> None:
        payload: dict[str, Any] = {"method": method}
        if params is not _MISSING:
            payload["params"] = params
        self._write(payload)

    def request(self, method: str, params: Any = _MISSING, *, timeout: float | None = None) -> Any:
        with self._request_lock:
            if not self.alive:
                raise RpcTransportError("Codex 连接未运行" + self._diagnostic_tail())
            self._next_id += 1
            request_id = self._next_id
            payload: dict[str, Any] = {"id": request_id, "method": method}
            if params is not _MISSING:
                payload["params"] = params
            self._write(payload)
            deadline = time.monotonic() + (timeout or self.default_timeout)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.close()
                    raise RpcTransportError(f"Codex RPC 超时: {method}")
                try:
                    message = self._messages.get(timeout=remaining)
                except queue.Empty:
                    self.close()
                    raise RpcTransportError(f"Codex RPC 超时: {method}")
                if message is None:
                    raise RpcTransportError("Codex 连接已关闭" + self._diagnostic_tail())
                if isinstance(message, BaseException):
                    raise message
                if message.get("id") == request_id and (
                    "result" in message or "error" in message
                ):
                    if "error" in message:
                        error = message.get("error")
                        if isinstance(error, dict):
                            raise RpcError(
                                error.get("code", "unknown"),
                                redact_text(str(error.get("message", "未知错误")), 300),
                            )
                        raise RpcError("unknown", redact_text(str(error), 300))
                    return message.get("result")
                if "method" in message:
                    name = str(message.get("method"))
                    self.last_notification = name
                    if name in ("account/rateLimits/updated",):
                        self.wakeup.set()
                # Server requests (for example approvals) are deliberately not
                # acted upon.  Sending a message never grants approval.

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    pass
        for thread in self._threads:
            thread.join(timeout=0.5)
        self._threads = []

    def __enter__(self) -> "CodexRpcClient":
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.close()


def start_shared_daemon(executable: str, *, timeout: float = 25.0) -> None:
    """Ensure Codex's own shared app-server daemon is available for queue RPC."""

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        result = subprocess.run(
            [executable, "app-server", "daemon", "start"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=flags,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RpcTransportError(f"无法启动 Codex 共享守护进程: {type(exc).__name__}") from exc
    if result.returncode != 0:
        detail = redact_text((result.stderr or result.stdout or "").strip(), 300)
        raise RpcTransportError(f"Codex 共享守护进程启动失败（退出码 {result.returncode}）: {detail}")
