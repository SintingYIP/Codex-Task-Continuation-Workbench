"""Send one literal ``继续`` into configured threads and verify receipt.

The installed Codex CLI's ``queue --resume`` command is the sending primitive:
it targets an existing thread, respects that thread's settings, and routes the
message through Codex's own local server.  We never write Codex's databases.
Receipt is verified independently through read-only app-server history/queue
queries before a delivery is considered complete.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .client import CodexClientError, RpcError, redact_text
from .store import MESSAGE_TEXT, Store


log = logging.getLogger(__name__)


@dataclass(frozen=True)
class QueueCallResult:
    returncode: int | None
    timed_out: bool
    summary: str


class CodexQueueCli:
    def __init__(self, executable: str | Callable[[], str], timeout: float = 45.0):
        self._resolve_executable = executable if callable(executable) else lambda: executable
        self.timeout = timeout

    def command(self, thread_id: str, message: str, cwd: str | None) -> list[str]:
        command = [
            self._resolve_executable(),
            "queue",
            "--thread",
            thread_id,
            "--message",
            message,
            "--resume",
        ]
        if cwd and Path(cwd).is_dir():
            command.extend(["--cd", cwd])
        return command

    def enqueue_and_resume(self, thread_id: str, message: str, cwd: str | None) -> QueueCallResult:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        command = self.command(thread_id, message, cwd)
        try:
            completed = subprocess.run(
                command,
                cwd=str(Path.home()),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout,
                creationflags=flags,
            )
        except subprocess.TimeoutExpired:
            return QueueCallResult(None, True, "Codex queue 命令超时")
        except OSError as exc:
            return QueueCallResult(1, False, f"无法启动 Codex queue: {type(exc).__name__}")
        summary = redact_text(((completed.stderr or "") + " " + (completed.stdout or "")).strip(), 300)
        return QueueCallResult(completed.returncode, False, summary)


def _text_of_user_input_parts(parts: Any) -> str | None:
    if not isinstance(parts, list):
        return None
    texts: list[str] = []
    for part in parts:
        if not isinstance(part, dict) or part.get("type") != "text":
            continue
        text = part.get("text")
        if isinstance(text, str):
            texts.append(text)
    return "".join(texts) if texts else None


def _queue_input_text(submission: dict[str, Any]) -> str | None:
    return _text_of_user_input_parts(submission.get("input"))


def _new_message_items(
    entries: list[dict[str, Any]], baseline_ids: set[str]
) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    for entry in entries:
        item = entry.get("item")
        if not isinstance(item, dict) or item.get("type") != "userMessage":
            continue
        item_id = item.get("id")
        if not isinstance(item_id, str) or item_id in baseline_ids:
            continue
        text = _text_of_user_input_parts(item.get("content"))
        if text is not None and text.strip() == MESSAGE_TEXT:
            matches.append(item)
    return matches


class Dispatcher:
    """Advance at most a small, deterministic state machine per active delivery."""

    RECEIPT_GRACE_SECONDS = 20
    WAKE_AFTER_SECONDS = 15
    WAKE_RETRY_SECONDS = 30
    SUBMIT_COOLDOWN_SECONDS = 2
    MAX_SEND_ATTEMPTS = 4

    def __init__(
        self,
        store: Store,
        cli: Any,
        *,
        now_fn: Callable[[], int],
        rpc_factory: Callable[[], Any],
    ) -> None:
        self.store = store
        self.cli = cli
        self.now_fn = now_fn
        self.rpc_factory = rpc_factory
        self._client: Any = None
        self._last_submit_at = -10**12
        self._wake_last: dict[int, int] = {}

    def _rpc(self) -> Any:
        if self._client is None:
            self._client = self.rpc_factory()
        return self._client

    def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def tick(self) -> None:
        self._reconcile_old_queue_reviews()
        blocked = False
        for delivery in self.store.active_deliveries():
            if delivery["state"] in ("needs_review", "failed_permanent"):
                continue
            now = int(self.now_fn())
            if delivery["state"] in ("pending_add", "retry_wait") and (
                blocked or now - self._last_submit_at < self.SUBMIT_COOLDOWN_SECONDS
            ):
                continue
            try:
                self._advance(delivery, now)
            except (CodexClientError, OSError, ValueError) as exc:
                # Querying Codex failed.  The persisted state is unchanged so
                # the next healthy tick can reconcile without duplicate sends.
                log.warning(
                    "delivery %s (%s) deferred: %s: %s",
                    delivery["id"],
                    delivery["state"],
                    type(exc).__name__,
                    redact_text(str(exc), 260),
                )
                self._drop_client()
            except Exception:
                log.exception("unexpected error advancing delivery %s", delivery["id"])
                self._drop_client()
            latest = self.store.get_delivery(int(delivery["id"])) or delivery
            if latest["state"] in ("pending_add", "retry_wait", "adding_unknown"):
                blocked = True

    def _reconcile_old_queue_reviews(self) -> None:
        """Read-only recovery for records mislabeled by old 600-second timeout."""

        for delivery in self.store.list_deliveries(limit=500):
            if delivery["state"] != "needs_review" or delivery.get("last_error_code") != "queued_not_started":
                continue
            baseline = _json_str_set(delivery.get("baseline_user_ids"))
            if baseline is None:
                continue
            try:
                client = self._rpc()
                items, _ = self._inspect(client, delivery["target_thread_id"])
                matches = _new_message_items(items, baseline)
                if not matches:
                    continue
                item = matches[-1]
                now = int(self.now_fn())
                self.store.update_delivery(
                    int(delivery["id"]), now=now, state="delivered", verified_at=now,
                    accepted_at=delivery.get("accepted_at") or now, matched_item_id=item.get("id"),
                    next_attempt_at=None, last_error_code=None, last_error=None,
                )
                log.info("reconciled old queued delivery %s as delivered from history", delivery["id"])
            except (CodexClientError, OSError, ValueError) as exc:
                log.warning("could not reconcile old delivery %s yet: %s", delivery["id"], type(exc).__name__)

    def _try_native_wake(self, client: Any, delivery: dict[str, Any], submission: dict[str, Any], now: int) -> None:
        """Resume an idle thread and start its already-queued submission. Never re-add."""

        delivery_id = int(delivery["id"])
        if now - self._wake_last.get(delivery_id, -10**12) < self.WAKE_RETRY_SECONDS:
            return
        self._wake_last[delivery_id] = now
        thread_id = delivery["target_thread_id"]
        try:
            client.request("thread/resume", {"threadId": thread_id, "excludeTurns": True}, timeout=25)
        except RpcError as exc:
            if "active writer" in str(exc).lower():
                log.info("delivery %s thread is desktop-owned (active writer); waiting without re-send", delivery_id)
            else:
                log.warning("native wake resume rejected for delivery %s: %s", delivery_id, redact_text(str(exc), 180))
            return
        # resume may already consume the persistent queue; only start if still queued.
        remaining = self._list_queue(client, thread_id)
        if not any(str(entry.get("id")) == str(submission.get("id")) for entry in remaining):
            log.info("native resume started queued delivery %s", delivery_id)
            return
        try:
            client.request(
                "thread/queue/start",
                {"threadId": thread_id, "queuedSubmissionId": submission["id"]},
                timeout=25,
            )
            log.info("native queue/start requested for delivery %s", delivery_id)
        except RpcError as exc:
            log.info("native queue/start for delivery %s deferred: %s", delivery_id, redact_text(str(exc), 180))

    def _drop_client(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    # ---------- read-only verification helpers ----------

    def _list_queue(self, client: Any, thread_id: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(20):
            params: dict[str, Any] = {"threadId": thread_id, "limit": 100}
            if cursor is not None:
                params["cursor"] = cursor
            page = client.request("thread/queue/list", params, timeout=15) or {}
            data = page.get("data")
            if isinstance(data, list):
                result.extend(entry for entry in data if isinstance(entry, dict))
            next_cursor = page.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return result

    def _list_recent_items(self, client: Any, thread_id: str) -> list[dict[str, Any]]:
        page = client.request(
            "thread/items/list",
            {"threadId": thread_id, "limit": 100, "sortDirection": "desc"},
            timeout=20,
        ) or {}
        data = page.get("data")
        return [entry for entry in data if isinstance(entry, dict)] if isinstance(data, list) else []

    def _inspect(self, client: Any, thread_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        # History first, then queue: a message that moved from queue to history
        # between the two calls is therefore observed in history next time,
        # never lost by racing in the other order.
        items = self._list_recent_items(client, thread_id)
        queued = self._list_queue(client, thread_id)
        return items, queued

    # ---------- delivery state machine ----------

    def _advance(self, delivery: dict[str, Any], now: int) -> None:
        delivery_id = int(delivery["id"])
        state = delivery["state"]
        next_at = delivery.get("next_attempt_at")
        if state in ("pending_add", "retry_wait") and next_at is not None and now < int(next_at):
            return
        if state == "queued" and next_at is not None and now < int(next_at):
            return
        if state == "adding_unknown" and next_at is not None and now < int(next_at):
            return

        target_record = self.store.get_target(delivery["target_thread_id"])
        if (not target_record or not target_record.get("armed")) and state in ("pending_add", "retry_wait"):
            self.store.update_delivery(
                delivery_id,
                now=now,
                state="cancelled",
                next_attempt_at=None,
                last_error_code="target_removed",
                last_error="目标已从自动发送名单移除，尚未发送的投递已取消",
            )
            return

        if self.store.paused() and state in ("pending_add", "retry_wait"):
            return

        client = self._rpc()
        items, queued = self._inspect(client, delivery["target_thread_id"])
        baseline_users = _json_str_set(delivery.get("baseline_user_ids"))
        baseline_queue = _json_str_set(delivery.get("baseline_queue_ids"))

        if baseline_users is None:
            # First contact for this delivery: remember the pre-send state.
            current_users = {
                item["id"]
                for entry in items
                for item in [entry.get("item")]
                if isinstance(item, dict) and item.get("type") == "userMessage" and isinstance(item.get("id"), str)
            }
            current_queue = {
                entry["id"]
                for entry in queued
                if isinstance(entry.get("id"), str)
            }
            self.store.update_delivery(
                delivery_id,
                now=now,
                baseline_user_ids=json.dumps(sorted(current_users)),
                baseline_queue_ids=json.dumps(sorted(current_queue)),
            )
            baseline_users = current_users
            baseline_queue = current_queue
            delivery = self.store.get_delivery(delivery_id) or delivery

        # Has a matching new user message appeared in the thread?
        new_messages = _new_message_items(items, baseline_users)
        if new_messages:
            item = new_messages[-1]
            self.store.update_delivery(
                delivery_id,
                now=now,
                state="delivered",
                verified_at=now,
                accepted_at=delivery.get("accepted_at") or now,
                matched_item_id=item.get("id"),
                next_attempt_at=None,
                last_error_code=None,
                last_error=None,
            )
            self.store.target_error(delivery["target_thread_id"], now, None)
            log.info("delivery %s verified in thread %s", delivery_id, delivery["target_thread_id"])
            return

        new_queue = [
            entry
            for entry in queued
            if isinstance(entry.get("id"), str)
            and entry["id"] not in baseline_queue
            and (_queue_input_text(entry) or "").strip() == MESSAGE_TEXT
        ]

        if state in ("adding_unknown", "queued"):
            if new_queue:
                submission = new_queue[-1]
                queued_at = delivery.get("queued_at") or now
                waiting = now - int(queued_at) >= self.WAKE_AFTER_SECONDS
                self.store.update_delivery(
                    delivery_id,
                    now=now,
                    state="queued",
                    queued_submission_id=submission["id"],
                    queued_at=queued_at,
                    next_attempt_at=now + (5 if waiting else 4),
                    last_error_code="queued_waiting_for_codex" if waiting else None,
                    last_error="已安全入队，等待 Codex 启动处理；无需重发，打开 Codex 可立即处理" if waiting else None,
                )
                if waiting:
                    self._try_native_wake(client, delivery, submission, now)
                return

            # It was previously seen in the queue, but now is in neither queue
            # nor the recent history page.  Do not re-add; wait briefly for
            # visibility, then require manual reconciliation if still absent.
            if state == "queued":
                if now - int(delivery.get("queued_at") or now) > 90:
                    self.store.update_delivery(
                        delivery_id,
                        now=now,
                        state="needs_review",
                        last_error_code="queued_item_vanished",
                        last_error="消息曾进入队列，但当前未在队列或历史中找到；未自动重发",
                        next_attempt_at=None,
                    )
                else:
                    self.store.update_delivery(delivery_id, now=now, next_attempt_at=now + 8)
                return

            # state == adding_unknown
            last_attempt = int(delivery.get("last_attempt_at") or now)
            if now - last_attempt < self.RECEIPT_GRACE_SECONDS:
                self.store.update_delivery(delivery_id, now=now, next_attempt_at=now + 3)
                return
            code = delivery.get("last_error_code") or ""
            if code.startswith("cli_exit_") and self.store.paused() is False:
                attempts = int(delivery.get("attempts") or 0)
                if attempts < self.MAX_SEND_ATTEMPTS:
                    self.store.update_delivery(
                        delivery_id,
                        now=now,
                        state="retry_wait",
                        next_attempt_at=now + _retry_delay(attempts),
                        last_error_code="not_queued_retrying",
                        last_error="Codex 未接受该操作，且尚未观察到入队或消息；将使用同一投递意图重试",
                    )
                    return
                self.store.update_delivery(
                    delivery_id,
                    now=now,
                    state="needs_review",
                    last_error_code="send_failed",
                    last_error="多次发送均未被 Codex 接受；未观察到入队或消息",
                    next_attempt_at=None,
                )
                return
            # Timeout, crash, or rc=0 without any receipt: it may have been
            # accepted.  Never blindly submit another copy.
            self.store.update_delivery(
                delivery_id,
                now=now,
                state="needs_review",
                last_error_code="receipt_unconfirmed",
                last_error="无法确认 Codex 是否已接收；为避免重复发送，未自动重试",
                next_attempt_at=None,
            )
            return

        if state not in ("pending_add", "retry_wait"):
            return
        if state == "retry_wait":
            self.store.update_delivery(delivery_id, now=now, state="pending_add")
            delivery["state"] = "pending_add"

        if self.store.paused():
            return

        # Never inject behind an unrelated existing queue.  Wait for the user's
        # own queued work to drain; our message has not been added yet.
        if queued:
            current_users = {
                item["id"]
                for entry in items
                for item in [entry.get("item")]
                if isinstance(item, dict) and item.get("type") == "userMessage" and isinstance(item.get("id"), str)
            }
            current_queue = {entry["id"] for entry in queued if isinstance(entry.get("id"), str)}
            self.store.update_delivery(
                delivery_id,
                now=now,
                baseline_user_ids=json.dumps(sorted(current_users)),
                baseline_queue_ids=json.dumps(sorted(current_queue)),
                next_attempt_at=now + 15,
                last_error_code="target_queue_busy",
                last_error="目标线程已有待处理队列；继续等待，尚未发送",
            )
            return

        # Write-ahead attempt.  If the process dies during the CLI call this
        # state and the saved baseline allow receipt reconciliation on restart.
        self.store.update_delivery(
            delivery_id,
            now=now,
            state="adding_unknown",
            attempts=int(delivery.get("attempts") or 0) + 1,
            last_attempt_at=now,
            next_attempt_at=now + 3,
            last_error_code="send_in_progress",
            last_error=None,
        )
        target = self.store.get_target(delivery["target_thread_id"])
        cwd = target.get("cwd") if target else None
        log.info("submitting delivery %s to thread %s", delivery_id, delivery["target_thread_id"])
        result = self.cli.enqueue_and_resume(delivery["target_thread_id"], MESSAGE_TEXT, cwd)
        finished_at = int(self.now_fn())
        self._last_submit_at = finished_at
        if result.timed_out:
            code = "cli_timeout"
        elif result.returncode == 0:
            code = "awaiting_receipt"
        else:
            code = f"cli_exit_{result.returncode}"
        self.store.update_delivery(
            delivery_id,
            now=finished_at,
            state="adding_unknown",
            last_attempt_at=finished_at,
            next_attempt_at=finished_at + 3,
            last_error_code=code,
            last_error=result.summary or None,
        )
        log.info(
            "submission %s for delivery %s returned code=%s timed_out=%s; verifying receipt",
            delivery_id,
            delivery["target_thread_id"],
            result.returncode,
            result.timed_out,
        )


def _json_str_set(raw: Any) -> set[str] | None:
    if raw is None:
        return None
    if isinstance(raw, set):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if isinstance(parsed, list):
            return {value for value in parsed if isinstance(value, str)}
    return None


def _retry_delay(attempts: int) -> int:
    # attempts counts already-finished calls (1, 2, ...).
    return {1: 15, 2: 60, 3: 180}.get(attempts, 300)
