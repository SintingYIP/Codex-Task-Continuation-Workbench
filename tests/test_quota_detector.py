from __future__ import annotations

import unittest

from codex_quota_continue.detector import detect
from codex_quota_continue.quota import (
    FIVE_HOUR,
    WEEKLY,
    QuotaDataError,
    QuotaSnapshot,
    Window,
    normalize_rate_limits,
)


T0 = 1_800_000_000
H = 18_000
W = 604_800


def snap(
    now: int,
    *,
    five_used: int = 20,
    five_reset: int = T0 + H,
    weekly_used: int = 10,
    weekly_reset: int = T0 + W,
    account: str | None = "acct-a",
    ordinary: bool | None = True,
    reached: str | None = None,
) -> QuotaSnapshot:
    return QuotaSnapshot(
        observed_at=now,
        account_ref=account,
        limit_id="codex",
        plan_type="plus",
        ordinary_usage_allowed=ordinary,
        spend_control_reached=False,
        rate_limit_reached_type=reached,
        windows={
            FIVE_HOUR: Window(FIVE_HOUR, 300, five_used, five_reset),
            WEEKLY: Window(WEEKLY, 10080, weekly_used, weekly_reset),
        },
    )


def baseline_exhausted_five(now: int = T0):
    result = detect(
        None,
        snap(now, five_used=100, five_reset=T0 + H, ordinary=False, reached="rate_limit_reached"),
    )
    return result.baseline


class QuotaNormalizationTests(unittest.TestCase):
    def fixture(self, **overrides):
        result = {
            "accountId": "private-account-id",
            "ordinaryUsageAllowed": True,
            "rateLimits": {"limitId": "codex", "primary": None, "secondary": None},
            "rateLimitsByLimitId": {
                "codex": {
                    "limitId": "codex",
                    "planType": "plus",
                    "primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": T0 + H},
                    "secondary": {"usedPercent": 16, "windowDurationMins": 10080, "resetsAt": T0 + W},
                    "spendControlReached": False,
                    "rateLimitReachedType": "rate_limit_reached",
                },
                "other": {
                    "limitId": "other",
                    "primary": {"usedPercent": 1, "windowDurationMins": 300, "resetsAt": T0 + H},
                    "secondary": {"usedPercent": 1, "windowDurationMins": 10080, "resetsAt": T0 + W},
                },
            },
        }
        result.update(overrides)
        return result

    def test_extracts_only_codex_and_hashes_account(self):
        normalized = normalize_rate_limits(self.fixture(), T0)
        self.assertEqual(normalized.limit_id, "codex")
        self.assertEqual(normalized.windows[FIVE_HOUR].used_percent, 100)
        self.assertEqual(normalized.windows[WEEKLY].used_percent, 16)
        self.assertNotEqual(normalized.account_ref, "private-account-id")
        self.assertEqual(len(normalized.account_ref or ""), 16)
        self.assertFalse(normalized.usable)

    def test_missing_window_is_rejected_not_guessed(self):
        broken = self.fixture()
        broken["rateLimitsByLimitId"]["codex"]["secondary"] = None
        with self.assertRaises(QuotaDataError):
            normalize_rate_limits(broken, T0)

    def test_unknown_duration_is_rejected(self):
        broken = self.fixture()
        broken["rateLimitsByLimitId"]["codex"]["primary"]["windowDurationMins"] = 301
        with self.assertRaises(QuotaDataError):
            normalize_rate_limits(broken, T0)


