"""SQLite-backed persistence for scheduled tasks and run logs."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

_CREATE_TASKS_TABLE = """\
CREATE TABLE IF NOT EXISTS scheduled_tasks (
    id              TEXT PRIMARY KEY,
    prompt          TEXT    NOT NULL,
    schedule_type   TEXT    NOT NULL,
    schedule_value  TEXT    NOT NULL,
    context_mode    TEXT    NOT NULL DEFAULT 'isolated',
    status          TEXT    NOT NULL DEFAULT 'active',
    next_run        TEXT,
    last_run        TEXT,
    agent           TEXT    NOT NULL DEFAULT 'simple',
    tools           TEXT    NOT NULL DEFAULT '',
    metadata        TEXT    NOT NULL DEFAULT '{}',
    priority        INTEGER NOT NULL DEFAULT 3,
    deadline        TEXT
);
"""

#: Task columns added after the first release. Existing databases are
#: migrated in place with ``ALTER TABLE ... ADD COLUMN``; every addition
#: carries a DEFAULT so SQLite can add it to a non-empty table.
_TASK_COLUMNS: Dict[str, str] = {
    "priority": "INTEGER NOT NULL DEFAULT 3",
    "deadline": "TEXT",
}

_CREATE_LOGS_TABLE = """\
CREATE TABLE IF NOT EXISTS task_run_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT    NOT NULL,
    started_at  TEXT    NOT NULL,
    finished_at TEXT,
    success     INTEGER NOT NULL DEFAULT 0,
    result      TEXT    NOT NULL DEFAULT '',
    error       TEXT    NOT NULL DEFAULT ''
);
"""

_CREATE_NOTIFICATIONS_TABLE = """\
CREATE TABLE IF NOT EXISTS deferred_notifications (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id       TEXT    NOT NULL DEFAULT '',
    created_at    TEXT    NOT NULL,
    deliver_after TEXT    NOT NULL,
    title         TEXT    NOT NULL DEFAULT '',
    body          TEXT    NOT NULL DEFAULT '',
    delivered_at  TEXT
);
"""

# Delivery tracking added after the first release. Existing databases are
# migrated in place with ``ALTER TABLE ... ADD COLUMN``; SQLite accepts a
# NOT NULL column here only because every addition carries a DEFAULT.
_NOTIFICATION_COLUMNS: Dict[str, str] = {
    "dedupe_key": "TEXT",
    "channel": "TEXT NOT NULL DEFAULT 'log'",
    "recipient": "TEXT NOT NULL DEFAULT ''",
    "account": "TEXT NOT NULL DEFAULT ''",
    "status": "TEXT NOT NULL DEFAULT 'pending'",
    "attempts": "INTEGER NOT NULL DEFAULT 0",
    "last_attempt_at": "TEXT",
    "next_attempt_at": "TEXT",
    "last_error": "TEXT NOT NULL DEFAULT ''",
    "provider_message_id": "TEXT NOT NULL DEFAULT ''",
    "sent_at": "TEXT",
    # Idempotency key persisted *before* transmission, so a retry of the same
    # notification occurrence reuses it and the bridge can recognise the repeat.
    "client_id": "TEXT NOT NULL DEFAULT ''",
    # The gateway approval that gated this send, when one was required.
    "approval_id": "TEXT NOT NULL DEFAULT ''",
    "auth_decision": "TEXT NOT NULL DEFAULT ''",
    # Authorization context: who decided, when, why and the correlation id
    # that ties the verdict to the gateway's approval/audit record.
    "auth_actor": "TEXT NOT NULL DEFAULT ''",
    "auth_decided_at": "TEXT NOT NULL DEFAULT ''",
    "auth_reason": "TEXT NOT NULL DEFAULT ''",
    "auth_correlation_id": "TEXT NOT NULL DEFAULT ''",
    # When the bridge acknowledged the send (distinct from provider delivery).
    "ack_at": "TEXT",
    "uncertain_at": "TEXT",
}

_CREATE_NOTIFICATION_DEDUPE_INDEX = """\
CREATE UNIQUE INDEX IF NOT EXISTS deferred_notifications_dedupe
    ON deferred_notifications (dedupe_key)
    WHERE dedupe_key IS NOT NULL;
