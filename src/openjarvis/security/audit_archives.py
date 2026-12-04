"""Read-only inspection of retained audit archives.

Retention moves whole prefixes of the audit chain into archive databases.
This module answers the questions an owner or an auditor has about that
history — what was archived, whether each file still verifies, and whether the
chain continues correctly from one archive to the next — without giving the
inspector any way to change it.

Everything here is read-only by construction: databases are opened with
``mode=ro`` (so a missing log is reported, not created), nothing is renamed,
deleted, repaired or pruned, and the only lock taken is a momentary liveness
probe on a temporary archive's lease, released before it is reported.

States reported for an archive:

``valid``
    Every stored row hash recomputes and every ``prev_hash`` link matches.
``invalid``
    A row hash or a link inside the file does not match, or the file is empty.
``unreadable``
    Not a SQLite database, or it has no ``security_events`` table.
``missing``
    A recorded anchor names a file that is not on disk.
``unrecorded``
    A published archive on disk that no retention anchor refers to. This is
    what an interrupted prune leaves behind: the file exists, the rows were
    never deleted, and the next prune reuses it.
``anchor-mismatch``
    The file's last row is not the row its anchor names.

States reported for a temporary:

``active``
    Its lease is held by a running pruner.
``orphan``
    Its lease is free, so its owner is gone; ``audit prune`` removes it.
``unverified``
    No lease at all, so ownership cannot be proved and nothing will remove it.
"""

from __future__ import annotations

import os
import sqlite3
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from openjarvis.security.audit import chain_fields, row_chain_hash

VALID = "valid"
INVALID = "invalid"
UNREADABLE = "unreadable"
MISSING = "missing"
UNRECORDED = "unrecorded"
ANCHOR_MISMATCH = "anchor-mismatch"
#: Present but deliberately not read, because the caller asked for a bounded
#: pass (health runs verify the newest archive only).
NOT_CHECKED = "not-checked"

ACTIVE = "active"
ORPHAN = "orphan"
UNVERIFIED = "unverified"


def iso_time(timestamp: Optional[float]) -> Optional[str]:
    """Format a stored epoch timestamp, or ``None``."""
    if timestamp is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(float(timestamp)))


@dataclass(frozen=True)
class ArchiveInfo:
    """One published archive, as recorded and as found on disk."""

    name: str
    path: str
    exists: bool = False
    size: int = 0
    rows: int = 0
    first_id: Optional[int] = None
    last_id: Optional[int] = None
    recorded: bool = False
    anchor_id: Optional[int] = None
    anchor_hash: str = ""
    rows_recorded: int = 0
    archived_at: Optional[float] = None
    state: str = MISSING
    detail: str = ""
    chain: str = "unknown"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "exists": self.exists,
            "size": self.size,
            "rows": self.rows,
            "first_id": self.first_id,
            "last_id": self.last_id,
            "recorded": self.recorded,
            "anchor_id": self.anchor_id,
            "anchor_hash": self.anchor_hash,
            "rows_recorded": self.rows_recorded,
            "archived_at": self.archived_at,
            "archived_at_iso": iso_time(self.archived_at),
            "state": self.state,
            "detail": self.detail,
            "chain": self.chain,
        }


@dataclass(frozen=True)
class TemporaryInfo:
    """One abandoned (or in-use) archive temporary."""

    name: str
    path: str
    state: str
    detail: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "state": self.state,
            "detail": self.detail,
        }


@dataclass
class ArchiveReport:
    """Everything ``audit archives`` reports, computed without writing."""

    db_path: str
    archives: List[ArchiveInfo] = field(default_factory=list)
    temporaries: List[TemporaryInfo] = field(default_factory=list)
    malformed: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    @property
    def missing(self) -> List[ArchiveInfo]:
        return [entry for entry in self.archives if entry.state == MISSING]

    @property
    def invalid(self) -> List[ArchiveInfo]:
        return [
            entry
            for entry in self.archives
            if entry.state in {INVALID, UNREADABLE, ANCHOR_MISMATCH}
            or entry.chain == "broken"
        ]

    @property
    def unrecorded(self) -> List[ArchiveInfo]:
        return [entry for entry in self.archives if not entry.recorded]

    @property
    def ok(self) -> bool:
        """Whether every *recorded* archive is present and verifies."""
        return not self.missing and not self.invalid

    def to_dict(self) -> Dict[str, Any]:
        return {
            "db_path": self.db_path,
            "ok": self.ok,
            "archives": [entry.to_dict() for entry in self.archives],
            "temporaries": [entry.to_dict() for entry in self.temporaries],
            "malformed": list(self.malformed),
            "missing": [entry.name for entry in self.missing],
            "invalid": [entry.name for entry in self.invalid],
            "unrecorded": [entry.name for entry in self.unrecorded],
            "notes": list(self.notes),
        }


