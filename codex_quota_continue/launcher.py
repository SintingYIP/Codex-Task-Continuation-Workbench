"""Windowless desktop launcher and per-user background supervisor."""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import os
import signal
import subprocess
import sys
import time
import webbrowser
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.error import URLError
from urllib.request import urlopen

from .paths import APP_NAME, configured_data_dir, is_frozen
from .watcher import AlreadyRunning, InstanceLock


STATE_NAME = "supervisor.json"
STOP_NAME = "supervisor.stop"
ALREADY_RUNNING = 3


def ensure_standard_streams() -> None:
    """A windowed PyInstaller process has no stdio; file logging still works."""

    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))


def _entry_command(extra: Sequence[str]) -> list[str]:
    if is_frozen():
        return [sys.executable, *extra]
    entry = Path(__file__).resolve().parent.parent / "cqc_gui.py"
    return [sys.executable, str(entry), *extra]


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


def running_url(data_dir: str | os.PathLike[str], *, timeout: float = 1.5) -> str | None:
    """Only accept a fresh local response from this application's workbench."""

    info = _read_json(Path(data_dir) / "dashboard.json")
    url = info.get("url")
    if not isinstance(url, str) or not url.startswith(
        ("http://127.0.0.1:", "http://localhost:", "http://[::1]:")
    ):
        return None
    try:
        with urlopen(url, timeout=timeout) as response:
            if response.status != 200:
                return None
            html = response.read(150_000)
    except (OSError, URLError, ValueError):
        return None
    # The local token-authenticated page always carries this meta element.
    return url if b'name="cqc-token"' in html else None