"""

#: Append-only authorization history. The notification row carries the latest
#: verdict, while this table preserves every distinct verdict for audit. The
#: unique index makes recording the same verdict twice idempotent without
#: losing a later, different decision.
_CREATE_AUTH_EVENTS_TABLE = """\
CREATE TABLE IF NOT EXISTS notification_auth_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    notification_id INTEGER NOT NULL,
    decision        TEXT    NOT NULL,
    actor           TEXT    NOT NULL DEFAULT '',
    reason          TEXT    NOT NULL DEFAULT '',
    correlation_id  TEXT    NOT NULL DEFAULT '',
    created_at      TEXT    NOT NULL
);
"""

_CREATE_AUTH_EVENTS_INDEX = """\
CREATE UNIQUE INDEX IF NOT EXISTS notification_auth_events_once
    ON notification_auth_events
    (notification_id, decision, correlation_id);
"""

#: Retry attempts repeat the same verdict at a new time. The index above is
#: deliberately independent of ``created_at`` so history records each distinct
#: authorization fact once; the first occurrence keeps its original timestamp.
_DEDUPE_AUTH_EVENTS = """\
DELETE FROM notification_auth_events
 WHERE id NOT IN (
   SELECT MIN(id) FROM notification_auth_events
    GROUP BY notification_id, decision, correlation_id
 );
"""

#: Only the gateway's own vocabulary is a valid authorization verdict. An
#: arbitrary string must never be stored as an authorization outcome.
AUTH_DECISIONS = frozenset(
    {"approval-required", "allowed", "denied", "expired", "revoked"}
)

#: Delivery states that still need the scheduler's attention. ``uncertain``
#: is included deliberately: a send whose acknowledgement was lost may or may
#: not have arrived, so the row must stay visible instead of disappearing into
#: an assumed success or an assumed failure.
PENDING_NOTIFICATION_STATUSES = (
    "pending",
    "sending",
    "retrying",
    "pending_approval",
    "uncertain",
)

#: States a send may be claimed from. ``pending_approval`` is claimable once its
#: backoff elapses so a granted approval can release the held notification.
_CLAIMABLE_NOTIFICATION_STATUSES = ("pending", "retrying", "pending_approval")

_INSERT_TASK = """\
INSERT OR REPLACE INTO scheduled_tasks
    (id, prompt, schedule_type, schedule_value, context_mode,
     status, next_run, last_run, agent, tools, metadata, priority, deadline)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_INSERT_LOG = """\
INSERT INTO task_run_logs
    (task_id, started_at, finished_at, success, result, error)
VALUES (?, ?, ?, ?, ?, ?)
"""


def _task_priority(task: Dict[str, Any]) -> int:
    """Return a storable priority for *task*, defaulting to routine work."""
    try:
        return int(task.get("priority", 3))
    except (TypeError, ValueError):
        return 3


