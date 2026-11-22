"""Read-only inspection of retained audit archives.

The inspector must answer real questions about retention — what was archived,
does each file still verify, does the chain continue, was a prune interrupted —
without being able to change any of it. These tests build genuine archives with
the real pruning path (no fixture database is hand-written) and then assert both
the report and the fact that nothing on disk moved.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

from click.testing import CliRunner

from openjarvis.cli.audit_cmd import audit
from openjarvis.security.audit import (
    _ARCHIVE_LEASE_SUFFIX,
    AuditLogger,
    _acquire_archive_lease,
)
from openjarvis.security.audit_archives import (
    ACTIVE,
    ORPHAN,
    UNVERIFIED,
    inspect,
    read_records,
)
from openjarvis.security.types import SecurityEvent, SecurityEventType

DAY = 86400.0


def _log(logger: AuditLogger, *, age_days: float, text: str) -> None:
    logger.log(
        SecurityEvent(
            event_type=SecurityEventType.TOOL_EXECUTED,
            timestamp=time.time() - age_days * DAY,
            findings=[],
            content_preview=text,
            action_taken="success",
        )
    )


def _one_archive(directory: Path) -> tuple[Path, str]:
    """Prune three old rows into a real archive; return ``(db, archive_name)``."""
    db = directory / "audit.db"
    logger = AuditLogger(db_path=db)
    try:
        for index in range(3):
            _log(logger, age_days=100, text=f"first-{index}")
        result = logger.prune(30)
    finally:
        logger.close()
    return db, Path(result["archive_path"]).name


def _two_archives(directory: Path) -> tuple[Path, str, str]:
    """Prune rows 1-3, then rows 4-6, so the second archive continues the chain."""
    db = directory / "audit.db"
    logger = AuditLogger(db_path=db)
    try:
        for index in range(3):
            _log(logger, age_days=100, text=f"first-{index}")
        first = logger.prune(30)
        for index in range(3):
            _log(logger, age_days=100, text=f"second-{index}")
        second = logger.prune(30)
    finally:
        logger.close()
    return db, Path(first["archive_path"]).name, Path(second["archive_path"]).name


def _config(db: Path, *, policy: str = "", default_deny: bool = False):
    return SimpleNamespace(
        security=SimpleNamespace(
            audit_log_path=str(db),
            audit_retention_days=30,
            capabilities=SimpleNamespace(policy_path=policy, default_deny=default_deny),
        )
    )


def _run(monkeypatch, db: Path, *args: str, **kwargs):
    monkeypatch.setattr(
        "openjarvis.core.config.load_config", lambda *a, **k: _config(db, **kwargs)
    )
    return CliRunner().invoke(audit, list(args))


def _snapshot(directory: Path) -> dict[str, tuple[int, int, str]]:
    """Size, mtime and digest of every file, to prove an inspection wrote nothing."""
    state = {}
    for path in sorted(directory.iterdir()):
        if not path.is_file():
            continue
        data = path.read_bytes()
        state[path.name] = (
            len(data),
            path.stat().st_mtime_ns,
            hashlib.sha256(data).hexdigest(),
        )
    return state


# -- report contents --------------------------------------------------------


def test_no_audit_log_is_reported_not_raised(tmp_path: Path):
    report = inspect(tmp_path / "missing.db")
    assert report.archives == []
    assert report.ok is True
    assert any("no audit log" in note for note in report.notes)


def test_a_log_without_retention_history_has_no_archives(tmp_path: Path):
    db = tmp_path / "audit.db"
    logger = AuditLogger(db_path=db)
    logger.close()
    report = inspect(db)
    assert report.archives == []
    assert report.ok is True

    # A log written before retention existed has no anchor table at all; that
    # is reported as a note rather than crashing the listing.
    legacy = tmp_path / "legacy.db"
    with sqlite3.connect(legacy) as conn:
        conn.execute(
            "CREATE TABLE security_events (id INTEGER PRIMARY KEY, timestamp REAL)"
        )
    legacy_report = inspect(legacy)
    assert legacy_report.archives == []
    assert any("no retention history" in note for note in legacy_report.notes)


def test_one_valid_archive_is_described(tmp_path: Path):
    db, name = _one_archive(tmp_path)
    report = inspect(db)
    assert [entry.name for entry in report.archives] == [name]
    entry = report.archives[0]
    assert entry.state == "valid"
    assert entry.chain == "start"
    assert entry.rows == 3
    assert entry.rows_recorded == 3
    assert entry.anchor_id == 3
    assert entry.first_id == 1 and entry.last_id == 3
    assert entry.size > 0
    assert entry.recorded is True
    assert report.ok is True


def test_two_archives_are_linked_into_one_chain(tmp_path: Path):
    db, first, second = _two_archives(tmp_path)
    report = inspect(db)
    assert [entry.name for entry in report.archives] == [first, second]
    assert report.archives[0].chain == "start"
    assert report.archives[1].chain == "linked"
    assert report.archives[1].first_id == 4
    assert report.archives[1].anchor_id == 6
    assert report.ok is True


def test_a_corrupt_archive_is_unreadable(tmp_path: Path):
    db, name = _one_archive(tmp_path)
    (tmp_path / name).write_bytes(b"this is not a sqlite database" * 8)
    report = inspect(db)
    assert report.archives[0].state == "unreadable"
    assert report.ok is False


def test_a_tampered_archive_is_invalid(tmp_path: Path):
    db, name = _one_archive(tmp_path)
    with sqlite3.connect(tmp_path / name) as conn:
        conn.execute("UPDATE security_events SET content_preview = 'rewritten'")
    report = inspect(db)
    entry = report.archives[0]
    assert entry.state == "invalid"
    assert "hash mismatch" in entry.detail
    assert report.ok is False


def test_a_missing_archive_is_reported(tmp_path: Path):
    db, name = _one_archive(tmp_path)
    (tmp_path / name).unlink()
    report = inspect(db)
    assert report.archives[0].state == "missing"
    assert report.archives[0].size == 0
    assert [entry.name for entry in report.missing] == [name]
    assert report.ok is False


def test_an_anchor_that_names_the_wrong_row_is_reported(tmp_path: Path):
    db, _ = _one_archive(tmp_path)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE audit_retention SET archived_through_id = 2"
            " WHERE archived_through_id = 3"
        )
    report = inspect(db)
    assert report.archives[0].state == "anchor-mismatch"
    assert "anchor names row 2" in report.archives[0].detail
    assert report.ok is False


def test_an_archive_that_does_not_continue_the_chain_is_reported(tmp_path: Path):
    db, _, second = _two_archives(tmp_path)
    # Rewrite the second archive's first row so it verifies internally but
    # continues from a hash the previous anchor never produced.
    with sqlite3.connect(tmp_path / second) as conn:
        row = conn.execute(
            "SELECT id, timestamp, event_type, findings_json, content_preview,"
            " action_taken FROM security_events ORDER BY id LIMIT 1"
        ).fetchone()
        wrong_prev = "0" * 64
        wrong_hash = hashlib.sha256(
            f"{wrong_prev}|{row[1]}|{row[2]}|{row[3]}|{row[4]}|{row[5]}".encode()
        ).hexdigest()
        conn.execute(
            "UPDATE security_events SET prev_hash = ?, row_hash = ? WHERE id = ?",
            (wrong_prev, wrong_hash, row[0]),
        )
    report = inspect(db)
    assert report.archives[1].chain == "broken"
    assert report.ok is False


def test_a_published_archive_without_an_anchor_is_unrecorded(tmp_path: Path):
    db, _, second = _two_archives(tmp_path)
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM audit_retention WHERE archived_through_id = 6")
    report = inspect(db)
    entry = next(item for item in report.archives if item.name == second)
    assert entry.recorded is False
    assert entry.state == "unrecorded"
    assert entry.chain == "unrecorded"
    # A pending archive is not a broken chain: the rows are still in the log.
    assert report.ok is True


def test_a_malformed_archive_name_is_listed_not_inspected(tmp_path: Path):
    db, name = _one_archive(tmp_path)
    (tmp_path / "audit.archive-nothex.db").write_bytes(b"x")
    report = inspect(db)
    assert report.malformed == ["audit.archive-nothex.db"]
    assert [entry.name for entry in report.archives] == [name]


def test_another_databases_archives_are_ignored(tmp_path: Path):
    db, name = _one_archive(tmp_path)
    other = "other.archive-1-" + "a" * 12 + ".db"
    (tmp_path / other).write_bytes(b"x")
    (tmp_path / "other.db.tmp-1-0123456789abcdef").write_bytes(b"x")
    report = inspect(db)
    assert [entry.name for entry in report.archives] == [name]
    assert report.malformed == []
    assert report.temporaries == []


# -- temporaries and leases -------------------------------------------------


def _temporary(directory: Path, *, lease: bool) -> Path:
    name = f"audit.archive-1-{'a' * 12}.db.tmp-4242-0123456789abcdef"
    path = directory / name
    path.write_bytes(b"temporary archive under construction")
    if lease:
        Path(f"{path}{_ARCHIVE_LEASE_SUFFIX}").write_bytes(b"L")
    return path


def test_a_temporary_without_a_lease_is_unverified(tmp_path: Path):
    db, _ = _one_archive(tmp_path)
    temporary = _temporary(tmp_path, lease=False)
    report = inspect(db)
    assert [item.state for item in report.temporaries] == [UNVERIFIED]
    assert temporary.exists(), "an unverified temporary must never be removed"


def test_a_held_lease_reads_as_active(tmp_path: Path):
    db, _ = _one_archive(tmp_path)
    temporary = _temporary(tmp_path, lease=True)
    lease = _acquire_archive_lease(Path(f"{temporary}{_ARCHIVE_LEASE_SUFFIX}"))
    assert lease is not None
    try:
        report = inspect(db)
    finally:
        lease.close()
    assert [item.state for item in report.temporaries] == [ACTIVE]
    assert temporary.exists()


def test_a_released_lease_reads_as_an_orphan_candidate(tmp_path: Path):
    db, _ = _one_archive(tmp_path)
    temporary = _temporary(tmp_path, lease=True)
    report = inspect(db)
    assert [item.state for item in report.temporaries] == [ORPHAN]
    assert "audit prune" in report.temporaries[0].detail
    # Reporting an orphan must not remove it: only a prune may do that.
    assert temporary.exists()
    assert Path(f"{temporary}{_ARCHIVE_LEASE_SUFFIX}").exists()


def test_records_can_be_read_for_inspection(tmp_path: Path):
    db, name = _one_archive(tmp_path)
    records = read_records(tmp_path / name)
    assert [record["content_preview"] for record in records] == [
        "first-0",
        "first-1",
        "first-2",
    ]
    assert all(record["row_hash"] for record in records)


# -- read-only guarantee ----------------------------------------------------


def test_inspection_leaves_every_file_unchanged(tmp_path: Path, monkeypatch):
    db, name, _ = _two_archives(tmp_path)
    temporary = _temporary(tmp_path, lease=True)
    before = _snapshot(tmp_path)
    inspect(db)
    inspect(db, probe_leases=False)
    read_records(tmp_path / name)
    assert _run(monkeypatch, db, "archives", "list").exit_code == 0
    assert _run(monkeypatch, db, "archives", "verify").exit_code == 0
    assert _run(monkeypatch, db, "archives", "show", name).exit_code == 0
    assert _run(monkeypatch, db, "archives", "show", name, "--records").exit_code == 0
    assert _snapshot(tmp_path) == before
    assert temporary.exists()


# -- command line -----------------------------------------------------------


def test_list_shows_archives_and_the_chain(tmp_path: Path, monkeypatch):
    db, first, second = _two_archives(tmp_path)
    result = _run(monkeypatch, db, "archives", "list")
    assert result.exit_code == 0, result.output
    assert first in result.output
    assert second in result.output
    assert "valid" in result.output
    assert "chain valid" in result.output


def test_list_emits_machine_readable_json(tmp_path: Path, monkeypatch):
    db, first, _ = _two_archives(tmp_path)
    result = _run(monkeypatch, db, "archives", "list", "--json")
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["archives"][0]["name"] == first
    assert payload["archives"][0]["rows"] == 3


def test_verify_passes_on_a_healthy_chain(tmp_path: Path, monkeypatch):
    db, _, _ = _two_archives(tmp_path)
    result = _run(monkeypatch, db, "archives", "verify")
    assert result.exit_code == 0, result.output
    assert "archive chain valid" in result.output


def test_verify_fails_when_an_archive_is_damaged(tmp_path: Path, monkeypatch):
    db, name, _ = _two_archives(tmp_path)
    (tmp_path / name).write_bytes(b"not a database" * 8)
    result = _run(monkeypatch, db, "archives", "verify")
    assert result.exit_code == 1
    assert "INVALID" in result.output


def test_verify_can_target_one_archive(tmp_path: Path, monkeypatch):
    db, _, second = _two_archives(tmp_path)
    result = _run(monkeypatch, db, "archives", "verify", "--archive", second)
    assert result.exit_code == 0, result.output
    assert "1 archive(s) checked" in result.output


def test_show_describes_one_archive(tmp_path: Path, monkeypatch):
    db, name = _one_archive(tmp_path)
    result = _run(monkeypatch, db, "archives", "show", name)
    assert result.exit_code == 0, result.output
    assert "anchor:     row 3" in result.output
    assert "state:      valid" in result.output
    assert "first-0" not in result.output, "metadata must not leak contents"


def test_show_refuses_an_unknown_name(tmp_path: Path, monkeypatch):
    db, _ = _one_archive(tmp_path)
    result = _run(monkeypatch, db, "archives", "show", "nope.db")
    assert result.exit_code != 0
    assert "No archive named" in result.output


def test_records_are_hidden_without_the_flag(tmp_path: Path, monkeypatch):
    db, name = _one_archive(tmp_path)
    result = _run(monkeypatch, db, "archives", "show", name)
    assert "first-0" not in result.output


def test_records_are_shown_with_the_flag(tmp_path: Path, monkeypatch):
    db, name = _one_archive(tmp_path)
    result = _run(monkeypatch, db, "archives", "show", name, "--records")
    assert result.exit_code == 0, result.output
    assert "first-0" in result.output


def test_record_inspection_is_denied_by_the_capability_policy(
    tmp_path: Path, monkeypatch
):
    db, name = _one_archive(tmp_path)
    policy = tmp_path / "capabilities.json"
    policy.write_text(
        json.dumps({"agents": [{"agent_id": "owner", "deny": ["audit:read"]}]}),
        encoding="utf-8",
    )
    denied = _run(
        monkeypatch, db, "archives", "show", name, "--records", policy=str(policy)
    )
    assert denied.exit_code != 0
    assert "audit:read" in denied.output
    assert "first-0" not in denied.output, "a denial must not leak the records"
    # Metadata stays available, and so does a policy that denies nothing.
    assert (
        _run(monkeypatch, db, "archives", "show", name, policy=str(policy)).exit_code
        == 0
    )
    allowed = _run(
        monkeypatch, db, "archives", "show", name, "--records", default_deny=False
    )
    assert allowed.exit_code == 0, allowed.output


def test_record_inspection_is_denied_by_deny_by_default(tmp_path: Path, monkeypatch):
    db, name = _one_archive(tmp_path)
    result = _run(
        monkeypatch, db, "archives", "show", name, "--records", default_deny=True
    )
    assert result.exit_code != 0
    assert "audit:read" in result.output


def test_a_missing_log_is_a_clear_error(tmp_path: Path, monkeypatch):
    result = _run(monkeypatch, tmp_path / "missing.db", "archives", "list")
    assert result.exit_code != 0
    assert "No audit log" in result.output


def test_an_unreadable_log_is_reported_not_raised(tmp_path: Path):
    db = tmp_path / "audit.db"
    db.write_bytes(b"definitely not sqlite" * 8)
    report = inspect(db)
    assert report.archives == []
    assert any("cannot" in note for note in report.notes)