def _open_read_only(path: Union[str, Path]) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True)


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _read_anchors(db_path: Path) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Read ``audit_retention`` oldest-first, or explain why it is unavailable."""
    if not db_path.is_file():
        return [], "no audit log at this path"
    try:
        conn = _open_read_only(db_path)
    except sqlite3.Error as exc:
        return [], f"cannot open the audit log: {exc}"
    try:
        if not _has_table(conn, "audit_retention"):
            return [], "the audit log has no retention history yet"
        rows = conn.execute(
            "SELECT archived_through_id, archived_through_hash, archived_at,"
            " rows_archived, archive_path FROM audit_retention"
            " ORDER BY archived_through_id"
        ).fetchall()
    except sqlite3.Error as exc:
        return [], f"cannot read retention history: {exc}"
    finally:
        conn.close()
    return [
        {
            "anchor_id": int(row[0]),
            "anchor_hash": str(row[1] or ""),
            "archived_at": float(row[2]),
            "rows_archived": int(row[3]),
            "archive_path": str(row[4] or ""),
        }
        for row in rows
    ], None


def _read_rows(path: Path) -> Tuple[List[Tuple[Any, ...]], Optional[str]]:
    """Read an archive's rows without writing, or explain why it cannot be read."""
    try:
        conn = _open_read_only(path)
    except sqlite3.Error as exc:
        return [], f"cannot open the archive: {exc}"
    try:
        if not _has_table(conn, "security_events"):
            return [], "the file has no security_events table"
        # Archives written before P0-3 have no actor columns. Their rows are
        # read as "no actor recorded, hash version 1" rather than rejected.
        present = {
            str(info[1])
            for info in conn.execute("PRAGMA table_info(security_events)").fetchall()
        }
        extra = (
            ", actor_type, actor_id, device_id, surface, hash_version"
            if {"actor_type", "actor_id", "device_id", "surface", "hash_version"}
            <= present
            else ", '', '', '', '', 1"
        )
        rows = conn.execute(
            "SELECT id, timestamp, event_type, findings_json, content_preview,"
            " action_taken, row_hash, prev_hash"
            + extra
            + " FROM security_events ORDER BY id"
        ).fetchall()
    except sqlite3.Error as exc:
        return [], f"cannot read the archive: {exc}"
    finally:
        conn.close()
    return rows, None


def _verify_rows(
    rows: List[Tuple[Any, ...]], expected_prev: str
) -> Tuple[str, str, str]:
    """Verify one archive's internal chain.

    Returns ``(state, detail, chain_link)``. The link is relative to the
    previous archive's anchor hash, which is what makes consecutive archives a
    single verifiable chain.
    """
    if not rows:
        return INVALID, "the archive holds no records", "unknown"
    chain = "start"
    if expected_prev:
        chain = "linked" if str(rows[0][7] or "") == expected_prev else "broken"
    prev = expected_prev
    for row in rows:
        rid, ts, etype, findings, preview, action, stored_hash, stored_prev = row[:8]
        if not stored_hash:
            # A row that predates the Merkle upgrade has nothing to verify.
            prev = str(stored_prev or "")
            continue
        if str(stored_prev or "") != prev:
            return INVALID, f"broken link at row {rid}", chain
        actor_type, actor_id, device_id, surface, version = chain_fields(row)
        if (
            row_chain_hash(
                stored_prev,
                ts,
                etype,
                findings,
                preview,
                action,
                actor_type=actor_type,
                actor_id=actor_id,
                device_id=device_id,
                surface=surface,
                hash_version=version,
            )
            != stored_hash
        ):
            return INVALID, f"row hash mismatch at row {rid}", chain
        prev = str(stored_hash)
    return VALID, "", chain


