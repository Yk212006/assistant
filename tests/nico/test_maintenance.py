"""Scheduled audit retention: once a day, restart-safe, never fatal."""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from openjarvis.core.config import JarvisConfig
from openjarvis.nico.maintenance import (
    audit_database_path,
    audit_retention_days,
    maybe_prune_audit,
)
from openjarvis.nico.scheduler import NicoTaskScheduler
from openjarvis.scheduler.store import SchedulerStore
from openjarvis.security.audit import AuditLogger
from openjarvis.security.types import SecurityEvent, SecurityEventType

DAY = 86400.0
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


class _System:
    def ask(self, prompt, **kwargs):  # noqa: ANN001, ANN201
        return "body"


def _config(tmp_path: Path, days: int) -> JarvisConfig:
    config = JarvisConfig()
    config.security.audit_retention_days = days
    config.security.audit_log_path = str(tmp_path / "audit.db")
    return config


def _seed(path: Path, *, old: int, recent: int = 0) -> None:
    logger = AuditLogger(db_path=path)
    try:
        for _ in range(old):
            logger.log(
                SecurityEvent(
                    event_type=SecurityEventType.TOOL_EXECUTED,
                    timestamp=time.time() - 100 * DAY,
                    findings=[],
                    content_preview="old",
                    action_taken="success",
                )
            )
        for _ in range(recent):
            logger.log(
                SecurityEvent(
                    event_type=SecurityEventType.TOOL_EXECUTED,
                    timestamp=time.time() - DAY,
                    findings=[],
                    content_preview="recent",
                    action_taken="success",
                )
            )
    finally:
        logger.close()


def test_retention_helpers_read_the_configured_window(tmp_path: Path) -> None:
    config = _config(tmp_path, 30)
    assert audit_retention_days(config) == 30
    assert audit_database_path(config) == tmp_path / "audit.db"


def test_disabled_retention_does_not_create_a_database(tmp_path: Path) -> None:
    config = _config(tmp_path, 0)
    result = maybe_prune_audit(config, now=NOW.timestamp())
    assert result == {"pruned": 0, "reason": "retention disabled"}
    assert not Path(config.security.audit_log_path).exists()


def test_old_rows_are_archived_and_recent_rows_kept(tmp_path: Path) -> None:
    config = _config(tmp_path, 30)
    path = Path(config.security.audit_log_path)
    _seed(path, old=3, recent=2)

    result = maybe_prune_audit(config, now=time.time())

    assert result["pruned"] == 3
    assert result["deleted"] == 3
    assert Path(result["archive_path"]).exists()
    audit = AuditLogger(db_path=path)
    try:
        assert audit.count() == 2
        assert len(audit.retention_history()) == 1
    finally:
        audit.close()


def test_a_second_run_within_a_day_is_not_due(tmp_path: Path) -> None:
    config = _config(tmp_path, 30)
    _seed(Path(config.security.audit_log_path), old=1)
    moment = time.time()

    first = maybe_prune_audit(config, now=moment)
    second = maybe_prune_audit(config, now=moment + 60)

    assert first["pruned"] == 1
    assert second["reason"] == "not due"
    assert second["pruned"] == 0


def test_a_run_a_day_later_is_due_again(tmp_path: Path) -> None:
    config = _config(tmp_path, 30)
    _seed(Path(config.security.audit_log_path), old=1, recent=1)
    moment = time.time()
    maybe_prune_audit(config, now=moment)

    later = maybe_prune_audit(config, now=moment + 2 * DAY)

    assert later["reason"] != "not due"
    assert later["pruned"] == 0
    assert later["reason"] == "nothing older than the retention window"


def test_a_broken_chain_is_reported_instead_of_raising(tmp_path: Path) -> None:
    config = _config(tmp_path, 30)
    path = Path(config.security.audit_log_path)
    _seed(path, old=2)
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("UPDATE security_events SET row_hash = 'tampered'")
        connection.commit()
    finally:
        connection.close()

    result = maybe_prune_audit(config, now=time.time())

    assert result["pruned"] == 0
    assert result["reason"] == "error"
    assert "chain is broken" in result["error"]


