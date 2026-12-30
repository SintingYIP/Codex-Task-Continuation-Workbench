"""Long-running quota observer and deterministic dispatch tick."""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any, Callable

from .client import CodexClientError, CodexRpcClient, redact_text
from .detector import baseline_windows, detect
from .quota import QuotaSnapshot, normalize_rate_limits
from .store import Store


log = logging.getLogger(__name__)


class AlreadyRunning(RuntimeError):
    pass


class InstanceLock:
    """One watcher per data directory, released automatically on process exit."""

    def __init__(self, path: Path):
        self.path = path
        self._file: Any = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, BlockingIOError):
            handle.close()
            raise AlreadyRunning("已有另一个 Codex 额度监视进程在运行")
        self._file = handle

    def release(self) -> None:
        handle, self._file = self._file, None
        if handle is None:
            return
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        handle.close()


class Watcher:
    def __init__(
        self,
        store: Store,
        *,
        clock: Callable[[], float] = time.time,
        rpc_factory: Callable[[], Any] | None = None,
        dispatcher: Any = None,
        codex_executable: str | None = None,
    ) -> None:
        self.store = store
        self.clock = clock
        self.rpc_factory = rpc_factory
        self.codex_executable = codex_executable
        self.dispatcher = dispatcher
        self._client: Any = None
        self._instance_lock: InstanceLock | None = None

    def _rpc(self) -> Any:
        if self._client is not None and getattr(self._client, "alive", True):
            return self._client
        self._drop_client()
        if self.rpc_factory is not None:
            self._client = self.rpc_factory()
        else:
            if not self.codex_executable:
                raise CodexClientError("未配置 Codex 可执行文件")
            self._client = CodexRpcClient(self.codex_executable).start()
        return self._client

    def _drop_client(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def _read_snapshot(self, now: int) -> QuotaSnapshot:
        client = self._rpc()
        result = client.request("account/rateLimits/read", None, timeout=20)
        return normalize_rate_limits(result, now)

    def _next_delay(self, now: int, base: int) -> int:
        delay = base
        baseline = self.store.get_baseline()
        for record in baseline_windows(baseline).values():
            if not isinstance(record, dict) or not record.get("exhausted"):
                continue
            try:
                boundary = int(record["resets_at"]) + 2
            except (KeyError, TypeError, ValueError):
                continue
            if boundary > now:
                delay = min(delay, max(2, boundary - now))
            elif now - boundary < 300:
                # Near a reset, check often until the server publishes a new
                # snapshot.  This is never used as a substitute for evidence.
                delay = min(delay, 15)
        # A reset may have just created/reconciled deliveries.  Poll their
        # receipt promptly rather than waiting a full quota polling interval.
        paused = self.store.paused()
        for delivery in self.store.active_deliveries():
            state = delivery.get("state")
            if state not in ("pending_add", "retry_wait", "adding_unknown", "queued"):
                continue
            if paused and state in ("pending_add", "retry_wait"):
                continue
            try:
                due = int(delivery.get("next_attempt_at") or now)
            except (TypeError, ValueError):
                due = now
            delay = min(delay, max(1, due - now))
        return max(1, delay)

    def run_once(self) -> int:
        """Perform one fresh observation and one dispatch/reconciliation tick."""

        now = int(self.clock())
        ok = False
        try:
            snapshot = self._read_snapshot(now)
            detection = detect(self.store.get_baseline(), snapshot)
            applied = self.store.apply_detection(snapshot, detection, now=now)
            ok = True
            for event in detection.events:
                log.info(
                    "reset observed kind=%s category=%s scheduled_at=%s confirmed_at=%s before=%s after=%s",
                    event.kind,
                    event.category,
                    event.scheduled_at,
                    event.confirmed_at,
                    event.used_before,
                    event.used_after,
                )
            if applied.delivery_ids:
                log.info("deliveries created: %s", ",".join(str(value) for value in applied.delivery_ids))
            elif applied.outcome.startswith("suppressed") and detection.events:
                log.info("reset recorded without sending: %s", applied.outcome)
            health = self.store.get_health()
            self.store.set_health(
                status="running",
                heartbeat_at=now,
                last_success_at=now,
                last_error_code=None,
                last_error=None,
                started_at=health.get("started_at") or now,
                pid=os.getpid(),
            )
        except Exception as exc:
            # Transport/payload errors are expected operational conditions.
            # They must never become evidence of a reset.
            message = redact_text(str(exc), 300)
            health = self.store.get_health()
            self.store.set_health(
                status="degraded",
                heartbeat_at=now,
                last_error_at=now,
                last_error_code=type(exc).__name__,
                last_error=message,
                started_at=health.get("started_at") or now,
                pid=os.getpid(),
            )
            log.warning("quota read failed: %s: %s", type(exc).__name__, message)
            self._drop_client()

        if self.dispatcher is not None:
            self.dispatcher.tick()

        base = self.store.poll_seconds()
        delay = self._next_delay(now, base) if ok else min(60, max(5, base // 4))
        self.store.set_health(next_poll_at=int(now + delay))
        return delay

    def run_forever(self) -> None:
        lock = InstanceLock(self.store.data_dir / "watcher.lock")
        lock.acquire()
        self._instance_lock = lock
        started = int(self.clock())
        self.store.set_health(
            status="starting",
            started_at=started,
            heartbeat_at=started,
            pid=os.getpid(),
            last_error=None,
            last_error_code=None,
        )
        log.info("watcher starting pid=%s", os.getpid())
        failures = 0
        try:
            while True:
                before = self.store.get_setting("failed_reads", "0")
                try:
                    delay = self.run_once()
                except KeyboardInterrupt:
                    raise
                health = self.store.get_health()
                if health.get("status") == "degraded":
                    failures += 1
                    delay = min(60, 5 * (2 ** min(failures - 1, 4)))
                else:
                    failures = 0
                client = self._client
                if client is not None and hasattr(client, "wakeup"):
                    client.wakeup.clear()
                    try:
                        client.wakeup.wait(timeout=delay)
                    except KeyboardInterrupt:
                        raise
                else:
                    time.sleep(delay)
        finally:
            self._drop_client()
            if self.dispatcher is not None:
                try:
                    self.dispatcher.close()
                except Exception:
                    pass
            lock.release()
            self._instance_lock = None
            log.info("watcher stopped pid=%s", os.getpid())
