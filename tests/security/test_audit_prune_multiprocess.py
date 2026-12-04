"""Cross-process audit pruning.

The concurrency test in ``tests/nico/test_maintenance.py`` races two threads in
one interpreter. Two operating-system processes are a different problem: each
has its own SQLite connection, its own page cache and its own crash boundary.
These tests spawn real child processes (the ``spawn`` start method, so they
behave the same on Windows as on POSIX) and release them through a shared file
barrier so the race is genuine rather than sequential.

Every assertion here is about retention safety: the surviving chain must stay
verifiable, retained rows must survive, the archived prefix must be complete and
recoverable, and the unique retention anchor must remain the arbiter.
"""

from __future__ import annotations

import json
import multiprocessing
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from openjarvis.security.audit import AuditLogger
from openjarvis.security.types import SecurityEvent, SecurityEventType

DAY = 86400.0
CHILD_TIMEOUT = 90.0
BARRIER_TIMEOUT = 30.0
#: Independent repeats; each repeat is a fresh database and two fresh processes.
RACE_RUNS = 10
LOCK_HOLD_SECONDS = 3.0


# -- child-process side -----------------------------------------------------


def _wait_for_start(go_path: Path, timeout: float) -> None:
    """Wait for the parent's absolute start instant and begin on it.

    The parent writes a wall-clock timestamp a few hundred milliseconds in the
    future. Sleeping until slightly before it and spinning the last 20 ms keeps
    the two children within about a millisecond of each other; OS sleep
    granularity alone is far too coarse and differs per process.
    """
    deadline = time.monotonic() + timeout
    target = None
    while time.monotonic() < deadline:
        try:
            target = float(go_path.read_text(encoding="utf-8").strip())
            break
        except (OSError, ValueError):
            time.sleep(0.005)
    if target is None:
        raise TimeoutError("the start barrier never opened")
    remaining = target - time.time()
    if remaining > 0:
        time.sleep(max(0.0, remaining - 0.02))
        while time.time() < target:
            pass


def _prune_race_worker(
    db_path: str,
    moment: float,
    ready_path: str,
    go_path: str,
    result_path: str,
    timeout: float,
) -> None:
    """Open an independent connection, wait for the barrier, prune."""
    logger = AuditLogger(db_path=db_path)
    try:
        Path(ready_path).write_text("ready", encoding="utf-8")
        _wait_for_start(Path(go_path), timeout)
        payload = dict(logger.prune(30, now=moment))
        Path(result_path).write_text(
            json.dumps({"ok": True, "result": payload}, default=str),
            encoding="utf-8",
        )
    finally:
        logger.close()


def _crash_after_archive_worker(
    db_path: str,
    moment: float,
    ready_path: str,
    go_path: str,
    result_path: str,
    timeout: float,
) -> None:
    """Die abruptly between publishing the archive and the delete transaction.

    ``os._exit`` is a real process termination: no ``finally`` block, no
    ``atexit`` handler and no SQLite rollback run. This is the crash window a
    power loss or a killed process would produce.
    """
    import os

    logger = AuditLogger(db_path=db_path)
    Path(ready_path).write_text("ready", encoding="utf-8")
    _wait_for_start(Path(go_path), timeout)
    real_replace = os.replace

    def _replace_then_exit(source, destination):  # noqa: ANN001, ANN202
        real_replace(source, destination)
        os._exit(0)

    os.replace = _replace_then_exit
    logger.prune(30, now=moment)
    os._exit(9)  # only reached if the patch did not take effect


def _crash_before_publish_worker(
    db_path: str,
    moment: float,
    ready_path: str,
    go_path: str,
    result_path: str,
    timeout: float,
) -> None:
    """Die after writing the temporary archive, before it is renamed."""
    import os

    logger = AuditLogger(db_path=db_path)
    Path(ready_path).write_text("ready", encoding="utf-8")
    _wait_for_start(Path(go_path), timeout)

    def _die_before_replace(source, destination):  # noqa: ANN001, ANN202
        os._exit(7)

    os.replace = _die_before_replace
    logger.prune(30, now=moment)
    os._exit(9)  # only reached if the patch did not take effect


