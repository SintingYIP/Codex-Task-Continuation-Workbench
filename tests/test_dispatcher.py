from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

from codex_quota_continue.detector import detect
from codex_quota_continue.dispatcher import CodexQueueCli, Dispatcher, QueueCallResult
from codex_quota_continue.client import RpcError
from codex_quota_continue.store import MESSAGE_TEXT, Store
from tests.test_quota_detector import H, T0, W, snap


TARGET = "00000000-0000-0000-0000-000000000001"


class FakeCodex:
    def __init__(self):
        self.items = [
            {
                "turnId": "turn-old",
                "item": {
                    "id": "user-old",
                    "type": "userMessage",
                    "content": [{"type": "text", "text": "原来的任务"}],
                },
            }
        ]
        self.queue: list[dict] = []
        self._queue_id = 0
        self.resume_error: str | None = None

    def enqueue(self, text="继续"):
        self._queue_id += 1
        submission = {
            "id": f"queued-{self._queue_id}",
            "clientUserMessageId": f"client-{self._queue_id}",
            "input": [{"type": "text", "text": text}],
        }
        self.queue.append(submission)
        return submission

    def deliver_next(self):
        if not self.queue:
            return
        submission = self.queue.pop(0)
        text = submission["input"][0]["text"]
        self.items.append(
            {
                "turnId": f"turn-new-{self._queue_id}",
                "item": {
                    "id": f"user-new-{self._queue_id}",
                    "type": "userMessage",
                    "content": [{"type": "text", "text": text}],
                    "clientId": submission["clientUserMessageId"],
                },
            }
        )

    def request(self, method, params=None, timeout=None):
        if method == "thread/resume":
            if self.resume_error:
                raise RpcError(-32600, self.resume_error)
            self.deliver_next()
            return {"thread": {"id": params["threadId"]}}
        if method == "thread/items/list":
            data = list(reversed(self.items))
            return {"data": data[: params.get("limit", 100)], "nextCursor": None}
        if method == "thread/queue/list":
            return {"data": copy.deepcopy(self.queue), "nextCursor": None}
        raise AssertionError(f"unexpected RPC {method}")


class FakeCli:
    def __init__(self, codex: FakeCodex, modes=None):
        self.codex = codex
        self.modes = list(modes or ["queue"])
        self.calls: list[tuple] = []

    def enqueue_and_resume(self, thread_id, message, cwd):
        self.calls.append((thread_id, message, cwd))
        mode = self.modes.pop(0) if self.modes else "queue"
        if mode == "queue":
            self.codex.enqueue(message)
            return QueueCallResult(0, False, "")
        if mode == "instant":
            self.codex.enqueue(message)
            self.codex.deliver_next()
            return QueueCallResult(0, False, "")
        if mode == "exit1":
            return QueueCallResult(1, False, "not accepted")
        if mode == "timeout":
            return QueueCallResult(None, True, "timed out")
        if mode == "silent":
            return QueueCallResult(0, False, "")
        raise AssertionError(mode)


