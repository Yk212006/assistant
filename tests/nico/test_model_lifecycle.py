"""Central model lifecycle: dedupe, reference counting, eviction and memory.

The target server has 16 GB of shared memory and no dedicated VRAM, so a second
resident model is not an optimisation - it is a page fault. These tests pin the
guarantees the rest of NICO relies on.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from openjarvis.nico.admission import (
    AdmissionController,
)
from openjarvis.nico.model_lifecycle import (
    ModelLifecycleError,
    ModelLifecycleManager,
    ModelLoadDeferred,
    ModelLoadFailed,
)
from openjarvis.nico.resources import (
    ResourceGovernor,
    ResourceSample,
    ResourceThresholds,
)


class Clock:
    def __init__(self, start: float = 100.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class FakeStatus:
    def __init__(
        self,
        *,
        required_gb: float = 4.0,
        available_gb: float = 10.0,
        fits: bool = True,
        installed: bool = True,
        device: str = "cpu",
        reason: str = "fits",
    ) -> None:
        self.required_gb = required_gb
        self.available_gb = available_gb
        self.fits = fits
        self.installed = installed
        self.device = device
        self.fit_reason = reason


class FakeModelManager:
    """The parts of ``NicoModelManager`` the lifecycle manager uses."""

    def __init__(self, statuses=None, engine_name: str = "ollama") -> None:
        self.engine_name = engine_name
        self.statuses = statuses or {}
        self.engine = SimpleNamespace(_host="http://127.0.0.1:11434")

    def status(self, model_id):  # noqa: ANN001, ANN201
        if model_id in self.statuses:
            return self.statuses[model_id]
        return FakeStatus()

    def _loaded(self):  # noqa: ANN202
        return {}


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


def admission(*samples: ResourceSample, enabled: bool = True) -> AdmissionController:
    clock = Clock()
    scripted = list(samples) or [sample()]
    index = {"value": 0}

    def sampler() -> ResourceSample:
        index["value"] += 1
        return scripted[min(index["value"] - 1, len(scripted) - 1)]

    governor = ResourceGovernor(
        sampler=sampler,
        thresholds=ResourceThresholds(sustained_samples=3, sample_interval_seconds=0),
        clock=clock,
    )
    return AdmissionController(
        governor=governor, enabled=enabled, clock=clock, defer_seconds=30.0
    )


class Loader:
    """A load function that records calls and can block or fail."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fail_with: Exception | None = None
        self.started = threading.Event()
        self.release = threading.Event()
        self.block = False

    def __call__(self, model_id: str) -> None:
        self.calls.append(model_id)
        if self.fail_with is not None:
            raise self.fail_with
        if self.block:
            self.started.set()
            self.release.wait(5)


class Unloader:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[str] = []
        self.fail = fail

    def __call__(self, model_id: str) -> None:
        self.calls.append(model_id)
        if self.fail:
            raise RuntimeError("engine refused the unload")


def manager(
    *,
    statuses=None,
    engine_name: str = "ollama",
    loader=None,
    unloader=None,
    clock=None,
    residency_limit: int = 1,
    idle_seconds: float = 60.0,
    controller=None,
    eviction_enabled: bool = True,
) -> tuple[ModelLifecycleManager, Loader, Clock]:
    loader = loader or Loader()
    lifecycle = ModelLifecycleManager(
        manager=FakeModelManager(statuses, engine_name=engine_name),
        admission=controller or admission(),
        clock=clock or Clock(),
        loader=loader,
        unloader=unloader,
        residency_limit=residency_limit,
        idle_seconds=idle_seconds,
        eviction_enabled=eviction_enabled,
    )
    return lifecycle, loader, lifecycle._clock  # noqa: SLF001 - the same clock


# ---------------------------------------------------------------------------
# Deduplication and reference counting
# ---------------------------------------------------------------------------


def test_concurrent_callers_load_the_model_exactly_once():
    loader = Loader()
    loader.block = True
    lifecycle, _, _ = manager(loader=loader)
    entered = threading.Event()
    holder = threading.Event()
    count = {"value": 0}
    count_lock = threading.Lock()

    def worker() -> None:
        with lifecycle.lease("qwen2.5:3b") as lease:
            assert lease.local is True
            with count_lock:
                count["value"] += 1
                if count["value"] == 2:
                    entered.set()
            holder.wait(5)

    first = threading.Thread(target=worker, name="first")
    first.start()
    assert loader.started.wait(5) is True

    second = threading.Thread(target=worker, name="second")
    second.start()

    # The second caller is waiting on the per-model load lock, not loading.
    assert loader.calls == ["qwen2.5:3b"]
    loader.release.set()
    assert entered.wait(5) is True, "both leases should be held"

    with lifecycle._lock:  # noqa: SLF001 - observing the bookkeeping
        assert lifecycle._resident["qwen2.5:3b"].references == 2

    holder.set()
    first.join(5)
    second.join(5)
    assert not first.is_alive() and not second.is_alive()
    assert loader.calls == ["qwen2.5:3b"]