class DetectorTests(unittest.TestCase):
    def test_first_snapshot_only_establishes_baseline(self):
        result = detect(None, snap(T0, five_used=100, ordinary=False, reached="rate_limit_reached"))
        self.assertTrue(result.baseline_reinitialized)
        self.assertFalse(result.events)
        self.assertFalse(result.eligible_now)
        self.assertTrue(result.baseline["windows"][FIVE_HOUR]["exhausted"])

    def test_exhausted_five_hour_reset_at_boundary_triggers_once(self):
        base = baseline_exhausted_five()
        after = snap(
            T0 + H + 5,
            five_used=0,
            five_reset=T0 + 2 * H,
            weekly_reset=T0 + W,
        )
        result = detect(base, after)
        self.assertTrue(result.eligible_now)
        self.assertEqual(result.trigger_windows, [FIVE_HOUR])
        self.assertEqual([e.category for e in result.events], ["scheduled_reset"])
        self.assertEqual(result.events[0].scheduled_at, T0 + H)
        self.assertEqual(result.events[0].confirmed_at, T0 + H + 5)
        # Once the consumer has created a delivery it clears the credit; the
        # same observation must then be a no-op rather than a second trigger.
        consumed = result.baseline
        consumed["windows"][FIVE_HOUR]["pending_recovery"] = False
        consumed["windows"][FIVE_HOUR]["pending_event_id"] = None
        again = detect(consumed, after)
        self.assertFalse(again.eligible_now)
        self.assertFalse(again.events)

    def test_recovery_before_scheduled_time_is_recorded_but_not_sent(self):
        base = baseline_exhausted_five()
        after = snap(T0 + 50, five_used=0, five_reset=T0 + 60 + H)
        result = detect(base, after)
        self.assertFalse(result.eligible_now)
        self.assertEqual(result.events[0].category, "early_reset")
        self.assertFalse(result.events[0].trigger_candidate)
        self.assertFalse(result.baseline["windows"][FIVE_HOUR]["pending_recovery"])

    def test_same_timestamp_can_be_confirmed_by_fresh_available_snapshot(self):
        base = baseline_exhausted_five()
        after = snap(T0 + H + 1, five_used=0, five_reset=T0 + H)
        result = detect(base, after)
        self.assertTrue(result.eligible_now)
        self.assertEqual(result.events[0].category, "scheduled_reset")

    def test_boundary_without_server_recovery_never_sends(self):
        base = baseline_exhausted_five()
        stale = snap(T0 + H + 30, five_used=100, five_reset=T0 + H, ordinary=False, reached="rate_limit_reached")
        result = detect(base, stale)
        self.assertFalse(result.eligible_now)
        self.assertFalse(result.events)
        self.assertTrue(result.baseline["windows"][FIVE_HOUR]["exhausted"])

    def test_other_exhausted_window_defers_until_both_available(self):
        base = baseline_exhausted_five()
        base["windows"][WEEKLY]["exhausted"] = True
        base["windows"][WEEKLY]["used_percent"] = 100
        base["windows"][WEEKLY]["resets_at"] = T0 + W

        five_back = snap(
            T0 + H + 1,
            five_used=0,
            five_reset=T0 + 2 * H,
            weekly_used=100,
            weekly_reset=T0 + W,
            ordinary=False,
            reached="rate_limit_reached",
        )
        first = detect(base, five_back)
        self.assertFalse(first.eligible_now)
        self.assertTrue(first.baseline["windows"][FIVE_HOUR]["pending_recovery"])
        self.assertTrue(first.events[0].trigger_candidate)

        all_back = snap(
            T0 + W + 1,
            five_used=0,
            five_reset=T0 + 2 * H,
            weekly_used=0,
            weekly_reset=T0 + 2 * W,
        )
        second = detect(first.baseline, all_back)
        self.assertTrue(second.eligible_now)
        self.assertEqual(set(second.trigger_windows), {FIVE_HOUR, WEEKLY})

    def test_unused_window_rollover_is_recorded_only(self):
        base = detect(None, snap(T0)).baseline
        result = detect(base, snap(T0 + H + 1, five_used=0, five_reset=T0 + 2 * H))
        self.assertFalse(result.eligible_now)
        self.assertEqual([e.category for e in result.events], ["observed_rollover"])
        self.assertFalse(result.events[0].trigger_candidate)

    def test_rolling_timestamp_before_boundary_is_not_a_reset(self):
        base = detect(None, snap(T0)).baseline
        result = detect(base, snap(T0 + 100, five_used=30, five_reset=T0 + H + 100))
        self.assertFalse(result.events)
        self.assertFalse(result.eligible_now)
        self.assertIn("five_hour:schedule_shift", result.notes)
        self.assertEqual(result.baseline["windows"][FIVE_HOUR]["resets_at"], T0 + H + 100)

    def test_account_or_bucket_change_discards_recovery_credit(self):
        base = baseline_exhausted_five()
        result = detect(
            base,
            snap(T0 + H + 2, account="acct-b", five_used=0, five_reset=T0 + 2 * H),
        )
        self.assertTrue(result.baseline_reinitialized)
        self.assertFalse(result.eligible_now)
        self.assertFalse(result.events)
        self.assertFalse(result.baseline["windows"][FIVE_HOUR]["pending_recovery"])

    def test_false_permission_veto_keeps_credit_for_next_usable_snapshot(self):
        base = baseline_exhausted_five()
        after = snap(
            T0 + H + 1,
            five_used=0,
            five_reset=T0 + 2 * H,
            ordinary=False,
            reached="workspace_other_limit",
        )
        first = detect(base, after)
        self.assertFalse(first.eligible_now)
        self.assertTrue(first.baseline["windows"][FIVE_HOUR]["pending_recovery"])
        second = detect(first.baseline, snap(T0 + H + 2, five_used=0, five_reset=T0 + 2 * H))
        self.assertTrue(second.eligible_now)

    def test_re_exhaustion_clears_pending_recovery_credit(self):
        base = baseline_exhausted_five()
        first = detect(base, snap(T0 + H + 1, five_used=0, five_reset=T0 + 2 * H, weekly_used=100))
        self.assertTrue(first.baseline["windows"][FIVE_HOUR]["pending_recovery"])
        again = snap(
            T0 + H + 2,
            five_used=100,
            five_reset=T0 + 2 * H,
            weekly_used=100,
            ordinary=False,
            reached="rate_limit_reached",
        )
        second = detect(first.baseline, again)
        self.assertFalse(second.baseline["windows"][FIVE_HOUR]["pending_recovery"])


if __name__ == "__main__":
    unittest.main()
