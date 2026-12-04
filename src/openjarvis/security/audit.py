"""Audit logger — persist security events to SQLite with Merkle hash chain."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import uuid
from functools import wraps
from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple, Union

from openjarvis.core.config import DEFAULT_CONFIG_DIR
from openjarvis.core.events import Event, EventBus, EventType
from openjarvis.security.types import (
    ScanFinding,
    SecurityEvent,
    SecurityEventType,
    ThreatLevel,
)

logger = logging.getLogger(__name__)

#: Suffix of the advisory-lock file that marks one archive temporary as live.
_ARCHIVE_LEASE_SUFFIX = ".lock"


def _db_locked(func):
    """Serialize access to an audit connection shared by worker threads."""

    @wraps(func)
    def wrapped(self, *args, **kwargs):
        with self._db_lock:
            return func(self, *args, **kwargs)

    return wrapped


def _lock_exclusive(handle) -> None:
    """Take a non-blocking exclusive lock, raising ``OSError`` when busy."""
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(handle) -> None:
    """Release a lock taken by :func:`_lock_exclusive`."""
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:  # pragma: no cover - closing the handle releases it anyway
        pass


def _open_lease_file(lease_path: Path):
    """Open (creating when needed) the lease file for one temporary archive."""
    try:
        return open(lease_path, "r+b")
    except FileNotFoundError:
        pass
    try:
        return open(lease_path, "x+b")
    except FileExistsError:  # a crashed run left it behind
        return open(lease_path, "r+b")


def _acquire_archive_lease(lease_path: Path):
    """Create and lock the lease that keeps one archive temporary live.

    The operating system drops this lock when the owning process dies, even on
    a hard kill. A *locked* lease therefore means "a pruner owns this file now"
    and an *unlocked* one means "its owner is gone" — evidence a later cleanup
    can trust, unlike a PID (which gets reused) or a timestamp (which a slow but
    healthy operation can outlive).
    """
    try:
        handle = _open_lease_file(lease_path)
    except OSError:
        return None
    try:
        if lease_path.stat().st_size == 0:
            # Windows byte-range locks cover a range, not a whole file; one
            # byte makes the range unambiguous on every platform.
            handle.write(b"L")
            handle.flush()
        handle.seek(0)
        _lock_exclusive(handle)
    except OSError:
        handle.close()
        return None
    return handle


def _try_lock_lease(lease_path: Path):
    """Lock an existing lease, or return ``None`` when someone else holds it."""
    try:
        handle = open(lease_path, "r+b")
    except OSError:
        return None
    try:
        handle.seek(0)
        _lock_exclusive(handle)
    except OSError:
        handle.close()
        return None
    return handle


def _release_archive_lease(handle, lease_path: Path) -> None:
    """Unlock and remove a lease once its temporary is published or gone."""
    if handle is None:
        return
    _unlock(handle)
    handle.close()
    try:
        lease_path.unlink()
    except OSError:
        # Windows refuses to unlink a path another handle still holds open.
        # The lease is already unlocked, so a later cleanup removes it.
        pass


#: Columns copied verbatim into an archive, in insertion order.
#: Columns every chain reader selects, in the order the verifiers unpack them.
#: A database or archive written before P0-3 has none of the last five; readers
#: fill them in rather than assuming the file is corrupt.
_ROW_COLUMNS = (
    "id, timestamp, event_type, findings_json, content_preview, action_taken,"
    " row_hash, prev_hash, actor_type, actor_id, device_id, surface,"
    " hash_version"
)
_ARCHIVE_COLUMNS = f"SELECT {_ROW_COLUMNS}"

#: Actor identity is part of the chain hash from this version on. The grammar is
#: versioned instead of replaced: rows hashed under version 1 keep their hash
#: and keep verifying, so an existing audit history is never invalidated.
AUDIT_HASH_VERSION = 2
AUDIT_HASH_VERSION_LEGACY = 1


def row_chain_hash(
    prev_hash: str,
    timestamp: Any,
    event_type: Any,
    findings_json: Any,
    content_preview: Any,
    action_taken: Any,
    *,
    actor_type: Any = "",
    actor_id: Any = "",
    device_id: Any = "",
    surface: Any = "",
    hash_version: Any = AUDIT_HASH_VERSION_LEGACY,
) -> str:
    """Return the chain hash of one audit row.

    This is the single definition of the hash grammar: ``log()`` writes rows
    with it and every verifier (``verify_chain``, the archive inspector, the
    retention diagnostic) recomputes with it. A second copy of the formula in
    another module would keep verifying after one side changed, which is the
    silent failure a hash chain exists to prevent.
    """
    payload = (
        f"{prev_hash}|{timestamp}|{event_type}|{findings_json}"
        f"|{content_preview}|{action_taken}"
    )
    try:
        version = int(hash_version or AUDIT_HASH_VERSION_LEGACY)
    except (TypeError, ValueError):
        version = AUDIT_HASH_VERSION_LEGACY
    if version >= AUDIT_HASH_VERSION:
        # The actor is covered by the hash, so an identity cannot be edited out
        # of a record after the fact without breaking the chain from that row.
        payload += (
            f"|v{version}|{actor_type or ''}|{actor_id or ''}"
            f"|{device_id or ''}|{surface or ''}"
        )
    return hashlib.sha256(payload.encode()).hexdigest()


def chain_fields(row: Sequence[Any]) -> Tuple[Any, Any, Any, Any, Any]:
    """Return ``(actor_type, actor_id, device_id, surface, hash_version)``.

    A record read from an archive written before P0-3 carries only its first
    eight columns. The missing ones are the historical truth — no actor was
    recorded and the row used hash version 1 — so readers fill them in instead
    of treating the archive as corrupt.
    """
    extra = list(row[8:13])
    extra += [""] * (5 - len(extra))
    actor_type, actor_id, device_id, surface, version = extra
    return actor_type, actor_id, device_id, surface, version or 1


def archive_temp_pattern(db_path: Union[str, Path]) -> "re.Pattern[str]":
    """Match only *db_path*'s abandoned archive temporaries, by exact name.

    The name is the only thing cleanup may act on, so the pattern is anchored
    to this database's stem, the archive prefix, the ``.db`` extension, the
    ``.tmp-`` marker, a PID and the 16-hex-digit token the publisher generated.
    A published archive never matches, and neither does anything a user put in
    the directory by hand under another name.
    """
    stem = re.escape(Path(db_path).stem)
    return re.compile(rf"^{stem}\.archive-[^\\/]*\.db\.tmp-\d+-[0-9a-f]{{16}}$")


def archive_name_pattern(db_path: Union[str, Path]) -> "re.Pattern[str]":
    """Match only *db_path*'s published archives.

    Two shapes exist: the deterministic ``<stem>.archive-<id>-<hash>.db`` and
    the timestamped ``<stem>.archive-<stamp>-<id>.db`` used while the chain
    has no hash yet. Anchoring on the stem keeps one log's archives from ever
    being reported as another's.
    """
    stem = re.escape(Path(db_path).stem)
    return re.compile(
        rf"^{stem}\.archive-(?:(\d+)-([0-9a-f]{{12}})|(\d{{8}}T\d{{6}})-(\d+))\.db$"
    )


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
                prev_hash   TEXT DEFAULT '',
                actor_type  TEXT NOT NULL DEFAULT '',
                actor_id    TEXT NOT NULL DEFAULT '',
                device_id   TEXT NOT NULL DEFAULT '',
                surface     TEXT NOT NULL DEFAULT '',
                hash_version INTEGER NOT NULL DEFAULT 1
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
        # P0-3 actor identity. ``hash_version`` defaults to 1 for rows that were
        # hashed before it existed, which is exactly the grammar they used, so
        # the migration adds columns without rewriting or invalidating a hash.
        for name, declaration in (
            ("actor_type", "TEXT NOT NULL DEFAULT ''"),
            ("actor_id", "TEXT NOT NULL DEFAULT ''"),
            ("device_id", "TEXT NOT NULL DEFAULT ''"),
            ("surface", "TEXT NOT NULL DEFAULT ''"),
            ("hash_version", "INTEGER NOT NULL DEFAULT 1"),
        ):
            if name not in columns:
                self._conn.execute(
                    f"ALTER TABLE security_events ADD COLUMN {name} {declaration}"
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
            row_hash = row_chain_hash(
                prev_hash,
                event.timestamp,
                event.event_type.value,
                findings_json,
                event.content_preview,
                event.action_taken,
                actor_type=event.actor_type,
                actor_id=event.actor_id,
                device_id=event.device_id,
                surface=event.surface,
                hash_version=AUDIT_HASH_VERSION,
            )

            # The id is chosen here, not by SQLite: a plain ``INTEGER PRIMARY
            # KEY`` reuses 1 once retention has emptied the table, which would
            # put new records at or below the retention anchor. verify_chain
            # skips everything at or below the anchor, so a reused id makes new
            # audit records unverifiable, and the next prune cannot record its
            # anchor again (the unique index rejects the repeat). Continuing
            # above both the live tail and the last anchor keeps the log an
            # append-only chain across any number of prune cycles.
            self._conn.execute(
                """
                INSERT INTO security_events
                    (id, timestamp, event_type, findings_json, content_preview,
                     action_taken, row_hash, prev_hash, actor_type, actor_id,
                     device_id, surface, hash_version)
                VALUES (
                    (SELECT MAX(
                        COALESCE((SELECT MAX(id) FROM security_events), 0),
                        COALESCE((SELECT MAX(archived_through_id)
                                  FROM audit_retention), 0)
                     ) + 1),
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    event.timestamp,
                    event.event_type.value,
                    findings_json,
                    event.content_preview,
                    event.action_taken,
                    row_hash,
                    prev_hash,
                    str(event.actor_type or ""),
                    str(event.actor_id or ""),
                    str(event.device_id or ""),
                    str(event.surface or ""),
                    AUDIT_HASH_VERSION,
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
            " content_preview, action_taken, actor_type, actor_id,"
            " device_id, surface"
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
            ts, etype, findings_json, preview, action, atype, aid, did, surface = row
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
                    actor_type=atype or "",
                    actor_id=aid or "",
                    device_id=did or "",
                    surface=surface or "",
                )
            )
        return events

    @_db_locked
    def tail_hash(self) -> str:
        """Return the hash the chain continues from.

        That is the last live row's hash, or — when retention has archived and
        removed every row — the retention anchor's hash. Returning an empty
        string there would start a fresh chain that no longer continues from
        anything, which verify_chain would reject forever after.
        """
        row = self._conn.execute(
            "SELECT row_hash FROM security_events ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row and row[0]:
            return str(row[0])
        anchor_id, anchor_hash = self._retention_anchor_locked()
        return anchor_hash if anchor_id is not None else ""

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
            " content_preview, action_taken, row_hash, prev_hash,"
            " actor_type, actor_id, device_id, surface, hash_version"
            " FROM security_events ORDER BY id"
        ).fetchall()

        anchor_id, anchor_hash = self._retention_anchor_locked()
        expected_prev = anchor_hash
        for row in rows:
            if anchor_id is not None and row[0] <= anchor_id:
                continue
            rid, ts, etype, fj, preview, action, stored_hash, stored_prev = row[:8]
            atype, aid, did, surface, version = chain_fields(row)
            # Skip rows that predate the Merkle upgrade
            if not stored_hash:
                continue
            # Verify prev_hash link
            if stored_prev != expected_prev:
                return False, rid
            # Verify row_hash. The grammar is the row's own version, so a record
            # written before actor identity existed still verifies unchanged.
            computed = row_chain_hash(
                stored_prev,
                ts,
                etype,
                fj,
                preview,
                action,
                actor_type=atype,
                actor_id=aid,
                device_id=did,
                surface=surface,
                hash_version=version,
            )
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

    def _archive_temp_pattern(self) -> "re.Pattern[str]":
        """Match only this log's abandoned archive temporaries, by exact name.

        The name is the only thing cleanup may act on, so the pattern is
        anchored to this database's stem, the archive prefix, the ``.db``
        extension, the ``.tmp-`` marker, a PID and the 16-hex-digit token the
        publisher generated. A published archive never matches, and neither
        does anything a user put in the directory by hand under another name.
        """
        return archive_temp_pattern(self._db_path)

    def cleanup_orphan_archives(self) -> dict:
        """Remove archive temporaries abandoned by a pruner that died.

        A temporary archive holds audit records, so it must never be deleted on
        a guess. This method removes one only when it can take the exclusive
        lease lock its publisher held from before the file was created until
        after it was published. The operating system releases that lock when
        the owning process ends — including a hard kill — so acquiring it is
        proof that no pruner is using the file any more.

        Files are left untouched when:

        * they have no lease (ownership cannot be proved),
        * their lease is held (a pruner is using them right now),
        * they are not a regular file, or are a symlink,
        * they do not match this log's exact temporary naming.

        Published archives, the database itself and anything outside the
        archive directory are never candidates. Failures are reported and
        never propagate: cleanup must not break retention.
        """
        summary = {
            "removed": [],
            "active": [],
            "unverified": [],
            "failed": [],
        }
        directory = self._db_path.parent
        pattern = self._archive_temp_pattern()
        try:
            entries = list(os.scandir(directory))
        except OSError as exc:
            logger.debug("audit archive cleanup cannot scan %s: %s", directory, exc)
            summary["error"] = str(exc)
            return summary

        temporaries: dict[str, str] = {}
        leases: list[str] = []
        for entry in entries:
            if entry.is_symlink():
                # Never follow a link out of the archive directory, and never
                # delete through one.
                continue
            if not entry.is_file(follow_symlinks=False):
                continue
            if entry.name.endswith(_ARCHIVE_LEASE_SUFFIX):
                base = entry.name[: -len(_ARCHIVE_LEASE_SUFFIX)]
                if pattern.match(base):
                    leases.append(entry.path)
                continue
            if pattern.match(entry.name):
                temporaries[entry.name] = entry.path

        for name in sorted(temporaries):
            path = temporaries[name]
            lease_path = Path(f"{path}{_ARCHIVE_LEASE_SUFFIX}")
            if not os.path.exists(lease_path):
                summary["unverified"].append(name)
                continue
            lease = _try_lock_lease(lease_path)
            if lease is None:
                summary["active"].append(name)
                continue
            try:
                os.unlink(path)
                summary["removed"].append(name)
            except FileNotFoundError:
                # A pruner published or removed it between the scan and here.
                # Nothing is left to clean, and reporting a benign race as a
                # failure would make real permission problems hard to spot.
                pass
            except OSError as exc:
                summary["failed"].append(name)
                logger.warning(
                    "could not remove orphaned audit archive temporary %s: %s",
                    name,
                    exc,
                )
            finally:
                _unlock(lease)
                lease.close()
            try:
                os.unlink(lease_path)
            except OSError:  # a concurrent cleaner won the race
                pass

        # A crash between creating the lease and creating its temporary leaves
        # a lone, unlocked lease. It protects nothing, so it goes too.
        for lease_path in leases:
            if os.path.exists(lease_path[: -len(_ARCHIVE_LEASE_SUFFIX)]):
                continue  # handled with its temporary above
            lease = _try_lock_lease(Path(lease_path))
            if lease is None:
                continue
            _unlock(lease)
            lease.close()
            try:
                os.unlink(lease_path)
                summary["removed"].append(os.path.basename(lease_path))
            except OSError:
                pass

        if summary["removed"]:
            logger.info(
                "removed %d orphaned audit archive temporary file(s)",
                len(summary["removed"]),
            )
        return summary

    def _publish_archive(
        self,
        temporary: Path,
        target: Path,
        rows: list,
    ) -> None:
        """Write *rows* beside *target* and publish the file atomically."""
        import time as _time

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
                    prev_hash TEXT DEFAULT '',
                    actor_type TEXT NOT NULL DEFAULT '',
                    actor_id TEXT NOT NULL DEFAULT '',
                    device_id TEXT NOT NULL DEFAULT '',
                    surface TEXT NOT NULL DEFAULT '',
                    hash_version INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            archive.executemany(
                "INSERT INTO security_events (id, timestamp, event_type,"
                " findings_json, content_preview, action_taken, row_hash,"
                " prev_hash, actor_type, actor_id, device_id, surface,"
                " hash_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            archive.commit()
        except sqlite3.Error:
            # Close before unlinking: Windows refuses to remove a file that a
            # live SQLite handle still holds open.
            archive.close()
            temporary.unlink(missing_ok=True)
            raise
        finally:
            archive.close()
        try:
            os.replace(temporary, target)
        except OSError:
            # Windows refuses a simultaneous rename onto the same destination
            # (ERROR_ACCESS_DENIED). Two pruners write the same rows under the
            # same deterministic name, so wait briefly for the other one to
            # publish and then accept its archive as ours. Any other failure
            # still raises.
            for _ in range(20):
                if self._archive_covers_prefix(target, rows):
                    break
                _time.sleep(0.05)
            else:
                temporary.unlink(missing_ok=True)
                raise
        temporary.unlink(missing_ok=True)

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
        if not dry_run:
            # Recover from an interrupted prune before starting this one. A
            # hard crash can leave a temporary archive behind, and this is the
            # only point where no archive of ours exists yet. Cleanup failure
            # must never block retention, so it cannot raise here.
            try:
                self.cleanup_orphan_archives()
            except Exception:  # pragma: no cover - defensive, cleanup is safe
                logger.warning("orphaned archive cleanup failed", exc_info=True)
        cutoff = (now if now is not None else _time.time()) - days * 86400.0
        with self._db_lock:
            valid, broken_at = self.verify_chain()
            if not valid:
                raise ValueError(
                    "Refusing to prune: the audit chain is broken at row"
                    f" {broken_at}. Investigate before deleting anything."
                )
            # Retention may only remove a contiguous *prefix* of the chain.
            # The anchor names one end of that prefix and verify_chain skips
            # everything at or below it, so selecting rows purely by timestamp
            # would let `DELETE id <= through_id` remove a newer record that
            # was never archived: an event logged with an older timestamp (a
            # backdated or replayed event) lands above a recent one. Stop at
            # the first row the window keeps and leave the rest for a prune
            # that can cover them with a single anchor.
            first_kept = self._conn.execute(
                "SELECT MIN(id) FROM security_events WHERE timestamp >= ?",
                (cutoff,),
            ).fetchone()[0]
            if first_kept is None:
                rows = self._conn.execute(
                    f"{_ARCHIVE_COLUMNS} FROM security_events ORDER BY id"
                ).fetchall()
                kept_out_of_order = 0
            else:
                rows = self._conn.execute(
                    f"{_ARCHIVE_COLUMNS} FROM security_events WHERE id < ? ORDER BY id",
                    (int(first_kept),),
                ).fetchall()
                # Older than the window, but above a row the window keeps, so
                # no single anchor can cover them. Reported, never deleted.
                kept_out_of_order = int(
                    self._conn.execute(
                        "SELECT COUNT(*) FROM security_events"
                        " WHERE id >= ? AND timestamp < ?",
                        (int(first_kept), cutoff),
                    ).fetchone()[0]
                )
            if not rows:
                return {
                    "deleted": 0,
                    "dry_run": dry_run,
                    "cutoff": cutoff,
                    "reason": "nothing older than the retention window",
                    "kept_out_of_order": kept_out_of_order,
                }
            through_id = int(rows[-1][0])
            through_hash = str(rows[-1][6] or "")
            plan = {
                "deleted": len(rows),
                "through_id": through_id,
                "through_hash": through_hash,
                "cutoff": cutoff,
                "dry_run": dry_run,
                "kept_out_of_order": kept_out_of_order,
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
                # Reuse is only safe when the file holds every row of the
                # prefix: the delete below is what this check authorises.
                if archive_path or not self._archive_covers_prefix(target, rows):
                    raise ValueError(
                        f"Refusing to overwrite an existing archive: {target}"
                    )
            else:
                # Write beside the target and replace atomically: two pruners
                # racing on the same deterministic name must never interleave
                # writes into one archive file.
                import os as _os

                temporary = target.with_name(
                    f"{target.name}.tmp-{_os.getpid()}-{uuid.uuid4().hex[:16]}"
                )
                # Hold a lease for the whole write-publish window. The lock is
                # released by the OS if this process dies, which is what lets a
                # later cleanup tell this file apart from a live one.
                lease_path = Path(f"{temporary}{_ARCHIVE_LEASE_SUFFIX}")
                lease = _acquire_archive_lease(lease_path)
                try:
                    self._publish_archive(temporary, target, rows)
                finally:
                    _release_archive_lease(lease, lease_path)

            try:
                self._conn.execute(
                    "INSERT INTO audit_retention (archived_through_id,"
                    " archived_through_hash, archived_at, rows_archived, archive_path)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (through_id, through_hash, _time.time(), len(rows), str(target)),
                )
                # Both predicates: the id bound is the anchor, and the window
                # makes the statement name exactly the rows it archived even
                # if something were inserted mid-transaction.
                self._conn.execute(
                    "DELETE FROM security_events WHERE id <= ? AND timestamp < ?",
                    (through_id, cutoff),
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
    def _archive_covers_prefix(target: Path, rows: list) -> bool:
        """Return whether *target* holds every row of the prefix unchanged.

        The rows are about to be deleted from the live log, so an archive that
        merely exists, or that holds only its last row, is not proof enough: a
        truncated or partly written file would authorise deleting records
        whose only remaining copy is incomplete. Comparing the full
        ``(id, row_hash)`` sequence also catches a substituted archive.
        """
        try:
            archive = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
        except sqlite3.Error:
            return False
        try:
            stored = archive.execute(
                "SELECT id, row_hash FROM security_events ORDER BY id"
            ).fetchall()
        except sqlite3.Error:
            return False
        finally:
            archive.close()
        return [(int(row[0]), str(row[1] or "")) for row in stored] == [
            (int(row[0]), str(row[6] or "")) for row in rows
        ]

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