def _spawn_detached(data_dir: Path) -> subprocess.Popen[Any]:
    options: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        options["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    return subprocess.Popen(_entry_command(["--background", "--data-dir", str(data_dir)]), **options)


def show_error(title: str, message: str) -> None:
    if os.name == "nt":
        try:
            ctypes.windll.user32.MessageBoxW(0, message, title, 0x10)
            return
        except Exception:
            pass
    if sys.stderr is not None:
        print(f"{title}：{message}", file=sys.stderr)


def open_workbench(
    data_dir: Path,
    *,
    probe: Callable[[Path], str | None] = running_url,
    spawn: Callable[[Path], Any] = _spawn_detached,
    opener: Callable[[str], Any] = webbrowser.open,
    error: Callable[[str, str], None] = show_error,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    startup_timeout: float = 15.0,
) -> int:
    url = probe(data_dir)
    if not url:
        try:
            spawn(data_dir)
        except OSError as exc:
            error(APP_NAME, f"无法启动后台程序：{exc}")
            return 1
        deadline = monotonic() + startup_timeout
        while not url and monotonic() < deadline:
            sleep(0.25)
            url = probe(data_dir)
    if not url:
        error(
            APP_NAME,
            "工作台未能启动。请重新打开；如仍失败，请重新安装本工具"
            "或查看用户数据目录中的 watcher.log。",
        )
        return 1
    try:
        opened = opener(url)
    except Exception:
        opened = False
    if opened is False:
        try:
            os.startfile(url)  # type: ignore[attr-defined]
        except Exception:
            error(APP_NAME, f"无法打开默认浏览器。请在浏览器中访问：{url}")
            return 1
    return 0


def _write_state(data_dir: Path, payload: Mapping[str, Any]) -> None:
    target = data_dir / STATE_NAME
    temporary = data_dir / f"{STATE_NAME}.{os.getpid()}.tmp"
    temporary.write_text(json.dumps(dict(payload), ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(target)


def _spawn_worker(data_dir: Path) -> subprocess.Popen[Any]:
    options: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.Popen(
        _entry_command(["--worker", "--data-dir", str(data_dir)]),
        **options,
    )


def _stop_child(child: subprocess.Popen[Any]) -> None:
    if child.poll() is not None:
        return
    try:
        child.terminate()
        child.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        try:
            child.kill()
        except OSError:
            pass


def run_supervisor(
    data_dir: Path,
    *,
    spawn: Callable[[Path], subprocess.Popen[Any]] = _spawn_worker,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
    stop_requested: Callable[[], bool] | None = None,
) -> int:
    """Start the watcher at logon and restart it after an abnormal exit."""

    data_dir.mkdir(parents=True, exist_ok=True)
    stop_file = data_dir / STOP_NAME
    lock = InstanceLock(data_dir / "supervisor.lock")
    try:
        lock.acquire()
    except AlreadyRunning:
        return 0
    try:
        try:
            stop_file.unlink()
        except FileNotFoundError:
            pass
        requested = stop_requested or stop_file.exists
        logger = logging.getLogger("cqc.supervisor")
        logger.setLevel(logging.INFO)
        handler = RotatingFileHandler(
            data_dir / "launcher.log", maxBytes=300_000, backupCount=1, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
        backoff = 2
        try:
            while not requested():
                try:
                    child = spawn(data_dir)
                except OSError as exc:
                    logger.warning("worker launch failed: %s", type(exc).__name__)
                    code = 1
                    child = None
                if child is not None:
                    _write_state(
                        data_dir,
                        {
                            "supervisor_pid": os.getpid(),
                            "worker_pid": child.pid,
                            "updated_at": int(clock()),
                        },
                    )
                    while child.poll() is None:
                        if requested():
                            _stop_child(child)
                            break
                        sleep(0.5)
                    code = child.poll()
                if requested() or code == ALREADY_RUNNING:
                    break
                if code == 0:
                    logger.info("worker stopped cleanly; supervisor exiting")
                    break
                logger.warning("worker exited code=%s; restarting after %ss", code, backoff)
                remaining = float(backoff)
                while remaining > 0 and not requested():
                    step = min(0.5, remaining)
                    sleep(step)
                    remaining -= step
                backoff = min(backoff * 2, 60)
            return 0
        finally:
            logger.removeHandler(handler)
            handler.close()
    finally:
        for name in (STATE_NAME, STOP_NAME):
            try:
                (data_dir / name).unlink()
            except OSError:
                pass
        lock.release()


def _pid_alive(pid: int) -> bool:
    if pid <= 0 or os.name != "nt":
        return False
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == 259  # STILL_ACTIVE
    finally:
        kernel.CloseHandle(handle)


def _same_program(pid: int, expected: str) -> bool:
    if pid <= 0 or os.name != "nt":
        return False
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return False
    try:
        size = ctypes.c_ulong(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return False
        return os.path.normcase(os.path.abspath(buffer.value)) == os.path.normcase(
            os.path.abspath(expected)
        )
    finally:
        kernel.CloseHandle(handle)


def _terminate(pid: int) -> None:
    if os.name != "nt":
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel.OpenProcess(0x0001, False, int(pid))  # PROCESS_TERMINATE
    if handle:
        try:
            kernel.TerminateProcess(handle, 1)
        finally:
            kernel.CloseHandle(handle)


def shutdown_background(
    data_dir: Path,
    *,
    timeout: float = 10.0,
    sleep: Callable[[float], None] = time.sleep,
    alive: Callable[[int], bool] = _pid_alive,
    matches: Callable[[int, str], bool] = _same_program,
    terminate: Callable[[int], None] = _terminate,
    monotonic: Callable[[], float] = time.monotonic,
) -> bool:
    """Ask only this installation's recorded processes to stop, then bound the wait."""

    state = _read_json(data_dir / STATE_NAME)
    try:
        supervisor = int(state.get("supervisor_pid") or 0)
        worker = int(state.get("worker_pid") or 0)
    except (TypeError, ValueError):
        supervisor, worker = 0, 0
    if not supervisor and not worker:
        return True
    data_dir.mkdir(parents=True, exist_ok=True)
    stop_file = data_dir / STOP_NAME
    stop_file.write_text(str(os.getpid()), encoding="utf-8")
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if not any(alive(pid) for pid in (worker, supervisor) if pid):
            return True
        sleep(0.2)
    expected = sys.executable
    for pid in (worker, supervisor):
        if pid and alive(pid) and matches(pid, expected):
            try:
                terminate(pid)
            except OSError:
                pass
    deadline = monotonic() + 2.0
    while monotonic() < deadline:
        if not any(alive(pid) for pid in (worker, supervisor) if pid):
            return True
        sleep(0.1)
    return False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=APP_NAME)
    parser.add_argument("--data-dir", default=None, help="本工具自己的数据目录")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--open", action="store_true", help="打开工作台（默认）")
    action.add_argument("--background", action="store_true", help="启动登录后台守护")
    action.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    action.add_argument("--shutdown", action="store_true", help="停止本工具的后台进程")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    ensure_standard_streams()
    data_dir = configured_data_dir(args.data_dir)
    if args.worker:
        from .cli import main as cli_main

        return cli_main(["--data-dir", str(data_dir), "watch"])
    if args.background:
        return run_supervisor(data_dir)
    if args.shutdown:
        return 0 if shutdown_background(data_dir) else 1
    return open_workbench(data_dir)


if __name__ == "__main__":
    raise SystemExit(main())
