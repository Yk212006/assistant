"""Audit logger — persist security events to SQLite with Merkle hash chain."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from functools import wraps
from pathlib import Path
from typing import List, Optional, Tuple, Union

from openjarvis.core.config import DEFAULT_CONFIG_DIR
from openjarvis.core.events import Event, EventBus, EventType
from openjarvis.security.types import (
    ScanFinding,
    SecurityEvent,
    SecurityEventType,
    ThreatLevel,
)


def _db_locked(func):
    """Serialize access to an audit connection shared by worker threads."""

    @wraps(func)
    def wrapped(self, *args, **kwargs):
        with self._db_lock:
            return func(self, *args, **kwargs)

    return wrapped


class AuditLogger:
    """Append-only SQLite audit log for security events.

    Parameters
    ----------
    db_path:
        Path to the SQLite database file.
    bus:
        Optional event bus — if provided, subscribes to security events
        (``SECURITY_SCAN``, ``SECURITY_ALERT``, ``SECURITY_BLOCK``).
    """

    def __init__(
        self,
        db_path: Union[str, Path] = DEFAULT_CONFIG_DIR / "audit.db",
        bus: Optional[EventBus] = None,
    ) -> None:
        self._db_path = Path(db_path)
        from openjarvis.security.file_utils import secure_create

        secure_create(self._db_path)
        self._db_lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self._db_path), check_same_thread=False, timeout=30.0
        )
        self._conn.execute("PRAGMA busy_timeout = 30000")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS security_events (
                id          INTEGER PRIMARY KEY,
                timestamp   REAL,
                event_type  TEXT,
                findings_json TEXT,
                content_preview TEXT,
                action_taken TEXT,
                row_hash    TEXT DEFAULT '',
                prev_hash   TEXT DEFAULT ''
            )
            """
        )
        self._conn.commit()
        self._migrate_schema()
        self._create_retention_schema()

        if bus is not None:
            bus.subscribe(EventType.SECURITY_SCAN, self._on_event)
            bus.subscribe(EventType.SECURITY_ALERT, self._on_event)
            bus.subscribe(EventType.SECURITY_BLOCK, self._on_event)
            bus.subscribe(EventType.TOOL_CALL_END, self._on_tool_event)
            bus.subscribe(EventType.CAPABILITY_DENIED, self._on_tool_event)
            bus.subscribe(EventType.RATE_LIMITED, self._on_tool_event)

    @_db_locked
    def _migrate_schema(self) -> None:
        """Add row_hash/prev_hash columns if missing (schema migration)."""
        columns = {
            row[1]
            for row in self._conn.execute(
                "PRAGMA table_info(security_events)"
            ).fetchall()
        }
        if "row_hash" not in columns:
            self._conn.execute(
                "ALTER TABLE security_events ADD COLUMN row_hash TEXT DEFAULT ''"
            )
        if "prev_hash" not in columns:
            self._conn.execute(
                "ALTER TABLE security_events ADD COLUMN prev_hash TEXT DEFAULT ''"
            )
        self._conn.commit()

    @_db_locked
    def _create_retention_schema(self) -> None:
        """Record where each archived prefix of the chain ended.

        Retention deletes a *prefix* of the log, which would otherwise look
        like tampering to :meth:`verify_chain`. The anchor row keeps the hash
        the surviving chain continues from, so integrity stays verifiable
        across a prune.
        """
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_retention (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                archived_through_id INTEGER NOT NULL,
                archived_through_hash TEXT NOT NULL,
                archived_at         REAL NOT NULL,
                rows_archived       INTEGER NOT NULL,
                archive_path        TEXT NOT NULL
            )
            """
        )
        # One anchor per archived prefix. Two processes racing a prune must not
        # both record the same prefix: the second insert fails instead of
        # silently advancing the anchor twice. Older databases may already
        # hold duplicates, so collapse them before creating the index.
        self._conn.execute(
            "DELETE FROM audit_retention WHERE id NOT IN"
            " (SELECT MIN(id) FROM audit_retention GROUP BY archived_through_id)"
        )
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS audit_retention_through"
            " ON audit_retention(archived_through_id)"
        )
        self._conn.commit()

    # -- public API ----------------------------------------------------------

    @_db_locked
    def log(self, event: SecurityEvent) -> None:
        """Insert a security event into the audit log with Merkle hash chain."""
        findings_json = json.dumps(
            [
                {
                    "pattern_name": f.pattern_name,
                    "matched_text": f.matched_text,
                    "threat_level": f.threat_level.value,
                    "start": f.start,
                    "end": f.end,
                    "description": f.description,
                }
                for f in event.findings
            ]
        )

        # Serialize writers across both threads and independent connections.
        # A deferred transaction would let two writers read the same tail
        # before either insert commits, breaking the Merkle chain.
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            prev_hash = self.tail_hash()
            hash_input = (
                f"{prev_hash}|{event.timestamp}|{event.event_type.value}"
                f"|{findings_json}|{event.content_preview}|{event.action_taken}"
            )
            row_hash = hashlib.sha256(hash_input.encode()).hexdigest()

            self._conn.execute(
                """
                INSERT INTO security_events
                    (timestamp, event_type, findings_json, content_preview,
                     action_taken, row_hash, prev_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.timestamp,
                    event.event_type.value,
                    findings_json,
                    event.content_preview,
                    event.action_taken,
                    row_hash,
                    prev_hash,
                ),
            )
            self._conn.commit()
        except BaseException:
            self._conn.rollback()
            raise

    @_db_locked
    def query(
        self,
        *,
        event_type: Optional[str] = None,
        since: Optional[float] = None,
        limit: int = 100,
    ) -> List[SecurityEvent]:
        """Query logged security events with optional filters."""
        sql = (
            "SELECT timestamp, event_type, findings_json,"
            " content_preview, action_taken"
            " FROM security_events WHERE 1=1"
        )
        params: list = []

        if event_type is not None:
            sql += " AND event_type = ?"
            params.append(event_type)
        if since is not None:
            sql += " AND timestamp >= ?"
            params.append(since)

        sql += " ORDER BY timestamp DESC LIMIT ?"
        params.append(limit)

        rows = self._conn.execute(sql, params).fetchall()
        events: List[SecurityEvent] = []
        for row in rows:
            ts, etype, findings_json, preview, action = row
            findings_raw = json.loads(findings_json) if findings_json else []
            findings = [
                ScanFinding(
                    pattern_name=f["pattern_name"],
                    matched_text=f["matched_text"],
                    threat_level=ThreatLevel(f["threat_level"]),
                    start=f["start"],
                    end=f["end"],
                    description=f.get("description", ""),
                )
                for f in findings_raw
            ]
            events.append(
                SecurityEvent(
                    event_type=SecurityEventType(etype),
                    timestamp=ts,
                    findings=findings,
                    content_preview=preview or "",
                    action_taken=action or "",
                )
            )
        return events

    @_db_locked
    def tail_hash(self) -> str:
        """Return the hash of the last row in the chain, or empty string."""
        row = self._conn.execute(
            "SELECT row_hash FROM security_events ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return row[0] if row and row[0] else ""

    @_db_locked
    def verify_chain(self) -> Tuple[bool, Optional[int]]:
        """Verify the Merkle hash chain integrity.

        Returns
        -------
        tuple
            ``(True, None)`` if the chain is valid, or
            ``(False, row_id)`` where *row_id* is the first broken link.
        """
        rows = self._conn.execute(
            "SELECT id, timestamp, event_type, findings_json,"
            " content_preview, action_taken, row_hash, prev_hash"
            " FROM security_events ORDER BY id"
        ).fetchall()

        anchor_id, anchor_hash = self._retention_anchor_locked()
        expected_prev = anchor_hash
        for row in rows:
            if anchor_id is not None and row[0] <= anchor_id:
                continue
            rid, ts, etype, fj, preview, action, stored_hash, stored_prev = row
            # Skip rows that predate the Merkle upgrade
            if not stored_hash:
                continue
            # Verify prev_hash link
            if stored_prev != expected_prev:
                return False, rid
            # Verify row_hash
            hash_input = f"{stored_prev}|{ts}|{etype}|{fj}|{preview}|{action}"
            computed = hashlib.sha256(hash_input.encode()).hexdigest()
            if computed != stored_hash:
                return False, rid
            expected_prev = stored_hash

        return True, None

    @_db_locked
    def _retention_anchor_locked(self) -> Tuple[Optional[int], str]:
        row = self._conn.execute(
            "SELECT archived_through_id, archived_through_hash"
            " FROM audit_retention ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if not row:
            return None, ""
        return int(row[0]), str(row[1] or "")

    def retention_anchor(self) -> Tuple[Optional[int], str]:
        """Return ``(archived_through_id, archived_through_hash)``."""
        with self._db_lock:
            return self._retention_anchor_locked()

    def retention_history(self) -> List[dict]:
        """Return every recorded prune, newest first."""
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT archived_through_id, archived_through_hash, archived_at,"
                " rows_archived, archive_path FROM audit_retention"
                " ORDER BY id DESC"
            ).fetchall()
        return [
            {
                "archived_through_id": int(row[0]),
                "archived_through_hash": str(row[1] or ""),
                "archived_at": float(row[2]),
                "rows_archived": int(row[3]),
                "archive_path": str(row[4] or ""),
            }
            for row in rows
        ]

    def prune(
        self,
        retention_days: int,
        *,
        now: Optional[float] = None,
        dry_run: bool = False,
        archive_path: Optional[Union[str, Path]] = None,
    ) -> dict:
        """Archive and then delete audit rows older than *retention_days*.

        Retention is never implicit: a non-positive window does nothing, the
        chain is verified first, and rows are copied to an archive database
        before any delete. The recorded anchor keeps :meth:`verify_chain`
        meaningful for the surviving rows. Two processes may race the same
        prefix; the unique anchor decides the winner and the loser reports the
        prefix as already archived instead of failing.
        """
        import time as _time

        days = int(retention_days)
        if days <= 0:
            return {"deleted": 0, "dry_run": dry_run, "reason": "retention disabled"}
        cutoff = (now if now is not None else _time.time()) - days * 86400.0
        with self._db_lock:
            valid, broken_at = self.verify_chain()
            if not valid:
                raise ValueError(
                    "Refusing to prune: the audit chain is broken at row"
                    f" {broken_at}. Investigate before deleting anything."
                )
            rows = self._conn.execute(
                "SELECT id, timestamp, event_type, findings_json, content_preview,"
                " action_taken, row_hash, prev_hash"
                " FROM security_events WHERE timestamp < ? ORDER BY id",
                (cutoff,),
            ).fetchall()
            if not rows:
                return {
                    "deleted": 0,
                    "dry_run": dry_run,
                    "cutoff": cutoff,
                    "reason": "nothing older than the retention window",
                }
            through_id = int(rows[-1][0])
            through_hash = str(rows[-1][6] or "")
            plan = {
                "deleted": len(rows),
                "through_id": through_id,
                "through_hash": through_hash,
                "cutoff": cutoff,
                "dry_run": dry_run,
            }
            if dry_run:
                return plan

            target = (
                Path(archive_path)
                if archive_path
                else self._default_archive_path(through_id, through_hash)
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                # A previous run archived these rows and stopped before the
                # delete committed. Reusing that archive makes the retry
                # idempotent instead of failing forever on the same name; a
                # different archive, or an explicit path, is never overwritten.
                if archive_path or not self._archive_has_row(
                    target, through_id, through_hash
                ):
                    raise ValueError(
                        f"Refusing to overwrite an existing archive: {target}"
                    )
            else:
                # Write beside the target and replace atomically: two pruners
                # racing on the same deterministic name must never interleave
                # writes into one archive file.
                import os as _os

                temporary = target.with_name(
                    f"{target.name}.tmp-{_os.getpid()}-{id(rows)}"
                )
                try:
                    archive = sqlite3.connect(str(temporary))
                except sqlite3.Error:
                    temporary.unlink(missing_ok=True)
                    raise
                try:
                    archive.execute(
                        """
                        CREATE TABLE security_events (
                            id INTEGER PRIMARY KEY,
                            timestamp REAL,
                            event_type TEXT,
                            findings_json TEXT,
                            content_preview TEXT,
                            action_taken TEXT,
                            row_hash TEXT DEFAULT '',
                            prev_hash TEXT DEFAULT ''
                        )
                        """
                    )
                    archive.executemany(
                        "INSERT INTO security_events (id, timestamp, event_type,"
                        " findings_json, content_preview, action_taken, row_hash,"
                        " prev_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        rows,
                    )
                    archive.commit()
                except sqlite3.Error:
                    # Close before unlinking: Windows refuses to remove a file
                    # that a live SQLite handle still holds open.
                    archive.close()
                    temporary.unlink(missing_ok=True)
                    raise
                finally:
                    archive.close()
                try:
                    _os.replace(temporary, target)
                except OSError:
                    # Windows refuses a simultaneous rename onto the same
                    # destination (ERROR_ACCESS_DENIED). Two pruners write the
                    # same rows under the same deterministic name, so wait
                    # briefly for the other one to publish and then accept its
                    # archive as ours. Any other failure still raises.
                    for _ in range(20):
                        if self._archive_has_row(target, through_id, through_hash):
                            break
                        _time.sleep(0.05)
                    else:
                        temporary.unlink(missing_ok=True)
                        raise
                temporary.unlink(missing_ok=True)

            try:
                self._conn.execute(
                    "INSERT INTO audit_retention (archived_through_id,"
                    " archived_through_hash, archived_at, rows_archived, archive_path)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (through_id, through_hash, _time.time(), len(rows), str(target)),
                )
                self._conn.execute(
                    "DELETE FROM security_events WHERE id <= ?", (through_id,)
                )
                self._conn.commit()
            except sqlite3.IntegrityError:
                # Another pruner recorded this exact prefix between our read and
                # our insert. The unique index on archived_through_id decides
                # the winner; dropping our transaction leaves that anchor as the
                # single record and the log exactly as it should be. Reporting
                # the prefix as already archived keeps a benign race from
                # looking like a failed prune.
                self._conn.rollback()
                if not self._prefix_is_archived(through_id, through_hash):
                    raise
                plan["deleted"] = 0
                plan["archive_path"] = str(target)
                plan["reason"] = "already archived by another process"
                return plan
            plan["archive_path"] = str(target)
            return plan

    @_db_locked
    def _prefix_is_archived(self, through_id: int, through_hash: str) -> bool:
        """Return whether this exact prefix already has a retention anchor."""
        row = self._conn.execute(
            "SELECT archived_through_hash FROM audit_retention"
            " WHERE archived_through_id = ?",
            (through_id,),
        ).fetchone()
        return row is not None and str(row[0] or "") == str(through_hash or "")

    def _default_archive_path(
        self, through_id: int = 0, through_hash: str = ""
    ) -> Path:
        """Name an archive after the rows it holds.

        The anchor id and hash make the name deterministic, so a run that was
        interrupted after writing the archive can find that same file and
        finish the delete instead of writing a second copy. Without a hash
        (an empty chain) a timestamp keeps two prunes in one second apart.
        """
        import time as _time

        digest = str(through_hash or "")[:12]
        if through_id and digest:
            return self._db_path.with_name(
                f"{self._db_path.stem}.archive-{int(through_id)}-{digest}.db"
            )
        stamp = _time.strftime("%Y%m%dT%H%M%S", _time.localtime())
        return self._db_path.with_name(
            f"{self._db_path.stem}.archive-{stamp}-{int(through_id)}.db"
        )

    @staticmethod
    def _archive_has_row(target: Path, through_id: int, through_hash: str) -> bool:
        """Return whether *target* already holds the archived anchor row."""
        try:
            archive = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
        except sqlite3.Error:
            return False
        try:
            row = archive.execute(
                "SELECT row_hash FROM security_events WHERE id = ?", (through_id,)
            ).fetchone()
        except sqlite3.Error:
            return False
        finally:
            archive.close()
        return row is not None and str(row[0] or "") == str(through_hash or "")

    @_db_locked
    def count(self) -> int:
        """Return the total number of logged security events."""
        row = self._conn.execute("SELECT COUNT(*) FROM security_events").fetchone()
        return row[0] if row else 0

    @_db_locked
    def close(self) -> None:
        """Close the SQLite connection."""
        self._conn.close()

    # -- EventBus handler ----------------------------------------------------

    def _on_event(self, event: Event) -> None:
        """Handle an event from the EventBus and log it."""
        data = event.data
        # Map EventType to SecurityEventType
        mapping = {
            EventType.SECURITY_SCAN: SecurityEventType.SECRET_DETECTED,
            EventType.SECURITY_ALERT: SecurityEventType.SECRET_DETECTED,
            EventType.SECURITY_BLOCK: SecurityEventType.SECRET_DETECTED,
        }
        event_type = mapping.get(event.event_type, SecurityEventType.SECRET_DETECTED)

        # Extract findings from event data if present
        findings: List[ScanFinding] = []
        for f in data.get("findings", []):
            findings.append(
                ScanFinding(
                    pattern_name=f.get("pattern", ""),
                    matched_text="",
                    threat_level=ThreatLevel(f.get("threat", "low")),
                    start=0,
                    end=0,
                    description=f.get("description", ""),
                )
            )

        sec_event = SecurityEvent(
            event_type=event_type,
            timestamp=event.timestamp,
            findings=findings,
            content_preview=data.get("content_preview", ""),
            action_taken=data.get("mode", ""),
        )
        self.log(sec_event)

    def _on_tool_event(self, event: Event) -> None:
        """Handle a TOOL_CALL_END / CAPABILITY_DENIED / RATE_LIMITED event."""
        data = event.data
        if event.event_type == EventType.TOOL_CALL_END:
            success = bool(data.get("success"))
            sec_event = SecurityEvent(
                event_type=SecurityEventType.TOOL_EXECUTED,
                timestamp=event.timestamp,
                findings=[],
                content_preview=(
                    f"tool={data.get('tool', '')} agent={data.get('agent', '')}"
                ),
                action_taken="success" if success else "failure",
            )
        else:
            # CAPABILITY_DENIED or RATE_LIMITED — both represent a blocked
            # tool call and share the same TOOL_BLOCKED category.
            sec_event = SecurityEvent(
                event_type=SecurityEventType.TOOL_BLOCKED,
                timestamp=event.timestamp,
                findings=[],
                content_preview=(
                    f"tool={data.get('tool', '')} agent={data.get('agent_id', '')}"
                ),
                action_taken=event.event_type.value,
            )
        self.log(sec_event)


__all__ = ["AuditLogger"]
