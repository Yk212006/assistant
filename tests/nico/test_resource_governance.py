"""Resource governor: cached sampling, sustained pressure and hysteresis.

The governor is what turns a passive monitor into an execution-control signal.
These tests pin the three properties that make that safe: sampling is cheap, a
spike is not a verdict, and recovery has to be real before work resumes.
"""

from __future__ import annotations

from types import SimpleNamespace

from openjarvis.nico.resources import (
    RESOURCE_KEYS,
    ResourceGovernor,
    ResourceMonitor,
    ResourceSample,
    ResourceThresholds,
    sample_once,
)


class Clock:
    """A deterministic monotonic clock for the governor."""

    def __init__(self, start: float = 1000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class Sampler:
    """Return scripted samples, repeating the last one."""

    def __init__(self, *samples: ResourceSample) -> None:
        self.samples = list(samples)
        self.index = 0
        self.calls = 0

    def __call__(self) -> ResourceSample:
        self.calls += 1
        if not self.samples:  # pragma: no cover - defensive
            raise AssertionError("no samples scripted")
        sample = self.samples[min(self.index, len(self.samples) - 1)]
        self.index += 1
        return sample


def sample(
    *,
    ram: float = 30.0,
    cpu: float = 10.0,
    disk: float = 40.0,
    free_gb: float = 300.0,
    total_mb: float = 16384.0,
    vram_dedicated: bool = False,
    vram_source: str = "integrated",
) -> ResourceSample:
    return ResourceSample(
        at=0.0,
        cpu_percent=cpu,
        ram_used_mb=total_mb * ram / 100.0,
        ram_total_mb=total_mb,
        ram_percent=ram,
        disk_free_gb=free_gb,
        disk_percent=disk,
        vram_dedicated=vram_dedicated,
        vram_source=vram_source,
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


# ---------------------------------------------------------------------------
# Sampling cost
# ---------------------------------------------------------------------------


def test_one_sample_per_interval_and_cached_reads_in_between():
    clock = Clock()
    sampler = Sampler(sample(), sample(ram=40))
    governor = ResourceGovernor(sampler=sampler, thresholds=thresholds(), clock=clock)

    first = governor.evaluate()
    second = governor.evaluate()
    third = governor.evaluate()

    assert sampler.calls == 1
    assert first.cached is False
    assert second.cached is True and third.cached is True
    assert first.sample is second.sample


def test_the_cache_expires_and_a_new_sample_is_taken():
    clock = Clock()
    sampler = Sampler(sample(), sample(ram=70))
    governor = ResourceGovernor(sampler=sampler, thresholds=thresholds(), clock=clock)

    governor.evaluate()
    clock.advance(31)
    state = governor.evaluate()

    assert sampler.calls == 2
    assert state.cached is False
    assert state.sample.ram_percent == 70


def test_force_resamples_immediately():
    clock = Clock()
    sampler = Sampler(sample(), sample(cpu=99))
    governor = ResourceGovernor(sampler=sampler, thresholds=thresholds(), clock=clock)

    governor.evaluate()
    state = governor.evaluate(force=True)

    assert sampler.calls == 2
    assert state.levels["cpu"] == "warn"


# ---------------------------------------------------------------------------
# Sustained critical pressure
# ---------------------------------------------------------------------------


def test_one_critical_spike_is_a_warning_not_a_verdict():
    clock = Clock()
    sampler = Sampler(sample(ram=97))
    governor = ResourceGovernor(sampler=sampler, thresholds=thresholds(), clock=clock)

    first = governor.evaluate(force=True)
    assert first.levels["ram"] == "warn"
    assert first.level == "warn"
    assert any("critical" in reason for reason in first.reasons)


def test_critical_pressure_takes_effect_after_the_configured_samples():
    clock = Clock()
    sampler = Sampler(sample(ram=97))
    governor = ResourceGovernor(sampler=sampler, thresholds=thresholds(), clock=clock)

    levels = [governor.evaluate(force=True).levels["ram"] for _ in range(3)]

    assert levels == ["warn", "warn", "critical"]
    assert governor.level == "critical"


def test_a_single_normal_sample_clears_the_streak():
    clock = Clock()
    sampler = Sampler(sample(ram=97), sample(ram=97), sample(ram=20), sample(ram=97))
    governor = ResourceGovernor(sampler=sampler, thresholds=thresholds(), clock=clock)

    governor.evaluate(force=True)
    governor.evaluate(force=True)
    recovered = governor.evaluate(force=True)
    again = governor.evaluate(force=True)

    assert recovered.levels["ram"] == "ok"
    assert again.levels["ram"] == "warn"


# ---------------------------------------------------------------------------
# Hysteresis
# ---------------------------------------------------------------------------


def test_critical_ram_does_not_clear_on_a_value_still_near_the_threshold():
    clock = Clock()
    sampler = Sampler(
        sample(ram=97),
        sample(ram=97),
        sample(ram=97),
        sample(ram=90),
        sample(ram=88),
        sample(ram=78),
    )
    governor = ResourceGovernor(sampler=sampler, thresholds=thresholds(), clock=clock)

    for _ in range(3):
        governor.evaluate(force=True)
    assert governor.level == "critical"

    # 90 % is below the 95 % critical threshold but inside the 5 % recovery
    # margin: a machine hovering there must not resume background work.
    assert governor.evaluate(force=True).levels["ram"] == "critical"
    assert governor.evaluate(force=True).levels["ram"] == "warn"
    # 78 % is below 85 % - 5 %: genuinely recovered.
    assert governor.evaluate(force=True).levels["ram"] == "ok"


def test_warning_clears_only_after_the_recovery_margin():
    clock = Clock()
    sampler = Sampler(sample(ram=86), sample(ram=83), sample(ram=79))
    governor = ResourceGovernor(sampler=sampler, thresholds=thresholds(), clock=clock)

    assert governor.evaluate(force=True).levels["ram"] == "warn"
    # 83 % is still inside the 5 % margin below the 85 % warning threshold.
    assert governor.evaluate(force=True).levels["ram"] == "warn"
    assert governor.evaluate(force=True).levels["ram"] == "ok"


def test_disk_and_cpu_have_their_own_levels_and_reasons():
    clock = Clock()
    sampler = Sampler(sample(disk=98.5, cpu=99))
    governor = ResourceGovernor(sampler=sampler, thresholds=thresholds(), clock=clock)
    for _ in range(3):
        state = governor.evaluate(force=True)

    assert state.levels["disk"] == "critical"
    assert state.levels["cpu"] == "critical"
    assert state.levels["ram"] == "ok"
    assert state.level == "critical"
    assert any("Disk" in reason for reason in state.reasons)
    assert any("CPU" in reason for reason in state.reasons)


def test_worst_resource_decides_the_overall_level():
    clock = Clock()
    sampler = Sampler(sample(ram=20, cpu=20, disk=93))
    governor = ResourceGovernor(sampler=sampler, thresholds=thresholds(), clock=clock)

    state = governor.evaluate(force=True)

    assert state.levels["disk"] == "warn"
    assert state.level == "warn"
    assert set(RESOURCE_KEYS) <= set(state.levels)


# ---------------------------------------------------------------------------
# GPU reporting
# ---------------------------------------------------------------------------


def test_integrated_gpu_reports_shared_memory_and_no_vram():
    clock = Clock()
    sampler = Sampler(sample(vram_dedicated=False, vram_source="integrated"))
    governor = ResourceGovernor(sampler=sampler, thresholds=thresholds(), clock=clock)

    summary = governor.summary()

    assert summary["gpu_memory"] == "shared"
    assert summary["vram_dedicated"] is False
    assert summary["vram_total_mb"] == 0.0


def test_a_dedicated_gpu_is_reported_as_such():
    clock = Clock()
    sampler = Sampler(
        ResourceSample(
            at=0.0,
            cpu_percent=10.0,
            ram_used_mb=4096.0,
            ram_total_mb=16384.0,
            ram_percent=25.0,
            disk_free_gb=300.0,
            disk_percent=40.0,
            vram_used_mb=1024.0,
            vram_total_mb=8192.0,
            vram_dedicated=True,
            vram_source="nvidia",
        )
    )
    governor = ResourceGovernor(sampler=sampler, thresholds=thresholds(), clock=clock)

    summary = governor.summary()

    assert summary["gpu_memory"] == "dedicated"
    assert summary["vram_total_mb"] == 8192.0


def test_available_ram_is_derived_from_the_sample():
    clock = Clock()
    sampler = Sampler(sample(ram=75, total_mb=16000))
    governor = ResourceGovernor(sampler=sampler, thresholds=thresholds(), clock=clock)

    assert governor.available_ram_mb == 4000.0


# ---------------------------------------------------------------------------
# Configuration and compatibility
# ---------------------------------------------------------------------------


def test_thresholds_read_the_new_configuration_keys():
    config = SimpleNamespace(
        nico=SimpleNamespace(
            resource_ram_warn_percent=80,
            resource_ram_critical_percent=93,
            resource_cpu_warn_percent=85,
            resource_cpu_critical_percent=96,
            resource_disk_warn_percent=90,
            resource_disk_critical_percent=98,
            resource_recovery_margin_percent=3,
            resource_sustained_samples=2,
            resource_sample_seconds=45,
        )
    )

    parsed = ResourceThresholds.from_config(config)

    assert parsed.ram_warn_percent == 80
    assert parsed.cpu_critical_percent == 96
    assert parsed.disk_critical_percent == 98
    assert parsed.recovery_margin_percent == 3
    assert parsed.sustained_samples == 2
    assert parsed.sample_interval_seconds == 45


def test_invalid_configuration_values_fall_back_to_the_defaults():
    config = SimpleNamespace(
        nico=SimpleNamespace(
            resource_ram_warn_percent="not a number",
            resource_sustained_samples=0,
        )
    )

    parsed = ResourceThresholds.from_config(config)

    assert parsed.ram_warn_percent == 85.0
    assert parsed.sustained_samples == 1


def test_the_monitor_api_still_works_for_existing_callers():
    monitor = ResourceMonitor(sampler=lambda: sample(ram=96), thresholds=thresholds())

    state = monitor.evaluate()

    assert state.level == "critical"
    assert state.levels["ram"] == "critical"
    assert monitor.should_defer() is True


def test_reset_forgets_the_sample_and_the_hysteresis_state():
    clock = Clock()
    sampler = Sampler(sample(ram=97))
    governor = ResourceGovernor(sampler=sampler, thresholds=thresholds(), clock=clock)
    for _ in range(3):
        governor.evaluate(force=True)
    assert governor.level == "critical"

    governor.reset()

    fresh = governor.evaluate()
    assert fresh.levels["ram"] == "warn"
    assert fresh.cached is False
    # The reading is cached again immediately: resetting does not make the
    # governor sample the machine on every call.
    assert governor.evaluate().cached is True


def test_sample_once_never_invents_vram():
    """A real sample reports what the hardware has, not what it might have."""
    reading = sample_once()

    if reading.vram_total_mb <= 0:
        assert reading.vram_dedicated is False
    else:
        assert reading.vram_dedicated is True
    assert reading.gpu_memory in {"dedicated", "shared", "none", "unknown"}


def test_sample_once_reports_an_integrated_gpu_as_shared_memory(monkeypatch):
    """A GPU with no memory of its own is shared, not absent and not VRAM.

    Iris Xe on the target host reports itself with zero dedicated memory. The
    sampler used to drop the source in that case and report ``none``, which hid
    the GPU; reporting dedicated VRAM instead would invent capacity. The sample
    must say ``shared`` and keep the dedicated total at zero.
    """
    from types import SimpleNamespace

    from openjarvis.nico import resources

    monkeypatch.setattr(
        "openjarvis.core.config.detect_hardware",
        lambda: SimpleNamespace(gpu=SimpleNamespace(vram_gb=0.0, vendor="intel")),
    )
    monkeypatch.setattr(resources, "_vram_used_mb", lambda: 0.0)
    resources.reset_hardware_cache()
    try:
        reading = sample_once()
    finally:
        resources.reset_hardware_cache()

    assert reading.vram_dedicated is False
    assert reading.vram_total_mb == 0.0
    assert reading.gpu_memory == "shared", reading.gpu_memory
    assert reading.to_dict()["gpu_memory"] == "shared"


def test_a_host_without_a_gpu_still_reports_none(monkeypatch):
    """The paired case: no GPU at all must not be reported as shared memory."""
    from types import SimpleNamespace

    from openjarvis.nico import resources

    monkeypatch.setattr(
        "openjarvis.core.config.detect_hardware", lambda: SimpleNamespace(gpu=None)
    )
    monkeypatch.setattr(resources, "_vram_used_mb", lambda: 0.0)
    resources.reset_hardware_cache()
    try:
        reading = sample_once()
    finally:
        resources.reset_hardware_cache()

    assert reading.vram_dedicated is False
    assert reading.vram_total_mb == 0.0
    assert reading.gpu_memory == "none", reading.gpu_memory