def _hold_database_lock_worker(
    db_path: str,
    ready_path: str,
    hold_seconds: float,
) -> None:
    """Hold an exclusive SQLite lock, then release it."""
    connection = sqlite3.connect(db_path, timeout=30.0)
    try:
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("BEGIN EXCLUSIVE")
        Path(ready_path).write_text("locked", encoding="utf-8")
        time.sleep(hold_seconds)
        connection.commit()
    finally:
        connection.close()


# -- parent-process side ----------------------------------------------------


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


def _row_hashes(path: Path) -> dict[int, str]:
    with closing(sqlite3.connect(path)) as connection:
        return {
            int(row_id): str(row_hash or "")
            for row_id, row_hash in connection.execute(
                "SELECT id, row_hash FROM security_events ORDER BY id"
            )
        }


def _verify_archive_chain(path: Path) -> list[int]:
    """Recompute every archived row hash and return the archived ids.

    The production grammar is used here (actor identity plus each row's own hash
    version) so this check cannot drift away from the logger.
    """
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
        assert prev_hash == previous, (
            f"archived row {row_id} links to the wrong predecessor"
        )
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
        assert row_hash == expected, f"archived row {row_id} does not verify"
        previous = row_hash
    return [int(row[0]) for row in rows]


def _spawn(context, target, args):  # noqa: ANN001, ANN202
    process = context.Process(target=target, args=args)
    process.start()
    return process


def _stop(process) -> None:  # noqa: ANN001
    if process.is_alive():
        process.terminate()
        process.join(5)


def _release_when_ready(processes, ready_paths, go_path: Path) -> None:
    """Wait for every child to signal readiness, then open the barrier."""
    deadline = time.monotonic() + BARRIER_TIMEOUT
    while time.monotonic() < deadline:
        if all(path.exists() for path in ready_paths):
            go_path.write_text(str(time.time() + 0.3), encoding="utf-8")
            return
        if any(not process.is_alive() for process in processes):
            break
        time.sleep(0.01)
    for process in processes:
        _stop(process)
    pytest.fail(
        "child processes never reached the start barrier: "
        f"ready={[path.exists() for path in ready_paths]}"
    )


def _wait(process, label: str) -> int:  # noqa: ANN001
    process.join(CHILD_TIMEOUT)
    if process.is_alive():
        _stop(process)
        pytest.fail(f"{label} did not exit within {CHILD_TIMEOUT}s (possible deadlock)")
    return int(process.exitcode or 0)


# -- tests ------------------------------------------------------------------