class DispatcherTests(unittest.TestCase):
    def setUp(self):
        self.dispatcher = None
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name))
        self.store.upsert_target(TARGET, now=T0, name="测试任务", cwd="C:/project", armed=True)
        initial = snap(T0, five_used=100, ordinary=False, reached="rate_limit_reached")
        self.store.apply_detection(initial, detect(None, initial), now=T0)
        self.reset_at = T0 + H + 1
        ready = snap(self.reset_at, five_used=0, five_reset=T0 + 2 * H)
        applied = self.store.apply_detection(
            ready, detect(self.store.get_baseline(), ready), now=self.reset_at
        )
        self.assertEqual(len(applied.delivery_ids), 1)
        self.delivery_id = applied.delivery_ids[0]
        self.codex = FakeCodex()
        self.now = self.reset_at

    def tearDown(self):
        if self.dispatcher is not None:
            self.dispatcher.close()
        self.store.close()
        self.temp.cleanup()

    def make(self, cli=None):
        self.cli = cli or FakeCli(self.codex)
        self.dispatcher = Dispatcher(
            self.store,
            self.cli,
            now_fn=lambda: self.now,
            rpc_factory=lambda: self.codex,
        )
        return self.dispatcher

    def advance_to(self, when):
        self.now = when
        self.dispatcher.tick()
        return self.store.get_delivery(self.delivery_id)

    def test_queue_then_history_verifies_once_and_never_duplicates(self):
        self.make()
        delivery = self.advance_to(self.reset_at)
        self.assertEqual(delivery["state"], "adding_unknown")
        self.assertEqual(delivery["attempts"], 1)
        self.assertEqual([c[1] for c in self.cli.calls], ["继续"])
        self.assertEqual([c[0] for c in self.cli.calls], [TARGET])

        queued = self.advance_to(self.reset_at + 3)
        self.assertEqual(queued["state"], "queued")
        self.assertEqual(queued["queued_submission_id"], "queued-1")
        self.assertEqual(len(self.cli.calls), 1)

        self.advance_to(self.reset_at + 12)
        self.assertEqual(len(self.cli.calls), 1)
        self.codex.deliver_next()
        done = self.advance_to(self.reset_at + 20)
        self.assertEqual(done["state"], "delivered")
        self.assertEqual(done["matched_item_id"], "user-new-1")
        self.assertIsNotNone(done["verified_at"])
        self.assertEqual(self.store.active_deliveries(), [])
        self.assertEqual(len(self.cli.calls), 1)
        self.advance_to(self.reset_at + 500)
        self.assertEqual(len(self.cli.calls), 1)

    def test_receipt_visible_in_history_is_delivered_without_queue_state(self):
        self.make(FakeCli(self.codex, ["instant"]))
        self.advance_to(self.reset_at)
        done = self.advance_to(self.reset_at + 3)
        self.assertEqual(done["state"], "delivered")
        self.assertEqual(len(self.cli.calls), 1)

    def test_nonzero_exit_without_receipt_retries_same_intent_then_succeeds(self):
        self.make(FakeCli(self.codex, ["exit1", "queue"]))
        first = self.advance_to(self.reset_at)
        self.assertEqual(first["last_error_code"], "cli_exit_1")
        waiting = self.advance_to(self.reset_at + 21)
        self.assertEqual(waiting["state"], "retry_wait")
        self.assertEqual(len(self.cli.calls), 1)
        second_attempt = self.advance_to(self.now + 15)
        self.assertEqual(second_attempt["state"], "adding_unknown")
        self.assertEqual(second_attempt["attempts"], 2)
        self.assertEqual(len(self.cli.calls), 2)
        queued = self.advance_to(self.now + 3)
        self.assertEqual(queued["state"], "queued")
        self.assertEqual(queued["id"], self.delivery_id)

    def test_timeout_without_any_receipt_requires_review_and_is_not_retried(self):
        self.make(FakeCli(self.codex, ["timeout"]))
        self.advance_to(self.reset_at)
        review = self.advance_to(self.reset_at + 21)
        self.assertEqual(review["state"], "needs_review")
        self.assertEqual(review["last_error_code"], "receipt_unconfirmed")
        self.assertEqual(len(self.cli.calls), 1)
        self.advance_to(self.reset_at + 1000)
        self.assertEqual(len(self.cli.calls), 1)

    def test_success_exit_without_receipt_requires_review_not_resend(self):
        self.make(FakeCli(self.codex, ["silent"]))
        self.advance_to(self.reset_at)
        review = self.advance_to(self.reset_at + 21)
        self.assertEqual(review["state"], "needs_review")
        self.assertEqual(review["last_error_code"], "receipt_unconfirmed")
        self.assertEqual(len(self.cli.calls), 1)

    def test_preexisting_target_queue_defers_our_send(self):
        self.codex.enqueue("用户已排队的消息")
        self.make()
        waiting = self.advance_to(self.reset_at)
        self.assertEqual(waiting["state"], "pending_add")
        self.assertEqual(waiting["last_error_code"], "target_queue_busy")
        self.assertEqual(self.cli.calls, [])
        # Drain by ordinary external processing, then retry after the delay.
        self.codex.queue.clear()
        self.codex.items.append(
            {
                "turnId": "turn-external",
                "item": {
                    "id": "user-external",
                    "type": "userMessage",
                    "content": [{"type": "text", "text": "用户已排队的消息"}],
                },
            }
        )
        sent = self.advance_to(self.reset_at + 15)
        self.assertEqual(sent["state"], "adding_unknown")
        self.assertEqual(len(self.cli.calls), 1)
        self.assertEqual(self.cli.calls[0][1], "继续")

    def test_paused_intent_waits_until_resume(self):
        self.make()
        self.store.set_paused(True)
        paused = self.advance_to(self.reset_at)
        self.assertEqual(paused["state"], "pending_add")
        self.assertEqual(self.cli.calls, [])
        self.store.set_paused(False)
        sent = self.advance_to(self.reset_at + 1)
        self.assertEqual(sent["state"], "adding_unknown")
        self.assertEqual(len(self.cli.calls), 1)

    def test_removed_target_cancels_unsubmitted_intent(self):
        self.make()
        self.store.remove_target(TARGET, self.reset_at)
        cancelled = self.advance_to(self.reset_at)
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertEqual(self.cli.calls, [])

    def test_queued_message_waits_for_codex_without_false_review_or_readd(self):
        self.make()
        self.advance_to(self.reset_at)
        queued = self.advance_to(self.reset_at + 3)
        self.assertEqual(queued["state"], "queued")
        # A desktop-owned writer is reported by a native resume attempt.  It is
        # not a send failure: the item stays safely queued and is never re-added.
        self.codex.resume_error = "thread already has an active writer"
        waiting = self.advance_to(self.reset_at + 20)
        self.assertEqual(waiting["state"], "queued")
        self.assertEqual(waiting["last_error_code"], "queued_waiting_for_codex")
        self.assertEqual(len(self.cli.calls), 1)
        self.assertEqual(len(self.codex.queue), 1)

    def test_command_uses_existing_thread_and_literal_message(self):
        cli = CodexQueueCli(r"C:\path with spaces\codex.exe")
        command = cli.command(TARGET, MESSAGE_TEXT, None)
        self.assertEqual(command[:2], [r"C:\path with spaces\codex.exe", "queue"])
        self.assertEqual(command[command.index("--thread") + 1], TARGET)
        self.assertEqual(command[command.index("--message") + 1], "继续")
        self.assertIn("--resume", command)
        self.assertNotIn("--last", command)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", command)


if __name__ == "__main__":
    unittest.main()