def test_references_are_released_when_the_lease_ends():
    lifecycle, loader, _ = manager()

    with lifecycle.lease("qwen2.5:3b"):
        assert lifecycle.references("qwen2.5:3b") == 1

    assert lifecycle.references("qwen2.5:3b") == 0
    assert lifecycle.is_loaded("qwen2.5:3b") is True
    assert loader.calls == ["qwen2.5:3b"]


def test_a_second_lease_of_a_loaded_model_does_not_load_again():
    lifecycle, loader, _ = manager()

    with lifecycle.lease("qwen2.5:3b"):
        with lifecycle.lease("qwen2.5:3b"):
            assert lifecycle.references("qwen2.5:3b") == 2

    assert loader.calls == ["qwen2.5:3b"]


# ---------------------------------------------------------------------------
# Residency limit and eviction
# ---------------------------------------------------------------------------


def test_a_second_large_model_is_deferred_by_the_residency_limit():
    statuses = {
        "qwen2.5:3b": FakeStatus(required_gb=3.0),
        "llama3:8b": FakeStatus(required_gb=6.0),
    }
    lifecycle, _, _ = manager(statuses=statuses, residency_limit=1)

    with lifecycle.lease("qwen2.5:3b"):
        with pytest.raises(ModelLoadDeferred, match="residency limit"):
            with lifecycle.lease("llama3:8b"):
                pass


def test_an_idle_model_is_evicted_after_the_idle_window():
    unloader = Unloader()
    clock = Clock()
    lifecycle, _, _ = manager(unloader=unloader, clock=clock, idle_seconds=60)

    with lifecycle.lease("qwen2.5:3b"):
        pass
    clock.advance(30)
    assert lifecycle.evict_idle() == []

    clock.advance(31)
    evicted = lifecycle.evict_idle()

    assert evicted == ["qwen2.5:3b"]
    assert unloader.calls == ["qwen2.5:3b"]
    assert lifecycle.is_loaded("qwen2.5:3b") is False
    assert lifecycle.diagnostics()["evictions"][0]["model"] == "qwen2.5:3b"


def test_a_model_serving_a_request_is_never_evicted():
    unloader = Unloader()
    clock = Clock()
    lifecycle, _, _ = manager(unloader=unloader, clock=clock, idle_seconds=0)

    with lifecycle.lease("qwen2.5:3b"):
        clock.advance(10_000)
        assert lifecycle.evict_idle() == []
        assert lifecycle.is_loaded("qwen2.5:3b") is True

    assert unloader.calls == []
    assert lifecycle.evict_idle() == ["qwen2.5:3b"]


def test_an_idle_model_makes_room_for_the_next_one():
    statuses = {
        "qwen2.5:3b": FakeStatus(required_gb=3.0),
        "llama3:8b": FakeStatus(required_gb=6.0),
    }
    clock = Clock()
    # The unloader is injected: without one the manager would fall back to the
    # engine's own unload API, so this test passed only on a host that happened
    # to be running Ollama and failed on a clean machine.
    unloader = Unloader()
    lifecycle, loader, _ = manager(
        statuses=statuses,
        residency_limit=1,
        clock=clock,
        idle_seconds=1,
        unloader=unloader,
    )

    with lifecycle.lease("qwen2.5:3b"):
        pass
    clock.advance(2)

    with lifecycle.lease("llama3:8b"):
        assert lifecycle.is_loaded("llama3:8b") is True
        assert lifecycle.is_loaded("qwen2.5:3b") is False
    assert lifecycle.diagnostics()["evictions"][-1]["model"] == "qwen2.5:3b"

    assert unloader.calls == ["qwen2.5:3b"]
    assert loader.calls == ["qwen2.5:3b", "llama3:8b"]


def test_unload_refuses_while_requests_reference_the_model():
    lifecycle, _, _ = manager(unloader=Unloader())

    with lifecycle.lease("qwen2.5:3b"):
        with pytest.raises(ModelLifecycleError, match="still serving"):
            lifecycle.unload("qwen2.5:3b")

    assert lifecycle.unload("qwen2.5:3b") is True
    assert lifecycle.is_loaded("qwen2.5:3b") is False


def test_an_eviction_failure_is_reported_and_retried_later():
    unloader = Unloader(fail=True)
    clock = Clock()
    lifecycle, _, _ = manager(unloader=unloader, clock=clock, idle_seconds=0)

    with lifecycle.lease("qwen2.5:3b"):
        pass

    assert lifecycle.evict_idle() == []
    assert lifecycle.is_loaded("qwen2.5:3b") is True
    assert "eviction failed" in lifecycle.diagnostics()["failures"][-1]["failure"]


# ---------------------------------------------------------------------------
# Memory admission
# ---------------------------------------------------------------------------