def test_two_processes_racing_one_prefix_stay_consistent(tmp_path: Path) -> None:
    """Two independent processes prune the same eligible prefix, ten times."""
    old, recent = 40, 3
    moment = time.time()
    context = multiprocessing.get_context("spawn")
    outcomes: list[str] = []

    for run in range(RACE_RUNS):
        run_dir = tmp_path / f"run-{run:02d}"
        run_dir.mkdir()
        db_path = run_dir / "audit.db"
        _seed(db_path, old=old, recent=recent)
        original = _row_hashes(db_path)
        assert len(original) == old + recent, f"run {run}: seed incomplete"

        ready = [run_dir / f"ready-{index}" for index in range(2)]
        go_path = run_dir / "go"
        results = [run_dir / f"result-{index}.json" for index in range(2)]
        processes = [
            _spawn(
                context,
                _prune_race_worker,
                (
                    str(db_path),
                    moment,
                    str(ready[index]),
                    str(go_path),
                    str(results[index]),
                    CHILD_TIMEOUT,
                ),
            )
            for index in range(2)
        ]
        try:
            _release_when_ready(processes, ready, go_path)
            codes = [
                _wait(process, f"run {run} child {index}")
                for index, process in enumerate(processes)
            ]
        finally:
            for process in processes:
                _stop(process)

        assert codes == [0, 0], f"run {run}: a pruner exited non-zero ({codes})"
        payloads = [json.loads(path.read_text(encoding="utf-8")) for path in results]
        assert all(payload["ok"] for payload in payloads), f"run {run}: {payloads}"
        deleted = sum(int(payload["result"]["deleted"]) for payload in payloads)
        outcomes.append(
            " / ".join(
                str(payload["result"].get("reason", "pruned")) for payload in payloads
            )
        )
        assert deleted == old, (
            f"run {run}: the prefix must be archived exactly once, got {deleted}"
        )

        with closing(sqlite3.connect(db_path)) as connection:
            retained = [
                int(row[0])
                for row in connection.execute(
                    "SELECT id FROM security_events ORDER BY id"
                )
            ]
            anchors = connection.execute(
                "SELECT archived_through_id, archived_through_hash, rows_archived"
                " FROM audit_retention"
            ).fetchall()
        assert retained == list(range(old + 1, old + recent + 1)), (
            f"run {run}: retained ids changed: {retained}"
        )
        assert len(anchors) == 1, f"run {run}: duplicate retention anchors: {anchors}"
        anchor_id, anchor_hash, rows_archived = anchors[0]
        assert int(anchor_id) == old, f"run {run}: wrong anchor id {anchor_id}"
        assert str(anchor_hash) == original[old], f"run {run}: wrong anchor hash"
        assert int(rows_archived) == old, f"run {run}: wrong archived row count"

        archives = sorted(run_dir.glob("audit.archive-*.db"))
        assert len(archives) == 1, (
            f"run {run}: expected one archive, found {[p.name for p in archives]}"
        )
        assert _verify_archive_chain(archives[0]) == list(range(1, old + 1)), (
            f"run {run}: the archived prefix is incomplete"
        )
        assert _row_hashes(archives[0]) == {
            index: original[index] for index in range(1, old + 1)
        }, f"run {run}: archived rows differ from the original log"
        assert list(run_dir.glob("*.tmp-*")) == [], (
            f"run {run}: a temporary archive was left behind"
        )

        audit = AuditLogger(db_path=db_path)
        try:
            assert audit.verify_chain() == (True, None), f"run {run}: chain is broken"
            again = audit.prune(30, now=moment)
            assert again["deleted"] == 0, f"run {run}: a repeat prune deleted rows"
            assert len(audit.retention_history()) == 1, (
                f"run {run}: a repeat prune added an anchor"
            )
            assert audit.verify_chain() == (True, None), (
                f"run {run}: chain broke after the repeat prune"
            )
        finally:
            audit.close()

        # The unique index is the arbiter that made the race safe: a second
        # anchor for the same prefix must be rejected, not silently accepted.
        with closing(sqlite3.connect(db_path)) as connection:
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO audit_retention (archived_through_id,"
                    " archived_through_hash, archived_at, rows_archived,"
                    " archive_path) VALUES (?, ?, ?, ?, ?)",
                    (old, original[old], 0.0, old, "duplicate"),
                )

    print("cross-process prune outcomes:", outcomes)


def test_a_process_that_dies_after_publishing_the_archive_is_recovered(
    tmp_path: Path,
) -> None:
    """A real hard exit between archive publish and delete must be recoverable."""
    db_path = tmp_path / "audit.db"
    _seed(db_path, old=4, recent=2)
    original = _row_hashes(db_path)
    moment = time.time()
    context = multiprocessing.get_context("spawn")
    ready = tmp_path / "ready"
    go_path = tmp_path / "go"

    process = _spawn(
        context,
        _crash_after_archive_worker,
        (
            str(db_path),
            moment,
            str(ready),
            str(go_path),
            str(tmp_path / "result.json"),
            CHILD_TIMEOUT,
        ),
    )
    try:
        _release_when_ready([process], [ready], go_path)
        code = _wait(process, "crashing pruner")
    finally:
        _stop(process)
    assert code == 0, "the child must terminate itself after publishing the archive"

    archives = sorted(tmp_path.glob("audit.archive-4-*.db"))
    assert len(archives) == 1, "the archive was not published before the crash"
    assert _verify_archive_chain(archives[0]) == [1, 2, 3, 4]
    assert _row_hashes(db_path) == original, "the crash deleted audit rows"
    with closing(sqlite3.connect(db_path)) as connection:
        anchors = connection.execute("SELECT COUNT(*) FROM audit_retention").fetchone()[
            0
        ]
    assert anchors == 0, "the crash recorded an anchor for a delete that never ran"
    # Publishing renamed the temporary archive away; only its now-unlocked
    # lease is left behind, and the recovery prune below removes it.
    stray = sorted(path.name for path in tmp_path.glob("*.tmp-*"))
    assert all(name.endswith(".lock") for name in stray), stray

    # The next process must finish the interrupted prune, not refuse to start.
    audit = AuditLogger(db_path=db_path)
    try:
        recovered = audit.prune(30, now=moment)
        assert recovered["deleted"] == 4
        assert recovered["archive_path"] == str(archives[0]), (
            "recovery did not reuse the archive the crashed run published"
        )
        assert audit.count() == 2
        assert audit.verify_chain() == (True, None)
        assert len(audit.retention_history()) == 1
    finally:
        audit.close()

    assert _verify_archive_chain(archives[0]) == [1, 2, 3, 4], (
        "recovery corrupted the archive"
    )
    assert _row_hashes(archives[0]) == {
        index: original[index] for index in (1, 2, 3, 4)
    }, "recovery wrote a second copy of the archived rows"
    assert list(tmp_path.glob("*.tmp-*")) == []


