"""Retention diagnostics: what is held back, why, and never by writing.

A record older than the window that sits above a newer record cannot be
archived yet: one anchor can only cover a contiguous prefix. These tests build
that situation with the real logger, then check that the diagnostic describes it
accurately, distinguishes it from an integrity failure, and changes nothing.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from openjarvis.cli.audit_cmd import audit
from openjarvis.security import audit_retention as retention
from openjarvis.security.audit import AuditLogger
from openjarvis.security.types import SecurityEvent, SecurityEventType

DAY = 86400.0
TEMP_NAME = "audit.archive-20220101.db.tmp-1234-0123456789abcdef"


def _log(logger: AuditLogger, *, age_days: float, text: str = "event", now=None):
    base = time.time() if now is None else now
    logger.log(
        SecurityEvent(
            event_type=SecurityEventType.TOOL_EXECUTED,
            timestamp=base - age_days * DAY,
            findings=[],
            content_preview=text,
            action_taken="success",
        )
    )


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "audit.db"


@pytest.fixture
def logger(db: Path):
    instance = AuditLogger(db_path=db)
    yield instance
    instance.close()


def _snapshot(directory: Path) -> dict[str, tuple[int, str]]:
    """Size and digest of every file, to prove a diagnostic wrote nothing."""
    state = {}
    for path in sorted(directory.iterdir()):
        if not path.is_file():
            continue
        data = path.read_bytes()
        state[path.name] = (len(data), hashlib.sha256(data).hexdigest())
    return state


def _config(db: Path, days: int = 30, default_deny: bool = False, policy: str = ""):
    return SimpleNamespace(
        security=SimpleNamespace(
            audit_log_path=str(db),
            audit_retention_days=days,
            capabilities=SimpleNamespace(policy_path=policy, default_deny=default_deny),
        )
    )


def _cli(monkeypatch, db: Path, *args: str, days: int = 30, default_deny: bool = False):
    config = _config(db, days, default_deny)
    monkeypatch.setattr("openjarvis.core.config.load_config", lambda *a, **k: config)
    return CliRunner().invoke(audit, list(args))


# --------------------------------------------------------------------------
# States: each condition gets its own name
# --------------------------------------------------------------------------


def test_no_log_is_reported_without_creating_one(tmp_path: Path):
    target = tmp_path / "audit.db"
    diagnostic = retention.diagnose(target, 30)
    assert diagnostic.state == retention.NO_LOG
    assert diagnostic.chain_ok is True
    assert not target.exists(), "a diagnostic must never create the audit log"
    assert "No audit log" in diagnostic.message


def test_disabled_retention_is_distinct_from_no_log(logger: AuditLogger, db: Path):
    now = time.time()
    _log(logger, age_days=10, now=now)
    diagnostic = retention.diagnose(db, 0, now=now)
    assert diagnostic.state == retention.DISABLED
    assert diagnostic.progress == "unknown"
    assert diagnostic.total_rows == 1
    assert diagnostic.held_back_rows == 0
    assert "disabled" in diagnostic.message


def test_empty_log_reports_empty(logger: AuditLogger, db: Path):
    diagnostic = retention.diagnose(db, 30)
    assert diagnostic.state == retention.EMPTY
    assert diagnostic.total_rows == 0
    assert diagnostic.chain_ok is True


def test_rows_inside_the_window_are_excluded_not_held_back(
    logger: AuditLogger, db: Path
):
    now = time.time()
    for age in (100, 100, 1):
        _log(logger, age_days=age, now=now)
    diagnostic = retention.diagnose(db, 30, now=now)
    assert diagnostic.state == retention.PROGRESSING
    assert diagnostic.recent_rows == 1
    assert diagnostic.eligible_rows == 2
    assert diagnostic.archivable_rows == 2
    assert diagnostic.held_back_rows == 0
    assert diagnostic.first_kept_id == 3
    assert diagnostic.progress == "clear"


def test_all_recent_rows_are_idle(logger: AuditLogger, db: Path):
    now = time.time()
    _log(logger, age_days=1, now=now)
    diagnostic = retention.diagnose(db, 30, now=now)
    assert diagnostic.state == retention.IDLE
    assert diagnostic.archivable_rows == 0
    assert diagnostic.held_back_rows == 0


# --------------------------------------------------------------------------
# Held-back rows: counted, aged, ranged and explained
# --------------------------------------------------------------------------


def test_one_backdated_row_above_a_recent_row_is_held_back(
    logger: AuditLogger, db: Path
):
    now = time.time()
    _log(logger, age_days=100, now=now, text="ordinary")
    _log(logger, age_days=1, now=now, text="recent")
    _log(logger, age_days=100, now=now, text="backdated")
    diagnostic = retention.diagnose(db, 30, now=now)
    assert diagnostic.state == retention.PARTIAL
    assert diagnostic.archivable_rows == 1
    assert diagnostic.held_back_rows == 1
    assert diagnostic.held_back_ranges == [(3, 3)]
    assert diagnostic.first_kept_id == 2
    assert diagnostic.oldest_held_back == diagnostic.newest_held_back
    assert abs((diagnostic.oldest_held_back_age_days or 0) - 100) < 0.01
    assert diagnostic.blocked is False
    assert diagnostic.progress == "partial"
    assert diagnostic.chain_ok is True


def test_multiple_held_back_rows_collapse_into_ranges(logger: AuditLogger, db: Path):
    now = time.time()
    _log(logger, age_days=1, now=now)
    _log(logger, age_days=100, now=now)
    _log(logger, age_days=200, now=now)
    _log(logger, age_days=400, now=now)
    _log(logger, age_days=0, now=now)
    diagnostic = retention.diagnose(db, 30, now=now)
    assert diagnostic.state == retention.BLOCKED
    assert diagnostic.archivable_rows == 0
    assert diagnostic.blocked is True
    assert diagnostic.held_back_rows == 3
    assert diagnostic.held_back_ranges == [(2, 4)]
    assert abs((diagnostic.oldest_held_back_age_days or 0) - 400) < 0.01
    assert diagnostic.newest_held_back > diagnostic.oldest_held_back


def test_prune_keeps_the_backdated_row_and_reports_it(logger: AuditLogger, db: Path):
    now = time.time()
    _log(logger, age_days=100, now=now)
    _log(logger, age_days=1, now=now)
    _log(logger, age_days=100, now=now)
    result = logger.prune(30)
    assert result["deleted"] == 1
    assert result["kept_out_of_order"] == 1
    assert logger.count() == 2

    diagnostic = retention.diagnose(db, 30, now=now)
    assert diagnostic.state == retention.BLOCKED
    assert diagnostic.held_back_rows == 1
    assert diagnostic.held_back_since_last_prune is True
    assert diagnostic.chain_ok is True
    assert retention.retention_view(diagnostic)["level"] == "warn"


# --------------------------------------------------------------------------
# Archives: a real failure, never a warning
# --------------------------------------------------------------------------


def test_archives_verify_after_a_prune(logger: AuditLogger, db: Path):
    now = time.time()
    for _ in range(3):
        _log(logger, age_days=100, now=now)
    logger.prune(30)
    diagnostic = retention.diagnose(db, 30, now=now, archives_limit=None)
    assert diagnostic.archives_checked == 1
    assert diagnostic.archives_invalid == []
    assert diagnostic.archives_missing == []
    assert diagnostic.anchor_id == 3
    assert diagnostic.history[0]["rows_archived"] == 3
    assert diagnostic.chain_ok is True


def test_a_missing_archive_is_an_error_not_a_warning(logger: AuditLogger, db: Path):
    now = time.time()
    for _ in range(2):
        _log(logger, age_days=100, now=now)
    result = logger.prune(30)
    Path(result["archive_path"]).unlink()

    diagnostic = retention.diagnose(db, 30, now=now)
    assert diagnostic.archives_missing
    view = retention.retention_view(diagnostic)
    assert view["level"] == "fail"
    assert "missing" in view["message"]


def test_a_tampered_archive_is_an_error(logger: AuditLogger, db: Path):
    now = time.time()
    for _ in range(2):
        _log(logger, age_days=100, now=now)
    result = logger.prune(30)
    with sqlite3.connect(result["archive_path"]) as conn:
        conn.execute("UPDATE security_events SET action_taken = 'tampered'")
        conn.commit()

    diagnostic = retention.diagnose(db, 30, now=now)
    assert diagnostic.archives_invalid
    assert retention.retention_view(diagnostic)["level"] == "fail"


def test_bounded_archive_pass_only_reads_the_newest(logger: AuditLogger, db: Path):
    now = time.time()
    for _ in range(2):
        _log(logger, age_days=100, now=now)
    first = logger.prune(30)
    for _ in range(2):
        _log(logger, age_days=100, now=now)
    logger.prune(30)
    with sqlite3.connect(first["archive_path"]) as conn:
        conn.execute("UPDATE security_events SET action_taken = 'tampered'")
        conn.commit()

    bounded = retention.diagnose(db, 30, now=now, archives_limit=1)
    assert bounded.archives_checked == 1
    assert bounded.archives_not_checked == 1
    assert bounded.archives_invalid == []

    full = retention.diagnose(db, 30, now=now, archives_limit=None)
    assert len(full.archives_invalid) == 1


# --------------------------------------------------------------------------
# Integrity failures fail closed
# --------------------------------------------------------------------------


def test_an_unreadable_database_is_not_healthy(tmp_path: Path):
    target = tmp_path / "audit.db"
    target.write_bytes(b"not a database at all")
    diagnostic = retention.diagnose(target, 30)
    assert diagnostic.state == retention.UNAVAILABLE
    assert diagnostic.chain_ok is None
    assert retention.retention_view(diagnostic)["level"] == "fail"


def test_a_broken_chain_is_detected(logger: AuditLogger, db: Path):
    now = time.time()
    _log(logger, age_days=100, now=now)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE security_events SET action_taken = 'tampered'")
        conn.commit()

    diagnostic = retention.diagnose(db, 30, now=now)
    assert diagnostic.chain_ok is False
    assert diagnostic.chain_broken_at == 1
    assert retention.retention_view(diagnostic)["level"] == "fail"


def test_view_warns_on_held_back_rows_and_flags_worsening(
    logger: AuditLogger, db: Path
):
    now = time.time()
    _log(logger, age_days=1, now=now)
    _log(logger, age_days=100, now=now)
    diagnostic = retention.diagnose(db, 30, now=now)
    view = retention.retention_view(diagnostic)
    assert view["level"] == "warn"
    assert view["held_back"] == 1
    assert view["worsening"] is False
    assert retention.retention_view(diagnostic, previous_held_back=0)["worsening"]
    assert not retention.retention_view(diagnostic, previous_held_back=1)["worsening"]


def test_disabled_retention_is_skipped_not_warned(logger: AuditLogger, db: Path):
    now = time.time()
    _log(logger, age_days=100, now=now)
    view = retention.retention_view(retention.diagnose(db, 0, now=now))
    assert view["level"] == "skip"


# --------------------------------------------------------------------------
# Read-only, non-destructive
# --------------------------------------------------------------------------


def test_diagnose_writes_nothing(logger: AuditLogger, db: Path, tmp_path: Path):
    now = time.time()
    _log(logger, age_days=100, now=now)
    _log(logger, age_days=1, now=now)
    _log(logger, age_days=100, now=now)
    logger.prune(30)
    logger.close()

    before = _snapshot(tmp_path)
    diagnostic = retention.diagnose(db, 30, now=now, archives_limit=None)
    assert diagnostic.held_back_rows == 1
    assert _snapshot(tmp_path) == before


def test_a_temporary_archive_is_reported_and_never_deleted(
    logger: AuditLogger, db: Path, tmp_path: Path
):
    now = time.time()
    _log(logger, age_days=100, now=now)
    temp = tmp_path / TEMP_NAME
    temp.write_bytes(b"abandoned")

    diagnostic = retention.diagnose(db, 30, now=now)
    assert diagnostic.temporaries >= 1
    assert temp.exists(), "a diagnostic must never delete an archive temporary"


def test_the_diagnostic_carries_no_payloads(logger: AuditLogger, db: Path):
    now = time.time()
    _log(logger, age_days=1, now=now, text="SECRET-RECENT")
    _log(logger, age_days=100, now=now, text="SECRET-BACKDATED")
    logger.prune(30)

    diagnostic = retention.diagnose(db, 30, now=now)
    assert diagnostic.held_back_rows == 1
    assert "SECRET" not in json.dumps(diagnostic.to_dict())


def test_held_back_records_are_available_only_on_request(logger: AuditLogger, db: Path):
    now = time.time()
    _log(logger, age_days=1, now=now, text="kept")
    _log(logger, age_days=100, now=now, text="withheld")

    diagnostic = retention.diagnose(db, 30, now=now)
    rows = retention.held_back_records(db, diagnostic)
    assert [row["id"] for row in rows] == [2]
    assert rows[0]["content_preview"] == "withheld"
    assert retention.held_back_records(db, diagnostic, limit=1) == rows
    assert retention.held_back_records(db, diagnostic, limit=0) == []
    # Nothing is held back here, so there is nothing to read.
    assert retention.held_back_records(db, retention.diagnose(db, 0, now=now)) == []


# --------------------------------------------------------------------------
# Owner-facing commands
# --------------------------------------------------------------------------


def test_status_command_reports_held_back_rows(
    logger: AuditLogger, db: Path, monkeypatch
):
    now = time.time()
    _log(logger, age_days=1, now=now, text="recent")
    _log(logger, age_days=100, now=now, text="withheld")

    result = _cli(monkeypatch, db, "status")
    assert result.exit_code == 0, result.output
    assert "held back: 1 record(s)" in result.output
    assert "chain: valid" in result.output
    assert "withheld" not in result.output


def test_status_json_is_machine_readable(logger: AuditLogger, db: Path, monkeypatch):
    now = time.time()
    _log(logger, age_days=1, now=now)
    _log(logger, age_days=100, now=now)

    result = _cli(monkeypatch, db, "status", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["state"] == "blocked"
    assert payload["progress"] == "blocked"
    assert payload["held_back_rows"] == 1
    assert payload["chain_ok"] is True
    assert "cutoff" in payload


def test_status_exits_nonzero_only_on_an_integrity_failure(
    logger: AuditLogger, db: Path, monkeypatch
):
    now = time.time()
    _log(logger, age_days=1, now=now)
    _log(logger, age_days=100, now=now)
    held_back = _cli(monkeypatch, db, "status")
    assert held_back.exit_code == 0, "held-back rows are a warning, not an error"

    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE security_events SET action_taken = 'tampered'")
        conn.commit()
    broken = _cli(monkeypatch, db, "status")
    assert broken.exit_code == 1
    assert "BROKEN" in broken.output


def test_status_without_a_log_is_not_an_error(tmp_path: Path, monkeypatch):
    result = _cli(monkeypatch, tmp_path / "audit.db", "status")
    assert result.exit_code == 0, result.output
    assert "no-log" in result.output


def test_held_back_lists_aggregates_without_records(
    logger: AuditLogger, db: Path, monkeypatch
):
    now = time.time()
    _log(logger, age_days=1, now=now, text="recent")
    _log(logger, age_days=100, now=now, text="PAYLOAD-CANARY")

    result = _cli(monkeypatch, db, "held-back")
    assert result.exit_code == 0, result.output
    assert "row 2" in result.output
    assert "PAYLOAD-CANARY" not in result.output
    assert "--records" in result.output


def test_held_back_records_require_audit_read(
    logger: AuditLogger, db: Path, monkeypatch
):
    now = time.time()
    _log(logger, age_days=1, now=now, text="recent")
    _log(logger, age_days=100, now=now, text="PAYLOAD-CANARY")

    denied = _cli(monkeypatch, db, "held-back", "--records", default_deny=True)
    assert denied.exit_code != 0
    assert "audit:read" in denied.output
    assert "PAYLOAD-CANARY" not in denied.output

    allowed = _cli(monkeypatch, db, "held-back", "--records")
    assert allowed.exit_code == 0, allowed.output
    assert "PAYLOAD-CANARY" in allowed.output


def test_retention_report_is_read_only(
    logger: AuditLogger, db: Path, monkeypatch, tmp_path
):
    now = time.time()
    _log(logger, age_days=100, now=now)
    _log(logger, age_days=1, now=now)
    _log(logger, age_days=100, now=now)
    logger.close()

    before = _snapshot(tmp_path)
    result = _cli(monkeypatch, db, "retention", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["rows"] == 3
    assert payload["held_back_rows"] == 1
    assert _snapshot(tmp_path) == before
