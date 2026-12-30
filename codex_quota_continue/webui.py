"""Loopback-only workbench for monitoring and controlling the watcher."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse

from .client import CodexClientError, CodexRpcClient, RpcError
from . import __version__
from .detector import baseline_windows
from .mobile_auth import verify_password
from .paths import web_assets_dir
from .quota import FIVE_HOUR, KIND_LABELS, WEEKLY
from .store import ACTIVE_DELIVERY_STATES, Store


log = logging.getLogger(__name__)
WEB_DIR = web_assets_dir()

ASSET_TYPES = {
    "styles.css": "text/css; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "login.css": "text/css; charset=utf-8",
    "login.js": "text/javascript; charset=utf-8",
}

MOBILE_COOKIE = "cqc_mobile"
MOBILE_SESSION_SECONDS = 12 * 60 * 60
LOGIN_FAILURE_WINDOW_SECONDS = 10 * 60
LOGIN_MAX_FAILURES = 5

STATE_LABELS = {
    "pending_add": "准备发送「继续」",
    "retry_wait": "等待重试发送",
    "adding_unknown": "正在确认发送结果",
    "queued": "已入队 · 等待 Codex 处理",
    "delivered": "已发送「继续」",
    "needs_review": "需要你核对",
    "failed_permanent": "发送失败",
    "cancelled": "已取消",
}

CATEGORY_LABELS = {
    "scheduled_reset": "计划重置，额度恢复",
    "observed_rollover": "窗口轮换，此前未耗尽",
    "early_reset": "早于计划时间恢复，不自动发送",
    "ambiguous_recovery": "恢复含义不明确，不自动发送",
}

OUTCOME_LABELS = {
    "recorded_only": "仅记录",
    "credit_pending": "等待整体额度可用",
    "suppressed_paused": "已暂停，未发送",
    "suppressed_no_target": "名单为空，未发送",
    "suppressed_outstanding": "前一条未完成，未叠加发送",
    "delivery_created": "已进入投递",
}


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message
        super().__init__(message)


def normalize_thread_reference(raw: str) -> str:
    value = raw.strip()
    if not value:
        raise ApiError(400, "请填写 Codex 对话 UUID 或 codex://threads/… 链接")
    if len(value) > 300:
        raise ApiError(400, "UUID 或链接过长")
    if value.lower().startswith("codex://threads/"):
        value = unquote(value[len("codex://threads/") :]).split("?", 1)[0].split("#", 1)[0].strip("/")
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError):
        raise ApiError(400, "格式不是有效的 UUID；应类似 codex://threads/00000000-0000-0000-0000-000000000000")
    return str(parsed)


def validate_local_thread(
    executable: str, thread_id: str, proposed_name: str = ""
) -> dict[str, Any]:
    """Read a thread's metadata through a private Codex app-server.

    This does not resume, fork, or send to the thread.
    """

    client = CodexRpcClient(executable, default_timeout=18)
    try:
        client.start()
        result = client.request(
            "thread/read",
            {"threadId": thread_id, "includeTurns": False},
            timeout=18,
        )
    except RpcError as exc:
        text = str(exc).lower()
        if "not found" in text or "no such thread" in text or "unknown thread" in text:
            raise ApiError(404, "本机 Codex 对话中找不到这个 UUID")
        raise ApiError(502, f"Codex 暂时无法核对该对话（{exc.rpc_message[:120]}）")
    except CodexClientError as exc:
        raise ApiError(503, f"无法启动 Codex 来核对这个对话：{str(exc)[:160]}")
    finally:
        client.close()
    thread = result.get("thread") if isinstance(result, dict) else None
    if not isinstance(thread, dict) or str(thread.get("id", "")).lower() != thread_id.lower():
        raise ApiError(404, "本机 Codex 对话中找不到这个 UUID")
    if thread.get("ephemeral") is True:
        raise ApiError(400, "临时会话不会保存到本地，不能作为自动续跑目标")
    server_name = thread.get("name") if isinstance(thread.get("name"), str) else ""
    name = proposed_name.strip() or server_name.strip() or "未命名任务"
    name = re.sub(r"[\x00-\x1f\x7f]", " ", name).strip()[:120]
    return {
        "thread_id": thread_id,
        "name": name,
        "server_name": server_name.strip() or None,
        "cwd": thread.get("cwd") if isinstance(thread.get("cwd"), str) else None,
    }


def _latest_delivery(deliveries: list[dict[str, Any]], target_id: str) -> dict[str, Any] | None:
    for delivery in deliveries:
        if delivery.get("target_thread_id") == target_id and delivery.get("state") != "cancelled":
            return delivery
    return None


def _target_state(latest: dict[str, Any] | None) -> tuple[str, str]:
    if latest is None:
        return "waiting", "等待重置"
    state = str(latest.get("state") or "")
    label = STATE_LABELS.get(state, state or "等待重置")
    if state in ("pending_add", "retry_wait"):
        label = "等待目标空闲" if latest.get("last_error_code") == "target_queue_busy" else "准备发送「继续」"
    if state == "queued":
        label = "已入队 · 等待处理"
    if state == "adding_unknown":
        label = "正在确认是否入队"
    return state or "waiting", label


def build_state(store: Store, now: int) -> dict[str, Any]:
    health = store.get_health()
    heartbeat = int(health.get("heartbeat_at") or store.get_setting("heartbeat_at", "0") or 0)
    poll = store.poll_seconds()
    fresh_after = max(35, poll * 2 + 20)
    age = now - heartbeat if heartbeat else 10**9
    raw_status = str(health.get("status") or "starting")
    if age > fresh_after:
        effective = "stopped"
        label = "后台心跳已过期"
    elif raw_status == "degraded":
        effective = "degraded"
        label = "监视中 · 读取异常，正在重试"
    elif raw_status == "starting":
        effective = "starting"
        label = "后台正在启动"
    else:
        effective = "running"
        label = "后台监视中"

    snapshot = store.last_snapshot()
    if isinstance(snapshot, dict):
        windows = snapshot.get("windows")
        if isinstance(windows, dict):
            for value in windows.values():
                if isinstance(value, dict) and "used_percent" in value:
                    value["exhausted"] = int(value["used_percent"]) >= 100
                    value["kind_label"] = KIND_LABELS.get(value.get("kind"), value.get("kind"))

    paused = store.paused()
    armed_targets = store.list_targets()
    all_deliveries = store.list_deliveries(limit=300)
    targets: list[dict[str, Any]] = []
    for target in armed_targets:
        latest = _latest_delivery(all_deliveries, target["thread_id"])
        target_code, target_label = _target_state(latest)
        public_delivery = None
        if latest is not None:
            public_delivery = {
                "id": latest["id"],
                "state": latest["state"],
                "state_label": STATE_LABELS.get(latest["state"], latest["state"]),
                "updated_at": latest.get("updated_at"),
                "verified_at": latest.get("verified_at"),
                "last_error": latest.get("last_error"),
                "last_error_code": latest.get("last_error_code"),
            }
        targets.append(
            {
                "thread_id": target["thread_id"],
                "name": target.get("name") or "未命名任务",
                "cwd": target.get("cwd"),
                "last_error": target.get("last_error"),
                "last_validated_at": target.get("last_validated_at"),
                "state_code": target_code,
                "state_label": target_label,
                "latest_delivery": public_delivery,
            }
        )

    events: list[dict[str, Any]] = []
    for raw in store.list_events(limit=30):
        category = raw["category"]
        outcome = raw["outcome"]
        if category in ("early_reset", "ambiguous_recovery"):
            outcome_label = "仅记录，不自动发送"
        elif category == "observed_rollover":
            outcome_label = "仅记录，不触发"
        else:
            outcome_label = OUTCOME_LABELS.get(outcome, outcome)
        linked = []
        for delivery in store.event_deliveries(raw["id"]):
            target = store.get_target(delivery["target_thread_id"])
            linked.append(
                {
                    "id": delivery["id"],
                    "target_thread_id": delivery["target_thread_id"],
                    "target_name": (target or {}).get("name") or delivery["target_thread_id"],
                    "state": delivery["state"],
                    "state_label": STATE_LABELS.get(delivery["state"], delivery["state"]),
                }
            )
        events.append(
            {
                "id": raw["id"],
                "kind": raw["kind"],
                "kind_label": KIND_LABELS.get(raw["kind"], raw["kind"]),
                "category": category,
                "category_label": CATEGORY_LABELS.get(category, category),
                "scheduled_at": raw["scheduled_at"],
                "confirmed_at": raw["confirmed_at"],
                "used_before": raw["used_before"],
                "used_after": raw["used_after"],
                "trigger_candidate": bool(raw["trigger_candidate"]),
                "outcome": outcome,
                "outcome_label": outcome_label,
                "deliveries": linked,
            }
        )

    return {
        "version": __version__,
        "now": now,
        "paused": paused,
        "watcher": {
            "effective_status": effective,
            "label": label,
            "heartbeat_at": heartbeat or None,
            "last_success_at": health.get("last_success_at"),
            "last_error": health.get("last_error"),
            "last_error_code": health.get("last_error_code"),
            "next_poll_at": health.get("next_poll_at"),
            "pid": health.get("pid"),
            "poll_seconds": poll,
        },
        "snapshot": snapshot,
        "targets": targets,
        "events": events,
        "mobile": {
            "enabled": store.get_setting("mobile_enabled", "0") == "1",
            "url": store.get_setting("mobile_url"),
            "password_set": bool(store.get_setting("mobile_password_hash")),
            "bind_host": store.get_setting("mobile_bind_host"),
            "runtime_status": (store.get_json("mobile_runtime") or {}).get("status"),
            "runtime_error": (store.get_json("mobile_runtime") or {}).get("last_error"),
            "next_retry_at": (store.get_json("mobile_runtime") or {}).get("next_retry_at"),
        },
    }


class _DashboardHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets two servers bind the same loopback port,
    # so a second instance could silently shadow or be shadowed by the first.
    allow_reuse_address = os.name != "nt"
    owner: "DashboardServer"


class _Handler(BaseHTTPRequestHandler):
    server: _DashboardHttpServer
    server_version = "CodexTaskContinue"
    sys_version = ""

    def log_message(self, fmt: str, *args: Any) -> None:
        log.debug("dashboard http: " + fmt, *args)

    def _send(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
        )
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: Any, extra: dict[str, str] | None = None) -> None:
        self._send(
            status,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
            extra,
        )

    def _error(self, status: int, message: str, extra: dict[str, str] | None = None) -> None:
        self._json(status, {"ok": False, "error": message}, extra)

    def _cookie_token(self) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        parsed = SimpleCookie()
        try:
            parsed.load(raw)
        except Exception:
            return None
        morsel = parsed.get(MOBILE_COOKIE)
        return morsel.value if morsel is not None and morsel.value else None

    def _current_session(self) -> dict[str, Any] | None:
        if self.server.owner.auth_mode != "password":
            return None
        raw = self._cookie_token()
        return self.server.owner.get_session(raw) if raw else None

    def _authorized(self) -> bool:
        provided = self.headers.get("X-CQC-Token", "")
        owner = self.server.owner
        if owner.auth_mode == "token":
            return secrets.compare_digest(provided, owner.token)
        session = self._current_session()
        if session is None:
            return False
        expected = str(session.get("csrf", ""))
        return bool(expected) and secrets.compare_digest(provided, expected)

    def _api_guard(self) -> bool:
        if not self._authorized():
            if self.server.owner.auth_mode == "password" and self._current_session() is None:
                self._error(401, "手机访问尚未登录或会话已过期，请重新输入访问密码")
            else:
                self._error(403, "页面令牌无效，请刷新页面")
            return False
        return True

    def _read_json(self) -> dict[str, Any]:
        content_type = self.headers.get("Content-Type", "")
        if not content_type.lower().startswith("application/json"):
            raise ApiError(415, "请求必须使用 application/json")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ApiError(400, "Content-Length 无效")
        if length < 0 or length > 32768:
            raise ApiError(413, "请求内容过大")
        try:
            value = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "请求 JSON 无效")
        if not isinstance(value, dict):
            raise ApiError(400, "请求 JSON 必须是对象")
        return value

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/":
            owner = self.server.owner
            if owner.auth_mode == "password":
                session = self._current_session()
                if session is None:
                    login_html = owner.login_html.replace("__CQC_VERSION__", __version__)
                    self._send(200, login_html.encode("utf-8"), "text/html; charset=utf-8")
                    return
                html = owner.index_html.replace("__CQC_TOKEN__", str(session["csrf"]))
            else:
                html = owner.index_html.replace("__CQC_TOKEN__", owner.token)
            html = html.replace("__CQC_MOBILE__", "true" if owner.auth_mode == "password" else "false")
            html = html.replace("__CQC_VERSION__", __version__)
            self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path.startswith("/assets/"):
            name = path[len("/assets/") :]
            if name in ASSET_TYPES:
                try:
                    body = (WEB_DIR / name).read_bytes()
                except OSError:
                    self._error(404, "资源不可用")
                    return
                self._send(200, body, ASSET_TYPES[name])
                return
        if path == "/favicon.ico":
            try:
                body = (WEB_DIR / "favicon.ico").read_bytes()
            except OSError:
                self._send(204, b"", "image/x-icon")
                return
            self._send(200, body, "image/x-icon")
            return
        if path == "/api/state":
            if not self._api_guard():
                return
            store = Store(self.server.owner.data_dir)
            try:
                self._json(200, build_state(store, int(self.server.owner.clock())))
            finally:
                store.close()
            return
        self._error(404, "未找到")

    def do_HEAD(self) -> None:
        self.do_GET()

    def _handle_mobile_login(self) -> None:
        owner = self.server.owner
        if owner.auth_mode != "password":
            self._error(404, "未找到")
            return
        now = int(owner.clock())
        ip = str(self.client_address[0])
        retry_after = owner.login_retry_after(ip, now)
        if retry_after > 0:
            self._error(
                429,
                f"密码尝试次数过多，请在 {max(1, (retry_after + 59) // 60)} 分钟后重试",
                {"Retry-After": str(retry_after)},
            )
            return
        try:
            body = self._read_json()
        except ApiError as exc:
            self._error(exc.status, exc.message)
            return
        password = body.get("password")
        if not isinstance(password, str) or not password or len(password) > 512:
            owner.record_login_failure(ip, now)
            self._error(401, "访问密码不正确")
            return
        current_hash = owner.current_password_hash()
        if not current_hash:
            self._error(503, "手机访问密码尚未设置，请在电脑上重新运行配置")
            return
        if not verify_password(password, current_hash):
            owner.record_login_failure(ip, now)
            self._error(401, "访问密码不正确")
            return
        owner.clear_login_failures(ip)
        raw_token, session = owner.create_session(now)
        cookie = (
            f"{MOBILE_COOKIE}={raw_token}; Path=/; HttpOnly; SameSite=Strict; "
            f"Max-Age={MOBILE_SESSION_SECONDS}"
        )
        self._json(
            200,
            {"ok": True, "expires_at": session["expires_at"]},
            {"Set-Cookie": cookie},
        )

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/mobile/login":
            self._handle_mobile_login()
            return
        if not path.startswith("/api/") or not self._api_guard():
            if not path.startswith("/api/"):
                self._error(404, "未找到")
            return
        try:
            body = self._read_json()
            now = int(self.server.owner.clock())
            if path == "/api/mobile/logout":
                raw = self._cookie_token()
                if raw:
                    self.server.owner.drop_session(raw)
                self._json(
                    200,
                    {"ok": True},
                    {"Set-Cookie": f"{MOBILE_COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"},
                )
                return
            store = Store(self.server.owner.data_dir)
            try:
                if path == "/api/pause":
                    paused = body.get("paused")
                    if not isinstance(paused, bool):
                        raise ApiError(400, "paused 必须是布尔值")
                    store.set_paused(paused)
                    self._json(200, {"ok": True, "paused": paused})
                    return
                if path == "/api/targets":
                    raw_thread = body.get("thread")
                    raw_name = body.get("name", "")
                    if not isinstance(raw_thread, str) or not isinstance(raw_name, str):
                        raise ApiError(400, "thread 和 name 必须是字符串")
                    if len(raw_name) > 120:
                        raise ApiError(400, "中文任务名不能超过 120 个字符")
                    thread_id = normalize_thread_reference(raw_thread)
                    existing = store.get_target(thread_id)
                    if existing and existing.get("armed"):
                        raise ApiError(409, "这个 UUID 已在自动续跑名单中，可以直接修改任务名")
                    try:
                        executable = self.server.owner.executable
                        if callable(executable):
                            executable = executable()
                    except CodexClientError as exc:
                        raise ApiError(
                            503,
                            f"Codex 尚未就绪：{str(exc)[:160]}。请先安装并登录 Codex，后台会自动重试。",
                        )
                    info = validate_local_thread(executable, thread_id, raw_name)
                    store.upsert_target(
                        thread_id,
                        now=now,
                        name=info["name"],
                        cwd=info["cwd"],
                        armed=True,
                    )
                    self._json(200, {"ok": True, "target": info})
                    return
                self._error(404, "未找到")
            finally:
                store.close()
        except ApiError as exc:
            self._error(exc.status, exc.message)
        except Exception:
            log.exception("dashboard POST failed")
            self._error(500, "工作台处理请求时发生内部错误，详情见 watcher.log")

    def do_PATCH(self) -> None:
        path = urlparse(self.path).path
        if not path.startswith("/api/") or not self._api_guard():
            if not path.startswith("/api/"):
                self._error(404, "未找到")
            return
        try:
            if not path.startswith("/api/targets/"):
                raise ApiError(404, "未找到")
            thread_id = normalize_thread_reference(unquote(path[len("/api/targets/") :]))
            body = self._read_json()
            raw_name = body.get("name")
            if not isinstance(raw_name, str):
                raise ApiError(400, "name 必须是字符串")
            name = re.sub(r"[\x00-\x1f\x7f]", " ", raw_name).strip()
            if not name:
                raise ApiError(400, "任务名不能为空")
            if len(name) > 120:
                raise ApiError(400, "任务名不能超过 120 个字符")
            store = Store(self.server.owner.data_dir)
            try:
                changed = store.rename_target(thread_id, name, int(self.server.owner.clock()))
            finally:
                store.close()
            if not changed:
                raise ApiError(404, "自动续跑名单中没有这个 UUID")
            self._json(200, {"ok": True})
        except ApiError as exc:
            self._error(exc.status, exc.message)
        except Exception:
            log.exception("dashboard PATCH failed")
            self._error(500, "修改任务名失败，详情见 watcher.log")

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        if not path.startswith("/api/") or not self._api_guard():
            if not path.startswith("/api/"):
                self._error(404, "未找到")
            return
        try:
            if not path.startswith("/api/targets/"):
                raise ApiError(404, "未找到")
            thread_id = normalize_thread_reference(unquote(path[len("/api/targets/") :]))
            store = Store(self.server.owner.data_dir)
            try:
                removed = store.remove_target(thread_id, int(self.server.owner.clock()))
            finally:
                store.close()
            if not removed:
                raise ApiError(404, "自动续跑名单中没有这个 UUID")
            self._json(200, {"ok": True})
        except ApiError as exc:
            self._error(exc.status, exc.message)
        except Exception:
            log.exception("dashboard DELETE failed")
            self._error(500, "移除目标失败，详情见 watcher.log")


class DashboardServer:
    def __init__(
        self,
        data_dir: str | Path,
        executable: str | Callable[[], str],
        *,
        host: str = "127.0.0.1",
        port: int = 17890,
        clock=time.time,
        auth_mode: str = "token",
        password_hash: str | None = None,
        announce_name: str = "dashboard.json",
        allow_port_fallback: bool = True,
    ):
        if auth_mode not in ("token", "password"):
            raise ValueError("未知的工作台认证方式")
        self.auth_mode = auth_mode
        if auth_mode == "token":
            if host not in ("127.0.0.1", "localhost", "::1"):
                raise ValueError("无需密码的本地工作台只允许监听回环地址")
            self.token = secrets.token_urlsafe(24)
        else:
            try:
                address = ipaddress.ip_address(host)
            except ValueError as exc:
                raise ValueError("手机工作台必须绑定明确的 IP 地址") from exc
            if address.is_unspecified or address.is_multicast:
                raise ValueError("手机工作台不能监听全部网卡或组播地址")
            if not password_hash:
                raise ValueError("手机工作台必须先设置访问密码")
            self.token = ""
        self.password_hash = password_hash or ""
        self.data_dir = Path(data_dir)
        self.executable = executable
        self.host = host
        self.port = int(port)
        self.clock = clock
        self.announce_name = announce_name
        self.allow_port_fallback = allow_port_fallback
        self.index_html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        self.login_html = (WEB_DIR / "login.html").read_text(encoding="utf-8")
        self.httpd: _DashboardHttpServer | None = None
        self.thread: threading.Thread | None = None
        self.url: str | None = None
        self._auth_lock = threading.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._login_failures: dict[str, deque[int]] = defaultdict(deque)

    # ---------- mobile-password session and rate-limit state ----------

    def current_password_hash(self) -> str | None:
        store = Store(self.data_dir)
        try:
            return store.get_setting("mobile_password_hash")
        finally:
            store.close()

    def _prune_sessions_locked(self, now: int) -> None:
        expired = [key for key, value in self._sessions.items() if int(value["expires_at"]) <= now]
        for key in expired:
            self._sessions.pop(key, None)

    def create_session(self, now: int) -> tuple[str, dict[str, Any]]:
        raw = secrets.token_urlsafe(32)
        session = {
            "csrf": secrets.token_urlsafe(24),
            "expires_at": now + MOBILE_SESSION_SECONDS,
            "created_at": now,
        }
        with self._auth_lock:
            self._prune_sessions_locked(now)
            self._sessions[raw] = session
        return raw, dict(session)

    def get_session(self, raw: str | None) -> dict[str, Any] | None:
        if not raw:
            return None
        now = int(self.clock())
        with self._auth_lock:
            self._prune_sessions_locked(now)
            session = self._sessions.get(raw)
            return dict(session) if session is not None else None

    def drop_session(self, raw: str) -> None:
        with self._auth_lock:
            self._sessions.pop(raw, None)

    def _recent_failures(self, ip: str, now: int) -> deque[int]:
        failures = self._login_failures[ip]
        cutoff = now - LOGIN_FAILURE_WINDOW_SECONDS
        while failures and failures[0] <= cutoff:
            failures.popleft()
        return failures

    def login_retry_after(self, ip: str, now: int) -> int:
        with self._auth_lock:
            failures = self._recent_failures(ip, now)
            if len(failures) < LOGIN_MAX_FAILURES:
                return 0
            return max(1, int(failures[0]) + LOGIN_FAILURE_WINDOW_SECONDS - now)

    def record_login_failure(self, ip: str, now: int) -> None:
        with self._auth_lock:
            failures = self._recent_failures(ip, now)
            failures.append(now)

    def clear_login_failures(self, ip: str) -> None:
        with self._auth_lock:
            self._login_failures.pop(ip, None)

    # ---------- socket lifecycle ----------

    def start(self) -> str:
        owner = self
        try:
            server = _DashboardHttpServer((self.host, self.port), _Handler)
        except OSError:
            if self.port == 0 or not self.allow_port_fallback:
                raise
            log.warning("dashboard port %s unavailable; choosing a free local port", self.port)
            server = _DashboardHttpServer((self.host, 0), _Handler)
        server.owner = owner
        self.httpd = server
        actual_port = int(server.server_address[1])
        display_host = "[::1]" if self.host == "::1" else self.host
        self.url = f"http://{display_host}:{actual_port}/"
        info = {
            "url": self.url,
            "host": self.host,
            "port": actual_port,
            "auth": self.auth_mode,
            "pid": __import__("os").getpid(),
            "started_at": int(self.clock()),
        }
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / self.announce_name).write_text(
            json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.thread = threading.Thread(
            target=server.serve_forever,
            name="cqc-mobile" if self.auth_mode == "password" else "cqc-dashboard",
            daemon=True,
        )
        self.thread.start()
        log.info("dashboard listening at %s (%s)", self.url, self.auth_mode)
        return self.url

    def close(self) -> None:
        server, self.httpd = self.httpd, None
        if server is not None:
            server.shutdown()
            server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=3)
            self.thread = None
        try:
            (self.data_dir / self.announce_name).unlink(missing_ok=True)
        except OSError:
            pass
