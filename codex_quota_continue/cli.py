"""Command-line control surface for Codex Task Continuation Workbench."""

from __future__ import annotations

import argparse
import getpass
import ipaddress
import json
import logging
import os
import sys
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from . import __version__
from .client import CodexClientError, CodexRpcClient, resolve_codex_executable
from .detector import baseline_windows
from .dispatcher import CodexQueueCli, Dispatcher
from .mobile_auth import generate_mobile_password, hash_password
from .mobile_runtime import MobileDashboardSupervisor
from .paths import configured_data_dir, default_data_dir
from .quota import KIND_LABELS
from .store import ACTIVE_DELIVERY_STATES, Store
from .watcher import AlreadyRunning, InstanceLock, Watcher
from .webui import (
    CATEGORY_LABELS,
    OUTCOME_LABELS,
    STATE_LABELS,
    ApiError,
    DashboardServer,
    build_state,
    normalize_thread_reference,
    validate_local_thread,
)


DEFAULT_DATA_DIR = default_data_dir()
log = logging.getLogger(__name__)


def _local_time(epoch: Any) -> str:
    if not isinstance(epoch, (int, float)) or epoch <= 0:
        return "—"
    return datetime.fromtimestamp(epoch).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


def _duration(epoch: Any, now: int) -> str:
    if not isinstance(epoch, int) or epoch <= now:
        return "已到计划时间，等待服务端快照"
    seconds = epoch - now
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, _ = divmod(seconds, 60)
    if days:
        return f"{days} 天 {hours} 小时 {minutes} 分后"
    if hours:
        return f"{hours} 小时 {minutes} 分后"
    return f"{max(1, minutes)} 分钟后"


def _default_data_dir() -> Path:
    return configured_data_dir()