def test_a_model_that_cannot_fit_is_rejected_before_it_is_loaded():
    statuses = {
        "llama3:70b": FakeStatus(
            required_gb=48.0,
            available_gb=9.6,
            fits=False,
            reason="needs about 48.0 GB but only 9.6 GB is available",
        )
    }
    lifecycle, loader, _ = manager(statuses=statuses)

    with pytest.raises(ModelLoadFailed, match="does not fit"):
        with lifecycle.lease("llama3:70b"):
            pass

    assert loader.calls == []


def test_a_load_that_only_has_to_wait_is_deferred_with_the_reason():
    controller = admission(sample(ram=88))
    lifecycle, loader, _ = manager(controller=controller)

    with pytest.raises(ModelLoadDeferred) as excinfo:
        with lifecycle.lease("qwen2.5:3b"):
            pass

    assert "ram" in str(excinfo.value).lower()
    assert loader.calls == []
    assert excinfo.value.decision is not None


def test_memory_pressure_during_inference_does_not_unload_the_model():
    controller = admission(sample(ram=30), sample(ram=97))
    lifecycle, _, clock = manager(controller=controller, idle_seconds=0)

    with lifecycle.lease("qwen2.5:3b"):
        # Background work sees critical memory; the serving model stays.
        for _ in range(3):
            controller.governor.evaluate(force=True)
        assert controller.governor.level == "critical"
        assert lifecycle.evict_idle() == []
        assert lifecycle.is_loaded("qwen2.5:3b") is True


def test_a_failed_load_is_reported_and_can_be_retried():
    loader = Loader()
    loader.fail_with = RuntimeError("ollama is not running")
    lifecycle, _, _ = manager(loader=loader)

    with pytest.raises(ModelLoadFailed, match="ollama is not running"):
        with lifecycle.lease("qwen2.5:3b"):
            pass

    assert lifecycle.is_loaded("qwen2.5:3b") is False
    assert lifecycle.diagnostics()["failures"][-1]["model"] == "qwen2.5:3b"

    loader.fail_with = None
    with lifecycle.lease("qwen2.5:3b"):
        assert lifecycle.is_loaded("qwen2.5:3b") is True
    assert loader.calls == ["qwen2.5:3b", "qwen2.5:3b"]


def test_an_uninstalled_model_is_refused_rather_than_substituted():
    statuses = {"missing:7b": FakeStatus(installed=False)}
    lifecycle, loader, _ = manager(statuses=statuses)

    with pytest.raises(ModelLoadFailed, match="not installed"):
        with lifecycle.lease("missing:7b"):
            pass
    assert loader.calls == []


# ---------------------------------------------------------------------------
# Remote models
# ---------------------------------------------------------------------------


def test_a_remote_model_never_consumes_a_local_residency_slot():
    lifecycle, loader, _ = manager(engine_name="openai", residency_limit=1)

    with lifecycle.lease("gpt-4o", purpose="chat") as lease:
        assert lease.local is False
        assert lease.remote is True
        assert lifecycle.is_local("gpt-4o") is False
        report = lifecycle.diagnostics()
        assert report["resident_count"] == 0
        assert report["remote_models"] == ["gpt-4o"]
        assert report["remote_uses"] == 1

    # No local slot, no loader call, and nothing to evict later.
    assert loader.calls == []
    assert lifecycle.resident_models() == []
    assert lifecycle.evict_idle() == []


# ---------------------------------------------------------------------------
# Configuration and reporting
# ---------------------------------------------------------------------------


def test_lifecycle_reads_the_residency_and_idle_configuration():
    config = SimpleNamespace(
        nico=SimpleNamespace(
            model_residency_limit=2,
            model_idle_seconds=120,
            model_keep_alive_seconds=90,
            model_idle_eviction_enabled=False,
        )
    )
    lifecycle = ModelLifecycleManager(
        config,
        manager=FakeModelManager(),
        admission=admission(),
        clock=Clock(),
        loader=Loader(),
    )

    assert lifecycle.residency_limit == 2
    assert lifecycle.idle_seconds == 120
    assert lifecycle.keep_alive_seconds == 90
    assert lifecycle.eviction_enabled is False


def test_diagnostics_report_residency_and_references_without_content():
    lifecycle, _, _ = manager()

    with lifecycle.lease("qwen2.5:3b", purpose="chat"):
        report = lifecycle.diagnostics()
        assert report["resident_count"] == 1
        assert report["references"] == 1
        assert report["estimated_gb"] == 4.0
        assert report["resident"][0]["load_mode"] == "injected"

    assert "api_key" not in report
    assert "prompt" not in report


def test_estimate_does_not_load_the_model():
    lifecycle, loader, _ = manager()

    estimate = lifecycle.estimate("qwen2.5:3b")

    assert estimate["required_gb"] == 4.0
    assert loader.calls == []
