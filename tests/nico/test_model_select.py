"""Tests for local-model selection and resource monitoring."""

from __future__ import annotations

import time

import pytest

from openjarvis.nico.model_select import (
    ModelSelectionError,
    explain,
    required_context,
    select,
)
from openjarvis.nico.models import ModelStatus
from openjarvis.nico.resources import (
    ResourceMonitor,
    ResourceSample,
    ResourceState,
    ResourceThresholds,
)


def _model(
    model_id: str,
    *,
    params: float = 3.0,
    size_gb: float = 2.0,
    available_gb: float = 12.0,
    required_gb: float = 2.4,
    fits: bool = True,
    loaded: bool = False,
    installed: bool = True,
) -> ModelStatus:
    return ModelStatus(
        model_id=model_id,
        engine="ollama",
        installed=installed,
        active=loaded,
        loaded=loaded,
        parameter_count_b=params,
        size_gb=size_gb,
        required_gb=required_gb,
        available_gb=available_gb,
        fits=fits,
        fit_reason="" if fits else "needs more memory than is available",
    )


def _sample(ram: float = 40.0, cpu: float = 10.0, disk: float = 50.0) -> ResourceSample:
    return ResourceSample(
        at=time.time(),
        cpu_percent=cpu,
        ram_used_mb=ram * 100,
        ram_total_mb=10000,
        ram_percent=ram,
        disk_free_gb=500,
        disk_percent=disk,
    )


def test_small_task_prefers_the_smaller_model_when_both_fit():
    small = _model("qwen2.5:3b", params=3, required_gb=2.4)
    large = _model("gemma4:12b", params=12, size_gb=8, required_gb=9.6)
    choice = select([small, large], task="low")
    assert choice.model_id == "qwen2.5:3b"
    assert "quality" in " ".join(choice.reasons)


def test_large_task_can_pick_the_larger_model_when_memory_allows():
    small = _model("qwen2.5:3b", params=3, required_gb=2.4)
    large = _model("gemma4:12b", params=12, size_gb=8, required_gb=9.6)
    choice = select([small, large], task="high", prompt_chars=40_000)
    assert choice.model_id == "gemma4:12b"
    assert choice.required_context >= 8192


def test_preference_and_loaded_model_dominate():
    small = _model("qwen2.5:3b")
    large = _model("gemma4:12b", params=12, size_gb=8, required_gb=9.6)
    assert select([small, large], task="medium", preferred=["gemma4:12b"]).model_id == (
        "gemma4:12b"
    )
    assert select([small, large], task="medium", preferred=["qwen2.5:3b"]).model_id == (
        "qwen2.5:3b"
    )
    loaded = _model("gemma4:12b", params=12, size_gb=8, required_gb=9.6, loaded=True)
    assert select([small, loaded], task="medium").model_id == "gemma4:12b"


def test_uninstalled_and_unfitting_models_are_rejected_with_reasons():
    choice = select(
        [
            _model("qwen2.5:3b"),
            _model("missing:7b", installed=False),
            _model("huge:70b", params=70, fits=False, required_gb=40),
        ],
        task="medium",
    )
    assert choice.model_id == "qwen2.5:3b"
    reasons = {item["model"]: item["reason"] for item in choice.rejected}
    assert reasons["missing:7b"] == "not installed"
    assert "memory" in reasons["huge:70b"]


def test_concurrent_workload_pushes_selection_to_a_smaller_model():
    small = _model("qwen2.5:3b", required_gb=2.4)
    large = _model("gemma4:12b", params=12, size_gb=8, required_gb=6.0)
    assert select([small, large], task="low", concurrent_tasks=1).model_id == (
        "qwen2.5:3b"
    )
    choice = select([small, large], task="high", concurrent_tasks=3)
    assert choice.model_id == "qwen2.5:3b"
    rejected = {item["model"]: item["reason"] for item in choice.rejected}
    assert "concurrent" in rejected["gemma4:12b"]


def test_context_requirement_rejects_short_windows():
    short = _model("tiny:1b", params=1)
    with pytest.raises(ModelSelectionError, match="No installed local model"):
        select(
            [short],
            task="high",
            prompt_chars=400_000,
            context_windows={"tiny:1b": 4096},
        )
    assert required_context("high", 0) == 32768
    assert required_context("low", 100_000) > 16384


def test_critical_resources_refuse_to_load_another_model():
    state = ResourceState(
        level="critical", reasons=["RAM at 97% (critical 95%)"], sample=_sample(97)
    )
    with pytest.raises(ModelSelectionError, match="critical"):
        select([_model("qwen2.5:3b")], resources=state)


def test_explain_lists_the_choice_and_rejections():
    choice = select(
        [_model("qwen2.5:3b"), _model("missing:7b", installed=False)], task="low"
    )
    text = explain(choice)
    assert "Selected qwen2.5:3b" in text
    assert "rejected missing:7b: not installed" in text


def test_monitor_levels_and_threshold_override():
    monitor = ResourceMonitor(
        sampler=lambda: _sample(ram=70, cpu=20, disk=50),
        thresholds=ResourceThresholds(
            ram_warn_percent=60, ram_critical_percent=95, cpu_warn_percent=90
        ),
    )
    state = monitor.evaluate()
    assert state.level == "warn"
    assert any("RAM" in reason for reason in state.reasons)
    assert monitor.should_defer() is False


def test_monitor_critical_ram_defers_inference():
    monitor = ResourceMonitor(
        sampler=lambda: _sample(ram=96),
        thresholds=ResourceThresholds(ram_critical_percent=95),
    )
    state = monitor.evaluate()
    assert state.level == "critical"
    assert monitor.should_defer() is True
    history = monitor.history()
    assert history and history[-1].ram_percent == 96


def test_monitor_thread_starts_and_stops():
    monitor = ResourceMonitor(
        sampler=lambda: _sample(), thresholds=ResourceThresholds()
    )
    monitor.start(interval=30)
    assert monitor.running is True
    monitor.start(interval=30)  # idempotent
    monitor.stop()
    assert monitor.running is False


def test_thresholds_read_from_config():
    from types import SimpleNamespace

    config = SimpleNamespace(
        nico=SimpleNamespace(
            resource_ram_warn_percent=70,
            resource_ram_critical_percent=90,
            resource_cpu_warn_percent=80,
            resource_disk_warn_percent=95,
        )
    )
    thresholds = ResourceThresholds.from_config(config)
    assert thresholds.ram_warn_percent == 70
    assert thresholds.ram_critical_percent == 90
    assert thresholds.disk_warn_percent == 95
