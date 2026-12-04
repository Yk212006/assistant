"""Resource diagnostics: useful, bounded, and free of sensitive content."""

from __future__ import annotations

import json

from openjarvis.nico.admission import AdmissionController, Workload
from openjarvis.nico.diagnostics import render, resource_diagnostics
from openjarvis.nico.resources import (
    ResourceGovernor,
    ResourceSample,
    ResourceThresholds,
)
from openjarvis.scheduler.store import SchedulerStore

PAST = "2026-01-01T11:00:00+00:00"
FUTURE = "2026-01-01T23:00:00+00:00"


class Clock:
    def __init__(self) -> None:
        self.value = 1000.0

    def __call__(self) -> float:
        return self.value


def sample(**overrides) -> ResourceSample:
    values = dict(ram=30.0, cpu=10.0, disk=40.0, free_gb=300.0)
    values.update(overrides)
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


def controller(reading: ResourceSample | None = None) -> AdmissionController:
    clock = Clock()
    governor = ResourceGovernor(
        sampler=lambda: reading or sample(),
        thresholds=ResourceThresholds(sustained_samples=1, sample_interval_seconds=0),
        clock=clock,
    )
    return AdmissionController(governor=governor, clock=clock, defer_seconds=60.0)


class Lifecycle:
    def diagnostics(self):  # noqa: ANN201
        return {
            "engine": "ollama",
            "resident_count": 1,
            "resident": [
                {
                    "model": "qwen2.5:3b",
                    "loaded": True,
                    "references": 1,
                    "estimated_gb": 4.0,
                    "load_mode": "keepalive",
                }
            ],
            "references": 1,
            "estimated_gb": 4.0,
            "remote_models": [],
            "failures": [],
            "evictions": [],
        }


def store_with_tasks(tmp_path) -> SchedulerStore:
    store = SchedulerStore(str(tmp_path / "scheduler.db"))
    store.save_task(
        {
            "id": "project",
            "prompt": "draft the weekly project update",
            "schedule_type": "interval",
            "schedule_value": "3600",
            "status": "active",
            "next_run": FUTURE,
            "priority": 4,
            "deadline": "2026-01-01T10:00:00+00:00",
            "metadata": {
                "deferred": {
                    "reason": (
                        "an active conversation reserves the machine for the user"
                    ),
                    "count": 2,
                    "retry_at": FUTURE,
                },
                "api_key": "sk-should-never-appear",
            },
        }
    )
    store.save_task(
        {
            "id": "practice",
            "prompt": "solve a leetcode problem",
            "schedule_type": "interval",
            "schedule_value": "3600",
            "status": "active",
            "next_run": PAST,
            "priority": 5,
            "metadata": {},
        }
    )
    return store


def test_the_report_describes_resources_tasks_and_models(tmp_path):
    control = controller(sample(ram=88))
    store = store_with_tasks(tmp_path)
    try:
        report = resource_diagnostics(
            admission=control,
            lifecycle=Lifecycle(),
            store=store,
        )
    finally:
        store.close()

    assert report["resources"]["level"] == "warn"
    assert report["resources"]["ram_percent"] == 88.0
    assert report["admission"]["enabled"] is True
    assert report["models"]["resident_count"] == 1
    assert report["tasks"]["total"] == 2
    assert report["tasks"]["by_priority"] == {"4": 1, "5": 1}
    assert report["tasks"]["deferred_count"] == 1
    assert report["tasks"]["deferred"][0]["priority"] == 4
    assert report["tasks"]["overdue_count"] == 1
    assert report["storage"]["free_gb"] > 0


def test_the_report_never_contains_message_text_or_credentials(tmp_path):
    control = controller()
    control.note_failure(Workload.MODEL_LOAD, "engine refused the load")
    store = store_with_tasks(tmp_path)
    try:
        payload = json.dumps(
            resource_diagnostics(admission=control, lifecycle=Lifecycle(), store=store)
        )
    finally:
        store.close()

    assert "sk-should-never-appear" not in payload
    assert "draft the weekly project update" not in payload
    assert "solve a leetcode problem" not in payload
    assert "engine refused the load" in payload


def test_active_and_deferred_workloads_are_reported():
    control = controller(sample(ram=88))
    control.begin(Workload.ALERT)
    control.decide(Workload.LEETCODE)

    report = resource_diagnostics(
        admission=control, lifecycle=Lifecycle(), include_tasks=False
    )

    assert report["admission"]["active"] == {"alert": 1}
    assert "leetcode" in report["admission"]["deferred"]
    assert report["admission"]["deferred"]["leetcode"]["attempts"] == 1


def test_diagnostics_do_not_create_a_scheduler_database(tmp_path, monkeypatch):
    from openjarvis.nico import scheduler as scheduler_module

    missing = tmp_path / "does-not-exist.db"
    monkeypatch.setattr(
        scheduler_module, "scheduler_db_path", lambda config=None: str(missing)
    )

    report = resource_diagnostics(
        admission=controller(),
        lifecycle=Lifecycle(),
        include_tasks=True,
    )

    assert missing.exists() is False
    assert "tasks" not in report


def test_a_broken_model_manager_does_not_break_the_report(monkeypatch):
    def explode(config=None):
        raise RuntimeError("engine is unreachable")

    monkeypatch.setattr("openjarvis.nico.model_lifecycle.get_model_lifecycle", explode)

    report = resource_diagnostics(admission=controller())

    assert "error" in report["models"]
    assert "engine is unreachable" not in json.dumps(report["models"])


def test_render_is_readable_and_lists_the_reason(tmp_path):
    store = store_with_tasks(tmp_path)
    try:
        text = render(
            resource_diagnostics(
                admission=controller(sample(ram=88)),
                lifecycle=Lifecycle(),
                store=store,
            )
        )
    finally:
        store.close()

    assert "Resources: warn" in text
    assert "CPU" in text and "RAM" in text and "Disk" in text
    assert "GPU memory: shared" in text
    assert "qwen2.5:3b" in text
    assert "deferred: 1" in text
    assert "overdue: 1" in text


def test_the_cli_command_is_registered():
    from click.testing import CliRunner

    from openjarvis.cli import cli

    result = CliRunner().invoke(cli, ["resources", "--help"])

    assert result.exit_code == 0
    assert "resource pressure" in result.output.lower()
