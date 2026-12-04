"""Deterministic cross-process audit pruning.

``test_audit_prune_multiprocess.py`` releases two pruners on the same
wall-clock instant and repeats until the interesting interleaving happens. That
proves the lock and the unique retention anchor survive a real race, but a
passing run does not prove the *losing* branch was ever executed.

These tests force the interleaving instead of hoping for it:

1. the parked pruner reads the eligible rows, publishes its archive and pauses
   on an event, still holding the row set it read;
2. the other pruner runs to completion, records the retention anchor and
   deletes the prefix;
3. the parked pruner resumes and its anchor insert must lose to the unique
   index and report the benign "already archived" outcome.

Which pruner parks is parametrised, so both the winning and the losing role is
exercised every run on every machine, with no sleeps and no retries.
"""

from __future__ import annotations

import json
import multiprocessing
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from openjarvis.security.audit import AuditLogger
from openjarvis.security.types import SecurityEvent, SecurityEventType

DAY = 86400.0
CHILD_TIMEOUT = 120.0
RELEASE_TIMEOUT = 60.0


# -- child-process side -----------------------------------------------------


def _sequenced_pruner(
    db_path: str,
    moment: float,
    retention_days: int,
    published: Any,
    release: Any,
    result_path: str,
    pause: str,
) -> None:
    """Prune once, pausing at *pause* until the parent releases this process."""
    import os

    logger = AuditLogger(db_path=db_path)
    real_replace = os.replace
    try:
        if pause == "after_publish":

            def _replace_and_park(source, destination):  # noqa: ANN001, ANN202
                real_replace(source, destination)
                published.set()
                if not release.wait(RELEASE_TIMEOUT):
                    raise RuntimeError("the parked pruner was never released")

        elif pause == "before_replace":

            def _replace_and_park(source, destination):  # noqa: ANN001, ANN202
                published.set()
                if not release.wait(RELEASE_TIMEOUT):
                    raise RuntimeError("the parked pruner was never released")
                real_replace(source, destination)

        else:

            def _replace_and_park(source, destination):  # noqa: ANN001, ANN202
                real_replace(source, destination)
                published.set()

        os.replace = _replace_and_park
        payload = dict(logger.prune(retention_days, now=moment))
        Path(result_path).write_text(
            json.dumps({"ok": True, "result": payload}, default=str),
            encoding="utf-8",
        )
    except BaseException as exc:  # noqa: BLE001 - reported to the parent
        Path(result_path).write_text(
            json.dumps({"ok": False, "error": repr(exc)}), encoding="utf-8"
        )
        raise
    finally:
        os.replace = real_replace
        logger.close()


# -- parent-process helpers -------------------------------------------------


def _stop(process) -> None:  # noqa: ANN001
    if process.is_alive():
        process.terminate()
        process.join(5)


def _wait(process, label: str) -> int:  # noqa: ANN001
    process.join(CHILD_TIMEOUT)
    if process.is_alive():
        _stop(process)
        pytest.fail(f"{label} did not exit within {CHILD_TIMEOUT}s")
    return int(process.exitcode or 0)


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


