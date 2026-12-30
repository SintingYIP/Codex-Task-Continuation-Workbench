"""Pure reset detector: no I/O, clocks, or Codex calls.

The detector compares fresh server snapshots.  A local clock reaching a reset
timestamp is never sufficient evidence by itself; a new server observation
must also show that the exhausted window is available again.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from .quota import FIVE_HOUR, KIND_LABELS, TRACKED_DURATIONS, WEEKLY, QuotaSnapshot


BASELINE_VERSION = 1
SKEW_SECONDS = 10
# A server timestamp can advance slightly without the window actually resetting
# (rolling-window behaviour).  This threshold is only used to classify an
# already-observed ordinary rollover; it can never create a send by itself.
ROLLOVER_ADVANCE_SECONDS = 60


@dataclass(frozen=True)
class ResetEvent:
    kind: str
    category: str
    scheduled_at: int | None
    confirmed_at: int
    used_before: int
    used_after: int
    resets_before: int
    resets_after: int
    trigger_candidate: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "category": self.category,
            "scheduled_at": self.scheduled_at,
            "confirmed_at": self.confirmed_at,
            "used_before": self.used_before,
            "used_after": self.used_after,
            "resets_before": self.resets_before,
            "resets_after": self.resets_after,
            "trigger_candidate": self.trigger_candidate,
            "detail": self.detail,
        }


@dataclass
class Detection:
    baseline: dict[str, Any]
    events: list[ResetEvent]
    eligible_now: bool
    trigger_windows: list[str]
    baseline_reinitialized: bool = False
    notes: list[str] = field(default_factory=list)


def _identity_parts(baseline: dict[str, Any]) -> tuple[Any, Any]:
    return baseline.get("account_ref"), baseline.get("limit_id")


def _new_window_record(snapshot: QuotaSnapshot, kind: str) -> dict[str, Any]:
    window = snapshot.windows[kind]
    return {
        "kind": kind,
        "duration_mins": window.duration_mins,
        "used_percent": window.used_percent,
        "resets_at": window.resets_at,
        "exhausted": window.exhausted,
        "exhausted_at": snapshot.observed_at if window.exhausted else None,
        "pending_recovery": False,
        "pending_event_id": None,
        "last_seen_at": snapshot.observed_at,
    }


def initial_baseline(snapshot: QuotaSnapshot) -> dict[str, Any]:
    return {
        "version": BASELINE_VERSION,
        "account_ref": snapshot.account_ref,
        "limit_id": snapshot.limit_id,
        "created_at": snapshot.observed_at,
        "updated_at": snapshot.observed_at,
        "windows": {kind: _new_window_record(snapshot, kind) for kind in TRACKED_DURATIONS},
    }


def detect(previous: dict[str, Any] | None, snapshot: QuotaSnapshot) -> Detection:
    """Compare two normalized observations and return reset observations.

    Only a window that was previously observed exhausted can create
    ``pending_recovery`` credit.  Such credit becomes ``eligible_now`` when the
    latest snapshot says all tracked Codex quota is usable.
    """

    if previous is None:
        return Detection(
            baseline=initial_baseline(snapshot),
            events=[],
            eligible_now=False,
            trigger_windows=[],
            baseline_reinitialized=True,
            notes=["initial_baseline"],
        )

    old_identity = _identity_parts(previous)
    new_identity = (snapshot.account_ref, snapshot.limit_id)
    if old_identity != new_identity:
        return Detection(
            baseline=initial_baseline(snapshot),
            events=[],
            eligible_now=False,
            trigger_windows=[],
            baseline_reinitialized=True,
            notes=["account_or_bucket_changed"],
        )

    baseline = deepcopy(previous)
    baseline["version"] = BASELINE_VERSION
    baseline["updated_at"] = snapshot.observed_at
    baseline.setdefault("windows", {})
    events: list[ResetEvent] = []
    notes: list[str] = []
    now = snapshot.observed_at

    for kind in TRACKED_DURATIONS:
        current = snapshot.windows[kind]
        old = baseline["windows"].get(kind)
        if not isinstance(old, dict) or old.get("duration_mins") != current.duration_mins:
            baseline["windows"][kind] = _new_window_record(snapshot, kind)
            notes.append(f"{kind}:baseline")
            continue

        previous_used = int(old.get("used_percent", 0))
        previous_resets = int(old.get("resets_at", 0))
        was_exhausted = bool(old.get("exhausted")) or previous_used >= 100
        pending = bool(old.get("pending_recovery"))
        pending_event_id = old.get("pending_event_id")
        new_record = dict(old)
        new_record.update(
            {
                "used_percent": current.used_percent,
                "resets_at": current.resets_at,
                "last_seen_at": now,
            }
        )

        if current.exhausted:
            new_record["exhausted"] = True
            if not was_exhausted:
                new_record["exhausted_at"] = now
                notes.append(f"{kind}:exhausted")
            new_record["pending_recovery"] = False
            new_record["pending_event_id"] = None
            baseline["windows"][kind] = new_record
            continue

        # Current window is not exhausted.
        new_record["exhausted"] = False
        new_record["exhausted_at"] = None
        advance = current.resets_at - previous_resets
        reached_old_boundary = now >= previous_resets - SKEW_SECONDS

        if was_exhausted:
            if advance < -SKEW_SECONDS:
                # Time went backwards for this window, or the backend returned
                # an unrelated schedule.  Never turn that into a send.
                category = "ambiguous_recovery"
                trigger = False
                detail = "新的 resetsAt 早于旧周期"
            elif not reached_old_boundary:
                category = "early_reset"
                trigger = False
                detail = "未到服务端原计划重置时间就恢复，可能是手动重置点数"
            else:
                category = "scheduled_reset"
                trigger = True
                detail = ""
            events.append(
                ResetEvent(
                    kind=kind,
                    category=category,
                    scheduled_at=previous_resets,
                    confirmed_at=now,
                    used_before=previous_used,
                    used_after=current.used_percent,
                    resets_before=previous_resets,
                    resets_after=current.resets_at,
                    trigger_candidate=trigger,
                    detail=detail,
                )
            )
            new_record["pending_recovery"] = trigger
            # A real new cycle gets a fresh database id later.  Non-trigger
            # recoveries never carry credit or an event id forward.
            new_record["pending_event_id"] = None
            baseline["windows"][kind] = new_record
            continue

        # Previously available and still available.  Record an ordinary
        # rollover only if the timestamp moved forward after the old boundary.
        if (
            reached_old_boundary
            and advance >= ROLLOVER_ADVANCE_SECONDS
        ):
            events.append(
                ResetEvent(
                    kind=kind,
                    category="observed_rollover",
                    scheduled_at=previous_resets,
                    confirmed_at=now,
                    used_before=previous_used,
                    used_after=current.used_percent,
                    resets_before=previous_resets,
                    resets_after=current.resets_at,
                    trigger_candidate=False,
                    detail="此前未观察到该窗口耗尽，只记录轮换",
                )
            )
        elif advance != 0:
            notes.append(f"{kind}:schedule_shift")

        # Credit earned during an earlier recovery survives ordinary usage and
        # rolling timestamp changes until it is consumed or the window exhausts.
        new_record["pending_recovery"] = pending
        new_record["pending_event_id"] = pending_event_id if pending else None
        baseline["windows"][kind] = new_record

    trigger_windows = [
        kind
        for kind in TRACKED_DURATIONS
        if baseline["windows"].get(kind, {}).get("pending_recovery")
    ]
    eligible_now = bool(trigger_windows) and snapshot.usable
    if trigger_windows and not snapshot.usable:
        notes.append("recovery_waiting_for_usable_quota")

    return Detection(
        baseline=baseline,
        events=events,
        eligible_now=eligible_now,
        trigger_windows=trigger_windows,
        notes=notes,
    )


def baseline_windows(baseline: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not isinstance(baseline, dict):
        return {}
    windows = baseline.get("windows")
    return windows if isinstance(windows, dict) else {}


def label_for(kind: str) -> str:
    return KIND_LABELS.get(kind, kind)

