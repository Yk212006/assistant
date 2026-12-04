"""Persistent task priority, admission gating, yielding and recovery.

These tests cover the queue behaviour Audit Fix 6 requires: priority survives a
restart, weekly project work outranks practice, a deferred task keeps its place
with a reason, an over-subscribed machine cannot run one occurrence twice, and
a cooperative task gives the machine back instead of being killed.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from openjarvis.core.config import JarvisConfig
from openjarvis.nico.admission import (
    P_ALERT,
    P_PRACTICE,
    P_PROJECT,
    AdmissionController,
    Workload,
)
from openjarvis.nico.resources import (
    ResourceGovernor,
    ResourceSample,
    ResourceThresholds,
)
from openjarvis.nico.scheduler import (
    DEFERRALS_PER_PRIORITY_STEP,
    NicoSchedulerError,
    NicoTaskScheduler,
)
from openjarvis.scheduler.scheduler import ScheduledTask
from openjarvis.scheduler.store import SchedulerStore

START = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
PAST = "2026-01-01T11:00:00+00:00"
FUTURE = "2026-01-01T23:00:00+00:00"


class Clock:
    def __init__(self, now: datetime = START) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now = self.now + timedelta(**kwargs)


class Sampler:
    def __init__(self, *samples: ResourceSample) -> None:
        self.samples = list(samples)
        self.calls = 0

    def __call__(self) -> ResourceSample:
        self.calls += 1
        return self.samples[min(self.calls - 1, len(self.samples) - 1)]


def sample(
    *, ram: float = 30.0, cpu: float = 10.0, disk: float = 40.0, free_gb: float = 300.0
) -> ResourceSample:
    return ResourceSample(
        at=0.0,
        cpu_percent=cpu,
        ram_used_mb=16384.0 * ram / 100.0,
        ram_total_mb=16384.0,
        ram_percent=ram,
        disk_free_gb=free_gb,
        disk_percent=disk,
        vram_source="integrated",
    )


class System:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    def ask(self, prompt, **kwargs):  # noqa: ANN001, ANN201
        self.prompts.append(prompt)
        return f"ran {prompt}"


class YieldingSystem:
    def __init__(self) -> None:
        self.calls = 0

    def ask(self, prompt, **kwargs):  # noqa: ANN001, ANN201
        from openjarvis.nico.admission import checkpoint, current_task_signal

        self.calls += 1
        if self.calls == 1:
            signal = current_task_signal()
            assert signal is not None
            signal.request("the user started a conversation")
            checkpoint()
        return "done"


class Lifecycle:
    def __init__(self) -> None:
        self.calls = 0

    def evict_idle(self):  # noqa: ANN201
        self.calls += 1
        return []

    def diagnostics(self):  # noqa: ANN201
        return {"engine": "ollama", "resident_count": 0, "references": 0}


def _config() -> JarvisConfig:
    config = JarvisConfig()
    config.engine.default = "ollama"
    config.nico.quiet_hours_enabled = False
    config.nico.admission_task_defer_seconds = 60
    return config


def controller(*samples: ResourceSample, enabled: bool = True) -> AdmissionController:
    scripted = list(samples) or [sample()]
    index = {"value": 0}

    def sampler() -> ResourceSample:
        index["value"] += 1
        return scripted[min(index["value"] - 1, len(scripted) - 1)]

    governor = ResourceGovernor(
        sampler=sampler,
        thresholds=ResourceThresholds(sustained_samples=3, sample_interval_seconds=0),
        clock=lambda: 1000.0,
    )
    return AdmissionController(
        governor=governor,
        enabled=enabled,
        clock=lambda: 1000.0,
        defer_seconds=60.0,
    )


@pytest.fixture
def store(tmp_path):
    instance = SchedulerStore(str(tmp_path / "scheduler.db"))
    yield instance
    instance.close()


def scheduler(
    store,
    gateway,
    *,
    system=None,
    control=None,
    clock=None,
    lifecycle=None,
) -> NicoTaskScheduler:
    return NicoTaskScheduler(
        store,
        system or System(),
        config=_config(),
        gateway=gateway,
        notifier=None,
        clock=clock or Clock(),
        admission=control or controller(),
        lifecycle=lifecycle or Lifecycle(),
    )


def insert(
    store: SchedulerStore,
    task_id: str,
    *,
    prompt: str | None = None,
    priority: int = 3,
    deadline: str | None = None,
    metadata: dict | None = None,
    next_run: str = PAST,
    status: str = "active",
) -> None:
    store.save_task(
        {
            "id": task_id,
            "prompt": prompt or f"task {task_id}",
            "schedule_type": "interval",
            "schedule_value": "3600",
            "context_mode": "isolated",
            "status": status,
            "next_run": next_run,
            "last_run": None,
            "agent": "simple",
            "tools": "",
            "metadata": metadata or {},
            "priority": priority,
            "deadline": deadline,
        }
    )


# ---------------------------------------------------------------------------
# Persistence and validation
# ---------------------------------------------------------------------------


def test_priority_is_persisted_across_a_reopen(tmp_path):
    path = tmp_path / "scheduler.db"
    first = SchedulerStore(str(path))
    insert(first, "project", priority=P_PROJECT, deadline=FUTURE)
    first.close()

    second = SchedulerStore(str(path))
    try:
        row = second.get_task("project")
        assert row["priority"] == P_PROJECT
        assert row["deadline"] == FUTURE
        assert ScheduledTask.from_dict(row).priority == P_PROJECT
    finally:
        second.close()


def test_create_task_persists_priority_and_normalises_the_deadline(store, gateway):
    instance = scheduler(store, gateway)

    task = instance.create_task(
        "write the weekly note",
        "interval",
        "3600",
        priority=P_PROJECT,
        deadline="2026-01-02T09:00:00+02:00",
    )

    row = store.get_task(task.id)
    assert row["priority"] == P_PROJECT
    assert row["deadline"] == "2026-01-02T07:00:00+00:00"


def test_create_task_derives_the_priority_from_a_workload_name(store, gateway):
    instance = scheduler(store, gateway)

    leetcode = instance.create_task(
        "solve two problems", "interval", "3600", workload="leetcode"
    )
    project = instance.create_task(
        "weekly project", "interval", "3600", workload="project"
    )

    assert store.get_task(leetcode.id)["priority"] == P_PRACTICE
    assert store.get_task(project.id)["priority"] == P_PROJECT


def test_create_task_rejects_an_invalid_priority_or_deadline(store, gateway):
    instance = scheduler(store, gateway)

    with pytest.raises(NicoSchedulerError, match="priority"):
        instance.create_task("x", "interval", "3600", priority="urgh")
    with pytest.raises(NicoSchedulerError, match="deadline"):
        instance.create_task("x", "interval", "3600", deadline="tomorrow-ish")


def test_an_out_of_range_priority_is_clamped(store, gateway):
    instance = scheduler(store, gateway)

    task = instance.create_task("x", "interval", "3600", priority=99)

    assert store.get_task(task.id)["priority"] == 5


# ---------------------------------------------------------------------------
# Priority order
# ---------------------------------------------------------------------------


def test_weekly_project_work_runs_before_leetcode_practice(store, gateway):
    insert(store, "practice", prompt="practice", priority=P_PRACTICE)
    insert(store, "project", prompt="project", priority=P_PROJECT)
    system = System()
    instance = scheduler(store, gateway, system=system)

    instance.tick()

    assert system.prompts == ["project", "practice"]


def test_routine_work_runs_before_practice_and_project(store, gateway):
    insert(store, "practice", prompt="practice", priority=5)
    insert(store, "routine", prompt="routine", priority=3)
    insert(store, "project", prompt="project", priority=4)
    system = System()
    instance = scheduler(store, gateway, system=system)

    instance.tick()

    assert system.prompts == ["routine", "project", "practice"]


def test_an_overdue_task_is_ordered_before_an_on_time_task_of_the_same_lane(
    store, gateway
):
    insert(store, "on-time", prompt="on-time", priority=5, next_run=PAST)
    insert(
        store,
        "overdue",
        prompt="overdue",
        priority=5,
        deadline="2026-01-01T09:00:00+00:00",
    )
    system = System()
    instance = scheduler(store, gateway, system=system)

    instance.tick()

    assert system.prompts == ["overdue", "on-time"]


# ---------------------------------------------------------------------------
# Admission gating and deferral
# ---------------------------------------------------------------------------


def test_background_work_is_deferred_while_the_user_is_talking(store, gateway):
    insert(store, "practice", prompt="practice", priority=P_PRACTICE)
    system = System()
    control = controller()
    instance = scheduler(store, gateway, system=system, control=control)

    with control.conversation():
        outcomes = instance.tick(background=False)

    row = store.get_task("practice")
    assert [outcome.status for outcome in outcomes] == ["deferred"]
    assert system.prompts == []
    assert row["status"] == "active"
    assert row["next_run"] > PAST
    assert "conversation" in row["metadata"]["deferred"]["reason"]


def test_a_deferred_task_runs_once_the_machine_is_free_again(store, gateway):
    insert(store, "practice", prompt="practice", priority=P_PRACTICE)
    system = System()
    control = controller()
    instance = scheduler(store, gateway, system=system, control=control)
    clock = instance._clock  # noqa: SLF001 - the scheduler's own clock

    with control.conversation():
        instance.tick()

    clock.advance(seconds=61)
    outcomes = instance.tick()

    assert [outcome.status for outcome in outcomes] != ["deferred"]
    assert system.prompts == ["practice"]
    assert "deferred" not in (store.get_task("practice")["metadata"] or {})


def test_memory_pressure_defers_routine_work_but_still_lets_an_alert_through(
    store, gateway
):
    insert(store, "project", prompt="project", priority=P_PROJECT)
    system = System()
    control = controller(sample(ram=97))
    for _ in range(3):
        control.governor.evaluate(force=True)
    instance = scheduler(store, gateway, system=system, control=control)

    outcomes = instance.tick()
    alert = control.decide(Workload.ALERT, priority=P_ALERT, cpu_bound=False)

    assert outcomes[0].status == "deferred"
    assert "RAM" in outcomes[0].deferred_reason
    assert system.prompts == []
    assert alert.allowed is True


def test_a_deferred_task_is_retried_after_the_configured_delay(store, gateway):
    insert(store, "project", prompt="project", priority=P_PROJECT)
    control = controller(sample(ram=97))
    for _ in range(3):
        control.governor.evaluate(force=True)
    instance = scheduler(store, gateway, control=control)
    clock = instance._clock  # noqa: SLF001

    instance.tick()
    deferred = store.get_task("project")["metadata"]["deferred"]
    retry_at = datetime.fromisoformat(deferred["retry_at"])

    assert retry_at == clock.now + timedelta(seconds=60)
    assert deferred["workload"] == Workload.PROJECT.value


# ---------------------------------------------------------------------------
# Duplicate prevention
# ---------------------------------------------------------------------------


def test_claiming_one_occurrence_twice_fails_the_second_time(store):
    insert(store, "t1")
    now_iso = "2026-01-01T12:00:00+00:00"

    assert store.claim_task("t1", now_iso) is True
    assert store.claim_task("t1", now_iso) is False


def test_two_schedulers_cannot_run_one_occurrence_twice(tmp_path, gateway):
    path = tmp_path / "shared.db"
    first_store = SchedulerStore(str(path))
    second_store = SchedulerStore(str(path))
    try:
        insert(first_store, "t1", prompt="report")
        first_system = System()
        second_system = System()
        first = scheduler(first_store, gateway, system=first_system)
        second = scheduler(second_store, gateway, system=second_system)

        first.tick()
        # The row is no longer due (it advanced), so the second scheduler does
        # not see it; force the same occurrence to prove the claim guard.
        row = first_store.get_task("t1")
        row["status"] = "active"
        row["next_run"] = PAST
        first_store.update_task(row)
        assert first_store.claim_task("t1", "2026-01-01T12:00:00+00:00") is True

        task = ScheduledTask.from_dict(first_store.get_task("t1"))
        stale = second._execute_task(task)  # noqa: SLF001 - the guard is the subject

        assert stale.status == "skipped"
        assert second_system.prompts == []
        assert first_system.prompts == ["report"]
    finally:
        first_store.close()
        second_store.close()


# ---------------------------------------------------------------------------
# Starvation and yielding
# ---------------------------------------------------------------------------


def test_deferral_aging_never_lifts_background_work_above_p2(store, gateway):
    insert(
        store,
        "practice",
        priority=P_PRACTICE,
        metadata={"deferred": {"count": DEFERRALS_PER_PRIORITY_STEP * 10}},
    )
    instance = scheduler(store, gateway)

    task = ScheduledTask.from_dict(store.get_task("practice"))

    assert instance._effective_priority(task) == 2  # noqa: SLF001


def test_an_old_deferred_task_is_ordered_before_fresher_work_of_a_lower_lane(
    store, gateway
):
    insert(
        store,
        "old-practice",
        prompt="old-practice",
        priority=5,
        metadata={"deferred": {"count": DEFERRALS_PER_PRIORITY_STEP * 3}},
    )
    insert(store, "project", prompt="project", priority=4)
    system = System()
    instance = scheduler(store, gateway, system=system)

    instance.tick()

    # Aged practice work (effective P2) now precedes the project lane, without
    # ever reaching the user's own priority.
    assert system.prompts == ["old-practice", "project"]


def test_a_cooperative_task_yields_and_is_resumed(store, gateway):
    insert(store, "project", priority=P_PROJECT, metadata={"cooperative": True})
    system = YieldingSystem()
    instance = scheduler(store, gateway, system=system)
    clock = instance._clock  # noqa: SLF001

    first = instance.tick()

    row = store.get_task("project")
    assert [outcome.status for outcome in first] == ["yielded"]
    assert row["status"] == "active"
    assert row["metadata"]["yielded"]["count"] == 1
    assert system.calls == 1
    assert datetime.fromisoformat(row["next_run"]) > clock.now

    clock.advance(seconds=61)
    second = instance.tick()

    assert second and second[0].executed is True
    assert system.calls == 2


# ---------------------------------------------------------------------------
# Restart recovery
# ---------------------------------------------------------------------------


def test_a_crashed_running_task_is_recovered_on_restart(store, gateway):
    insert(store, "t1", status="running")
    instance = scheduler(store, gateway)

    recovered = instance.recover()

    row = store.get_task("t1")
    assert "t1" in recovered
    assert row["status"] == "active"
    assert row["next_run"] == "2026-01-01T12:00:00+00:00"
    assert row["metadata"]["recovered_at"]


def test_deferred_work_is_resumed_on_restart(store, gateway):
    insert(
        store,
        "t1",
        next_run=FUTURE,
        metadata={
            "deferred": {
                "reason": "an active conversation reserves the machine for the user",
                "count": 2,
                "retry_at": FUTURE,
            }
        },
    )
    instance = scheduler(store, gateway)

    recovered = instance.recover()

    row = store.get_task("t1")
    assert "t1" in recovered
    assert row["status"] == "active"
    assert row["next_run"] == "2026-01-01T12:00:00+00:00"
    assert "deferred" not in row["metadata"]
    assert row["metadata"]["resumed_from_defer"]["count"] == 2


def test_recovery_is_idempotent(store, gateway):
    insert(store, "t1", status="running")
    instance = scheduler(store, gateway)

    assert instance.recover() == ["t1"]
    assert instance.recover() == []
    assert store.get_task("t1")["status"] == "active"


# ---------------------------------------------------------------------------
# Reporting and migration
# ---------------------------------------------------------------------------


def test_status_reports_priorities_deferrals_and_resources(store, gateway):
    insert(store, "practice", priority=P_PRACTICE)
    insert(store, "project", priority=P_PROJECT)
    instance = scheduler(store, gateway)

    report = instance.status()

    assert report["task_priorities"]["4"] == 1
    assert report["task_priorities"]["5"] == 1
    assert report["priority_labels"]["0"].startswith("P0")
    assert "resources" in report
    assert report["admission"]["enabled"] is True
    assert report["deferred_tasks"] == []


def test_a_legacy_scheduler_database_is_migrated_in_place(tmp_path):
    path = tmp_path / "legacy.db"
    connection = sqlite3.connect(str(path))
    try:
        connection.execute(
            """
            CREATE TABLE scheduled_tasks (
                id TEXT PRIMARY KEY, prompt TEXT NOT NULL,
                schedule_type TEXT NOT NULL, schedule_value TEXT NOT NULL,
                context_mode TEXT NOT NULL DEFAULT 'isolated',
                status TEXT NOT NULL DEFAULT 'active', next_run TEXT,
                last_run TEXT, agent TEXT NOT NULL DEFAULT 'simple',
                tools TEXT NOT NULL DEFAULT '',
                metadata TEXT NOT NULL DEFAULT '{}'
            )
            """
        )
        connection.execute(
            "INSERT INTO scheduled_tasks (id, prompt, schedule_type,"
            " schedule_value, next_run, metadata) VALUES (?, ?, ?, ?, ?, ?)",
            ("old", "old task", "interval", "3600", PAST, "{}"),
        )
        connection.commit()
    finally:
        connection.close()

    store = SchedulerStore(str(path))
    try:
        row = store.get_task("old")
        assert row["priority"] == 3
        assert row["deadline"] is None
        assert [
            item["id"] for item in store.get_due_tasks("2026-01-01T12:00:00+00:00")
        ] == ["old"]
        assert store.count_by_priority()["active"]["3"] == 1
    finally:
        store.close()
