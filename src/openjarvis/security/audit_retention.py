"""Read-only retention diagnostics: what retention would do now, and why not.

Retention may only remove a *contiguous prefix* of the audit chain, because one
anchor row records where that prefix ended. A record older than the window that
sits above a newer record cannot be archived yet: no single anchor can cover it.
Those rows are deliberately preserved, and this module is how the owner finds
out about them.

Everything here is read-only. The database is opened with ``mode=ro`` (so a
missing log is reported, never created), no archive content is modified, no
lease is probed, and nothing prunes, cleans or repairs. The one shared
diagnostic feeds ``nico audit status``, ``nico audit held-back``, ``nico health``
and ``jarvis doctor``, so those surfaces cannot disagree.

Diagnostic states
-----------------
``disabled``
    ``security.audit_retention_days`` is 0; nothing is ever archived.
``no-log``
    There is no audit database at the configured path yet.
``unavailable``
    The database exists but cannot be read (locked, corrupt, not SQLite).
``empty``
    The log exists and holds no records.
``idle``
    Every record is newer than the window; there is nothing to archive.
``progressing``
    A prune would archive records, and nothing is being held back.
``partial``
    A prune would archive records, and older records above them must wait.
``blocked``
    Nothing can be archived: every record old enough is above a newer one.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from openjarvis.security.audit import chain_fields, row_chain_hash

DISABLED = "disabled"
NO_LOG = "no-log"
UNAVAILABLE = "unavailable"
EMPTY = "empty"
IDLE = "idle"
PROGRESSING = "progressing"
PARTIAL = "partial"
BLOCKED = "blocked"

_DAY = 86400.0
_SELECT_ROWS = (
    "SELECT id, timestamp, event_type, findings_json, content_preview,"
    " action_taken, row_hash, prev_hash, actor_type, actor_id, device_id,"
    " surface, hash_version FROM security_events ORDER BY id"
)
_SELECT_ANCHORS = (
    "SELECT archived_through_id, archived_through_hash, archived_at,"
    " rows_archived, archive_path FROM audit_retention"
    " ORDER BY archived_through_id"
)


@dataclass
class RetentionDiagnostics:
    """What retention is doing, in aggregate. Never contains payloads."""

    db_path: str
    state: str = DISABLED
    window_days: int = 0
    cutoff: Optional[float] = None
    total_rows: int = 0
    #: Newer than the window: correctly kept, not a problem.
    recent_rows: int = 0
    #: Older than the window (the age test alone would archive these).
    eligible_rows: int = 0
    #: The contiguous prefix a prune would archive right now.
    archivable_rows: int = 0
    #: Older than the window but above a row the window keeps.
    held_back_rows: int = 0
    #: Records at or below the retention anchor, left by an interrupted prune.
    unarchived_rows: int = 0
    first_kept_id: Optional[int] = None
    oldest_held_back: Optional[float] = None
    newest_held_back: Optional[float] = None
    oldest_held_back_age_days: Optional[float] = None
    held_back_ranges: List[Tuple[int, int]] = field(default_factory=list)
    anchor_id: Optional[int] = None
    oldest_at: Optional[float] = None
    newest_at: Optional[float] = None
    #: Every recorded prune, oldest first, exactly as ``retention_history``.
    history: List[Dict[str, Any]] = field(default_factory=list)
    last_prune_at: Optional[float] = None
    #: A prune ran after the oldest held-back record was logged, and the record
    #: survived it: the condition has outlived at least one retention cycle.
    held_back_since_last_prune: bool = False
    chain_ok: Optional[bool] = None
    chain_broken_at: Optional[int] = None
    archives_checked: int = 0
    archives_invalid: List[str] = field(default_factory=list)
    archives_missing: List[str] = field(default_factory=list)
    archives_not_checked: int = 0
    temporaries: int = 0
    leased_temporaries: int = 0
    malformed_archives: List[str] = field(default_factory=list)
    message: str = ""

    @property
    def blocked(self) -> bool:
        """Whether the held-back rows stop retention from making any progress."""
        return self.held_back_rows > 0 and self.archivable_rows == 0

    @property
    def progress(self) -> str:
        """``blocked``, ``partial``, ``clear`` or ``unknown``."""
        if self.state in {BLOCKED}:
            return "blocked"
        if self.state == PARTIAL:
            return "partial"
        if self.state in {IDLE, PROGRESSING, EMPTY}:
            return "clear"
        return "unknown"

    @property
    def integrity_failed(self) -> bool:
        """Whether an integrity check failed (as opposed to a retention wait)."""
        return (
            self.chain_ok is False
            or bool(self.archives_invalid)
            or bool(self.archives_missing)
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "db_path": self.db_path,
            "state": self.state,
            "progress": self.progress,
            "blocked": self.blocked,
            "window_days": self.window_days,
            "cutoff": self.cutoff,
            "total_rows": self.total_rows,
            "recent_rows": self.recent_rows,
            "eligible_rows": self.eligible_rows,
            "archivable_rows": self.archivable_rows,
            "held_back_rows": self.held_back_rows,
            "unarchived_rows": self.unarchived_rows,
            "first_kept_id": self.first_kept_id,
            "oldest_held_back": self.oldest_held_back,
            "newest_held_back": self.newest_held_back,
            "oldest_held_back_age_days": self.oldest_held_back_age_days,
            "held_back_ranges": [list(item) for item in self.held_back_ranges],
            "anchor_id": self.anchor_id,
            "oldest_at": self.oldest_at,
            "newest_at": self.newest_at,
            "history": list(self.history),
            "last_prune_at": self.last_prune_at,
            "held_back_since_last_prune": self.held_back_since_last_prune,
            "chain_ok": self.chain_ok,
            "chain_broken_at": self.chain_broken_at,
            "archives_checked": self.archives_checked,
            "archives_invalid": list(self.archives_invalid),
            "archives_missing": list(self.archives_missing),
            "archives_not_checked": self.archives_not_checked,
            "temporaries": self.temporaries,
            "leased_temporaries": self.leased_temporaries,
            "malformed_archives": list(self.malformed_archives),
            "message": self.message,
        }


def _ranges(ids: List[int]) -> List[Tuple[int, int]]:
    """Collapse sorted ids into inclusive contiguous ranges."""
    spans: List[Tuple[int, int]] = []
    for row_id in sorted(ids):
        if spans and row_id == spans[-1][1] + 1:
            spans[-1] = (spans[-1][0], row_id)
        else:
            spans.append((row_id, row_id))
    return spans


def _verify_chain(
    rows: List[Tuple[Any, ...]], anchor_id: Optional[int], anchor_hash: str
) -> Tuple[bool, Optional[int]]:
    """Recompute the live chain exactly as ``AuditLogger.verify_chain`` does."""
    expected = anchor_hash
    for row in rows:
        if anchor_id is not None and int(row[0]) <= anchor_id:
            continue
        if not row[6]:
            # A row from before the Merkle upgrade has nothing to verify.
            continue
        stored_prev = str(row[7] or "")
        if stored_prev != expected:
            return False, int(row[0])
        actor_type, actor_id, device_id, surface, version = chain_fields(row)
        computed = row_chain_hash(
            stored_prev,
            row[1],
            row[2],
            row[3],
            row[4],
            row[5],
            actor_type=actor_type,
            actor_id=actor_id,
            device_id=device_id,
            surface=surface,
            hash_version=version,
        )
        if computed != str(row[6]):
            return False, int(row[0])
        expected = str(row[6])
    return True, None


def _summarise(result: RetentionDiagnostics, count_word: str) -> str:
    """One sentence the owner can act on, with no record contents."""
    total = f"{result.total_rows} record(s)"
    if result.state == DISABLED:
        return (
            "Retention is disabled (security.audit_retention_days = 0);"
            f" {total} are kept indefinitely."
        )
    if result.state == EMPTY:
        return "The audit log is empty; there is nothing to archive."
    if result.state == IDLE:
        return (
            f"{total}; none is older than the {result.window_days}-day window,"
            " so there is nothing to archive yet."
        )
    if result.state == PROGRESSING:
        return (
            f"{result.archivable_rows} record(s) older than the"
            f" {result.window_days}-day window are ready to archive;"
            " nothing is held back."
        )
    if result.state == PARTIAL:
        return (
            f"{result.archivable_rows} record(s) are ready to archive, but"
            f" {result.held_back_rows} older record(s) sit above row"
            f" {result.first_kept_id} (the first record the window keeps) and"
            " cannot be covered by the same archive yet."
        )
    if result.state == BLOCKED:
        oldest = result.oldest_held_back_age_days or 0.0
        return (
            f"Retention cannot progress: {result.held_back_rows} record(s)"
            f" older than the window sit above row {result.first_kept_id}."
            f" The oldest is {oldest:.1f} day(s) old. They are preserved until"
            " the records above them also age out."
        )
    return f"{count_word}: {result.total_rows} record(s); state unknown."


def diagnose(
    db_path: Union[str, Path],
    window_days: int,
    *,
    now: Optional[float] = None,
    verify_archives: bool = True,
    archives_limit: Optional[int] = 1,
) -> RetentionDiagnostics:
    """Describe retention without changing anything.

    Parameters
    ----------
    db_path:
        The audit database to inspect.
    window_days:
        ``security.audit_retention_days``. Zero or less means retention is off.
    now:
        The instant the window is measured against; defaults to the wall clock.
    verify_archives:
        Whether to check published archives at all. Health uses this; the
        diagnostic itself can still report retention without touching archives.
    archives_limit:
        Verify only the newest *n* archives' contents (still checking that every
        other one exists). ``None`` verifies all of them.
    """
    window = max(0, int(window_days or 0))
    path = Path(db_path).expanduser()
    moment = time.time() if now is None else float(now)
    result = RetentionDiagnostics(db_path=str(path), window_days=window, state=DISABLED)
    if not path.is_file():
        result.state = NO_LOG
        result.chain_ok = True  # nothing exists to be inconsistent
        result.message = "No audit log at this path yet."
        return result

    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        result.state = UNAVAILABLE
        result.message = f"Cannot open the audit log: {exc}"
        return result
    try:
        rows = conn.execute(_SELECT_ROWS).fetchall()
        anchors = conn.execute(_SELECT_ANCHORS).fetchall()
    except sqlite3.Error as exc:
        result.state = UNAVAILABLE
        result.message = f"Cannot read the audit log: {exc}"
        return result
    finally:
        conn.close()

    result.anchor_id = int(anchors[-1][0]) if anchors else None
    anchor_hash = str(anchors[-1][1] or "") if anchors else ""
    result.last_prune_at = float(anchors[-1][2]) if anchors else None
    result.history = [
        {
            "archived_through_id": int(row[0]),
            "archived_through_hash": str(row[1] or ""),
            "archived_at": float(row[2]),
            "rows_archived": int(row[3]),
            "archive_path": str(row[4] or ""),
        }
        for row in anchors
    ]
    result.chain_ok, result.chain_broken_at = _verify_chain(
        rows, result.anchor_id, anchor_hash
    )
    result.total_rows = len(rows)
    if rows:
        stamps = [float(row[1] or 0.0) for row in rows]
        result.oldest_at = min(stamps)
        result.newest_at = max(stamps)

    cutoff = moment - window * _DAY
    result.cutoff = cutoff
    recent_ids: List[int] = []
    held_ids: List[int] = []
    held_times: List[float] = []
    for row in rows:
        row_id = int(row[0])
        timestamp = float(row[1] or 0.0)
        if timestamp >= cutoff:
            recent_ids.append(row_id)
        else:
            result.eligible_rows += 1
            if result.anchor_id is not None and row_id <= result.anchor_id:
                result.unarchived_rows += 1
    result.recent_rows = len(recent_ids)
    result.first_kept_id = min(recent_ids) if recent_ids else None

    if result.first_kept_id is None:
        result.archivable_rows = len(rows)
    else:
        result.archivable_rows = sum(
            1 for row in rows if int(row[0]) < int(result.first_kept_id)
        )
        for row in rows:
            row_id = int(row[0])
            timestamp = float(row[1] or 0.0)
            if row_id >= int(result.first_kept_id) and timestamp < cutoff:
                held_ids.append(row_id)
                held_times.append(timestamp)

    result.held_back_rows = len(held_ids)
    if held_ids:
        result.held_back_ranges = _ranges(held_ids)
        result.oldest_held_back = min(held_times)
        result.newest_held_back = max(held_times)
        result.oldest_held_back_age_days = max(
            0.0, (moment - result.oldest_held_back) / _DAY
        )
        result.held_back_since_last_prune = (
            result.last_prune_at is not None
            and result.oldest_held_back < result.last_prune_at
        )

    if window <= 0:
        result.state = DISABLED
    elif not rows:
        result.state = EMPTY
    elif result.held_back_rows and result.archivable_rows:
        result.state = PARTIAL
    elif result.held_back_rows:
        result.state = BLOCKED
    elif result.archivable_rows:
        result.state = PROGRESSING
    else:
        result.state = IDLE
    result.message = _summarise(result, "audit log")

    if verify_archives:
        _summarise_archives(result, path, archives_limit)
    return result


def retention_view(
    diagnostic: RetentionDiagnostics, *, previous_held_back: Optional[int] = None
) -> Dict[str, Any]:
    """Classify a diagnostic for a health surface.

    Returns ``{level, message, held_back, worsening}`` with the same level
    vocabulary ``nico.notifier.evaluate_delivery`` uses (ok/warn/fail/skip), so
    ``nico health`` and ``jarvis doctor`` report one verdict instead of two
    opinions. Integrity failures are checked first and fail closed: a broken
    chain or an unverifiable archive is never reported as a warning.

    ``previous_held_back`` is optional because these surfaces are stateless
    between runs; a caller that kept the previous count gets the "is it getting
    worse" answer, otherwise the message says whether the condition has already
    survived a retention cycle.
    """
    worsening = previous_held_back is not None and (
        diagnostic.held_back_rows > int(previous_held_back)
    )
    base = {
        "held_back": diagnostic.held_back_rows,
        "worsening": worsening,
        "state": diagnostic.state,
        "progress": diagnostic.progress,
    }
    if diagnostic.state == UNAVAILABLE:
        return {**base, "level": "fail", "message": diagnostic.message}
    if diagnostic.chain_ok is False:
        return {
            **base,
            "level": "fail",
            "message": (
                "Audit chain is broken at row"
                f" {diagnostic.chain_broken_at}; retention is blocked until it"
                " is investigated"
            ),
        }
    if diagnostic.archives_invalid:
        return {
            **base,
            "level": "fail",
            "message": (
                "Published archive(s) do not verify:"
                f" {', '.join(diagnostic.archives_invalid)}"
            ),
        }
    if diagnostic.archives_missing:
        return {
            **base,
            "level": "fail",
            "message": (
                "Recorded archive(s) are missing:"
                f" {', '.join(diagnostic.archives_missing)}"
            ),
        }
    if diagnostic.state == DISABLED:
        return {**base, "level": "skip", "message": diagnostic.message}
    if diagnostic.state == NO_LOG:
        return {**base, "level": "skip", "message": diagnostic.message}
    if diagnostic.held_back_rows:
        message = diagnostic.message
        if worsening:
            message += " Held-back records increased since the previous check."
        elif diagnostic.held_back_since_last_prune:
            message += " The condition has already survived a retention cycle."
        return {**base, "level": "warn", "message": message}
    return {**base, "level": "ok", "message": diagnostic.message}


def held_back_records(
    db_path: Union[str, Path],
    diagnostics: RetentionDiagnostics,
    *,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Read the held-back rows themselves, read-only.

    Callers are expected to authorise this (``audit:read``) before showing
    anything it returns: the rows carry the same preview text as the log.
    """
    if diagnostics.first_kept_id is None or diagnostics.cutoff is None:
        return []
    if not diagnostics.held_back_rows:
        return []
    path = Path(db_path).expanduser()
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    sql = (
        "SELECT id, timestamp, event_type, findings_json, content_preview,"
        " action_taken, row_hash, prev_hash FROM security_events"
        " WHERE id >= ? AND timestamp < ? ORDER BY id"
    )
    params: List[Any] = [int(diagnostics.first_kept_id), float(diagnostics.cutoff)]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return [
        {
            "id": int(row[0]),
            "timestamp": float(row[1] or 0.0),
            "event_type": str(row[2] or ""),
            "findings_json": str(row[3] or ""),
            "content_preview": str(row[4] or ""),
            "action_taken": str(row[5] or ""),
            "row_hash": str(row[6] or ""),
            "prev_hash": str(row[7] or ""),
        }
        for row in rows
    ]