def test_scheduler_housekeeping_runs_once_a_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, 30)
    store = SchedulerStore(str(tmp_path / "scheduler.db"))
    calls: list[float] = []

    import openjarvis.nico.maintenance as maintenance

    def _record(config_arg, *, now=None):  # noqa: ANN001, ANN202
        calls.append(float(now or 0.0))
        return {"pruned": 0, "reason": "not due"}

    monkeypatch.setattr(maintenance, "maybe_prune_audit", _record)
    try:
        scheduler = NicoTaskScheduler(
            store, _System(), config=config, clock=lambda: NOW
        )
        scheduler.tick()
        scheduler.tick()
        assert len(calls) == 1

        tomorrow = NicoTaskScheduler(
            store,
            _System(),
            config=config,
            clock=lambda: NOW + timedelta(days=1),
        )
        tomorrow.tick()
        assert len(calls) == 2
    finally:
        store.close()


def test_dry_run_ticks_do_not_touch_the_audit_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, 30)
    store = SchedulerStore(str(tmp_path / "scheduler.db"))
    calls: list[float] = []

    import openjarvis.nico.maintenance as maintenance

    monkeypatch.setattr(
        maintenance, "maybe_prune_audit", lambda *a, **k: calls.append(1.0)
    )
    try:
        scheduler = NicoTaskScheduler(
            store, _System(), config=config, clock=lambda: NOW
        )
        scheduler.tick(dry_run=True)
        assert calls == []
    finally:
        store.close()


def test_an_archive_left_by_an_interrupted_prune_is_reused(tmp_path: Path) -> None:
    """A crash between archive write and delete must not block the retry."""
    config = _config(tmp_path, 30)
    path = Path(config.security.audit_log_path)
    _seed(path, old=2, recent=1)
    audit = AuditLogger(db_path=path)
    try:
        plan = audit.prune(30, dry_run=True, now=time.time())
        target = audit._default_archive_path(plan["through_id"], plan["through_hash"])
        # Simulate the interrupted run faithfully: the archive holds exactly
        # the prefix it was written for, and the rows are still in the log
        # because the delete never committed.
        cutoff = time.time() - 30 * 86400.0
        prefix = audit._conn.execute(
            "SELECT id, timestamp, event_type, findings_json, content_preview,"
            " action_taken, row_hash, prev_hash FROM security_events"
            " WHERE timestamp < ? ORDER BY id",
            (cutoff,),
        ).fetchall()
        assert len(prefix) == 2
        with sqlite3.connect(target) as archive:
            archive.execute(
                "CREATE TABLE security_events (id INTEGER PRIMARY KEY,"
                " timestamp REAL, event_type TEXT, findings_json TEXT,"
                " content_preview TEXT, action_taken TEXT,"
                " row_hash TEXT DEFAULT '', prev_hash TEXT DEFAULT '')"
            )
            archive.executemany(
                "INSERT INTO security_events (id, timestamp, event_type,"
                " findings_json, content_preview, action_taken, row_hash,"
                " prev_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                prefix,
            )

        result = audit.prune(30, now=time.time())

        assert result["archive_path"] == str(target)
        assert result["deleted"] == 2
        assert audit.count() == 1
        assert audit.verify_chain()[0] is True
        assert len(audit.retention_history()) == 1
    finally:
        audit.close()


def test_a_failed_archive_write_keeps_every_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, 30)
    path = Path(config.security.audit_log_path)
    _seed(path, old=2, recent=1)
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory", encoding="utf-8")

    audit = AuditLogger(db_path=path)
    try:
        monkeypatch.setattr(
            audit, "_default_archive_path", lambda *a: blocker / "archive.db"
        )
        with pytest.raises(OSError):
            audit.prune(30, now=time.time())

        # Nothing was archived, deleted or anchored by the failed attempt.
        assert audit.count() == 3
        assert audit.verify_chain()[0] is True
        assert audit.retention_history() == []

        # The retry succeeds once the obstruction is gone.
        monkeypatch.undo()
        result = audit.prune(30, now=time.time())
        assert result["deleted"] == 2
        assert audit.count() == 1
        assert audit.verify_chain()[0] is True
    finally:
        audit.close()