def _check_archive(
    path: Path,
    *,
    anchor_id: Optional[int],
    anchor_hash: str,
    rows_recorded: int,
    archived_at: Optional[float],
    expected_prev: str,
    recorded: bool,
    name: Optional[str] = None,
    verify: bool = True,
) -> ArchiveInfo:
    """Verify one archive file and describe it."""
    label = name or path.name
    common: Dict[str, Any] = {
        "name": label,
        "path": str(path),
        "recorded": recorded,
        "anchor_id": anchor_id,
        "anchor_hash": anchor_hash,
        "rows_recorded": rows_recorded,
        "archived_at": archived_at,
    }
    if not path.is_file():
        return ArchiveInfo(
            **common,
            state=MISSING,
            detail="recorded archive is not on disk" if recorded else "not on disk",
        )
    try:
        size = path.stat().st_size
    except OSError as exc:
        return ArchiveInfo(
            **common,
            state=UNREADABLE,
            detail=f"cannot stat the archive: {exc}",
        )
    if not verify:
        # Existence and size only: a bounded caller never opens the file.
        return ArchiveInfo(
            **common,
            exists=True,
            size=size,
            state=NOT_CHECKED,
            detail="content not verified in this pass",
        )
    rows, error = _read_rows(path)
    if error is not None:
        return ArchiveInfo(
            **common,
            exists=True,
            size=size,
            state=UNREADABLE,
            detail=error,
        )
    state, detail, chain = _verify_rows(rows, expected_prev)
    first_id = int(rows[0][0]) if rows else None
    last_id = int(rows[-1][0]) if rows else None
    if state == VALID and recorded and anchor_id is not None:
        if last_id != anchor_id or str(rows[-1][6] or "") != str(anchor_hash or ""):
            state = ANCHOR_MISMATCH
            detail = (
                f"the archive ends at row {last_id}, but its anchor names row"
                f" {anchor_id}"
            )
        elif rows_recorded and len(rows) != rows_recorded:
            state = INVALID
            detail = (
                f"the archive holds {len(rows)} row(s), but its anchor records"
                f" {rows_recorded}"
            )
    return ArchiveInfo(
        **common,
        exists=True,
        size=size,
        rows=len(rows),
        first_id=first_id,
        last_id=last_id,
        state=state,
        detail=detail,
        chain=chain,
    )


def _as_unrecorded(info: ArchiveInfo) -> ArchiveInfo:
    """Relabel a verified on-disk archive that no anchor refers to."""
    if info.state in {VALID, INVALID, UNREADABLE}:
        return replace(
            info,
            state=UNRECORDED,
            chain="unrecorded",
            detail=(
                "published but never recorded by a retention anchor;"
                " the next prune reuses it"
                + (f" ({info.detail})" if info.detail else "")
            ),
        )
    return replace(info, chain="unrecorded")


def _probe_lease(lease_path: Path) -> str:
    """Classify a temporary by probing its lease, then release it immediately."""
    from openjarvis.security.audit import _try_lock_lease, _unlock

    if not lease_path.exists():
        return UNVERIFIED
    lease = _try_lock_lease(lease_path)
    if lease is None:
        return ACTIVE
    try:
        _unlock(lease)
    finally:
        lease.close()
    return ORPHAN