def _summarise_archives(
    result: RetentionDiagnostics,
    path: Path,
    archives_limit: Optional[int],
) -> None:
    """Attach archive and temporary counts from the read-only inspector."""
    from openjarvis.security.audit_archives import NOT_CHECKED, inspect

    try:
        report = inspect(path, probe_leases=False, archives_limit=archives_limit)
    except OSError as exc:  # pragma: no cover - defensive
        result.archives_invalid.append(f"could not list archives: {exc}")
        return
    result.archives_checked = sum(
        1 for entry in report.archives if entry.state != NOT_CHECKED
    )
    result.archives_not_checked = sum(
        1 for entry in report.archives if entry.state == NOT_CHECKED
    )
    result.archives_invalid = [entry.name for entry in report.invalid]
    result.archives_missing = [entry.name for entry in report.missing]
    result.malformed_archives = list(report.malformed)
    result.temporaries = len(report.temporaries)
    result.leased_temporaries = sum(
        1
        for item in report.temporaries
        if item.state in {"unprobed", "active", "orphan"}
    )


__all__ = [
    "BLOCKED",
    "DISABLED",
    "EMPTY",
    "IDLE",
    "NO_LOG",
    "PARTIAL",
    "PROGRESSING",
    "RetentionDiagnostics",
    "UNAVAILABLE",
    "diagnose",
    "held_back_records",
    "retention_view",
]
