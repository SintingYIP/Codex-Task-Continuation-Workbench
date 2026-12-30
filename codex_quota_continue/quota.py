"""Normalize the account/rateLimits/read response from Codex app-server."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any


FIVE_HOUR = "five_hour"
WEEKLY = "weekly"
TRACKED_DURATIONS = {FIVE_HOUR: 300, WEEKLY: 10080}
KIND_LABELS = {FIVE_HOUR: "5 小时", WEEKLY: "周"}


class QuotaDataError(ValueError):
    """The server returned something we cannot safely interpret."""


@dataclass(frozen=True)
class Window:
    kind: str
    duration_mins: int
    used_percent: int
    resets_at: int

    @property
    def exhausted(self) -> bool:
        return self.used_percent >= 100

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "duration_mins": self.duration_mins,
            "used_percent": self.used_percent,
            "resets_at": self.resets_at,
        }


@dataclass(frozen=True)
class QuotaSnapshot:
    observed_at: int
    account_ref: str | None
    limit_id: str
    plan_type: str | None
    ordinary_usage_allowed: bool | None
    spend_control_reached: bool | None
    rate_limit_reached_type: str | None
    windows: dict[str, Window]

    @property
    def quantitatively_available(self) -> bool:
        return all(not window.exhausted for window in self.windows.values())

    @property
    def usable(self) -> bool:
        """Whether the backend currently permits ordinary included usage.

        ``ordinaryUsageAllowed`` is nullable for compatibility.  A false value
        and explicit spend/rate-limit signals always veto dispatch.  When the
        field is unavailable we rely on the actual, freshly observed window
        percentages rather than on a timestamp alone.
        """

        if self.ordinary_usage_allowed is False:
            return False
        if self.spend_control_reached is True:
            return False
        if self.rate_limit_reached_type is not None:
            return False
        return self.quantitatively_available

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "observed_at": self.observed_at,
            "account_ref": self.account_ref,
            "limit_id": self.limit_id,
            "plan_type": self.plan_type,
            "ordinary_usage_allowed": self.ordinary_usage_allowed,
            "spend_control_reached": self.spend_control_reached,
            "rate_limit_reached_type": self.rate_limit_reached_type,
            "windows": {kind: window.to_dict() for kind, window in self.windows.items()},
            "usable": self.usable,
        }


def _as_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise QuotaDataError(f"{field} 不是整数")
    return value


def _parse_window(raw: Any, label: str) -> Window:
    if not isinstance(raw, dict):
        raise QuotaDataError(f"{label} 窗口缺失")
    duration = _as_int(raw.get("windowDurationMins"), f"{label}.windowDurationMins")
    kind = next((name for name, minutes in TRACKED_DURATIONS.items() if minutes == duration), None)
    if kind is None:
        raise QuotaDataError(f"未识别的窗口时长: {duration}")
    used = _as_int(raw.get("usedPercent"), f"{label}.usedPercent")
    if used < 0:
        raise QuotaDataError(f"{label}.usedPercent 为负数")
    resets_at = _as_int(raw.get("resetsAt"), f"{label}.resetsAt")
    if resets_at <= 0:
        raise QuotaDataError(f"{label}.resetsAt 无效")
    return Window(kind=kind, duration_mins=duration, used_percent=used, resets_at=resets_at)


def _account_reference(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def normalize_rate_limits(result: Any, observed_at: int) -> QuotaSnapshot:
    """Extract only the default Codex bucket and its 5-hour/weekly windows."""

    if not isinstance(result, dict):
        raise QuotaDataError("额度响应不是对象")
    legacy = result.get("rateLimits")
    by_id = result.get("rateLimitsByLimitId")
    bucket: Any = None

    if isinstance(by_id, dict) and by_id:
        candidate = by_id.get("codex")
        if isinstance(candidate, dict):
            bucket = candidate
        elif isinstance(legacy, dict) and legacy.get("limitId") == "codex":
            bucket = legacy
    elif isinstance(legacy, dict):
        # Some local/older servers only expose the backward-compatible view.
        if legacy.get("limitId") in (None, "codex"):
            bucket = legacy

    if not isinstance(bucket, dict):
        raise QuotaDataError("没有默认 Codex 额度桶")

    windows: dict[str, Window] = {}
    for slot in ("primary", "secondary"):
        window = _parse_window(bucket.get(slot), f"{slot}")
        if window.kind in windows:
            raise QuotaDataError("两个额度槽对应了同一个窗口时长")
        windows[window.kind] = window

    if set(windows) != set(TRACKED_DURATIONS):
        raise QuotaDataError("额度响应没有同时包含 5 小时和周窗口")

    plan_type = bucket.get("planType")
    ordinary = result.get("ordinaryUsageAllowed")
    spend_reached = bucket.get("spendControlReached")
    reached_type = bucket.get("rateLimitReachedType")
    limit_id = bucket.get("limitId") or "codex"
    if not isinstance(limit_id, str):
        raise QuotaDataError("limitId 无效")

    return QuotaSnapshot(
        observed_at=observed_at,
        account_ref=_account_reference(result.get("accountId")),
        limit_id=limit_id,
        plan_type=plan_type if isinstance(plan_type, str) else None,
        ordinary_usage_allowed=ordinary if isinstance(ordinary, bool) else None,
        spend_control_reached=spend_reached if isinstance(spend_reached, bool) else None,
        rate_limit_reached_type=reached_type if isinstance(reached_type, str) else None,
        windows=windows,
    )