def inspect(
    db_path: Union[str, Path],
    *,
    probe_leases: bool = True,
    archives_limit: Optional[int] = None,
) -> ArchiveReport:
    """Describe every archive of *db_path* without changing anything.

    Parameters
    ----------
    db_path:
        The audit log whose archives should be inspected.
    probe_leases:
        Whether to try each temporary's lease to tell a live one from an
        orphan. Probing takes the lock for an instant and releases it; on
        Windows a probe against a held lock retries for up to ~10 seconds, so
        a caller that must stay fast can turn it off and read ``unprobed``.
    archives_limit:
        Verify the contents of only the newest *n* recorded archives, still
        checking that every other one exists. Health runs use this so a long
        history cannot turn a diagnostic into a slow scan; ``None`` verifies
        everything, which is what the ``audit archives`` commands do.
    """
    from openjarvis.security.audit import archive_name_pattern, archive_temp_pattern

    path = Path(db_path)
    report = ArchiveReport(db_path=str(path))
    anchors, note = _read_anchors(path)
    if note:
        report.notes.append(note)

    directory = path.parent
    published_files: Dict[str, Path] = {}
    temporaries: List[Path] = []
    leases: List[Path] = []
    malformed: List[str] = []
    name_pattern = archive_name_pattern(path)
    temp_pattern = archive_temp_pattern(path)
    prefix = f"{path.stem}.archive-"
    directory_readable = True
    try:
        entries = list(os.scandir(directory))
    except OSError as exc:
        entries = []
        directory_readable = False
        report.notes.append(f"cannot list {directory}: {exc}")
    for entry in entries:
        # Symlinks are never followed, and never reported as an archive.
        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
            continue
        base = entry.name
        if base.endswith(".lock"):
            if temp_pattern.match(base[: -len(".lock")]):
                leases.append(Path(entry.path))
            continue
        if temp_pattern.match(base):
            temporaries.append(Path(entry.path))
            continue
        if name_pattern.match(base):
            published_files[base] = Path(entry.path)
        elif base.startswith(prefix):
            malformed.append(base)
    if not directory_readable and anchors:
        report.notes.append(
            "archive names cannot be checked while the directory is unreadable"
        )

    # The anchors are the chain of record: each archive's first row must
    # continue from the hash the previous anchor recorded, whether or not that
    # previous file is still readable.
    expected_prev = ""
    accounted: set[str] = set()
    seen_anchor_ids: set[int] = set()
    deepest = (
        0 if archives_limit is None else max(0, len(anchors) - int(archives_limit))
    )
    for index, anchor in enumerate(anchors):
        if anchor["anchor_id"] in seen_anchor_ids:
            report.notes.append(
                f"two anchors claim row {anchor['anchor_id']}; checked separately"
            )
        seen_anchor_ids.add(anchor["anchor_id"])
        archive_path = (
            Path(anchor["archive_path"])
            if anchor["archive_path"]
            else directory / "<unrecorded path>"
        )
        info = _check_archive(
            archive_path,
            anchor_id=anchor["anchor_id"],
            anchor_hash=anchor["anchor_hash"],
            rows_recorded=anchor["rows_archived"],
            archived_at=anchor["archived_at"],
            expected_prev=expected_prev,
            recorded=True,
            verify=index >= deepest,
        )
        if anchor["archive_path"] and archive_path.parent != directory:
            note = "stored outside the audit directory"
            info = replace(
                info, detail=f"{info.detail}; {note}" if info.detail else note
            )
        report.archives.append(info)
        accounted.add(str(archive_path))
        expected_prev = str(anchor["anchor_hash"])

    for name, archive_path in sorted(published_files.items()):
        if str(archive_path) in accounted:
            continue
        report.archives.append(
            _as_unrecorded(
                _check_archive(
                    archive_path,
                    anchor_id=None,
                    anchor_hash="",
                    rows_recorded=0,
                    archived_at=None,
                    expected_prev=expected_prev,
                    recorded=False,
                    name=name,
                )
            )
        )

    report.malformed = sorted(malformed)
    for temporary in sorted(temporaries, key=lambda item: item.name):
        lease_path = Path(f"{temporary}.lock")
        if probe_leases:
            state = _probe_lease(lease_path)
            detail = {
                ACTIVE: "a pruner is using this file",
                ORPHAN: "its owner is gone; audit prune removes it",
                UNVERIFIED: "no lease, so nothing will remove it",
            }[state]
        else:
            state = UNVERIFIED if not lease_path.exists() else "unprobed"
            detail = "lease probing was disabled"
        report.temporaries.append(
            TemporaryInfo(
                name=temporary.name, path=str(temporary), state=state, detail=detail
            )
        )
    for lease in sorted(leases, key=lambda item: item.name):
        base = lease.name[: -len(".lock")]
        if not (lease.parent / base).exists():
            report.temporaries.append(
                TemporaryInfo(
                    name=lease.name,
                    path=str(lease),
                    state="lone-lease",
                    detail="a lease whose temporary is gone; audit prune removes it",
                )
            )
    return report


def read_records(
    path: Union[str, Path], *, limit: Optional[int] = None
) -> List[Dict[str, Any]]:
    """Read an archive's records for detailed inspection, read-only.

    This is the second, more sensitive access level: it returns what was
    recorded, not just that the file verifies. Callers are expected to
    authorise it before calling.
    """
    rows, error = _read_rows(Path(path))
    if error is not None:
        raise ValueError(error)
    selected = rows if limit is None else rows[: int(limit)]
    return [
        {
            "id": int(row[0]),
            "timestamp": float(row[1]) if row[1] is not None else None,
            "timestamp_iso": iso_time(row[1]),
            "event_type": str(row[2] or ""),
            "findings_json": str(row[3] or ""),
            "content_preview": str(row[4] or ""),
            "action_taken": str(row[5] or ""),
            "row_hash": str(row[6] or ""),
            "prev_hash": str(row[7] or ""),
            # Empty for records archived before P0-3: they had no actor field,
            # and the inspector reports that rather than guessing one.
            "actor_type": str(chain_fields(row)[0] or ""),
            "actor_id": str(chain_fields(row)[1] or ""),
            "device_id": str(chain_fields(row)[2] or ""),
            "surface": str(chain_fields(row)[3] or ""),
        }
        for row in selected
    ]


__all__ = [
    "ACTIVE",
    "ANCHOR_MISMATCH",
    "ArchiveInfo",
    "ArchiveReport",
    "INVALID",
    "MISSING",
    "NOT_CHECKED",
    "ORPHAN",
    "TemporaryInfo",
    "UNREADABLE",
    "UNRECORDED",
    "UNVERIFIED",
    "VALID",
    "inspect",
    "iso_time",
    "read_records",
]
