"""Audit retention that archives first and keeps the chain verifiable."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from openjarvis.security.audit import AuditLogger
from openjarvis.security.types import SecurityEvent, SecurityEventType

DAY = 86400.0


def log_event(logger: AuditLogger, *, age_days: float, text: str = "event") -> None:
    logger.log(
        SecurityEvent(
            event_type=SecurityEventType.TOOL_EXECUTED,
            timestamp=time.time() - age_days * DAY,
            findings=[],
            content_preview=text,
            action_taken="success",
        )
    )


@pytest.fixture
def audit(tmp_path: Path):
    logger = AuditLogger(db_path=tmp_path / "audit.db")
    yield logger
    logger.close()


def test_retention_disabled_deletes_nothing(audit: AuditLogger):
    for age in (100, 100, 100):
        log_event(audit, age_days=age)
    result = audit.prune(0)
    assert result["deleted"] == 0
    assert result["reason"] == "retention disabled"
    assert audit.count() == 3


def test_dry_run_reports_without_deleting(audit: AuditLogger):
    log_event(audit, age_days=100)
    log_event(audit, age_days=1)
    result = audit.prune(30, dry_run=True)
    assert result["deleted"] == 1
    assert "archive_path" not in result
    assert audit.count() == 2


def test_prune_archives_before_deleting(audit: AuditLogger, tmp_path: Path):
    for _ in range(3):
        log_event(audit, age_days=100)
    for _ in range(2):
        log_event(audit, age_days=1)

    archive = tmp_path / "archive.db"
    result = audit.prune(30, archive_path=archive)

    assert result["deleted"] == 3
    assert audit.count() == 2
    assert archive.is_file()
    with sqlite3.connect(archive) as conn:
        assert conn.execute("SELECT COUNT(*) FROM security_events").fetchone()[0] == 3
    # Retention itself must not look like tampering.
    assert audit.verify_chain() == (True, None)


def test_prune_keeps_chain_valid_across_two_windows(audit: AuditLogger):
    for age in (200, 150, 100):
        log_event(audit, age_days=age)
    for age in (40, 20):
        log_event(audit, age_days=age)
    for _ in range(2):
        log_event(audit, age_days=0)

    audit.prune(90)
    assert audit.verify_chain() == (True, None)
    audit.prune(10)
    assert audit.verify_chain() == (True, None)
    assert audit.count() == 2
    history = audit.retention_history()
    assert len(history) == 2
    assert history[0]["archived_through_id"] > history[1]["archived_through_id"]


def test_prune_refuses_a_broken_chain(audit: AuditLogger, tmp_path: Path):
    log_event(audit, age_days=100)
    log_event(audit, age_days=99)
    audit.close()
    with sqlite3.connect(tmp_path / "audit.db") as conn:
        conn.execute(
            "UPDATE security_events SET content_preview = 'tampered' WHERE id = 1"
        )
        conn.commit()
    reopened = AuditLogger(db_path=tmp_path / "audit.db")
    try:
        assert reopened.verify_chain()[0] is False
        with pytest.raises(ValueError, match="chain is broken"):
            reopened.prune(30)
        assert reopened.count() == 2
    finally:
        reopened.close()


def test_prune_never_overwrites_an_existing_archive(audit: AuditLogger, tmp_path: Path):
    log_event(audit, age_days=100)
    archive = tmp_path / "existing.db"
    archive.write_text("do not overwrite", encoding="utf-8")
    with pytest.raises(ValueError, match="Refusing to overwrite"):
        audit.prune(30, archive_path=archive)
    assert audit.count() == 1


def test_nothing_older_than_the_window_is_a_no_op(audit: AuditLogger):
    log_event(audit, age_days=1)
    result = audit.prune(30)
    assert result["deleted"] == 0
    assert result["reason"] == "nothing older than the retention window"


def test_retention_anchor_is_recorded(audit: AuditLogger):
    log_event(audit, age_days=100)
    log_event(audit, age_days=0)
    audit.prune(30)
    anchor_id, anchor_hash = audit.retention_anchor()
    assert anchor_id == 1
    assert anchor_hash
    assert audit.query(limit=10)[0].timestamp > time.time() - 2 * DAY


# -- retention may only delete what it archived -----------------------------


def _archive_rows(path: str) -> list[tuple[int, str]]:
    with sqlite3.connect(path) as conn:
        return [
            (int(row[0]), str(row[1] or ""))
            for row in conn.execute(
                "SELECT id, row_hash FROM security_events ORDER BY id"
            )
        ]


def test_the_deleted_rows_are_exactly_the_archived_rows(
    audit: AuditLogger, tmp_path: Path
):
    """No record may leave the log without a copy in the archive."""
    for index in range(2):
        log_event(audit, age_days=100, text=f"old-{index}")
    log_event(audit, age_days=1, text="recent")

    result = audit.prune(30)

    archived = {row[0] for row in _archive_rows(result["archive_path"])}
    live = {row[0] for row in audit._conn.execute("SELECT id FROM security_events")}
    assert archived == {1, 2}
    assert live == {3}
    assert archived | live == {1, 2, 3}
    assert archived & live == set()
    ok, broken = audit.verify_chain()
    assert ok, broken


def test_a_backdated_row_above_a_recent_one_survives(audit: AuditLogger):
    """A record older than the window but above a retained row is not deleted.

    Selecting eligible rows by timestamp alone would let
    ``DELETE id <= through_id`` remove row 1 here: it sits above the archived
    prefix yet below its anchor, so it would leave the log without ever having
    been archived.
    """
    log_event(audit, age_days=1, text="recent")
    log_event(audit, age_days=100, text="backdated")

    result = audit.prune(30)

    assert result["deleted"] == 0
    assert result["kept_out_of_order"] == 1
    assert audit.count() == 2
    assert {event.content_preview for event in audit.query(limit=10)} == {
        "recent",
        "backdated",
    }
    ok, broken = audit.verify_chain()
    assert ok, broken


def test_a_newer_row_does_not_block_the_prefix_below_it(audit: AuditLogger):
    for _ in range(2):
        log_event(audit, age_days=100)
    log_event(audit, age_days=1)

    result = audit.prune(30)

    assert result["deleted"] == 2
    assert audit.count() == 1


def test_prune_refuses_to_delete_against_an_incomplete_archive(
    audit: AuditLogger, tmp_path: Path
):
    """An archive that does not hold every row cannot authorise the delete."""
    for _ in range(3):
        log_event(audit, age_days=100)

    plan = audit.prune(30, dry_run=True)
    target = audit._default_archive_path(plan["through_id"], plan["through_hash"])
    # An interrupted run left an archive holding only its last row.
    with sqlite3.connect(target) as conn:
        conn.execute(
            "CREATE TABLE security_events (id INTEGER PRIMARY KEY, timestamp REAL,"
            " event_type TEXT, findings_json TEXT, content_preview TEXT,"
            " action_taken TEXT, row_hash TEXT DEFAULT '', prev_hash TEXT DEFAULT '')"
        )
        conn.execute(
            "INSERT INTO security_events (id, row_hash) VALUES (?, ?)",
            (plan["through_id"], plan["through_hash"]),
        )

    with pytest.raises(ValueError, match="Refusing to overwrite"):
        audit.prune(30)

    assert audit.count() == 3


def test_new_records_after_a_full_prune_stay_verifiable(audit: AuditLogger):
    """A drained log must keep recording a verifiable chain.

    A plain ``INTEGER PRIMARY KEY`` reuses id 1 once the table is empty, so the
    next records land at or below the retention anchor. ``verify_chain`` skips
    everything at or below the anchor, which made a tampered record pass
    silently: the check was vacuous, not correct.
    """
    for _ in range(2):
        log_event(audit, age_days=100)
    audit.prune(30)
    assert audit.count() == 0
    anchor_id, anchor_hash = audit.retention_anchor()

    log_event(audit, age_days=1, text="after retention")

    assert audit.count() == 1
    row = audit._conn.execute("SELECT id, prev_hash FROM security_events").fetchone()
    assert row[0] == anchor_id + 1, "an id may not be reused below the anchor"
    assert row[1] == anchor_hash, "the new chain must continue from the anchor"
    assert audit.verify_chain() == (True, None)

    # The chain is now genuinely verified, not skipped: tampering must fail.
    audit._conn.execute("UPDATE security_events SET content_preview = 'rewritten'")
    audit._conn.commit()
    ok, broken_at = audit.verify_chain()
    assert ok is False and broken_at == row[0]


def test_a_second_prune_cycle_records_its_own_anchor(
    audit: AuditLogger, tmp_path: Path
):
    """Pruning a log that retention already emptied must still work."""
    for _ in range(2):
        log_event(audit, age_days=100)
    first = audit.prune(30)
    for _ in range(2):
        log_event(audit, age_days=100)
    second = audit.prune(30)

    assert second["deleted"] == 2
    assert second["through_id"] > first["through_id"]
    assert audit.retention_anchor()[0] == second["through_id"]
    assert audit.count() == 0
    assert audit.verify_chain() == (True, None)
