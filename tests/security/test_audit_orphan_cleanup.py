"""Orphaned audit archive temporaries after a hard crash.

A prune writes the archive beside its final name and renames it atomically. A
hard crash in that window leaves a ``*.db.tmp-*`` file that may contain audit
records. This module covers the recovery path: the file is removed only when the
cleanup can *prove* no pruner owns it, which it does by taking the exclusive
lease lock that the publisher held for the whole write-publish window. The
operating system releases that lock when the owning process dies, so a crash
(``os._exit``, a killed process) always leaves an acquirable lease.

Every safety rule is asserted explicitly: a live temporary survives, a published
archive survives, an unrelated file survives, a symlink cannot redirect the
deletion, an unverifiable file is left alone and a permission failure never
breaks the chain.
"""

from __future__ import annotations

import multiprocessing
import os
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path

import pytest

from openjarvis.security.audit import (
    _ARCHIVE_LEASE_SUFFIX,
    AuditLogger,
    _acquire_archive_lease,
)
from openjarvis.security.types import SecurityEvent, SecurityEventType

DAY = 86400.0
CHILD_TIMEOUT = 120.0
RELEASE_TIMEOUT = 60.0


# -- child-process side -----------------------------------------------------


def _crash_before_publish(db_path: str, moment: float) -> None:
    """Die between writing the temporary archive and publishing it.

    ``os._exit`` is a real process termination: no ``finally``, no ``atexit``
    handler and no SQLite rollback run, so the temporary archive and its lease
    are left exactly as a power loss would leave them.
    """
    import os

    logger = AuditLogger(db_path=db_path)
    os.replace = lambda source, destination: os._exit(7)  # noqa: ARG005
    logger.prune(30, now=moment)
    os._exit(9)  # only reached if the patch did not take effect


def _hold_a_live_temporary(db_path: str, ready_path: str, hold_seconds: float) -> None:
    """Create a temporary archive with a locked lease, then wait to be killed.

    Synchronization is a file, not a ``multiprocessing`` event: terminating a
    process that used the same event leaves its Windows semaphores unbalanced,
    and the *parent* then deadlocks the next time it signals one.
    """
    import time as _time

    directory = Path(db_path).parent
    name = f"audit.archive-1-{'a' * 12}.db.tmp-{os.getpid()}-{uuid.uuid4().hex[:16]}"
    path = directory / name
    path.write_bytes(b"temporary archive under construction")
    lease = _acquire_archive_lease(Path(f"{path}{_ARCHIVE_LEASE_SUFFIX}"))
    if lease is None:  # pragma: no cover - only a broken lock implementation
        raise RuntimeError("could not lease the temporary archive")
    Path(ready_path).write_text("locked", encoding="utf-8")
    deadline = _time.monotonic() + hold_seconds
    while _time.monotonic() < deadline:
        _time.sleep(0.05)
    lease.close()


# -- parent-process helpers -------------------------------------------------


def _stop(process) -> None:  # noqa: ANN001
    if process.is_alive():
        process.terminate()
        process.join(5)


def _seed(path: Path, *, old: int, recent: int) -> None:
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


def _temporaries(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.glob("*.tmp-*"))