def test_a_process_that_dies_before_publishing_leaves_no_partial_archive(
    tmp_path: Path,
) -> None:
    """A hard exit during archive creation must leave no archive under its name."""
    db_path = tmp_path / "audit.db"
    _seed(db_path, old=4, recent=2)
    original = _row_hashes(db_path)
    moment = time.time()
    context = multiprocessing.get_context("spawn")
    ready = tmp_path / "ready"
    go_path = tmp_path / "go"

    process = _spawn(
        context,
        _crash_before_publish_worker,
        (
            str(db_path),
            moment,
            str(ready),
            str(go_path),
            str(tmp_path / "result.json"),
            CHILD_TIMEOUT,
        ),
    )
    try:
        _release_when_ready([process], [ready], go_path)
        code = _wait(process, "crashing pruner")
    finally:
        _stop(process)
    assert code == 7, "the child must terminate itself before publishing the archive"

    # Nothing may appear under the archive's real name until it is complete.
    assert sorted(tmp_path.glob("audit.archive-*.db")) == []
    assert _row_hashes(db_path) == original, "the crash deleted audit rows"
    with closing(sqlite3.connect(db_path)) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM audit_retention").fetchone()[0]
            == 0
        )
    # The crash leaves the temporary archive and the lease that proved it was
    # live; no file may carry the archive's real name.
    leftovers = sorted(path.name for path in tmp_path.glob("*.tmp-*"))
    assert len(leftovers) == 2, f"unexpected temporary archives: {leftovers}"
    assert sum(1 for name in leftovers if name.endswith(".lock")) == 1

    audit = AuditLogger(db_path=db_path)
    try:
        recovered = audit.prune(30, now=moment)
        assert recovered["deleted"] == 4
        assert audit.count() == 2
        assert audit.verify_chain() == (True, None)
        assert len(audit.retention_history()) == 1
    finally:
        audit.close()

    published = sorted(tmp_path.glob("audit.archive-*.db"))
    assert len(published) == 1, "the retry did not publish exactly one archive"
    assert _verify_archive_chain(published[0]) == [1, 2, 3, 4]
    # The retry's recovery pass removes the orphan the crash left behind and
    # creates nothing of its own; no partial file carries the archive name.
    assert sorted(path.name for path in tmp_path.glob("*.tmp-*")) == []


def test_a_prune_waits_for_another_process_to_release_the_database(
    tmp_path: Path,
) -> None:
    """An exclusive lock held by another process delays a prune, not corrupts it."""
    db_path = tmp_path / "audit.db"
    _seed(db_path, old=4, recent=2)
    moment = time.time()
    context = multiprocessing.get_context("spawn")
    ready = tmp_path / "locked"

    audit = AuditLogger(db_path=db_path)
    try:
        process = _spawn(
            context,
            _hold_database_lock_worker,
            (str(db_path), str(ready), LOCK_HOLD_SECONDS),
        )
        try:
            deadline = time.monotonic() + BARRIER_TIMEOUT
            while not ready.exists() and time.monotonic() < deadline:
                if not process.is_alive():
                    break
                time.sleep(0.01)
            assert ready.exists(), "the lock holder never took the lock"

            started = time.monotonic()
            result = audit.prune(30, now=moment)
            elapsed = time.monotonic() - started
            code = _wait(process, "lock holder")
        finally:
            _stop(process)

        assert code == 0
        assert result["deleted"] == 4
        assert elapsed >= LOCK_HOLD_SECONDS / 2, (
            f"the prune did not wait for the other process ({elapsed:.2f}s)"
        )
        assert audit.count() == 2
        assert audit.verify_chain() == (True, None)
        assert len(audit.retention_history()) == 1
    finally:
        audit.close()