def _seed_timed(path: Path, entries: list[tuple[float, int]]) -> None:
    """Log *count* events of each age, oldest group first."""
    logger = AuditLogger(db_path=path)
    try:
        for age_days, count in entries:
            for _ in range(count):
                logger.log(
                    SecurityEvent(
                        event_type=SecurityEventType.TOOL_EXECUTED,
                        timestamp=time.time() - age_days * DAY,
                        findings=[],
                        content_preview=f"{int(age_days)}d",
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


def _verify_archive_chain(path: Path, start_hash: str = "") -> list[int]:
    """Recompute every archived row hash from *start_hash*.

    Uses the production grammar rather than a second copy of it: the hash
    includes the actor identity of each row and each row's own version, so this
    check keeps agreeing with ``AuditLogger.verify_chain``.
    """
    from openjarvis.security.audit import chain_fields, row_chain_hash

    with closing(sqlite3.connect(path)) as connection:
        rows = connection.execute(
            "SELECT id, timestamp, event_type, findings_json, content_preview,"
            " action_taken, row_hash, prev_hash, actor_type, actor_id,"
            " device_id, surface, hash_version"
            " FROM security_events ORDER BY id"
        ).fetchall()
    previous = start_hash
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


def _start(context, target, args):  # noqa: ANN001, ANN202
    process = context.Process(target=target, args=args)
    process.start()
    return process


def _run_pair(
    run_dir: Path,
    db_path: Path,
    moment: float,
    *,
    parked: int,
    pause: str = "after_publish",
    retention_days: int = 30,
) -> list[dict]:
    """Run one parked pruner and one free pruner in a forced order."""
    context = multiprocessing.get_context("spawn")
    published = [context.Event() for _ in range(2)]
    release = [context.Event() for _ in range(2)]
    results = [run_dir / f"result-{index}.json" for index in range(2)]
    processes: list = [None, None]
    other = 1 - parked

    try:
        processes[parked] = _start(
            context,
            _sequenced_pruner,
            (
                str(db_path),
                moment,
                retention_days,
                published[parked],
                release[parked],
                str(results[parked]),
                pause,
            ),
        )
        assert published[parked].wait(RELEASE_TIMEOUT), (
            "the parked pruner never reached its pause point"
        )
        processes[other] = _start(
            context,
            _sequenced_pruner,
            (
                str(db_path),
                moment,
                retention_days,
                published[other],
                release[other],
                str(results[other]),
                "none",
            ),
        )
        assert _wait(processes[other], f"free pruner {other}") == 0
        release[parked].set()
        assert _wait(processes[parked], f"parked pruner {parked}") == 0
    finally:
        release[parked].set()
        release[other].set()
        for process in processes:
            if process is not None:
                _stop(process)

    payloads = [
        json.loads(results[index].read_text(encoding="utf-8")) for index in range(2)
    ]
    assert all(payload["ok"] for payload in payloads), payloads
    return payloads


def _run_single(
    run_dir: Path,
    db_path: Path,
    moment: float,
    *,
    retention_days: int,
    index: int,
) -> dict:
    context = multiprocessing.get_context("spawn")
    result_path = run_dir / f"single-{index}.json"
    process = _start(
        context,
        _sequenced_pruner,
        (
            str(db_path),
            moment,
            retention_days,
            context.Event(),
            context.Event(),
            str(result_path),
            "none",
        ),
    )
    try:
        assert _wait(process, f"pruner {index}") == 0
    finally:
        _stop(process)
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert payload["ok"], payload
    return payload["result"]


def _assert_single_window_state(
    run_dir: Path,
    db_path: Path,
    original: dict[int, str],
    *,
    old: int,
    recent: int,
    moment: float,
) -> None:
    with closing(sqlite3.connect(db_path)) as connection:
        retained = [
            int(row[0])
            for row in connection.execute("SELECT id FROM security_events ORDER BY id")
        ]
        anchors = connection.execute(
            "SELECT archived_through_id, archived_through_hash, rows_archived"
            " FROM audit_retention"
        ).fetchall()
    assert retained == list(range(old + 1, old + recent + 1)), retained
    assert len(anchors) == 1, anchors
    anchor_id, anchor_hash, rows_archived = anchors[0]
    assert int(anchor_id) == old
    assert str(anchor_hash) == original[old]
    assert int(rows_archived) == old

    archives = sorted(run_dir.glob("audit.archive-*.db"))
    assert len(archives) == 1, [path.name for path in archives]
    assert _verify_archive_chain(archives[0]) == list(range(1, old + 1))
    assert _row_hashes(archives[0]) == {
        index: original[index] for index in range(1, old + 1)
    }
    assert list(run_dir.glob("*.tmp-*")) == [], "a temporary or lease was left behind"

    audit = AuditLogger(db_path=db_path)
    try:
        assert audit.verify_chain() == (True, None)
        again = audit.prune(30, now=moment)
        assert again["deleted"] == 0
        assert len(audit.retention_history()) == 1
        assert audit.verify_chain() == (True, None)
    finally:
        audit.close()


# -- tests ------------------------------------------------------------------


@pytest.mark.parametrize("parked", [0, 1])
def test_the_pruner_that_inserts_first_wins_and_the_other_reports_benignly(
    tmp_path: Path, parked: int
) -> None:
    """Both roles are forced: one archives, the other observes it already did."""
    old, recent = 40, 3
    moment = time.time()
    run_dir = tmp_path / f"parked-{parked}"
    run_dir.mkdir()
    db_path = run_dir / "audit.db"
    _seed(db_path, old=old, recent=recent)
    original = _row_hashes(db_path)

    payloads = _run_pair(run_dir, db_path, moment, parked=parked)

    # The parked pruner is released only after the other process has exited, so
    # it always loses the anchor insert; the free one always wins it.
    winner = 1 - parked
    results = [payload["result"] for payload in payloads]

    assert int(results[winner]["deleted"]) == old, results[winner]
    assert results[winner].get("reason", "pruned") == "pruned"

    assert int(results[parked]["deleted"]) == 0, results[parked]
    assert results[parked]["reason"] == "already archived by another process"

    _assert_single_window_state(
        run_dir, db_path, original, old=old, recent=recent, moment=moment
    )


@pytest.mark.parametrize("parked", [0, 1])
def test_two_processes_publishing_the_same_archive_name_stay_valid(
    tmp_path: Path, parked: int
) -> None:
    """The archive publication race is forced, not sampled.

    The parked pruner stops *before* the rename, so the other process publishes
    the deterministic archive name first and the parked one renames its
    identical copy over it afterwards. Exactly one archive must survive, it must
    hold the prefix exactly once, and both processes must exit cleanly.
    """
    old, recent = 12, 2
    moment = time.time()
    run_dir = tmp_path / f"publish-{parked}"
    run_dir.mkdir()
    db_path = run_dir / "audit.db"
    _seed(db_path, old=old, recent=recent)
    original = _row_hashes(db_path)

    payloads = _run_pair(
        run_dir, db_path, moment, parked=parked, pause="before_replace"
    )

    winner = 1 - parked
    results = [payload["result"] for payload in payloads]
    assert int(results[winner]["deleted"]) == old
    assert int(results[parked]["deleted"]) == 0
    assert results[parked]["reason"] == "already archived by another process"

    _assert_single_window_state(
        run_dir, db_path, original, old=old, recent=recent, moment=moment
    )


def test_a_pruner_starting_after_the_commit_has_nothing_left_to_do(
    tmp_path: Path,
) -> None:
    """A sequential second pruner is idempotent, deterministically."""
    old, recent = 8, 2
    moment = time.time()
    db_path = tmp_path / "audit.db"
    _seed(db_path, old=old, recent=recent)
    original = _row_hashes(db_path)

    first = _run_single(tmp_path, db_path, moment, retention_days=30, index=0)
    second = _run_single(tmp_path, db_path, moment, retention_days=30, index=1)

    assert int(first["deleted"]) == old
    assert int(second["deleted"]) == 0
    assert second["reason"] == "nothing older than the retention window"

    _assert_single_window_state(
        tmp_path, db_path, original, old=old, recent=recent, moment=moment
    )


def test_overlapping_windows_archive_each_row_exactly_once(tmp_path: Path) -> None:
    """Two non-identical eligible prefixes chain together instead of colliding."""
    db_path = tmp_path / "audit.db"
    _seed_timed(db_path, [(100.0, 5), (50.0, 5), (1.0, 3)])
    original = _row_hashes(db_path)
    assert len(original) == 13
    moment = time.time()

    first = _run_single(tmp_path, db_path, moment, retention_days=80, index=0)
    second = _run_single(tmp_path, db_path, moment, retention_days=20, index=1)

    assert int(first["deleted"]) == 5
    assert int(first["through_id"]) == 5
    assert int(second["deleted"]) == 5
    assert int(second["through_id"]) == 10

    with closing(sqlite3.connect(db_path)) as connection:
        retained = [
            int(row[0])
            for row in connection.execute("SELECT id FROM security_events ORDER BY id")
        ]
        anchors = connection.execute(
            "SELECT archived_through_id, archived_through_hash, rows_archived"
            " FROM audit_retention ORDER BY id"
        ).fetchall()
    assert retained == [11, 12, 13]
    assert [int(row[0]) for row in anchors] == [5, 10]
    assert [int(row[2]) for row in anchors] == [5, 5]
    assert str(anchors[0][1]) == original[5]
    assert str(anchors[1][1]) == original[10]

    archives = sorted(tmp_path.glob("audit.archive-*.db"))
    assert len(archives) == 2, [path.name for path in archives]
    first_archive = tmp_path / f"audit.archive-5-{original[5][:12]}.db"
    second_archive = tmp_path / f"audit.archive-10-{original[10][:12]}.db"
    assert first_archive.is_file()
    assert second_archive.is_file()
    assert _verify_archive_chain(first_archive) == [1, 2, 3, 4, 5]
    # The second archive continues the chain from the first one's anchor hash.
    assert _verify_archive_chain(second_archive, original[5]) == [6, 7, 8, 9, 10]

    audit = AuditLogger(db_path=db_path)
    try:
        assert audit.verify_chain() == (True, None)
        assert audit.count() == 3
        assert (
            audit.prune(20, now=moment)["reason"]
            == "nothing older than the retention window"
        )
        assert len(audit.retention_history()) == 2
    finally:
        audit.close()
    assert list(tmp_path.glob("*.tmp-*")) == []