def _verify_archive_chain(path: Path) -> list[int]:
    """Verify the archived rows with the production, versioned grammar."""
    from openjarvis.security.audit import chain_fields, row_chain_hash

    with closing(sqlite3.connect(path)) as connection:
        rows = connection.execute(
            "SELECT id, timestamp, event_type, findings_json, content_preview,"
            " action_taken, row_hash, prev_hash, actor_type, actor_id,"
            " device_id, surface, hash_version"
            " FROM security_events ORDER BY id"
        ).fetchall()
    previous = ""
    for row in rows:
        row_id, ts, etype, findings, preview, action, row_hash, prev_hash = row[:8]
        actor_type, actor_id, device_id, surface, version = chain_fields(row)
        assert prev_hash == previous
        expected = row_chain_hash(
            previous,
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
        assert row_hash == expected
        previous = row_hash
    return [int(row[0]) for row in rows]


# -- tests ------------------------------------------------------------------


def test_a_crashed_prune_leaves_one_orphan_that_cleanup_removes(
    tmp_path: Path,
) -> None:
    """Real child termination, then verified recovery by the next cleanup."""
    db_path = tmp_path / "audit.db"
    _seed(db_path, old=4, recent=2)
    moment = time.time()
    context = multiprocessing.get_context("spawn")
    process = context.Process(
        target=_crash_before_publish,
        args=(str(db_path), moment),
    )
    process.start()
    try:
        process.join(CHILD_TIMEOUT)
        assert not process.is_alive(), "the child did not terminate"
        assert process.exitcode == 7
    finally:
        _stop(process)

    # The crash left exactly the temporary archive and its (now unlocked) lease.
    leftovers = _temporaries(tmp_path)
    assert len(leftovers) == 2, leftovers
    assert sum(1 for name in leftovers if name.endswith(_ARCHIVE_LEASE_SUFFIX)) == 1
    assert sorted(tmp_path.glob("audit.archive-*.db")) == []
    assert list(tmp_path.glob("audit.db")) == [db_path]

    audit = AuditLogger(db_path=db_path)
    try:
        summary = audit.cleanup_orphan_archives()
        assert len(summary["removed"]) == 1, summary
        assert summary["failed"] == [] and summary["active"] == []
        assert _temporaries(tmp_path) == [], "the orphan and its lease must both go"

        # Idempotent: a second pass has nothing to do.
        second = audit.cleanup_orphan_archives()
        assert second["removed"] == []
        assert second["failed"] == []

        # Recovery does not disturb the log, and retention still works.
        assert audit.count() == 6
        assert audit.verify_chain() == (True, None)
        recovered = audit.prune(30, now=moment)
        assert recovered["deleted"] == 4
        assert audit.count() == 2
        assert audit.verify_chain() == (True, None)
        assert len(audit.retention_history()) == 1
    finally:
        audit.close()

    published = sorted(tmp_path.glob("audit.archive-*.db"))
    assert len(published) == 1, [path.name for path in published]
    assert _verify_archive_chain(published[0]) == [1, 2, 3, 4]
    assert _temporaries(tmp_path) == []


def test_an_active_temporary_survives_until_its_owner_is_killed(
    tmp_path: Path,
) -> None:
    """The lease is what separates a live writer from an orphan."""
    db_path = tmp_path / "audit.db"
    _seed(db_path, old=1, recent=1)
    context = multiprocessing.get_context("spawn")
    ready_path = tmp_path / "ready"
    process = context.Process(
        target=_hold_a_live_temporary,
        args=(str(db_path), str(ready_path), 60.0),
    )
    process.start()
    try:
        deadline = time.monotonic() + RELEASE_TIMEOUT
        while not ready_path.exists() and time.monotonic() < deadline:
            if not process.is_alive():
                break
            time.sleep(0.01)
        assert ready_path.exists(), "the child never created its temporary"
        assert len(_temporaries(tmp_path)) == 2

        audit = AuditLogger(db_path=db_path)
        try:
            summary = audit.cleanup_orphan_archives()
            assert len(summary["active"]) == 1, summary
            assert summary["removed"] == []
            # Both the temporary and its lease must still be present.
            assert len(_temporaries(tmp_path)) == 2
        finally:
            audit.close()

        # A real process kill releases the OS lock the lease depends on.
        process.terminate()
        process.join(CHILD_TIMEOUT)
        assert not process.is_alive()

        audit = AuditLogger(db_path=db_path)
        try:
            summary = audit.cleanup_orphan_archives()
            assert len(summary["removed"]) == 1, summary
            assert _temporaries(tmp_path) == []
        finally:
            audit.close()
    finally:
        _stop(process)


def test_a_published_archive_and_unrelated_files_are_never_removed(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "audit.db"
    _seed(db_path, old=2, recent=1)
    moment = time.time()
    audit = AuditLogger(db_path=db_path)
    try:
        result = audit.prune(30, now=moment)
        published = Path(result["archive_path"])
        assert published.is_file()

        unrelated = tmp_path / "notes.txt"
        unrelated.write_text("keep me", encoding="utf-8")
        # A temporary-looking name with the wrong token length: not ours.
        malformed = tmp_path / "audit.archive-9-deadbeefdead.db.tmp-1-abc"
        malformed.write_bytes(b"not a managed temporary")
        # Another log's temporary: this logger must not claim it.
        foreign = tmp_path / ("other.archive-1-deadbeefdead.db.tmp-1-" + "a" * 16)
        foreign.write_bytes(b"another database's temporary")

        summary = audit.cleanup_orphan_archives()
        assert summary["removed"] == [], summary
        assert published.is_file()
        assert unrelated.read_text(encoding="utf-8") == "keep me"
        assert malformed.is_file()
        assert foreign.is_file()
        assert audit.verify_chain() == (True, None)
    finally:
        audit.close()


def test_a_temporary_without_a_lease_is_left_untouched(tmp_path: Path) -> None:
    """Ownership cannot be proved without a lease, so nothing is deleted."""
    db_path = tmp_path / "audit.db"
    _seed(db_path, old=1, recent=0)
    orphan = tmp_path / ("audit.archive-1-" + "b" * 12 + ".db.tmp-1-" + "c" * 16)
    orphan.write_bytes(b"no lease to prove it is dead")

    audit = AuditLogger(db_path=db_path)
    try:
        summary = audit.cleanup_orphan_archives()
        assert summary["unverified"] == [orphan.name]
        assert summary["removed"] == []
        assert orphan.is_file()
        assert audit.verify_chain() == (True, None)
    finally:
        audit.close()


def test_a_symlink_cannot_redirect_cleanup_outside_the_archive_directory(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "audit.db"
    _seed(db_path, old=1, recent=0)
    outside_dir = tmp_path.parent / f"{tmp_path.name}-outside"
    outside_dir.mkdir()
    secret = outside_dir / "records.db"
    secret.write_bytes(b"must not be deleted")

    link = tmp_path / ("audit.archive-1-" + "d" * 12 + ".db.tmp-1-" + "e" * 16)
    try:
        link.symlink_to(secret)
    except (OSError, NotImplementedError):
        pytest.skip("this host cannot create symlinks")

    audit = AuditLogger(db_path=db_path)
    try:
        summary = audit.cleanup_orphan_archives()
        assert summary["removed"] == []
        assert secret.read_bytes() == b"must not be deleted"
        assert link.is_symlink()
    finally:
        audit.close()
        secret.unlink(missing_ok=True)
        try:
            outside_dir.rmdir()
        except OSError:
            pass


def test_a_permission_failure_is_reported_and_keeps_the_chain_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "audit.db"
    _seed(db_path, old=2, recent=1)
    orphan = tmp_path / ("audit.archive-2-" + "f" * 12 + ".db.tmp-1-" + "a" * 16)
    orphan.write_bytes(b"orphan that cannot be deleted")
    # An unlocked lease is exactly what a crashed pruner leaves behind.
    Path(f"{orphan}{_ARCHIVE_LEASE_SUFFIX}").write_bytes(b"L")

    real_unlink = os.unlink

    def _refuse(target, *args, **kwargs):  # noqa: ANN001, ANN202
        if str(target) == str(orphan):
            raise PermissionError("simulated permission failure")
        return real_unlink(target, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", _refuse)

    audit = AuditLogger(db_path=db_path)
    try:
        summary = audit.cleanup_orphan_archives()
        assert summary["failed"] == [orphan.name], summary
        assert orphan.is_file()
        # The chain is untouched by a failed cleanup.
        assert audit.verify_chain() == (True, None)
        assert audit.count() == 3
    finally:
        audit.close()

    monkeypatch.undo()
    audit = AuditLogger(db_path=db_path)
    try:
        assert audit.prune(30, now=time.time())["deleted"] == 2
        assert audit.verify_chain() == (True, None)
    finally:
        audit.close()


def test_cleanup_after_a_successful_prune_removes_nothing(tmp_path: Path) -> None:
    db_path = tmp_path / "audit.db"
    _seed(db_path, old=3, recent=1)
    audit = AuditLogger(db_path=db_path)
    try:
        assert audit.prune(30, now=time.time())["deleted"] == 3
        before = _temporaries(tmp_path)
        assert before == []
        summary = audit.cleanup_orphan_archives()
        assert summary == {
            "removed": [],
            "active": [],
            "unverified": [],
            "failed": [],
        }
        assert len(sorted(tmp_path.glob("audit.archive-*.db"))) == 1
    finally:
        audit.close()


def test_a_temporary_that_vanishes_is_not_reported_as_a_failure(
    tmp_path: Path, monkeypatch, caplog
):
    """A benign publication race must not look like a permission problem."""
    db = tmp_path / "audit.db"
    AuditLogger(db_path=db).close()
    name = f"audit.archive-1-{'a' * 12}.db.tmp-4242-0123456789abcdef"
    temporary = tmp_path / name
    temporary.write_bytes(b"temporary archive under construction")
    Path(f"{temporary}{_ARCHIVE_LEASE_SUFFIX}").write_bytes(b"L")

    logger = AuditLogger(db_path=db)
    try:
        real_unlink = os.unlink

        def vanishing(path, *args, **kwargs):  # noqa: ANN001, ANN202
            if str(path) == str(temporary):
                # Another pruner published it between the scan and the unlink.
                real_unlink(path)
                raise FileNotFoundError(2, "vanished")
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "unlink", vanishing)
        with caplog.at_level("WARNING"):
            summary = logger.cleanup_orphan_archives()
        assert summary["failed"] == []
        assert summary["removed"] == []
        assert [r for r in caplog.records if r.levelname == "WARNING"] == []
    finally:
        monkeypatch.undo()
        logger.close()

    assert not temporary.exists()
    # It is genuinely gone, so the next cleanup has nothing to do.
    cleanup = AuditLogger(db_path=db)
    try:
        assert cleanup.cleanup_orphan_archives()["removed"] == []
    finally:
        cleanup.close()
