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
