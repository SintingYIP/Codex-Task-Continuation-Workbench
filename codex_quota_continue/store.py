"""Durable state for the watcher and command-line front end."""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .detector import Detection
from .quota import QuotaSnapshot


MESSAGE_TEXT = "继续"
ACTIVE_DELIVERY_STATES = (
    "pending_add",
    "adding_unknown",
    "queued",
    "retry_wait",
    "needs_review",
    "failed_permanent",
)


@dataclass
class ApplyResult:
    event_ids: list[int]
    delivery_ids: list[int]
    outcome: str


class Store:
    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "state.sqlite3"
        self.conn = sqlite3.connect(
            self.path,
            timeout=10,
            isolation_level=None,
            check_same_thread=False,
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=10000")
        self.conn.execute("PRAGMA foreign_keys=ON")
        # WAL allows the CLI to read status while the watcher is running.
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self._create_schema()

    def _create_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS targets (
                thread_id TEXT PRIMARY KEY,
                name TEXT,
                cwd TEXT,
                armed INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                last_validated_at INTEGER,
                last_error TEXT
            );
            CREATE TABLE IF NOT EXISTS reset_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                category TEXT NOT NULL,
                scheduled_at INTEGER,
                confirmed_at INTEGER NOT NULL,
                used_before INTEGER NOT NULL,
                used_after INTEGER NOT NULL,
                resets_before INTEGER NOT NULL,
                resets_after INTEGER NOT NULL,
                trigger_candidate INTEGER NOT NULL DEFAULT 0,
                outcome TEXT NOT NULL,
                detail TEXT
            );
            CREATE INDEX IF NOT EXISTS reset_events_confirmed
                ON reset_events(confirmed_at DESC, id DESC);
            CREATE TABLE IF NOT EXISTS deliveries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                target_thread_id TEXT NOT NULL,
                message TEXT NOT NULL,
                client_message_id TEXT NOT NULL UNIQUE,
                state TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at INTEGER,
                queued_submission_id TEXT,
                last_error_code TEXT,
                last_error TEXT,
                accepted_at INTEGER,
                verified_at INTEGER,
                baseline_user_ids TEXT,
                baseline_queue_ids TEXT,
                last_attempt_at INTEGER,
                queued_at INTEGER,
                matched_item_id TEXT,
                FOREIGN KEY(target_thread_id) REFERENCES targets(thread_id)
            );
            CREATE INDEX IF NOT EXISTS deliveries_target_state
                ON deliveries(target_thread_id, state);
            CREATE TABLE IF NOT EXISTS delivery_events (
                delivery_id INTEGER NOT NULL,
                event_id INTEGER NOT NULL,
                PRIMARY KEY(delivery_id, event_id),
                FOREIGN KEY(delivery_id) REFERENCES deliveries(id),
                FOREIGN KEY(event_id) REFERENCES reset_events(id)
            );
            """
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO settings(key,value) VALUES('paused','0')"
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO settings(key,value) VALUES('poll_seconds','60')"
        )

    def close(self) -> None:
        self.conn.close()

    # ---------- settings and targets ----------

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def get_json(self, key: str) -> Any:
        raw = self.get_setting(key)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None

    def set_json(self, key: str, value: Any) -> None:
        self.set_setting(key, json.dumps(value, ensure_ascii=False, separators=(",", ":")))

    def paused(self) -> bool:
        return self.get_setting("paused", "0") == "1"

    def set_paused(self, paused: bool) -> None:
        self.set_setting("paused", "1" if paused else "0")

    def poll_seconds(self) -> int:
        try:
            value = int(self.get_setting("poll_seconds", "60") or "60")
        except ValueError:
            value = 60
        return max(10, min(value, 300))

    def upsert_target(
        self,
        thread_id: str,
        *,
        now: int,
        name: str | None = None,
        cwd: str | None = None,
        armed: bool = True,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO targets(thread_id,name,cwd,armed,created_at,updated_at,last_validated_at,last_error)
            VALUES(?,?,?,?,?,?,?,NULL)
            ON CONFLICT(thread_id) DO UPDATE SET
                name=excluded.name, cwd=excluded.cwd, armed=excluded.armed,
                updated_at=excluded.updated_at, last_validated_at=excluded.last_validated_at,
                last_error=NULL
            """,
            (thread_id, name, cwd, 1 if armed else 0, now, now, now),
        )

    def set_target_armed(self, thread_id: str, armed: bool, now: int) -> bool:
        cur = self.conn.execute(
            "UPDATE targets SET armed=?,updated_at=? WHERE thread_id=?",
            (1 if armed else 0, now, thread_id),
        )
        return cur.rowcount > 0

    def target_error(self, thread_id: str, now: int, message: str | None) -> None:
        self.conn.execute(
            "UPDATE targets SET last_error=?,updated_at=? WHERE thread_id=?",
            (message, now, thread_id),
        )

    def list_targets(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM targets WHERE armed=1 ORDER BY created_at,thread_id"
        ).fetchall()
        return [dict(row) for row in rows]

    def armed_targets(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT thread_id FROM targets WHERE armed=1 ORDER BY created_at,thread_id"
        ).fetchall()
        return [row["thread_id"] for row in rows]

    def get_target(self, thread_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM targets WHERE thread_id=?", (thread_id,)).fetchone()
        return dict(row) if row else None

    def rename_target(self, thread_id: str, name: str, now: int) -> bool:
        cur = self.conn.execute(
            "UPDATE targets SET name=?,updated_at=? WHERE thread_id=? AND armed=1",
            (name, now, thread_id),
        )
        return cur.rowcount > 0

    def remove_target(self, thread_id: str, now: int | None = None) -> bool:
        """Remove from automatic sending while retaining targets referenced by history."""

        now = int(now if now is not None else 0)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            cur = self.conn.execute(
                "UPDATE targets SET armed=0,updated_at=?,last_error=NULL WHERE thread_id=? AND armed=1",
                (now, thread_id),
            )
            if cur.rowcount and now:
                # An intent that has not yet been submitted can be withdrawn.
                # Already-submitted state is reconciled, never recalled blindly.
                self.conn.execute(
                    """
                    UPDATE deliveries SET state='cancelled',updated_at=?,
                        next_attempt_at=NULL,last_error_code='target_removed',
                        last_error='目标已从自动发送名单移除，尚未发送的投递已取消'
                    WHERE target_thread_id=? AND state IN ('pending_add','retry_wait')
                    """,
                    (now, thread_id),
                )
            self.conn.execute("COMMIT")
            return cur.rowcount > 0
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    # ---------- observations ----------

    def get_baseline(self) -> dict[str, Any] | None:
        value = self.get_json("baseline")
        return value if isinstance(value, dict) else None

    def set_health(self, **fields: Any) -> None:
        current = self.get_json("health")
        if not isinstance(current, dict):
            current = {}
        current.update(fields)
        self.set_json("health", current)
        self.set_setting("heartbeat_at", str(fields.get("heartbeat_at", 0)))

    def get_health(self) -> dict[str, Any]:
        value = self.get_json("health")
        return value if isinstance(value, dict) else {}

    def last_snapshot(self) -> dict[str, Any] | None:
        value = self.get_json("last_snapshot")
        return value if isinstance(value, dict) else None

    def apply_detection(
        self,
        snapshot: QuotaSnapshot,
        detection: Detection,
        *,
        now: int,
    ) -> ApplyResult:
        """Persist a reset observation and create zero or more sends atomically."""

        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            baseline = detection.baseline
            inserted: list[tuple[int, Any]] = []
            for event in detection.events:
                outcome = "recorded_only"
                if event.trigger_candidate:
                    outcome = "credit_pending"
                cur = conn.execute(
                    """
                    INSERT INTO reset_events(
                        kind,category,scheduled_at,confirmed_at,used_before,used_after,
                        resets_before,resets_after,trigger_candidate,outcome,detail
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        event.kind,
                        event.category,
                        event.scheduled_at,
                        event.confirmed_at,
                        event.used_before,
                        event.used_after,
                        event.resets_before,
                        event.resets_after,
                        1 if event.trigger_candidate else 0,
                        outcome,
                        event.detail,
                    ),
                )
                event_id = int(cur.lastrowid)
                inserted.append((event_id, event))
                if event.trigger_candidate and event.category == "scheduled_reset":
                    record = baseline.get("windows", {}).get(event.kind)
                    if isinstance(record, dict) and record.get("pending_recovery"):
                        record["pending_event_id"] = event_id

            armed = self.armed_targets()
            paused = self.paused()
            delivery_ids: list[int] = []
            outcome = "recorded"

            pending_ids: list[int] = []
            for kind in detection.trigger_windows:
                record = baseline.get("windows", {}).get(kind)
                if isinstance(record, dict) and isinstance(record.get("pending_event_id"), int):
                    pending_ids.append(int(record["pending_event_id"]))
            pending_ids = sorted(set(pending_ids))

            def suppress(decision: str) -> None:
                nonlocal outcome
                outcome = decision
                for event_id in pending_ids:
                    conn.execute(
                        "UPDATE reset_events SET outcome=? WHERE id=? AND outcome='credit_pending'",
                        (decision, event_id),
                    )
                for kind in detection.trigger_windows:
                    record = baseline.get("windows", {}).get(kind)
                    if isinstance(record, dict):
                        record["pending_recovery"] = False
                        record["pending_event_id"] = None

            if detection.trigger_windows and paused:
                suppress("suppressed_paused")
            elif detection.trigger_windows and not armed:
                suppress("suppressed_no_target")
            elif detection.eligible_now:
                for target_id in armed:
                    active = conn.execute(
                        "SELECT id FROM deliveries WHERE target_thread_id=? AND state IN (%s) LIMIT 1"
                        % ",".join("?" for _ in ACTIVE_DELIVERY_STATES),
                        (target_id, *ACTIVE_DELIVERY_STATES),
                    ).fetchone()
                    if active is not None:
                        continue
                    client_message_id = str(uuid.uuid4())
                    cur = conn.execute(
                        """
                        INSERT INTO deliveries(
                            created_at,updated_at,target_thread_id,message,client_message_id,
                            state,attempts,next_attempt_at
                        ) VALUES(?,?,?,?,?,?,0,?)
                        """,
                        (now, now, target_id, MESSAGE_TEXT, client_message_id, "pending_add", now),
                    )
                    delivery_id = int(cur.lastrowid)
                    delivery_ids.append(delivery_id)
                    for event_id in pending_ids:
                        conn.execute(
                            "INSERT OR IGNORE INTO delivery_events(delivery_id,event_id) VALUES(?,?)",
                            (delivery_id, event_id),
                        )
                if delivery_ids:
                    outcome = "delivery_created"
                    for event_id in pending_ids:
                        conn.execute(
                            "UPDATE reset_events SET outcome='delivery_created' WHERE id=?",
                            (event_id,),
                        )
                else:
                    outcome = "suppressed_outstanding"
                    for event_id in pending_ids:
                        conn.execute(
                            "UPDATE reset_events SET outcome='suppressed_outstanding' WHERE id=?",
                            (event_id,),
                        )
                for kind in detection.trigger_windows:
                    record = baseline.get("windows", {}).get(kind)
                    if isinstance(record, dict):
                        record["pending_recovery"] = False
                        record["pending_event_id"] = None
            # Otherwise we are armed and waiting until every tracked window is
            # usable.  Keep pending credit so the next fresh snapshot can act.

            baseline["updated_at"] = now
            conn.execute(
                "UPDATE settings SET value=? WHERE key='baseline'",
                (json.dumps(baseline, ensure_ascii=False, separators=(",", ":")),),
            )
            if conn.execute("SELECT 1 FROM settings WHERE key='baseline'").fetchone() is None:
                conn.execute(
                    "INSERT INTO settings(key,value) VALUES('baseline',?)",
                    (json.dumps(baseline, ensure_ascii=False, separators=(",", ":")),),
                )
            conn.execute(
                "INSERT INTO settings(key,value) VALUES('last_snapshot',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(snapshot.to_public_dict(), ensure_ascii=False, separators=(",", ":")),),
            )
            conn.execute("COMMIT")
            return ApplyResult(
                event_ids=[item[0] for item in inserted],
                delivery_ids=delivery_ids,
                outcome=outcome,
            )
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    # ---------- deliveries ----------

    def get_delivery(self, delivery_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM deliveries WHERE id=?", (delivery_id,)).fetchone()
        return dict(row) if row else None

    def list_deliveries(self, *, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM deliveries ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(row) for row in rows]

    def active_deliveries(self, target_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM deliveries WHERE state IN (%s)" % ",".join("?" for _ in ACTIVE_DELIVERY_STATES)
        params: list[Any] = list(ACTIVE_DELIVERY_STATES)
        if target_id is not None:
            sql += " AND target_thread_id=?"
            params.append(target_id)
        sql += " ORDER BY id"
        return [dict(row) for row in self.conn.execute(sql, params).fetchall()]

    def update_delivery(self, delivery_id: int, *, now: int, **fields: Any) -> None:
        allowed = {
            "state",
            "attempts",
            "next_attempt_at",
            "queued_submission_id",
            "last_error_code",
            "last_error",
            "accepted_at",
            "verified_at",
            "baseline_user_ids",
            "baseline_queue_ids",
            "last_attempt_at",
            "queued_at",
            "matched_item_id",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown delivery fields: {sorted(unknown)}")
        fields["updated_at"] = now
        assignments = ",".join(f"{key}=?" for key in fields)
        values = list(fields.values()) + [delivery_id]
        self.conn.execute(f"UPDATE deliveries SET {assignments} WHERE id=?", values)

    def delivery_event_ids(self, delivery_id: int) -> list[int]:
        rows = self.conn.execute(
            "SELECT event_id FROM delivery_events WHERE delivery_id=? ORDER BY event_id",
            (delivery_id,),
        ).fetchall()
        return [int(row["event_id"]) for row in rows]

    def event_deliveries(self, event_id: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT d.* FROM deliveries d
            JOIN delivery_events de ON de.delivery_id=d.id
            WHERE de.event_id=? ORDER BY d.id
            """,
            (event_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_events(self, *, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM reset_events ORDER BY confirmed_at DESC,id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]

    def pending_event_ids(self) -> list[int]:
        rows = self.conn.execute(
            "SELECT id FROM reset_events WHERE trigger_candidate=1 AND outcome='credit_pending'"
        ).fetchall()
        return [int(row["id"]) for row in rows]

    def resolve_delivery(self, delivery_id: int, action: str, now: int) -> None:
        """Manual resolution for an ambiguous delivery.

        ``delivered`` records the user's confirmation; ``retry`` clears a
        terminal/needs-review state so the same idempotency key is submitted
        again; ``cancel`` only stops automation and never retracts a message.
        """

        delivery = self.get_delivery(delivery_id)
        if delivery is None:
            raise KeyError(f"delivery {delivery_id} not found")
        if action == "delivered":
            self.update_delivery(
                delivery_id,
                now=now,
                state="delivered",
                verified_at=now,
                next_attempt_at=None,
                last_error=None,
                last_error_code=None,
            )
        elif action == "retry":
            if delivery["state"] not in ("needs_review", "failed_permanent", "retry_wait"):
                raise ValueError("只有待核对、失败或等待重试的投递可以手动重试")
            self.update_delivery(
                delivery_id,
                now=now,
                state="pending_add",
                next_attempt_at=now,
                last_error=None,
                last_error_code=None,
            )
        elif action == "cancel":
            self.update_delivery(
                delivery_id,
                now=now,
                state="cancelled",
                next_attempt_at=None,
            )
        else:
            raise ValueError("action 必须是 delivered、retry 或 cancel")


def get_json_field(row: dict[str, Any], key: str, default: Any = None) -> Any:
    value = row.get(key)
    if value is None:
        return default
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return default
