"""Persisted priority for the shared background-task registry.

The registry is the *other* queue in NICO: tasks a device submits are accepted
with an idempotency key and executed once by the server. Priority has to
survive a restart there too, otherwise a resumed queue runs in submission
order and a P5 task can start before a P2 one.
"""

from __future__ import annotations

import sqlite3

import pytest

from openjarvis.server.multidevice import TASK_PENDING, TaskRegistry


class Counter:
    def __init__(self) -> None:
        self.value = 1_800_000_000.0

    def __call__(self) -> float:
        self.value += 1.0
        return self.value


def registry(path) -> TaskRegistry:
    return TaskRegistry(path, clock=Counter())


def test_priority_is_persisted_and_defaults_to_routine(tmp_path):
    store = registry(tmp_path / "shared.db")
    try:
        urgent, _ = store.submit("agent", idempotency_key="a", priority=1)
        routine, _ = store.submit("agent", idempotency_key="b")
        clamped, _ = store.submit("agent", idempotency_key="c", priority=99)

        assert store.get(urgent.task_id).priority == 1
        assert store.get(routine.task_id).priority == 3
        assert store.get(clamped.task_id).priority == 5
        assert store.get(urgent.task_id).to_dict()["priority"] == 1
    finally:
        store.close()


def test_resumed_pending_tasks_run_urgent_work_first(tmp_path):
    store = registry(tmp_path / "shared.db")
    try:
        practice, _ = store.submit("leetcode", idempotency_key="p", priority=5)
        project, _ = store.submit("project", idempotency_key="w", priority=4)
        alert, _ = store.submit("alert", idempotency_key="n", priority=1)

        assert list(store.pending_ids()) == [
            alert.task_id,
            project.task_id,
            practice.task_id,
        ]
    finally:
        store.close()


def test_an_older_database_gains_the_priority_column_without_losing_work(tmp_path):
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE shared_tasks (
            task_id         TEXT PRIMARY KEY,
            kind            TEXT NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE,
            device_id       TEXT NOT NULL DEFAULT '',
            status          TEXT NOT NULL DEFAULT 'pending',
            payload         TEXT NOT NULL DEFAULT '{}',
            progress        TEXT NOT NULL DEFAULT '{}',
            result          TEXT NOT NULL DEFAULT '',
            error           TEXT NOT NULL DEFAULT '',
            created_at      REAL NOT NULL,
            updated_at      REAL NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO shared_tasks (task_id, kind, idempotency_key, status,"
        " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        ("queued-before-upgrade", "agent", "legacy", TASK_PENDING, 1.0, 1.0),
    )
    conn.commit()
    conn.close()

    store = registry(path)
    try:
        recovered = store.get("queued-before-upgrade")
        assert recovered.priority == 3
        assert recovered.status == TASK_PENDING
        assert list(store.pending_ids()) == ["queued-before-upgrade"]
    finally:
        store.close()


def test_submitting_the_same_key_twice_does_not_create_a_second_task(tmp_path):
    store = registry(tmp_path / "shared.db")
    try:
        first, created = store.submit("agent", idempotency_key="same", priority=2)
        second, again = store.submit("agent", idempotency_key="same", priority=5)

        assert created is True
        assert again is False
        assert second.task_id == first.task_id
        # A retry must not overwrite the priority the first submission chose.
        assert second.priority == 2
        assert pytest.approx(len(store.pending_ids())) == 1
    finally:
        store.close()
