"""Admission control: who may run, who waits, and why.

The point of these tests is the rule the audit makes central: the user is never
queued behind background work, and background work still cannot starve.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from openjarvis.nico.admission import (
    P_ALERT,
    P_CONVERSATION,
    P_INTERACTIVE,
    P_PRACTICE,
    P_PROJECT,
    AdmissionController,
    AdmissionDenied,
    TaskYielded,
    Workload,
    activate_signal,
    budgets_from_config,
    checkpoint,
    coerce_workload,
    deactivate_signal,
    default_budgets,
    normalise_priority,
    priority_label,
    workload_for_priority,
)
from openjarvis.nico.resources import (
    ResourceGovernor,
    ResourceSample,
    ResourceThresholds,
)


class Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class Sampler:
    def __init__(self, *samples: ResourceSample) -> None:
        self.samples = list(samples)
        self.calls = 0

    def __call__(self) -> ResourceSample:
        self.calls += 1
        return self.samples[min(self.calls - 1, len(self.samples) - 1)]


def sample(
    *,
    ram: float = 30.0,
    cpu: float = 10.0,
    disk: float = 40.0,
    free_gb: float = 300.0,
    total_mb: float = 16384.0,
) -> ResourceSample:
    return ResourceSample(
        at=0.0,
        cpu_percent=cpu,
        ram_used_mb=total_mb * ram / 100.0,
        ram_total_mb=total_mb,
        ram_percent=ram,
        disk_free_gb=free_gb,
        disk_percent=disk,
        vram_source="integrated",
    )


def thresholds(**overrides: float) -> ResourceThresholds:
    values = dict(
        ram_warn_percent=85.0,
        ram_critical_percent=95.0,
        cpu_warn_percent=90.0,
        cpu_critical_percent=98.0,
        disk_warn_percent=92.0,
        disk_critical_percent=97.0,
        recovery_margin_percent=5.0,
        sustained_samples=3,
        sample_interval_seconds=30.0,
    )
    values.update(overrides)
    return ResourceThresholds(**values)


def controller(
    *samplers: ResourceSample,
    budgets=None,
    enabled: bool = True,
    defer_seconds: float = 30.0,
) -> tuple[AdmissionController, Clock]:
    clock = Clock()
    sampler = Sampler(*(samplers or (sample(),)))
    governor = ResourceGovernor(
        sampler=sampler, thresholds=thresholds(), clock=clock, sample_interval=0
    )
    return (
        AdmissionController(
            governor=governor,
            budgets=budgets,
            enabled=enabled,
            clock=clock,
            defer_seconds=defer_seconds,
        ),
        clock,
    )


def drive_to_critical(instance: AdmissionController, samples: int = 3) -> None:
    for _ in range(samples):
        instance.governor.evaluate(force=True)


# ---------------------------------------------------------------------------
# The user always wins
# ---------------------------------------------------------------------------


def test_a_conversation_is_admitted_even_when_memory_is_critical():
    instance, _ = controller(sample(ram=97))
    drive_to_critical(instance)

    decision = instance.decide(Workload.CONVERSATION, priority=P_CONVERSATION)

    assert decision.allowed is True
    assert decision.degraded is True
    assert "critical" in decision.reason
    assert decision.level == "critical"


def test_voice_is_admitted_under_pressure_too():
    instance, _ = controller(sample(ram=97, disk=99))
    drive_to_critical(instance)

    assert instance.decide(Workload.VOICE, priority=P_CONVERSATION).allowed is True


def test_an_urgent_alert_is_not_blocked_by_a_running_browser():
    instance, _ = controller()

    with instance.lease(Workload.BROWSER, priority=P_INTERACTIVE) as browser:
        assert browser.allowed is True
        offered = instance.begin(Workload.ALERT, priority=P_ALERT)

    assert offered.allowed is True
    assert offered.workload is Workload.ALERT
    instance.end(Workload.ALERT)


def test_a_conversation_never_consumes_a_background_slot():
    instance, _ = controller()
    # Two background agents are already running; that must not touch the
    # conversation budget at all.
    instance.begin(Workload.BACKGROUND, priority=P_PROJECT)
    instance.begin(Workload.BACKGROUND, priority=P_PROJECT)

    decision = instance.begin(Workload.CONVERSATION, priority=P_CONVERSATION)

    assert decision.allowed is True
    assert decision.active == 1
    instance.end(Workload.CONVERSATION)
    instance.end(Workload.BACKGROUND)
    instance.end(Workload.BACKGROUND)


# ---------------------------------------------------------------------------
# Resource pressure
# ---------------------------------------------------------------------------


def test_background_work_is_deferred_under_memory_warning_with_a_reason():
    instance, _ = controller(sample(ram=87))

    decision = instance.decide(Workload.LEETCODE, priority=P_PRACTICE)

    assert decision.allowed is False
    assert "ram" in decision.deferred_reason.lower()
    assert decision.retry_after_seconds > 0


def test_cpu_pressure_defers_cpu_bound_work_but_not_a_notification():
    instance, _ = controller(sample(cpu=95))

    assert (
        instance.decide(Workload.PROJECT, priority=P_PROJECT, cpu_bound=True).allowed
        is False
    )
    assert (
        instance.decide(Workload.ALERT, priority=P_ALERT, cpu_bound=False).allowed
        is True
    )


def test_disk_pressure_only_blocks_work_that_writes():
    instance, _ = controller(sample(disk=98))
    drive_to_critical(instance)

    assert (
        instance.decide(Workload.BACKUP, priority=P_PROJECT, disk_gb=2.0).allowed
        is False
    )
    # The same machine can still answer a conversation.
    assert instance.decide(Workload.CONVERSATION).allowed is True


def test_declared_memory_is_checked_against_available_ram():
    instance, _ = controller(sample(ram=40, total_mb=16000))  # 9.6 GB available

    decision = instance.decide(Workload.MODEL_LOAD, memory_gb=6.0)
    refused = instance.decide(Workload.MODEL_LOAD, memory_gb=12.0)

    assert decision.allowed is True
    assert refused.allowed is False
    assert "GB of RAM" in refused.deferred_reason


def test_declared_disk_includes_the_safety_margin():
    instance, _ = controller(sample(free_gb=5.0))

    decision = instance.decide(Workload.BACKUP, disk_gb=4.5)

    assert decision.allowed is False
    assert "GB of disk" in decision.deferred_reason


# ---------------------------------------------------------------------------
# Independent workload limits and reserved capacity
# ---------------------------------------------------------------------------


def test_each_workload_has_its_own_limit():
    budgets = default_budgets()
    budgets[Workload.BROWSER].max_concurrent = 1
    budgets[Workload.ALERT].max_concurrent = 4
    instance, _ = controller(budgets=budgets)

    first = instance.begin(Workload.BROWSER, priority=P_INTERACTIVE)
    second = instance.decide(Workload.BROWSER, priority=P_INTERACTIVE)
    alert = instance.decide(Workload.ALERT, priority=P_ALERT)

    assert first.allowed is True
    assert second.allowed is False
    assert "slot" in second.deferred_reason
    assert alert.allowed is True
    instance.end(Workload.BROWSER)


def test_reserved_capacity_keeps_a_slot_for_interactive_work():
    budgets = default_budgets()
    budgets[Workload.MODEL_INFERENCE].max_concurrent = 2
    budgets[Workload.MODEL_INFERENCE].reserved = 1
    instance, _ = controller(budgets=budgets)

    background = instance.begin(Workload.MODEL_INFERENCE, priority=P_PRACTICE)
    second_background = instance.decide(Workload.MODEL_INFERENCE, priority=P_PRACTICE)
    interactive = instance.decide(Workload.MODEL_INFERENCE, priority=P_CONVERSATION)

    assert background.allowed is True
    assert second_background.allowed is False
    assert second_background.capacity == 1
    assert interactive.allowed is True
    assert interactive.capacity == 2
    instance.end(Workload.MODEL_INFERENCE)


def test_a_lightweight_notification_is_not_blocked_by_a_model_inference_slot():
    budgets = default_budgets()
    budgets[Workload.MODEL_INFERENCE].max_concurrent = 1
    budgets[Workload.MODEL_INFERENCE].reserved = 0
    instance, _ = controller(budgets=budgets)

    instance.begin(Workload.MODEL_INFERENCE, priority=P_CONVERSATION)
    alert = instance.decide(Workload.ALERT, priority=P_ALERT)
    instance.end(Workload.MODEL_INFERENCE)

    assert alert.allowed is True


# ---------------------------------------------------------------------------
# Conversations and background work
# ---------------------------------------------------------------------------


def test_background_work_is_deferred_while_a_conversation_is_active():
    instance, _ = controller()

    with instance.conversation():
        blocked = instance.decide(Workload.SCHEDULED, priority=P_PROJECT)
        assert instance.conversation_active == 1

    after = instance.decide(Workload.SCHEDULED, priority=P_PROJECT)

    assert blocked.allowed is False
    assert "conversation" in blocked.deferred_reason
    assert after.allowed is True


def test_an_overdue_task_is_not_deferred_by_a_conversation():
    instance, _ = controller()

    with instance.conversation():
        decision = instance.decide(Workload.SCHEDULED, priority=P_PROJECT, overdue=True)

    assert decision.allowed is True


def test_a_user_requested_automation_is_not_deferred_by_a_conversation():
    instance, _ = controller()

    with instance.conversation():
        decision = instance.decide(Workload.INTERACTIVE, priority=P_INTERACTIVE)

    assert decision.allowed is True


# ---------------------------------------------------------------------------
# Deferral bookkeeping
# ---------------------------------------------------------------------------


def test_a_deferral_is_recorded_and_cleared_when_the_work_is_admitted():
    # First reading is under pressure, the second is after it recovered.
    instance, _ = controller(sample(ram=88), sample(ram=30))

    instance.decide(Workload.LEETCODE, priority=P_PRACTICE)
    diagnostics = instance.diagnostics()

    assert diagnostics["deferred"]["leetcode"]["attempts"] == 1
    assert "ram" in diagnostics["deferred"]["leetcode"]["reason"].lower()

    # Memory recovers; the record goes away.
    instance.governor.reset()
    instance.decide(Workload.LEETCODE, priority=P_PRACTICE)

    assert "leetcode" not in instance.diagnostics()["deferred"]


def test_diagnostics_never_include_content_or_credentials():
    instance, _ = controller()
    instance.note_failure(Workload.MODEL_LOAD, "Ollama refused the load")

    payload = instance.diagnostics()

    assert payload["enabled"] is True
    assert set(payload["limits"]) == {item.value for item in Workload}
    assert payload["failures"][0]["failure"] == "Ollama refused the load"
    for key in ("prompt", "message", "api_key", "token", "password"):
        assert key not in payload


def test_disabled_admission_admits_everything():
    instance, _ = controller(sample(ram=99), enabled=False)
    drive_to_critical(instance)

    decision = instance.decide(Workload.PROJECT, priority=P_PROJECT)

    assert decision.allowed is True
    assert decision.reason == "admission control disabled"


def test_require_raises_with_the_reason():
    instance, _ = controller(sample(ram=88))

    with pytest.raises(AdmissionDenied) as excinfo:
        instance.require(Workload.PROJECT, priority=P_PROJECT)

    assert "RAM" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Cooperative yielding
# ---------------------------------------------------------------------------


def test_a_conversation_asks_background_tasks_to_yield_at_their_checkpoint():
    instance, _ = controller()
    low = instance.register_yield("leetcode", P_PRACTICE)
    high = instance.register_yield("alert", P_ALERT)

    with instance.conversation():
        assert low.requested is True
        assert high.requested is False

    low.clear()
    instance.unregister_yield("leetcode")
    instance.unregister_yield("alert")
    assert instance.running_signals() == []


def test_checkpoint_raises_only_inside_a_task_that_was_asked_to_yield():
    instance, _ = controller()
    signal = instance.register_yield("project", P_PROJECT)

    # Outside a task context a checkpoint is a no-op.
    checkpoint()

    token = activate_signal(signal)
    try:
        checkpoint()  # nothing requested yet
        signal.request("the user started a conversation")
        with pytest.raises(TaskYielded, match="conversation"):
            checkpoint()
        # The flag is consumed, so a task that ignores the exception once is
        # not immediately killed again.
        checkpoint()
    finally:
        deactivate_signal(token)
    instance.unregister_yield("project")


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------


def test_budgets_read_per_workload_configuration():
    config = SimpleNamespace(
        nico=SimpleNamespace(
            admission_max_concurrent_leetcode=3,
            admission_max_concurrent_browser=2,
            admission_leetcode_ram_limit="critical",
            admission_project_cpu_limit="none",
            admission_backup_defer_during_conversation=False,
        )
    )

    budgets = budgets_from_config(config)

    assert budgets[Workload.LEETCODE].max_concurrent == 3
    assert budgets[Workload.BROWSER].max_concurrent == 2
    assert budgets[Workload.LEETCODE].ram_limit == "critical"
    assert budgets[Workload.PROJECT].cpu_limit is None
    assert budgets[Workload.BACKUP].defer_on_conversation is False


def test_priority_helpers_are_total_and_clamped():
    assert normalise_priority(-5) == 0
    assert normalise_priority(99) == 5
    assert normalise_priority("nonsense") == 3
    assert workload_for_priority(0) is Workload.CONVERSATION
    assert workload_for_priority(4) is Workload.PROJECT
    assert workload_for_priority(5) is Workload.LEETCODE
    assert "P5" in priority_label(5)
    assert coerce_workload("Model-Load") is Workload.MODEL_LOAD
    with pytest.raises(ValueError):
        coerce_workload("telepathy")
