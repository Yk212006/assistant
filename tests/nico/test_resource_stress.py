"""Resource stress: the eight scenarios from Audit Fix 6, phase 9.

Every test here models the target server (4C/8T, 16 GB, no dedicated VRAM) with
a scripted resource reading and a deterministic clock: no real sleeping, no
dependence on the developer's machine load. The assertions are about behaviour
(what is admitted, what is deferred, what keeps running) and about measured
cost, not about a claimed speed-up.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from openjarvis.core.config import JarvisConfig
from openjarvis.nico.admission import (
    P_CONVERSATION,
    P_PRACTICE,
    P_PROJECT,
    AdmissionController,
    Workload,
)
from openjarvis.nico.model_lifecycle import (
    ModelLifecycleManager,
    ModelLoadDeferred,
)
from openjarvis.nico.resources import (
    ResourceGovernor,
    ResourceSample,
    ResourceThresholds,
)
from openjarvis.nico.scheduler import NicoTaskScheduler
from openjarvis.scheduler.store import SchedulerStore

START = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
PAST = "2026-01-01T11:00:00+00:00"
FUTURE = "2026-01-01T23:00:00+00:00"

#: Measurements recorded by this module, for the audit report.
MEASUREMENTS: dict[str, float] = {}


class Clock:
    def __init__(self) -> None:
        self.value = 1000.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class Reading:
    """A mutable 'current resource reading' the governor samples."""

    def __init__(self, **overrides) -> None:
        self.values = dict(ram=30.0, cpu=10.0, disk=40.0, free_gb=300.0)
        self.values.update(overrides)
        self.calls = 0

    def set(self, **overrides) -> None:
        self.values.update(overrides)

    def __call__(self) -> ResourceSample:
        self.calls += 1
        values = self.values
        return ResourceSample(
            at=0.0,
            cpu_percent=values["cpu"],
            ram_used_mb=16384.0 * values["ram"] / 100.0,
            ram_total_mb=16384.0,
            ram_percent=values["ram"],
            disk_free_gb=values["free_gb"],
            disk_percent=values["disk"],
            vram_source="integrated",
        )


def build(reading: Reading, *, residency_limit: int = 1, idle_seconds: float = 300.0):
    clock = Clock()
    governor = ResourceGovernor(
        sampler=reading,
        thresholds=ResourceThresholds(sustained_samples=3, sample_interval_seconds=0),
        clock=clock,
    )
    control = AdmissionController(governor=governor, clock=clock, defer_seconds=60.0)
    return control, clock, governor


class Loader:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, model_id: str) -> None:
        self.calls.append(model_id)


class FakeStatus:
    def __init__(self, required_gb: float = 4.0, available_gb: float = 9.6) -> None:
        self.required_gb = required_gb
        self.available_gb = available_gb
        self.fits = required_gb <= available_gb
        self.installed = True
        self.device = "cpu"
        self.fit_reason = "fits" if self.fits else "too large"


class FakeManager:
    engine_name = "ollama"

    def __init__(self) -> None:
        self.engine = type("Engine", (), {"_host": "http://127.0.0.1:11434"})()

    def status(self, model_id):  # noqa: ANN001, ANN201
        return FakeStatus()

    def _loaded(self):  # noqa: ANN202
        return {}


class SchedulerClock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now = self.now + timedelta(**kwargs)


class System:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    def ask(self, prompt, **kwargs):  # noqa: ANN001, ANN201
        self.prompts.append(prompt)
        return "ok"


class NullLifecycle:
    def evict_idle(self):  # noqa: ANN201
        return []


def nico_config() -> JarvisConfig:
    config = JarvisConfig()
    config.engine.default = "ollama"
    config.nico.quiet_hours_enabled = False
    config.nico.admission_task_defer_seconds = 60
    return config


def add_task(
    store: SchedulerStore, task_id: str, *, priority: int, prompt: str | None = None
):
    store.save_task(
        {
            "id": task_id,
            "prompt": prompt or task_id,
            "schedule_type": "interval",
            "schedule_value": "3600",
            "status": "active",
            "next_run": PAST,
            "priority": priority,
            "metadata": {},
        }
    )


# ---------------------------------------------------------------------------
# 1. The user talks while LeetCode runs
# ---------------------------------------------------------------------------


def test_conversation_stays_admitted_while_practice_work_is_deferred(tmp_path, gateway):
    reading = Reading()
    control, clock, _ = build(reading)
    store = SchedulerStore(str(tmp_path / "scheduler.db"))
    try:
        add_task(store, "leetcode", priority=P_PRACTICE)
        system = System()
        instance = NicoTaskScheduler(
            store,
            system,
            config=nico_config(),
            gateway=gateway,
            notifier=None,
            clock=SchedulerClock(),
            admission=control,
            lifecycle=NullLifecycle(),
        )
        with control.conversation():
            outcomes = instance.tick()
            started = time.perf_counter()
            allowed = 0
            for _ in range(500):
                if control.decide(
                    Workload.CONVERSATION, priority=P_CONVERSATION
                ).allowed:
                    allowed += 1
            elapsed = time.perf_counter() - started
        MEASUREMENTS["conversation_decisions_while_practice_deferred"] = elapsed
    finally:
        store.close()

    assert outcomes[0].status == "deferred"
    assert system.prompts == []
    assert allowed == 500
    # 500 admission decisions are microseconds each; the bound is deliberately
    # generous so a loaded CI runner does not make this flaky.
    assert elapsed < 1.0


# ---------------------------------------------------------------------------
# 2. A WhatsApp alert during weekly project work
# ---------------------------------------------------------------------------


def test_an_urgent_alert_never_waits_for_weekly_project_work():
    reading = Reading()
    control, _, _ = build(reading)

    with control.lease(Workload.PROJECT, priority=P_PROJECT) as project:
        assert project.allowed is True
        alert = control.begin(Workload.ALERT, priority=1)
        try:
            assert alert.allowed is True
            assert alert.degraded is False
        finally:
            control.end(Workload.ALERT)


# ---------------------------------------------------------------------------
# 3. Browser automation while a local model is loaded
# ---------------------------------------------------------------------------


def test_browser_automation_and_a_resident_model_coexist_under_their_own_budgets():
    reading = Reading()
    control, clock, _ = build(reading)
    lifecycle = ModelLifecycleManager(
        manager=FakeManager(),
        admission=control,
        clock=clock,
        loader=Loader(),
        residency_limit=1,
    )

    with lifecycle.lease("qwen2.5:3b"):
        first = control.begin(Workload.BROWSER, priority=2)
        try:
            assert first.allowed is True
            second = control.decide(Workload.BROWSER, priority=2)
            assert second.allowed is False
            # The model keeps serving; the refused browser did not evict it.
            assert lifecycle.is_loaded("qwen2.5:3b") is True
        finally:
            control.end(Workload.BROWSER)


# ---------------------------------------------------------------------------
# 4. A second model requested while the first serves inference
# ---------------------------------------------------------------------------


def test_a_second_model_request_is_deferred_while_the_first_is_serving():
    reading = Reading()
    control, clock, _ = build(reading)
    lifecycle = ModelLifecycleManager(
        manager=FakeManager(),
        admission=control,
        clock=clock,
        loader=Loader(),
        residency_limit=1,
        idle_seconds=0,
    )

    with lifecycle.lease("qwen2.5:3b"):
        with pytest.raises(ModelLoadDeferred):
            with lifecycle.lease("llama3:8b"):
                pass
        assert lifecycle.is_loaded("qwen2.5:3b") is True


# ---------------------------------------------------------------------------
# 5. RAM pressure rises during background execution
# ---------------------------------------------------------------------------


def test_rising_memory_pressure_defers_new_work_without_killing_running_work():
    reading = Reading()
    control, _, governor = build(reading)

    running = control.begin(Workload.LEETCODE, priority=P_PRACTICE)
    assert running.allowed is True
    try:
        reading.set(ram=97)
        for _ in range(3):
            governor.evaluate(force=True)

        queued = control.decide(Workload.PROJECT, priority=P_PROJECT)
        conversation = control.decide(Workload.CONVERSATION, priority=P_CONVERSATION)

        # The already-running task keeps its slot: NICO never kills it.
        assert control.active(Workload.LEETCODE) == 1
        assert queued.allowed is False
        assert conversation.allowed is True and conversation.degraded is True
    finally:
        control.end(Workload.LEETCODE)


# ---------------------------------------------------------------------------
# 6. Several scheduled tasks become due at once
# ---------------------------------------------------------------------------


def test_simultaneous_due_tasks_are_ordered_and_executed(tmp_path, gateway):
    reading = Reading()
    control, _, _ = build(reading)
    store = SchedulerStore(str(tmp_path / "scheduler.db"))
    try:
        add_task(store, "practice", priority=5, prompt="practice")
        add_task(store, "project", priority=4, prompt="project")
        add_task(store, "routine", priority=3, prompt="routine")
        add_task(store, "alert-check", priority=1, prompt="alert-check")
        system = System()
        instance = NicoTaskScheduler(
            store,
            system,
            config=nico_config(),
            gateway=gateway,
            notifier=None,
            clock=SchedulerClock(),
            admission=control,
            lifecycle=NullLifecycle(),
        )

        instance.tick()
    finally:
        store.close()

    assert system.prompts == ["alert-check", "routine", "project", "practice"]


# ---------------------------------------------------------------------------
# 7. The server restarts with queued and deferred work
# ---------------------------------------------------------------------------


def test_a_restart_resumes_queued_and_deferred_work(tmp_path, gateway):
    reading = Reading(ram=97)
    control, _, governor = build(reading)
    for _ in range(3):
        governor.evaluate(force=True)
    store = SchedulerStore(str(tmp_path / "scheduler.db"))
    try:
        add_task(store, "project", priority=4)
        add_task(store, "practice", priority=5)
        system = System()
        instance = NicoTaskScheduler(
            store,
            system,
            config=nico_config(),
            gateway=gateway,
            notifier=None,
            clock=SchedulerClock(),
            admission=control,
            lifecycle=NullLifecycle(),
        )
        instance.tick()
        deferred = [
            row for row in store.list_tasks() if (row["metadata"] or {}).get("deferred")
        ]
        assert {row["id"] for row in deferred} == {"project", "practice"}
    finally:
        store.close()

    # A new process, a healthy machine: both are due again immediately.
    restarted_store = SchedulerStore(str(tmp_path / "scheduler.db"))
    try:
        healthy, _, _ = build(Reading())
        recovered_system = System()
        restarted = NicoTaskScheduler(
            restarted_store,
            recovered_system,
            config=nico_config(),
            gateway=gateway,
            notifier=None,
            clock=SchedulerClock(),
            admission=healthy,
            lifecycle=NullLifecycle(),
        )
        restarted.tick()
    finally:
        restarted_store.close()

    assert recovered_system.prompts == ["project", "practice"]


# ---------------------------------------------------------------------------
# 8. A backup while the disk is nearly full and the user is active
# ---------------------------------------------------------------------------


def test_a_backup_is_refused_with_a_reason_while_disk_is_nearly_full(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from openjarvis.nico import backup as backup_module
    from openjarvis.nico.backup import NicoBackupError, create_backup

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text("[nico]\nenabled = true\n", encoding="utf-8")
    snapshot = backup_module._Discovery(
        home=home, files=(home / "config.toml",), shadowed=()
    )
    monkeypatch.setattr(backup_module, "_discover", lambda config=None: snapshot)

    reading = Reading(disk=98.5, free_gb=0.5)
    control, _, governor = build(reading)
    for _ in range(3):
        governor.evaluate(force=True)
    monkeypatch.setattr(
        "openjarvis.nico.admission.get_admission_controller",
        lambda config=None: control,
    )

    destination = tmp_path / "out" / "state.nico-backup"
    with pytest.raises(NicoBackupError) as excinfo:
        create_backup(
            destination,
            config=SimpleNamespace(nico=SimpleNamespace()),
        )

    assert "deferred" in str(excinfo.value).lower()
    assert "disk" in str(excinfo.value).lower()
    assert destination.exists() is False
    assert control.active(Workload.BACKUP) == 0
    assert Path(destination).parent.exists() is False