def _setup_logging(data_dir: Path, *, foreground: bool = False) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    handler = RotatingFileHandler(
        data_dir / "watcher.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(formatter)
    root.addHandler(handler)
    if foreground and sys.stderr is not None:
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(formatter)
        root.addHandler(console)


def _load_store(args: argparse.Namespace) -> Store:
    return Store(Path(args.data_dir))


def _save_executable(store: Store, args: argparse.Namespace) -> str:
    executable = resolve_codex_executable(getattr(args, "codex", None))
    store.set_setting("codex_executable", executable)
    return executable


def command_watch(args: argparse.Namespace) -> int:
    data_dir = Path(args.data_dir)
    _setup_logging(data_dir, foreground=args.foreground)
    store = _load_store(args)

    def resolve_runtime() -> str:
        """Resolve lazily so a missing CLI never prevents the workbench starting."""

        return resolve_codex_executable(getattr(args, "codex", None))

    def codex_rpc() -> CodexRpcClient:
        return CodexRpcClient(resolve_runtime(), default_timeout=18).start()

    dispatcher = Dispatcher(
        store,
        CodexQueueCli(resolve_runtime),
        now_fn=lambda: int(time.time()),
        rpc_factory=codex_rpc,
    )
    watcher = Watcher(
        store,
        clock=time.time,
        dispatcher=dispatcher,
        rpc_factory=codex_rpc,
    )
    dashboard: DashboardServer | None = None
    mobile_supervisor: MobileDashboardSupervisor | None = None
    if not args.no_dashboard:
        port = args.port
        if port is None:
            try:
                port = int(store.get_setting("dashboard_port", "17890") or "17890")
            except ValueError:
                port = 17890
        dashboard = DashboardServer(data_dir, resolve_runtime, port=port)
        try:
            url = dashboard.start()
            print(f"工作台：{url}", flush=True)
        except Exception as exc:
            log.exception("dashboard could not start; quota monitoring continues")
            print(f"提示：工作台未能启动（{type(exc).__name__}），额度监视继续运行。", file=sys.stderr)
            dashboard = None
        if store.get_setting("mobile_enabled", "0") == "1":
            # WLAN may not have its DHCP address yet just after logon.  The
            # supervisor retries in the background while quota monitoring runs.
            mobile_supervisor = MobileDashboardSupervisor(data_dir, resolve_runtime)
            mobile_supervisor.start()
    try:
        watcher.run_forever()
    except AlreadyRunning as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        return 0
    finally:
        if mobile_supervisor is not None:
            mobile_supervisor.close()
        if dashboard is not None:
            dashboard.close()
        store.close()
    return 0


def command_run_once(args: argparse.Namespace) -> int:
    _setup_logging(Path(args.data_dir), foreground=True)
    store = _load_store(args)
    lock = InstanceLock(Path(args.data_dir) / "watcher.lock")
    try:
        lock.acquire()
    except AlreadyRunning as exc:
        store.close()
        print(f"错误：{exc}", file=sys.stderr)
        return 3
    try:
        executable = _save_executable(store, args)
        dispatcher = Dispatcher(
            store,
            CodexQueueCli(executable),
            now_fn=lambda: int(time.time()),
            rpc_factory=lambda: CodexRpcClient(executable, default_timeout=18).start(),
        )
        watcher = Watcher(store, dispatcher=dispatcher, codex_executable=executable)
        watcher.run_once()
        health = store.get_health()
        print(f"读取状态：{health.get('status')}；下次轮询间隔：{store.get_health().get('next_poll_at')}")
        return 0 if health.get("status") == "running" else 1
    finally:
        lock.release()
        store.close()


def command_status(args: argparse.Namespace) -> int:
    store = _load_store(args)
    try:
        state = build_state(store, int(time.time()))
        if args.json:
            print(json.dumps(state, ensure_ascii=False, indent=2))
            return 0
        now = state["now"]
        paused = state["paused"]
        watcher = state["watcher"]
        print(f"Codex任务续跑工作台 v{__version__} · 状态")
        print(f"自动发送：{'已暂停' if paused else '运行中' if state['targets'] else '仅监视（名单为空）'}")
        print(f"后台监视：{watcher['label']}（心跳 {_local_time(watcher['heartbeat_at'])}）")
        if watcher.get("last_error"):
            print(f"最近错误：{watcher['last_error']}")
        mobile = state.get("mobile") or {}
        if mobile.get("enabled") and mobile.get("url"):
            runtime = mobile.get("runtime_status")
            if runtime == "running":
                status_text = "监听中"
            elif runtime in ("starting", "retrying"):
                status_text = "等待 WLAN 地址，后台正在重试"
                if mobile.get("runtime_error"):
                    status_text += f"（{mobile['runtime_error']}）"
            elif runtime == "disabled":
                status_text = "未运行"
            else:
                status_text = "状态未知或已停止"
            print(f"手机访问：{mobile['url']}（仅家庭 Wi-Fi · 需要访问密码）· {status_text}")
        elif mobile.get("password_set"):
            print("手机访问：未启用（已设置密码）")
        else:
            print("手机访问：未启用")
        snapshot = state["snapshot"]
        if not snapshot:
            print("额度快照：尚无")
        else:
            print(f"额度快照：{_local_time(snapshot['observed_at'])} · 账户引用 {snapshot.get('account_ref') or '不可用'} · {snapshot.get('plan_type') or '未知计划'}")
            for kind in ("five_hour", "weekly"):
                window = snapshot.get("windows", {}).get(kind)
                if not window:
                    print(f"  {KIND_LABELS[kind]}：缺少数据")
                    continue
                mark = "已耗尽" if window.get("exhausted") or window["used_percent"] >= 100 else "可用"
                print(
                    f"  {KIND_LABELS[kind]}：已用 {window['used_percent']}%（{mark}）"
                    f" · 计划重置 {_local_time(window['resets_at'])} · {_duration(window['resets_at'], now)}"
                )
            print(f"整体普通额度可用：{'是' if snapshot.get('usable') else '否'}")
        print(f"自动续跑名单（{len(state['targets'])}）：")
        if not state["targets"]:
            print("  （空）")
        for target in state["targets"]:
            print(f"  · {target['name']}")
            print(f"    {target['thread_id']}  [{target['state_label']}]")
            if target.get("last_error"):
                print(f"    异常：{target['last_error']}")
        unresolved = [
            d for d in store.list_deliveries(limit=100) if d["state"] in ACTIVE_DELIVERY_STATES
        ]
        if unresolved:
            print(f"未完成投递（{len(unresolved)}）：")
            for delivery in unresolved:
                print(f"  #{delivery['id']} → {delivery['target_thread_id']} · {STATE_LABELS.get(delivery['state'], delivery['state'])}")
                if delivery.get("last_error"):
                    print(f"    {delivery['last_error']}")
        return 0
    finally:
        store.close()


def _event_outcome(event: dict[str, Any]) -> str:
    category = event["category"]
    if category in ("early_reset", "ambiguous_recovery"):
        return "仅记录，不自动发送"
    if category == "observed_rollover":
        return "仅记录，不触发"
    return OUTCOME_LABELS.get(event["outcome"], event["outcome"])


def command_history(args: argparse.Namespace) -> int:
    store = _load_store(args)
    try:
        events = store.list_events(limit=args.limit)
        if args.json:
            for event in events:
                event["deliveries"] = store.event_deliveries(event["id"])
            print(json.dumps(events, ensure_ascii=False, indent=2))
            return 0
        if not events:
            print("暂无重置记录。程序只记录启动后由服务端新快照确认的窗口变化。")
            return 0
        for event in events:
            print(
                f"[{_local_time(event['confirmed_at'])}] {KIND_LABELS.get(event['kind'], event['kind'])}"
                f" · {CATEGORY_LABELS.get(event['category'], event['category'])}"
                f" · 已用 {event['used_before']}% → {event['used_after']}%"
            )
            print(f"  计划重置 {_local_time(event['scheduled_at'])}；{_event_outcome(event)}")
            for delivery in store.event_deliveries(event["id"]):
                target = store.get_target(delivery["target_thread_id"])
                name = (target or {}).get("name") or delivery["target_thread_id"]
                print(f"  投递 #{delivery['id']} → {name}（{delivery['thread_id'] if 'thread_id' in delivery else delivery['target_thread_id']}）：{STATE_LABELS.get(delivery['state'], delivery['state'])}")
                if delivery.get("last_error"):
                    print(f"    {delivery['last_error']}")
        return 0
    finally:
        store.close()


def command_arm(args: argparse.Namespace) -> int:
    store = _load_store(args)
    try:
        executable = _save_executable(store, args)
        thread_id = normalize_thread_reference(args.thread)
        info = validate_local_thread(executable, thread_id, args.name or "")
        store.upsert_target(
            thread_id,
            now=int(time.time()),
            name=info["name"],
            cwd=info["cwd"],
            armed=True,
        )
        print(f"已加入自动续跑名单：{info['name']}")
        print(f"UUID：{thread_id}")
        if info.get("cwd"):
            print(f"工作目录：{info['cwd']}")
        if store.paused():
            print("提醒：全局自动发送当前处于暂停状态；运行 resume 才会实际发送。")
        return 0
    finally:
        store.close()


def command_remove(args: argparse.Namespace) -> int:
    store = _load_store(args)
    try:
        thread_id = normalize_thread_reference(args.thread)
        target = store.get_target(thread_id)
        if target is None or not target.get("armed"):
            print("错误：这个 UUID 不在自动续跑名单中。", file=sys.stderr)
            return 1
        store.remove_target(thread_id, int(time.time()))
        print(f"已移除并停止自动发送：{target.get('name') or thread_id}")
        print("历史记录保留；已入队的消息不会被撤回。")
        return 0
    finally:
        store.close()


def command_rename(args: argparse.Namespace) -> int:
    name = args.name.strip()
    if not name:
        print("错误：任务名不能为空。", file=sys.stderr)
        return 1
    if len(name) > 120:
        print("错误：任务名不能超过 120 个字符。", file=sys.stderr)
        return 1
    store = _load_store(args)
    try:
        thread_id = normalize_thread_reference(args.thread)
        if not store.rename_target(thread_id, name, int(time.time())):
            print("错误：自动续跑名单中没有这个 UUID。", file=sys.stderr)
            return 1
        print("中文任务名已更新。")
        return 0
    finally:
        store.close()


def command_pause(args: argparse.Namespace) -> int:
    store = _load_store(args)
    try:
        store.set_paused(args.command == "pause")
        print("已暂停自动发送；监测与记录继续运行。" if args.command == "pause" else "已恢复自动发送。")
        return 0
    finally:
        store.close()


def command_deliveries(args: argparse.Namespace) -> int:
    store = _load_store(args)
    try:
        rows = store.list_deliveries(limit=args.limit)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0
        if not rows:
            print("暂无投递记录。")
            return 0
        for row in rows:
            target = store.get_target(row["target_thread_id"])
            print(f"#{row['id']} {STATE_LABELS.get(row['state'], row['state'])} · {_local_time(row['updated_at'])} · 尝试 {row['attempts']} 次")
            print(f"  目标：{(target or {}).get('name') or '未知'}（{row['target_thread_id']}）")
            if row.get("last_error"):
                print(f"  说明：{row['last_error']}")
        return 0
    finally:
        store.close()


def command_resolve_delivery(args: argparse.Namespace) -> int:
    store = _load_store(args)
    try:
        store.resolve_delivery(args.id, args.action, int(time.time()))
        print({"delivered": "已人工确认该投递完成。", "retry": "已允许再次尝试同一投递。", "cancel": "已取消该投递的后续自动处理；不会撤回可能已入队的消息。"}[args.action])
        return 0
    except (KeyError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    finally:
        store.close()


def command_dashboard_url(args: argparse.Namespace) -> int:
    path = Path(args.data_dir) / "dashboard.json"
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
        url = info.get("url")
        if not isinstance(url, str) or not url.startswith(("http://127.0.0.1:", "http://[::1]:")):
            raise ValueError("invalid saved URL")
        print(url)
        return 0
    except (OSError, ValueError, json.JSONDecodeError):
        print("工作台未运行，或尚未写入本机地址。请确认后台监视任务正在运行。", file=sys.stderr)
        return 1


def command_set_mobile_password(args: argparse.Namespace) -> int:
    generated = False
    if args.generate:
        password = generate_mobile_password()
        generated = True
    elif args.password_stdin:
        password = sys.stdin.readline().rstrip("\r\n") if sys.stdin is not None else ""
    else:
        if not sys.stdin or not sys.stdin.isatty():
            print("错误：当前不是交互终端；请使用 --generate 生成随机密码。", file=sys.stderr)
            return 1
        first = getpass.getpass("设置手机访问密码（至少 12 个字符）：")
        second = getpass.getpass("再次输入以确认：")
        if first != second:
            print("错误：两次输入的密码不一致。", file=sys.stderr)
            return 1
        password = first
    if len(password) < 12:
        print("错误：手机访问密码至少需要 12 个字符。", file=sys.stderr)
        return 1
    if len(password) > 256:
        print("错误：手机访问密码不能超过 256 个字符。", file=sys.stderr)
        return 1
    store = _load_store(args)
    try:
        store.set_setting("mobile_password_hash", hash_password(password))
    finally:
        store.close()
    if generated:
        print("已生成新的手机访问密码（只在本次显示，请立即保存）：")
        print(f"    {password}")
    else:
        print("手机访问密码已更新；不会保存明文。")
    print("新的登录会使用新密码；已经登录的手机会话最多保持到原定过期时间。")
    return 0


def command_mobile_enable(args: argparse.Namespace) -> int:
    host = args.host.strip()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        print("错误：--host 必须是本机 WLAN 的数字 IPv4 地址，例如 192.168.1.20。", file=sys.stderr)
        return 1
    private_ranges = (
        ipaddress.ip_network("10.0.0.0/8"),
        ipaddress.ip_network("172.16.0.0/12"),
        ipaddress.ip_network("192.168.0.0/16"),
    )
    if not isinstance(address, ipaddress.IPv4Address) or not any(address in net for net in private_ranges):
        print("错误：手机工作台只允许绑定家庭/私有局域网 IPv4 地址。", file=sys.stderr)
        return 1
    if not 1024 <= args.port <= 65535:
        print("错误：端口必须在 1024–65535 之间。", file=sys.stderr)
        return 1
    store = _load_store(args)
    try:
        if not store.get_setting("mobile_password_hash"):
            print("错误：请先运行 set-mobile-password --generate 设置手机访问密码。", file=sys.stderr)
            return 1
        store.set_setting("mobile_enabled", "1")
        store.set_setting("mobile_bind_host", host)
        store.set_setting("mobile_port", str(args.port))
        store.set_setting("mobile_url", f"http://{host}:{args.port}/")
        print(f"手机访问已启用：http://{host}:{args.port}/（仅该 WLAN 地址，需要密码）")
        print("重启后台任务后生效；Windows 防火墙还需允许私有网络本地子网的 TCP 入站。")
        return 0
    finally:
        store.close()


def command_mobile_disable(args: argparse.Namespace) -> int:
    store = _load_store(args)
    try:
        store.set_setting("mobile_enabled", "0")
        print("手机访问已标记为停用；重启后台任务后关闭监听端口。密码和本机工作台不受影响。")
        return 0
    finally:
        store.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cqc",
        description="在 Codex 额度耗尽并恢复后，向指定的本地对话发送一次「继续」。",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--data-dir", default=str(_default_data_dir()), help="本工具自己的数据目录")
    parser.add_argument("--codex", default=None, help="codex CLI 路径（默认自动查找）")
    sub = parser.add_subparsers(dest="command", required=True)

    watch = sub.add_parser("watch", help="运行后台监视与工作台（通常由登录计划任务启动）")
    watch.add_argument("--port", type=int, default=None, help="工作台本机端口，默认 17890")
    watch.add_argument("--no-dashboard", action="store_true", help="只运行监视，不启动工作台")
    watch.add_argument("--foreground", action="store_true", help="同时把日志输出到标准错误")
    watch.set_defaults(func=command_watch)

    tick = sub.add_parser("run-once", help="执行一次读取和投递检查后退出")
    tick.set_defaults(func=command_run_once)

    status = sub.add_parser("status", help="查看额度、后台健康、名单和未完成投递")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=command_status)

    history = sub.add_parser("history", help="查看已确认的重置时间线和关联投递")
    history.add_argument("--limit", type=int, default=30)
    history.add_argument("--json", action="store_true")
    history.set_defaults(func=command_history)

    arm = sub.add_parser("arm", help="核对并添加一个要自动发送的本地 Codex 对话")
    arm.add_argument("--thread", required=True, help="UUID 或 codex://threads/… 链接")
    arm.add_argument("--name", default="", help="中文任务名；省略则读取 Codex 对话标题")
    arm.set_defaults(func=command_arm)

    remove = sub.add_parser("remove", help="停止向一个 UUID 自动发送并从名单移除")
    remove.add_argument("--thread", required=True)
    remove.set_defaults(func=command_remove)

    rename = sub.add_parser("rename", help="修改名单中的中文任务名")
    rename.add_argument("--thread", required=True)
    rename.add_argument("--name", required=True)
    rename.set_defaults(func=command_rename)

    for name, help_text in (("pause", "暂停所有自动发送，继续监视和记录"), ("resume", "恢复自动发送")):
        cmd = sub.add_parser(name, help=help_text)
        cmd.set_defaults(func=command_pause)

    deliveries = sub.add_parser("deliveries", help="查看投递状态与可能的待核对项")
    deliveries.add_argument("--limit", type=int, default=20)
    deliveries.add_argument("--json", action="store_true")
    deliveries.set_defaults(func=command_deliveries)

    resolve = sub.add_parser("resolve-delivery", help="人工确认、重试或取消一个未完成投递")
    resolve.add_argument("id", type=int)
    resolve.add_argument("action", choices=("delivered", "retry", "cancel"))
    resolve.set_defaults(func=command_resolve_delivery)

    url = sub.add_parser("dashboard-url", help="打印当前本机工作台地址")
    url.set_defaults(func=command_dashboard_url)

    password = sub.add_parser("set-mobile-password", help="设置或重置手机登录密码（只保存加盐哈希）")
    password_group = password.add_mutually_exclusive_group()
    password_group.add_argument("--generate", action="store_true", help="生成强随机密码并仅显示一次")
    password_group.add_argument("--password-stdin", action="store_true", help="从标准输入读取一行密码")
    password.set_defaults(func=command_set_mobile_password)

    mobile_enable = sub.add_parser("mobile-enable", help="开启仅 WLAN 地址、需密码的手机工作台")
    mobile_enable.add_argument("--host", required=True, help="电脑的 WLAN IPv4 地址，例如 192.168.1.20")
    mobile_enable.add_argument("--port", type=int, default=17890)
    mobile_enable.set_defaults(func=command_mobile_enable)

    mobile_disable = sub.add_parser("mobile-disable", help="停用手机工作台（重启任务后关闭端口）")
    mobile_disable.set_defaults(func=command_mobile_disable)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (CodexClientError, ApiError, ValueError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