def test_scheduler_retries_a_failed_prune_within_the_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openjarvis.nico.maintenance import MAINTENANCE_RETRY_SECONDS

    config = _config(tmp_path, 30)
    store = SchedulerStore(str(tmp_path / "scheduler.db"))
    clock = {"now": NOW}
    calls: list[str] = []

    import openjarvis.nico.maintenance as maintenance

    def _prune(config_arg, *, now=None):  # noqa: ANN001, ANN202
        calls.append("attempt")
        if len(calls) == 1:
            return {"pruned": 0, "reason": "error", "error": "database is locked"}
        return {"pruned": 0, "reason": "nothing older than the retention window"}

    monkeypatch.setattr(maintenance, "maybe_prune_audit", _prune)
    try:
        scheduler = NicoTaskScheduler(
            store, _System(), config=config, clock=lambda: clock["now"]
        )
        scheduler.tick()
        assert len(calls) == 1

        # Inside the retry window: no new attempt, no waiting until tomorrow.
        clock["now"] = NOW + timedelta(seconds=60)
        scheduler.tick()
        assert len(calls) == 1

        clock["now"] = NOW + timedelta(seconds=MAINTENANCE_RETRY_SECONDS + 1)
        scheduler.tick()
        assert len(calls) == 2

        # A successful run marks the day; later ticks are silent.
        clock["now"] = NOW + timedelta(minutes=30)
        scheduler.tick()
        assert len(calls) == 2
    finally:
        store.close()


def test_concurrent_prunes_record_one_anchor(tmp_path: Path) -> None:
    import threading

    config = _config(tmp_path, 30)
    path = Path(config.security.audit_log_path)
    _seed(path, old=4, recent=2)
    moment = time.time()
    results: list[dict] = []
    barrier = threading.Barrier(2)

    def _worker() -> None:
        barrier.wait()
        results.append(maybe_prune_audit(config, now=moment))

    threads = [threading.Thread(target=_worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    audit = AuditLogger(db_path=path)
    try:
        assert audit.count() == 2
        assert audit.verify_chain()[0] is True
        assert len(audit.retention_history()) == 1
    finally:
        audit.close()
    assert any(result.get("pruned") for result in results)


def test_a_failed_archive_write_leaves_no_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed archive write must not leave a .tmp-* database behind."""
    import sqlite3 as sqlite_module

    import openjarvis.security.audit as audit_module

    config = _config(tmp_path, 30)
    path = Path(config.security.audit_log_path)
    _seed(path, old=2, recent=1)
    audit = AuditLogger(db_path=path)
    real_connect = sqlite_module.connect

    class _FailingArchive:
        def __init__(self, connection) -> None:  # noqa: ANN001
            self._connection = connection

        def execute(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN201
            return self._connection.execute(*args, **kwargs)

        def executemany(self, *args, **kwargs):  # noqa: ANN002, ANN003
            raise sqlite_module.Error("disk full")

        def close(self) -> None:
            self._connection.close()

    def _connect(target, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        connection = real_connect(target, *args, **kwargs)
        if ".tmp-" in str(target):
            return _FailingArchive(connection)
        return connection

    try:
        monkeypatch.setattr(audit_module.sqlite3, "connect", _connect)
        with pytest.raises(sqlite_module.Error):
            audit.prune(30, now=time.time())

        assert audit.count() == 3
        assert audit.verify_chain()[0] is True
        assert list(tmp_path.glob("*.tmp-*")) == []
    finally:
        monkeypatch.undo()
        audit.close()