class SchedulerStore:
    """SQLite CRUD store for scheduled tasks and their run logs."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(_CREATE_TASKS_TABLE)
        self._conn.execute(_CREATE_LOGS_TABLE)
        self._conn.execute(_CREATE_NOTIFICATIONS_TABLE)
        self._conn.execute(_CREATE_AUTH_EVENTS_TABLE)
        # Earlier builds indexed on created_at, which let retries duplicate the
        # same verdict. Collapse those rows before recreating the index.
        self._conn.execute("DROP INDEX IF EXISTS notification_auth_events_once")
        self._conn.execute(_DEDUPE_AUTH_EVENTS)
        self._conn.execute(_CREATE_AUTH_EVENTS_INDEX)
        self._migrate_notifications()
        self._migrate_tasks()
        self._conn.commit()

    # -- Task CRUD -----------------------------------------------------------

    def save_task(self, task: Dict[str, Any]) -> None:
        """Insert or replace a scheduled task record."""
        self._conn.execute(
            _INSERT_TASK,
            (
                task["id"],
                task["prompt"],
                task["schedule_type"],
                task["schedule_value"],
                task.get("context_mode", "isolated"),
                task.get("status", "active"),
                task.get("next_run"),
                task.get("last_run"),
                task.get("agent", "simple"),
                task.get("tools", ""),
                json.dumps(task.get("metadata", {})),
                _task_priority(task),
                task.get("deadline"),
            ),
        )
        self._conn.commit()

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve a single task by ID, or ``None`` if not found."""
        row = self._conn.execute(
            "SELECT * FROM scheduled_tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            return None
        return self._row_to_dict(row)

    def list_tasks(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        """Return all tasks, optionally filtered by *status*."""
        if status is not None:
            rows = self._conn.execute(
                "SELECT * FROM scheduled_tasks WHERE status = ?", (status,)
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT * FROM scheduled_tasks").fetchall()
        return [self._row_to_dict(r) for r in rows]

    def get_due_tasks(self, now_iso: str) -> List[Dict[str, Any]]:
        """Return due tasks, highest priority first, overdue before on-time.

        Ordering is (priority, has-deadline, deadline, next_run). A priority
        lane therefore always runs to completion before a lower one starts,
        and within a lane a task that missed its deadline is picked first. The
        caller still decides admission and fairness; this is only the queue
        order, so a database written by an older build behaves identically
        once ``priority`` defaults to 3 for every row.
        """
        rows = self._conn.execute(
            "SELECT * FROM scheduled_tasks WHERE status = 'active' "
            "AND next_run IS NOT NULL AND next_run <= ? "
            "ORDER BY priority ASC, "
            "CASE WHEN deadline IS NULL THEN 1 ELSE 0 END ASC, "
            "deadline ASC, next_run ASC",
            (now_iso,),
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def claim_task(self, task_id: str, now_iso: str) -> bool:
        """Atomically claim a due task for execution.

        Two runners over the same database (a restarted server beside a timer,
        two overlapping ticks) can both observe the same due row. Only the
        caller whose conditional UPDATE matches may execute it, so a task is
        never run twice for one occurrence. ``last_run`` is stamped here as
        well: a crash after the claim is recovered by ``recover`` rather than
        by running the same occurrence again.
        """
        cursor = self._conn.execute(
            "UPDATE scheduled_tasks SET status = 'running', last_run = ? "
            "WHERE id = ? AND status = 'active' "
            "AND next_run IS NOT NULL AND next_run <= ?",
            (now_iso, str(task_id), now_iso),
        )
        self._conn.commit()
        return (cursor.rowcount or 0) == 1

    def count_by_priority(self) -> Dict[str, Dict[str, int]]:
        """Return ``{status: {priority: count}}`` for diagnostics."""
        rows = self._conn.execute(
            "SELECT status, priority, COUNT(*) AS total FROM scheduled_tasks "
            "GROUP BY status, priority"
        ).fetchall()
        counts: Dict[str, Dict[str, int]] = {}
        for row in rows:
            status = str(row["status"])
            counts.setdefault(status, {})[str(int(row["priority"]))] = int(row["total"])
        return counts

    def update_task(self, task: Dict[str, Any]) -> None:
        """Update an existing task (same as save_task — uses INSERT OR REPLACE)."""
        self.save_task(task)

    def delete_task(self, task_id: str) -> None:
        """Delete a task by ID."""
        self._conn.execute("DELETE FROM scheduled_tasks WHERE id = ?", (task_id,))
        self._conn.commit()

    # -- Run logs ------------------------------------------------------------

    def log_run(
        self,
        task_id: str,
        started_at: str,
        finished_at: str,
        success: bool,
        result: str = "",
        error: str = "",
    ) -> None:
        """Record a single execution of a task."""
        self._conn.execute(
            _INSERT_LOG,
            (task_id, started_at, finished_at, int(success), result, error),
        )
        self._conn.commit()

    def get_run_logs(self, task_id: str, limit: int = 10) -> List[Dict[str, Any]]:
        """Return the most recent run logs for *task_id*."""
        rows = self._conn.execute(
            "SELECT * FROM task_run_logs WHERE task_id = ? ORDER BY id DESC LIMIT ?",
            (task_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    # -- Deferred notifications ----------------------------------------------

    def add_notification(
        self,
        *,
        task_id: str = "",
        title: str = "",
        body: str = "",
        deliver_after: str,
        created_at: Optional[str] = None,
        dedupe_key: Optional[str] = None,
        channel: str = "log",
        recipient: str = "",
        account: str = "",
    ) -> int:
        """Record a notification, delivered or held until *deliver_after*.

        With a *dedupe_key* the insert is idempotent: the same scheduled
        occurrence cannot create a second notification, even across a restart,
        and the existing row's id is returned.
        """
        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO deferred_notifications "
            "(task_id, created_at, deliver_after, title, body, dedupe_key,"
            " channel, recipient, account) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                task_id,
                created_at or deliver_after,
                deliver_after,
                title,
                body,
                dedupe_key,
                channel,
                recipient,
                account,
            ),
        )
        self._conn.commit()
        if dedupe_key and (cursor.rowcount or 0) == 0:
            row = self._conn.execute(
                "SELECT id FROM deferred_notifications WHERE dedupe_key = ?",
                (dedupe_key,),
            ).fetchone()
            return int(row["id"]) if row is not None else 0
        return int(cursor.lastrowid or 0)

    def get_notification(self, notification_id: int) -> Optional[Dict[str, Any]]:
        """Return one notification row, including its delivery state."""
        row = self._conn.execute(
            "SELECT * FROM deferred_notifications WHERE id = ?",
            (notification_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def list_deferred_notifications(
        self,
        *,
        include_delivered: bool = False,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Return still-pending notifications, or recent history."""
        params: List[Any] = []
        if not include_delivered:
            placeholders = ", ".join("?" for _ in PENDING_NOTIFICATION_STATUSES)
            query = (
                "SELECT * FROM deferred_notifications "
                f"WHERE delivered_at IS NULL AND status IN ({placeholders}) "
                "ORDER BY id ASC LIMIT ?"
            )
            params.extend(PENDING_NOTIFICATION_STATUSES)
        else:
            query = "SELECT * FROM deferred_notifications ORDER BY id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        rows = self._conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def due_notifications(self, now_iso: str) -> List[Dict[str, Any]]:
        """Return notifications whose release time and backoff have elapsed."""
        rows = self._conn.execute(
            "SELECT * FROM deferred_notifications "
            "WHERE delivered_at IS NULL "
            "AND status IN ('pending', 'retrying', 'pending_approval') "
            "AND deliver_after <= ? "
            "AND (next_attempt_at IS NULL OR next_attempt_at <= ?) "
            "ORDER BY id ASC",
            (now_iso, now_iso),
        ).fetchall()
        return [dict(row) for row in rows]

    def claim_notification(
        self,
        notification_id: int,
        now_iso: str,
        *,
        respect_backoff: bool = True,
        allow_uncertain: bool = False,
    ) -> bool:
        """Atomically take ownership of one send; ``False`` if already owned.

        Two scheduler cycles (or two processes) can observe the same due row;
        only the one whose conditional UPDATE matches may send it.

        ``allow_uncertain`` is the explicit operator override used by ``flush``:
        an uncertain send is never retried automatically, because a message that
        may already have arrived would then be duplicated. A human asking for a
        retry is a decision the scheduler can honour.
        """
        statuses = list(_CLAIMABLE_NOTIFICATION_STATUSES)
        if allow_uncertain:
            statuses.append("uncertain")
        placeholders = ", ".join("?" for _ in statuses)
        query = (
            "UPDATE deferred_notifications "
            "SET status = 'sending', attempts = attempts + 1, last_attempt_at = ? "
            "WHERE id = ? AND delivered_at IS NULL "
            f"AND status IN ({placeholders})"
        )
        params: List[Any] = [now_iso, notification_id, *statuses]
        if respect_backoff:
            query += " AND (next_attempt_at IS NULL OR next_attempt_at <= ?)"
            params.append(now_iso)
        cursor = self._conn.execute(query, params)
        self._conn.commit()
        return (cursor.rowcount or 0) == 1

    def mark_notification_sent(
        self,
        notification_id: int,
        sent_at: str,
        provider_message_id: str = "",
        *,
        ack_at: Optional[str] = None,
    ) -> None:
        """Record that the provider *acknowledged* the message (not delivery).

        ``ack_at`` is the moment the bridge confirmed the send; it is not a
        delivery receipt and must never be reported as one.
        """
        self._conn.execute(
            "UPDATE deferred_notifications "
            "SET status = 'sent', sent_at = ?, provider_message_id = ?, "
            "ack_at = COALESCE(?, ?), last_error = '', uncertain_at = NULL "
            "WHERE id = ? AND delivered_at IS NULL",
            (sent_at, provider_message_id, ack_at, sent_at, notification_id),
        )
        self._conn.commit()

    def set_notification_client_id(self, notification_id: int, client_id: str) -> None:
        """Persist the idempotency key before the message is transmitted.

        Recording it first is what makes a retry after a crash reuse the same
        key: the bridge can then recognise the repeat instead of delivering a
        duplicate.
        """
        self._conn.execute(
            "UPDATE deferred_notifications SET client_id = ? "
            "WHERE id = ? AND (client_id = '' OR client_id IS NULL)",
            (str(client_id or ""), notification_id),
        )
        self._conn.commit()

    def mark_notification_awaiting_approval(
        self,
        notification_id: int,
        approval_id: str,
        reason: str,
        *,
        next_attempt_at: Optional[str] = None,
    ) -> None:
        """Hold a notification until an operator decides on its approval.

        Waiting is not a delivery attempt, so the incremented attempt counter is
        given back: five nights of waiting must not exhaust the retry budget.
        """
        self._conn.execute(
            "UPDATE deferred_notifications "
            "SET status = 'pending_approval', approval_id = ?, "
            "auth_decision = 'approval-required', last_error = ?, "
            "next_attempt_at = ?, "
            "attempts = CASE WHEN attempts > 0 THEN attempts - 1 ELSE 0 END "
            "WHERE id = ? AND delivered_at IS NULL",
            (
                str(approval_id or ""),
                str(reason or "")[:500],
                next_attempt_at,
                notification_id,
            ),
        )
        self._conn.commit()

    def mark_notification_uncertain(
        self,
        notification_id: int,
        reason: str,
        *,
        at: str,
    ) -> None:
        """Record a send whose outcome nobody observed.

        The row is kept and surfaced, never retried automatically: a blind retry
        of a message that may already have arrived is a duplicate, and marking
        it failed would hide a notification that may have been delivered.
        """
        self._conn.execute(
            "UPDATE deferred_notifications "
            "SET status = 'uncertain', last_error = ?, uncertain_at = ?, "
            "next_attempt_at = NULL "
            "WHERE id = ? AND delivered_at IS NULL",
            (str(reason or "")[:500], at, notification_id),
        )
        self._conn.commit()

    def set_notification_auth_decision(
        self,
        notification_id: int,
        decision: str,
        *,
        actor: str = "",
        reason: str = "",
        correlation_id: str = "",
        decided_at: Optional[str] = None,
    ) -> bool:
        """Record the gateway's verdict and its authorization context.

        Returns ``False`` for a verdict outside the gateway's vocabulary, so a
        caller cannot invent an authorization outcome. The verdict is written
        to the notification row (latest state, read by queue summaries) and to
        an append-only history row (audit trail); recording the exact same
        verdict twice is a no-op on the history table.
        """
        verdict = str(decision or "").strip().lower()
        if verdict not in AUTH_DECISIONS:
            return False
        moment = decided_at or datetime.now(tz=timezone.utc).isoformat()
        actor_value = str(actor or "")[:128]
        reason_value = str(reason or "")[:500]
        correlation = str(correlation_id or "")[:128]
        self._conn.execute(
            "UPDATE deferred_notifications SET auth_decision = ?, auth_actor = ?,"
            " auth_decided_at = ?, auth_reason = ?, auth_correlation_id = ?"
            " WHERE id = ?",
            (verdict, actor_value, moment, reason_value, correlation, notification_id),
        )
        self._conn.execute(
            "INSERT OR IGNORE INTO notification_auth_events"
            " (notification_id, decision, actor, reason, correlation_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (notification_id, verdict, actor_value, reason_value, correlation, moment),
        )
        self._conn.commit()
        return True

    def list_notification_auth_events(
        self, notification_id: int
    ) -> List[Dict[str, Any]]:
        """Return the authorization history for one notification, oldest first."""
        rows = self._conn.execute(
            "SELECT * FROM notification_auth_events WHERE notification_id = ?"
            " ORDER BY id ASC",
            (notification_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def mark_notification_delivered(
        self,
        notification_id: int,
        delivered_at: str,
    ) -> None:
        """Mark one notification as delivered exactly once."""
        self._conn.execute(
            "UPDATE deferred_notifications "
            "SET status = 'delivered', delivered_at = ?, "
            "sent_at = COALESCE(sent_at, ?) "
            "WHERE id = ? AND delivered_at IS NULL",
            (delivered_at, delivered_at, notification_id),
        )
        self._conn.commit()

    def mark_notification_failed(
        self,
        notification_id: int,
        error: str,
        *,
        next_attempt_at: Optional[str] = None,
        permanent: bool = False,
    ) -> None:
        """Record a failed attempt, keeping the row for retry or inspection."""
        status = "failed" if permanent or next_attempt_at is None else "retrying"
        self._conn.execute(
            "UPDATE deferred_notifications "
            "SET status = ?, last_error = ?, next_attempt_at = ? "
            "WHERE id = ? AND delivered_at IS NULL",
            (status, str(error or "")[:500], next_attempt_at, notification_id),
        )
        self._conn.commit()

    def defer_notification(
        self,
        notification_id: int,
        next_attempt_at: str,
        reason: str = "",
    ) -> None:
        """Keep a notification pending while its channel is unavailable.

        A missing session or an unconfigured account is not a delivery
        attempt: the row stays pending and is tried again later, so fixing the
        channel does not leave the notification stranded in ``failed``.
        """
        self._conn.execute(
            "UPDATE deferred_notifications "
            "SET status = 'pending', last_error = ?, next_attempt_at = ? "
            "WHERE id = ? AND delivered_at IS NULL "
            "AND status IN ('pending', 'retrying', 'sending', 'pending_approval')",
            (str(reason or "")[:500], next_attempt_at, notification_id),
        )
        self._conn.commit()

    def recover_inflight_notifications(
        self,
        now_iso: str,
        stale_before_iso: str,
    ) -> int:
        """Return sends interrupted by a crash to the retry queue."""
        cursor = self._conn.execute(
            "UPDATE deferred_notifications "
            "SET status = 'retrying', next_attempt_at = ? "
            "WHERE delivered_at IS NULL AND status = 'sending' "
            "AND (last_attempt_at IS NULL OR last_attempt_at <= ?)",
            (now_iso, stale_before_iso),
        )
        self._conn.commit()
        return int(cursor.rowcount or 0)

    def notification_status_counts(self) -> Dict[str, int]:
        """Return how many notifications sit in each delivery state."""
        rows = self._conn.execute(
            "SELECT status, COUNT(*) AS total FROM deferred_notifications "
            "GROUP BY status"
        ).fetchall()
        return {str(row["status"]): int(row["total"]) for row in rows}

    def last_delivery_error(self) -> Dict[str, Any]:
        """Return the most recent delivery failure, for diagnostics."""
        row = self._conn.execute(
            "SELECT id, task_id, channel, account, status, attempts, last_error "
            "FROM deferred_notifications WHERE last_error != '' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return {}
        return dict(row)

    # -- Lifecycle -----------------------------------------------------------

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        self._conn.close()

    # -- Migration and helpers -----------------------------------------------

    def _migrate_tasks(self) -> None:
        """Add the priority and deadline columns to an existing database."""
        present = {
            str(row["name"])
            for row in self._conn.execute(
                "PRAGMA table_info(scheduled_tasks)"
            ).fetchall()
        }
        for name, definition in _TASK_COLUMNS.items():
            if name in present:
                continue
            self._conn.execute(
                f"ALTER TABLE scheduled_tasks ADD COLUMN {name} {definition}"
            )

    def _migrate_notifications(self) -> None:
        """Add the delivery-tracking columns to an existing database."""
        present = {
            str(row["name"])
            for row in self._conn.execute(
                "PRAGMA table_info(deferred_notifications)"
            ).fetchall()
        }
        for name, definition in _NOTIFICATION_COLUMNS.items():
            if name in present:
                continue
            self._conn.execute(
                f"ALTER TABLE deferred_notifications ADD COLUMN {name} {definition}"
            )
        # The partial index ignores NULL keys, so clearing empty strings is
        # enough for rows that never had a key.
        self._conn.execute(
            "UPDATE deferred_notifications SET dedupe_key = NULL WHERE dedupe_key = ''"
        )
        # A savepoint keeps the recovery below from rolling back the column
        # additions and the rest of the migration.
        self._conn.execute("SAVEPOINT dedupe_index")
        try:
            self._conn.execute(_CREATE_NOTIFICATION_DEDUPE_INDEX)
        except sqlite3.IntegrityError:
            # A database written before the index existed could already hold
            # duplicate keys, which would block the index forever. Keep every
            # row and clear only the later duplicates' key: dedupe then works
            # for new occurrences and no notification is lost.
            self._conn.execute("ROLLBACK TO dedupe_index")
            self._conn.execute(
                "UPDATE deferred_notifications SET dedupe_key = NULL "
                "WHERE dedupe_key IS NOT NULL AND id NOT IN ("
                "SELECT MIN(id) FROM deferred_notifications "
                "WHERE dedupe_key IS NOT NULL GROUP BY dedupe_key)"
            )
            self._conn.execute(_CREATE_NOTIFICATION_DEDUPE_INDEX)
        self._conn.execute("RELEASE dedupe_index")
        self._conn.commit()

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        if "metadata" in d and isinstance(d["metadata"], str):
            try:
                d["metadata"] = json.loads(d["metadata"])
            except (json.JSONDecodeError, TypeError):
                d["metadata"] = {}
        return d


__all__ = ["PENDING_NOTIFICATION_STATUSES", "SchedulerStore"]
