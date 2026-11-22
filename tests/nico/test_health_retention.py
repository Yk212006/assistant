"""`nico health` and `jarvis doctor` report retention from one diagnostic.

The health surface must be read-only, repeatable, bounded and fail-closed on
integrity, and it must not call a harmless out-of-order row an integrity
failure. These tests drive the real health check and the real doctor check over
temporary databases built by the real logger.
"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjarvis.cli.doctor_cmd import _check_nico_audit
from openjarvis.nico.health import FAIL, OK, SKIPPED, WARN, _check_audit_retention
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


def _config(db: Path, days: int = 30):
    return SimpleNamespace(
        security=SimpleNamespace(audit_log_path=str(db), audit_retention_days=days)
    )


def _snapshot(directory: Path) -> dict[str, tuple[int, str]]:
    state = {}
    for path in sorted(directory.iterdir()):
        if not path.is_file():
            continue
        data = path.read_bytes()
        state[path.name] = (len(data), hashlib.sha256(data).hexdigest())
    return state


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "audit.db"


@pytest.fixture
def logger(db: Path):
    instance = AuditLogger(db_path=db)
    yield instance
    instance.close()


@pytest.fixture
def doctor_config(monkeypatch):
    def install(db: Path, days: int = 30) -> None:
        monkeypatch.setattr(
            "openjarvis.core.config.load_config",
            lambda *a, **k: _config(db, days),
        )

    return install


def _blocked(logger: AuditLogger, db: Path, now: float) -> None:
    """A recent row with an older row above it: retention cannot progress."""
    _log(logger, age_days=1, now=now, text="recent")
    _log(logger, age_days=100, now=now, text="backdated")


# --------------------------------------------------------------------------
# Health status rules
# --------------------------------------------------------------------------


def test_health_is_ok_when_nothing_is_held_back(logger: AuditLogger, db: Path):
    now = time.time()
    _log(logger, age_days=100, now=now)
    _log(logger, age_days=1, now=now)
    check = _check_audit_retention(_config(db))
    assert check.status == OK
    assert check.required is False
    assert "ready to archive" in check.detail


def test_health_warns_on_one_held_back_row(logger: AuditLogger, db: Path):
    now = time.time()
    _blocked(logger, db, now)
    check = _check_audit_retention(_config(db))
    assert check.status == WARN
    assert "cannot progress" in check.detail
    assert "1 record(s)" in check.detail


def test_health_warns_on_multiple_held_back_rows(logger: AuditLogger, db: Path):
    now = time.time()
    _log(logger, age_days=1, now=now)
    for age in (100, 200, 400):
        _log(logger, age_days=age, now=now)
    check = _check_audit_retention(_config(db))
    assert check.status == WARN
    assert "3 record(s)" in check.detail


def test_health_does_not_warn_for_rows_inside_the_window(logger: AuditLogger, db: Path):
    now = time.time()
    for age in (1, 2, 3):
        _log(logger, age_days=age, now=now)
    check = _check_audit_retention(_config(db))
    assert check.status == OK
    assert "nothing to archive" in check.detail


def test_health_says_when_the_condition_survived_a_cycle(logger: AuditLogger, db: Path):
    now = time.time()
    for _ in range(2):
        _log(logger, age_days=100, now=now)
    _blocked(logger, db, now)
    logger.prune(30)  # archives rows 1-2, records an anchor, keeps row 4
    check = _check_audit_retention(_config(db))
    assert check.status == WARN
    assert "survived a retention cycle" in check.detail


def test_health_is_ok_with_a_valid_archive(logger: AuditLogger, db: Path):
    now = time.time()
    for _ in range(3):
        _log(logger, age_days=100, now=now)
    logger.prune(30)
    check = _check_audit_retention(_config(db))
    assert check.status == OK


def test_health_fails_on_a_broken_archive_chain(logger: AuditLogger, db: Path):
    now = time.time()
    for _ in range(2):
        _log(logger, age_days=100, now=now)
    result = logger.prune(30)
    with sqlite3.connect(result["archive_path"]) as conn:
        conn.execute("UPDATE security_events SET action_taken = 'tampered'")
        conn.commit()

    check = _check_audit_retention(_config(db))
    assert check.status == FAIL
    assert check.required is True
    assert "do not verify" in check.detail


def test_health_fails_on_a_missing_archive(logger: AuditLogger, db: Path):
    now = time.time()
    for _ in range(2):
        _log(logger, age_days=100, now=now)
    result = logger.prune(30)
    Path(result["archive_path"]).unlink()

    check = _check_audit_retention(_config(db))
    assert check.status == FAIL
    assert "missing" in check.detail


def test_health_fails_when_the_database_cannot_be_read(tmp_path: Path):
    target = tmp_path / "audit.db"
    target.write_bytes(b"not a database at all")
    check = _check_audit_retention(_config(target))
    assert check.status == FAIL
    assert "could not be" in check.detail or "Cannot" in check.detail


def test_health_fails_on_a_broken_live_chain(logger: AuditLogger, db: Path):
    now = time.time()
    _log(logger, age_days=1, now=now)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE security_events SET action_taken = 'tampered'")
        conn.commit()
    check = _check_audit_retention(_config(db))
    assert check.status == FAIL
    assert "broken" in check.detail


def test_health_skips_without_a_log_or_a_path(tmp_path: Path):
    check = _check_audit_retention(_config(tmp_path / "audit.db"))
    assert check.status == SKIPPED
    assert not (tmp_path / "audit.db").exists()

    empty = SimpleNamespace(security=SimpleNamespace(audit_log_path=""))
    assert _check_audit_retention(empty).status == SKIPPED


def test_health_skips_when_retention_is_disabled(logger: AuditLogger, db: Path):
    now = time.time()
    _log(logger, age_days=100, now=now)
    check = _check_audit_retention(_config(db, days=0))
    assert check.status == SKIPPED
    assert "disabled" in check.detail


# --------------------------------------------------------------------------
# Health never writes, deletes or repairs
# --------------------------------------------------------------------------


def test_health_changes_nothing_on_disk(logger: AuditLogger, db: Path, tmp_path: Path):
    now = time.time()
    _log(logger, age_days=100, now=now)
    _log(logger, age_days=1, now=now)
    _log(logger, age_days=100, now=now)
    logger.prune(30)
    logger.close()
    (tmp_path / TEMP_NAME).write_bytes(b"abandoned")

    before = _snapshot(tmp_path)
    check = _check_audit_retention(_config(db))
    assert check.status == WARN
    assert _snapshot(tmp_path) == before, "a health check must not write or delete"
    assert (tmp_path / TEMP_NAME).exists()


def test_health_leaves_the_anchor_alone(logger: AuditLogger, db: Path):
    now = time.time()
    _log(logger, age_days=100, now=now)
    _log(logger, age_days=100, now=now)
    logger.prune(30)
    with sqlite3.connect(db) as conn:
        before = conn.execute(
            "SELECT archived_through_id, archived_through_hash FROM audit_retention"
        ).fetchall()

    _check_audit_retention(_config(db))
    with sqlite3.connect(db) as conn:
        after = conn.execute(
            "SELECT archived_through_id, archived_through_hash FROM audit_retention"
        ).fetchall()
    assert after == before


def test_health_is_repeatable(logger: AuditLogger, db: Path):
    now = time.time()
    _blocked(logger, db, now)
    first = _check_audit_retention(_config(db))
    second = _check_audit_retention(_config(db))
    assert (first.status, first.detail) == (second.status, second.detail)


# --------------------------------------------------------------------------
# Doctor reports the same verdict from the same diagnostic
# --------------------------------------------------------------------------


def test_doctor_warns_on_held_back_rows(logger: AuditLogger, db: Path, doctor_config):
    now = time.time()
    _blocked(logger, db, now)
    doctor_config(db)
    result = _check_nico_audit()
    assert result.status == "warn"
    assert "chain valid" in result.message
    assert "held back by ordering" in result.message


def test_doctor_is_ok_when_retention_has_nothing_to_do(
    logger: AuditLogger, db: Path, doctor_config
):
    now = time.time()
    _log(logger, age_days=1, now=now)
    doctor_config(db)
    result = _check_nico_audit()
    assert result.status == "ok"


def test_doctor_fails_on_a_missing_archive(
    logger: AuditLogger, db: Path, doctor_config
):
    now = time.time()
    for _ in range(2):
        _log(logger, age_days=100, now=now)
    result = logger.prune(30)
    Path(result["archive_path"]).unlink()
    doctor_config(db)
    check = _check_nico_audit()
    assert check.status == "fail"
    assert "missing" in check.message


def test_doctor_does_not_write_to_the_log(
    logger: AuditLogger, db: Path, doctor_config, tmp_path: Path
):
    now = time.time()
    _log(logger, age_days=1, now=now)
    logger.close()
    doctor_config(db)
    before = _snapshot(tmp_path)
    assert _check_nico_audit().status == "ok"
    assert _snapshot(tmp_path) == before


# --------------------------------------------------------------------------
# The complete lifecycle
# --------------------------------------------------------------------------


def test_complete_retention_lifecycle(
    logger: AuditLogger, db: Path, doctor_config, tmp_path: Path
):
    now = time.time()
    for index in range(3):
        _log(logger, age_days=100, now=now, text=f"ordinary-{index}")
    _log(logger, age_days=1, now=now, text="recent")
    _log(logger, age_days=100, now=now, text="backdated")
    assert logger.count() == 5

    first = logger.prune(30)
    assert first["deleted"] == 3
    assert first["kept_out_of_order"] == 1
    assert logger.count() == 2
    assert logger.verify_chain() == (True, None)

    diagnostic = retention.diagnose(db, 30, now=now)
    assert diagnostic.state == retention.BLOCKED
    assert diagnostic.held_back_rows == 1
    assert diagnostic.held_back_ranges == [(5, 5)]
    assert diagnostic.chain_ok is True

    health = _check_audit_retention(_config(db))
    assert health.status == WARN
    assert "1 record(s)" in health.detail

    doctor_config(db)
    doctor = _check_nico_audit()
    assert doctor.status == "warn"
    assert "held back by ordering" in doctor.message

    # More records arrive; retention still cannot pass the recent row.
    for index in range(2):
        _log(logger, age_days=100, now=now, text=f"later-{index}")
    second = logger.prune(30)
    assert second["deleted"] == 0
    assert logger.count() == 4
    assert logger.verify_chain() == (True, None)

    grown = retention.diagnose(db, 30, now=now)
    assert grown.held_back_rows == 3
    view = retention.retention_view(grown, previous_held_back=1)
    assert view["level"] == "warn"
    assert view["worsening"] is True

    # Nothing was lost: every record is either live or in a verified archive.
    logged = 7
    archived = sum(entry["rows_archived"] for entry in grown.history)
    assert archived + logger.count() == logged

    # The retention window finally passes every remaining row: full recovery.
    third = logger.prune(1)
    assert third["deleted"] == 4
    assert logger.count() == 0
    assert logger.verify_chain() == (True, None)

    recovered = retention.diagnose(db, 30, now=now, archives_limit=None)
    assert recovered.state == retention.EMPTY
    assert recovered.held_back_rows == 0
    assert recovered.chain_ok is True
    assert recovered.archives_invalid == []
    assert recovered.archives_missing == []
    assert sum(entry["rows_archived"] for entry in recovered.history) == logged
    assert _check_audit_retention(_config(db)).status == OK
