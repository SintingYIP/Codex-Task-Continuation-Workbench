from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from codex_quota_continue.detector import detect
from codex_quota_continue.store import Store
from tests.test_quota_detector import H, T0, W, baseline_exhausted_five, snap


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name))

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def targets(self, count=2):
        for i in range(count):
            self.store.upsert_target(f"00000000-0000-0000-0000-00000000000{i}", now=T0, name=f"任务{i}", cwd="C:/x", armed=True)

    def test_initial_observation_only_writes_baseline(self):
        initial = snap(T0, five_used=100, ordinary=False, reached="rate_limit_reached")
        detection = detect(None, initial)
        applied = self.store.apply_detection(initial, detection, now=T0)
        self.assertEqual(applied.delivery_ids, [])
        self.assertFalse(self.store.list_events())
        self.assertTrue(self.store.get_baseline()["windows"]["five_hour"]["exhausted"])

    def test_eligible_reset_creates_one_delivery_per_armed_target_and_no_duplicates(self):
        self.targets()
        initial = snap(T0, five_used=100, ordinary=False, reached="rate_limit_reached")
        self.store.apply_detection(initial, detect(None, initial), now=T0)
        ready = snap(T0 + H + 1, five_used=0, five_reset=T0 + 2 * H)
        detection = detect(self.store.get_baseline(), ready)
        applied = self.store.apply_detection(ready, detection, now=T0 + H + 1)
        self.assertEqual(len(applied.delivery_ids), 2)
        deliveries = self.store.active_deliveries()
        self.assertTrue(all(d["message"] == "继续" for d in deliveries))
        self.assertEqual(len({d["client_message_id"] for d in deliveries}), 2)
        self.assertTrue(all(self.store.delivery_event_ids(d["id"]) == applied.event_ids for d in deliveries))
        again = self.store.apply_detection(ready, detect(self.store.get_baseline(), ready), now=T0 + H + 2)
        self.assertEqual(again.delivery_ids, [])
        self.assertEqual(len(self.store.list_deliveries()), 2)

    def test_unarmed_or_paused_reset_is_recorded_and_credit_is_not_retroactively_sent(self):
        initial = snap(T0, five_used=100, ordinary=False, reached="rate_limit_reached")
        self.store.apply_detection(initial, detect(None, initial), now=T0)
        ready = snap(T0 + H + 1, five_used=0, five_reset=T0 + 2 * H)
        detection = detect(self.store.get_baseline(), ready)
        applied = self.store.apply_detection(ready, detection, now=T0 + H + 1)
        self.assertEqual(applied.outcome, "suppressed_no_target")
        self.assertEqual(self.store.list_events()[0]["outcome"], "suppressed_no_target")
        self.targets()
        later = self.store.apply_detection(ready, detect(self.store.get_baseline(), ready), now=T0 + H + 10)
        self.assertEqual(later.delivery_ids, [])

    def test_pause_suppresses_during_wait_for_other_window(self):
        self.targets()
        initial = snap(T0, five_used=100, weekly_used=100, ordinary=False, reached="rate_limit_reached")
        self.store.apply_detection(initial, detect(None, initial), now=T0)
        # Baseline only marks exhausted in apply? Detector initial uses snapshot, yes both.
        one_back = snap(T0 + H + 1, five_used=0, five_reset=T0 + 2 * H, weekly_used=100, ordinary=False, reached="rate_limit_reached")
        first = self.store.apply_detection(one_back, detect(self.store.get_baseline(), one_back), now=T0 + H + 1)
        self.assertEqual(first.delivery_ids, [])
        self.store.set_paused(True)
        all_back = snap(T0 + W + 1, five_used=0, five_reset=T0 + 2 * H, weekly_used=0, weekly_reset=T0 + 2 * W)
        second = self.store.apply_detection(all_back, detect(self.store.get_baseline(), all_back), now=T0 + W + 1)
        self.assertEqual(second.outcome, "suppressed_paused")
        self.assertEqual(self.store.active_deliveries(), [])

    def test_existing_outstanding_delivery_blocks_stacking_but_other_target_can_send(self):
        self.targets()
        initial = snap(T0, five_used=100, ordinary=False, reached="rate_limit_reached")
        self.store.apply_detection(initial, detect(None, initial), now=T0)
        ready1 = snap(T0 + H + 1, five_used=0, five_reset=T0 + 2 * H)
        first = self.store.apply_detection(ready1, detect(self.store.get_baseline(), ready1), now=T0 + H + 1)
        first_delivery = self.store.get_delivery(first.delivery_ids[0])
        # Remove one target; remaining target still has an outstanding delivery.
        self.store.remove_target("00000000-0000-0000-0000-000000000001", T0 + H + 2)
        # Exhaust and recover a second time; the original pending_add is cancelled by remove,
        # so make a fresh target with an active delivery instead.
        self.targets(1)
        exhausted2 = snap(T0 + H + 10, five_used=100, five_reset=T0 + 2 * H, weekly_used=20, weekly_reset=T0 + W, ordinary=False, reached="rate_limit_reached")
        self.store.apply_detection(exhausted2, detect(self.store.get_baseline(), exhausted2), now=T0 + H + 10)
        # Mark the target's earlier delivery as actively queued to simulate one still outstanding.
        earlier = [d for d in self.store.active_deliveries() if d["target_thread_id"] == "00000000-0000-0000-0000-000000000000"][-1]
        self.store.update_delivery(earlier["id"], now=T0 + H + 10, state="queued", queued_at=T0 + H + 10)
        self.store.upsert_target("00000000-0000-0000-0000-000000000002", now=T0 + H + 10, name="新任务", cwd="C:/x", armed=True)
        ready2 = snap(T0 + 2 * H + 1, five_used=0, five_reset=T0 + 3 * H, weekly_used=20, weekly_reset=T0 + W)
        second = self.store.apply_detection(ready2, detect(self.store.get_baseline(), ready2), now=T0 + 2 * H + 1)
        self.assertEqual(len(second.delivery_ids), 1)
        new_delivery = self.store.get_delivery(second.delivery_ids[0])
        self.assertEqual(new_delivery["target_thread_id"], "00000000-0000-0000-0000-000000000002")
        self.assertEqual(self.store.list_events()[0]["outcome"], "delivery_created")

    def test_remove_cancels_only_unsubmitted_delivery(self):
        self.targets()
        initial = snap(T0, five_used=100, ordinary=False, reached="rate_limit_reached")
        self.store.apply_detection(initial, detect(None, initial), now=T0)
        ready = snap(T0 + H + 1, five_used=0, five_reset=T0 + 2 * H)
        applied = self.store.apply_detection(ready, detect(self.store.get_baseline(), ready), now=T0 + H + 1)
        target_id = "00000000-0000-0000-0000-000000000000"
        self.assertTrue(self.store.remove_target(target_id, T0 + H + 2))
        self.assertEqual(self.store.get_delivery(applied.delivery_ids[0])["state"], "cancelled")
        self.assertEqual(self.store.get_delivery(applied.delivery_ids[1])["state"], "pending_add")
        self.assertNotIn(target_id, self.store.armed_targets())
        self.assertTrue(self.store.get_target(target_id))


if __name__ == "__main__":
    unittest.main()

