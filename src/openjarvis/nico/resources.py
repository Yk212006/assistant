"""NICO resource monitoring.

A small, dependency-light monitor over :mod:`psutil` (already a project
dependency) plus optional NVIDIA VRAM readings. It is deliberately passive:
sampling never changes configuration, never kills a process and never unloads a
model on its own. Callers use :meth:`ResourceMonitor.should_defer` to decide
whether to wait or to choose a smaller model.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

logger = logging.getLogger("openjarvis.nico.resources")

LEVELS = ("ok", "warn", "critical")


@dataclass(slots=True)
class ResourceSample:
    """One point-in-time resource reading."""

    at: float
    cpu_percent: float
    ram_used_mb: float
    ram_total_mb: float
    ram_percent: float
    disk_free_gb: float
    disk_percent: float
    vram_used_mb: float = 0.0
    vram_total_mb: float = 0.0
    source: str = "psutil"
    #: True only when the reading comes from a discrete GPU with its own
    #: memory. An integrated GPU (the target i5-1155G7 / Iris Xe) shares system
    #: RAM, so it must never be reported as extra VRAM capacity.
    vram_dedicated: bool = False
    vram_source: str = ""

    @property
    def ram_available_mb(self) -> float:
        """System RAM not currently in use (never negative)."""
        return max(0.0, self.ram_total_mb - self.ram_used_mb)

    @property
    def gpu_memory(self) -> str:
        """How GPU memory is provided: dedicated, shared or unknown."""
        if self.vram_dedicated:
            return "dedicated"
        if self.vram_source == "integrated" or self.source == "integrated":
            return "shared"
        return "none" if not self.vram_source else "unknown"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "at": self.at,
            "cpu_percent": round(self.cpu_percent, 1),
            "ram_used_mb": round(self.ram_used_mb, 1),
            "ram_total_mb": round(self.ram_total_mb, 1),
            "ram_available_mb": round(self.ram_available_mb, 1),
            "ram_percent": round(self.ram_percent, 1),
            "disk_free_gb": round(self.disk_free_gb, 1),
            "disk_percent": round(self.disk_percent, 1),
            "vram_used_mb": round(self.vram_used_mb, 1),
            "vram_total_mb": round(self.vram_total_mb, 1),
            "vram_dedicated": self.vram_dedicated,
            "gpu_memory": self.gpu_memory,
            "source": self.source,
        }


def _vram_used_mb() -> float:
    """Best-effort VRAM usage; zero when no supported tool is present."""
    if not shutil.which("nvidia-smi"):
        return 0.0
    try:
        output = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [
                "nvidia-smi",
                "--query-gpu=memory.used",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0.0
    if output.returncode != 0:
        return 0.0
    values = []
    for line in output.stdout.splitlines():
        try:
            values.append(float(line.strip()))
        except ValueError:
            continue
    return max(values) if values else 0.0


#: ``(dedicated_vram_mb, source)`` from the hardware probe. Detected once per
#: process: the GPU does not change while NICO is running, and the probe shells
#: out on some platforms, so repeating it every 30 s sampling tick is waste.
_HARDWARE_GPU: Optional[Tuple[float, str]] = None


def _gpu_memory() -> Tuple[float, str]:
    """Dedicated VRAM in MB and where that number came from; zero when none.

    An integrated GPU (the target host's Iris Xe) has no memory of its own, so
    the result is ``(0.0, "integrated")`` and the sample reports shared system
    memory. No capacity is ever invented.
    """
    global _HARDWARE_GPU
    if _HARDWARE_GPU is not None:
        return _HARDWARE_GPU
    vram_mb = 0.0
    source = ""
    try:
        from openjarvis.core.config import detect_hardware

        hardware = detect_hardware()
        if hardware.gpu is not None:
            vram_mb = float(hardware.gpu.vram_gb) * 1024.0
            source = str(getattr(hardware.gpu, "vendor", "") or "")
            if vram_mb <= 0:
                source = "integrated"
    except Exception:  # pragma: no cover - hardware probing is best effort
        logger.debug("GPU detection failed", exc_info=True)
    _HARDWARE_GPU = (vram_mb, source)
    return _HARDWARE_GPU


def reset_hardware_cache() -> None:
    """Forget the cached GPU probe (tests and hardware changes)."""
    global _HARDWARE_GPU
    _HARDWARE_GPU = None


def sample_once() -> ResourceSample:
    """Read CPU, RAM, disk and (when available) VRAM once."""
    import psutil

    memory = psutil.virtual_memory()
    disk = psutil.disk_usage(str(Path.home()))
    hardware_vram, gpu_source = _gpu_memory()
    nvidia_used = _vram_used_mb()
    return ResourceSample(
        at=time.time(),
        cpu_percent=float(psutil.cpu_percent(interval=None)),
        ram_used_mb=float(memory.used) / (1024 * 1024),
        ram_total_mb=float(memory.total) / (1024 * 1024),
        ram_percent=float(memory.percent),
        disk_free_gb=float(disk.free) / (1024**3),
        disk_percent=float(disk.percent),
        vram_used_mb=nvidia_used,
        vram_total_mb=hardware_vram,
        vram_dedicated=bool(hardware_vram > 0),
        # An integrated GPU (the target host's Iris Xe) borrows system RAM. That
        # is a fact about the host, not a VRAM figure, so the source is kept
        # even when the dedicated total is zero: `gpu_memory` turns it into
        # "shared", while `vram_total_mb` stays 0 so no capacity is invented.
        vram_source=(
            gpu_source
            if hardware_vram > 0 or nvidia_used or gpu_source == "integrated"
            else ""
        ),
    )


@dataclass(slots=True)
class ResourceThresholds:
    ram_warn_percent: float = 85.0
    ram_critical_percent: float = 95.0
    cpu_warn_percent: float = 90.0
    cpu_critical_percent: float = 98.0
    disk_warn_percent: float = 92.0
    disk_critical_percent: float = 97.0
    #: A resource must fall this far below a threshold before it is declared
    #: recovered. Without the gap a value hovering on the threshold would
    #: defer and resume work on every sample.
    recovery_margin_percent: float = 5.0
    #: Consecutive samples above a critical threshold before it takes effect.
    #: One spike (a build, a backup) must not stall every background job.
    sustained_samples: int = 3
    #: Seconds between real samples; the governor serves the cached reading in
    #: between so monitoring costs nothing on a 4-core host.
    sample_interval_seconds: float = 30.0

    @classmethod
    def from_config(cls, config: Any = None) -> "ResourceThresholds":
        nico = getattr(config, "nico", None)

        def value(name: str, default: float) -> float:
            raw = getattr(nico, name, default)
            try:
                return float(raw)
            except (TypeError, ValueError):
                return default

        return cls(
            ram_warn_percent=value("resource_ram_warn_percent", 85.0),
            ram_critical_percent=value("resource_ram_critical_percent", 95.0),
            cpu_warn_percent=value("resource_cpu_warn_percent", 90.0),
            cpu_critical_percent=value("resource_cpu_critical_percent", 98.0),
            disk_warn_percent=value("resource_disk_warn_percent", 92.0),
            disk_critical_percent=value("resource_disk_critical_percent", 97.0),
            recovery_margin_percent=value("resource_recovery_margin_percent", 5.0),
            sustained_samples=max(1, int(value("resource_sustained_samples", 3))),
            sample_interval_seconds=max(1.0, value("resource_sample_seconds", 30.0)),
        )


@dataclass(slots=True)
class ResourceState:
    level: str
    reasons: List[str] = field(default_factory=list)
    sample: Optional[ResourceSample] = None
    #: Per-resource level (``cpu``, ``ram``, ``disk``, ``vram``).
    levels: Dict[str, str] = field(default_factory=dict)
    #: True when the sample was served from the governor's cache.
    cached: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "level": self.level,
            "levels": dict(self.levels),
            "cached": self.cached,
            "reasons": list(self.reasons),
            "sample": self.sample.to_dict() if self.sample else None,
        }


class ResourceMonitor:
    """Sample resources, evaluate thresholds and optionally poll in a thread."""

    def __init__(
        self,
        config: Any = None,
        *,
        sampler: Optional[Callable[[], ResourceSample]] = None,
        thresholds: Optional[ResourceThresholds] = None,
        history: int = 120,
    ) -> None:
        self._sampler = sampler or sample_once
        self._thresholds = thresholds or ResourceThresholds.from_config(config)
        self._history: Deque[ResourceSample] = deque(maxlen=max(1, history))
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()

    @property
    def thresholds(self) -> ResourceThresholds:
        return self._thresholds

    def sample(self) -> ResourceSample:
        sample = self._sampler()
        with self._lock:
            self._history.append(sample)
        return sample

    def history(self) -> List[ResourceSample]:
        with self._lock:
            return list(self._history)

    def evaluate(
        self,
        sample: Optional[ResourceSample] = None,
        *,
        cached: bool = False,
    ) -> ResourceState:
        current = sample or self.sample()
        thresholds = self._thresholds
        level = "ok"
        reasons: List[str] = []
        levels: Dict[str, str] = {}

        def raise_level(candidate: str) -> None:
            nonlocal level
            if LEVELS.index(candidate) > LEVELS.index(level):
                level = candidate

        def classify(
            key: str,
            value: float,
            warn: float,
            critical: float,
            label: str,
        ) -> None:
            if critical > 0 and value >= critical:
                levels[key] = "critical"
                reasons.append(f"{label} at {value:.0f}% (critical {critical:.0f}%)")
            elif value >= warn:
                levels[key] = "warn"
                reasons.append(f"{label} at {value:.0f}% (warn {warn:.0f}%)")
            else:
                levels[key] = "ok"
            raise_level(levels[key])

        classify(
            "ram",
            current.ram_percent,
            thresholds.ram_warn_percent,
            thresholds.ram_critical_percent,
            "RAM",
        )
        classify(
            "cpu",
            current.cpu_percent,
            thresholds.cpu_warn_percent,
            thresholds.cpu_critical_percent,
            "CPU",
        )
        classify(
            "disk",
            current.disk_percent,
            thresholds.disk_warn_percent,
            thresholds.disk_critical_percent,
            "Disk",
        )
        # VRAM is reported, never assumed: an integrated GPU shares system RAM
        # and is already counted by the RAM thresholds.
        levels["vram"] = "dedicated" if current.vram_dedicated else "shared"
        return ResourceState(
            level=level, reasons=reasons, sample=current, levels=levels, cached=cached
        )

    def should_defer(self) -> bool:
        """True when inference should wait rather than load another model."""
        return self.evaluate().level == "critical"

    def start(self, interval: float = 60.0) -> None:
        """Start polling in a daemon thread; a second call is a no-op."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        wait = max(1.0, float(interval))

        def loop() -> None:
            while not self._stop.is_set():
                try:
                    self.evaluate()
                except Exception:  # pragma: no cover - sampling never crashes NICO
                    logger.debug("Resource sampling failed", exc_info=True)
                self._stop.wait(wait)

        self._thread = threading.Thread(
            target=loop, name="nico-resource-monitor", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2.0)
        self._thread = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()


#: Resources whose pressure is measured. VRAM is reported separately: on an
#: integrated GPU it *is* system RAM and counting it twice would refuse work
#: that fits.
RESOURCE_KEYS = ("cpu", "ram", "disk")


def _worst(levels: Dict[str, str]) -> str:
    worst = "ok"
    for key in RESOURCE_KEYS:
        candidate = levels.get(key, "ok")
        if LEVELS.index(candidate) > LEVELS.index(worst):
            worst = candidate
    return worst


class ResourceGovernor:
    """Cached, hysteretic resource evaluation for execution control.

    :class:`ResourceMonitor` answers "what is the machine doing now". The
    governor answers the question the scheduler and the model manager actually
    ask, "may this work start", and it does so cheaply and without flapping:

    * one real sample per ``sample_interval_seconds`` (30 s by default); every
      caller in between reads the cache, so monitoring costs one ``psutil``
      call per interval instead of one per task;
    * a critical level must be observed ``sustained_samples`` times in a row
      before it takes effect, so one backup or build spike cannot stall the
      whole queue;
    * recovery needs the value to fall ``recovery_margin_percent`` below the
      threshold, so a value hovering at 92 % cannot defer and resume work on
      every sample.
    """

    def __init__(
        self,
        config: Any = None,
        *,
        sampler: Optional[Callable[[], ResourceSample]] = None,
        thresholds: Optional[ResourceThresholds] = None,
        clock: Optional[Callable[[], float]] = None,
        sample_interval: Optional[float] = None,
        history: int = 120,
    ) -> None:
        self._sampler = sampler or sample_once
        self._thresholds = thresholds or ResourceThresholds.from_config(config)
        self._clock = clock or time.monotonic
        configured_interval = (
            sample_interval
            if sample_interval is not None
            else self._thresholds.sample_interval_seconds
        )
        self._interval = max(0.0, float(configured_interval))
        self._monitor = ResourceMonitor(
            config,
            sampler=self._sampler,
            thresholds=self._thresholds,
            history=history,
        )
        self._lock = threading.RLock()
        self._last_sample: Optional[ResourceSample] = None
        self._last_at: Optional[float] = None
        self._levels: Dict[str, str] = {key: "ok" for key in RESOURCE_KEYS}
        self._critical_streak: Dict[str, int] = {key: 0 for key in RESOURCE_KEYS}

    @property
    def thresholds(self) -> ResourceThresholds:
        return self._thresholds

    @property
    def monitor(self) -> ResourceMonitor:
        return self._monitor

    # -- sampling ----------------------------------------------------------

    def sample(self, *, force: bool = False) -> ResourceSample:
        """Return the current sample, resampling only when the cache expired."""
        with self._lock:
            now = self._clock()
            if (
                not force
                and self._last_sample is not None
                and self._last_at is not None
                and (now - self._last_at) < self._interval
            ):
                return self._last_sample
            sample = self._sampler()
            self._last_sample = sample
            self._last_at = now
            return sample

    def history(self) -> List[ResourceSample]:
        return self._monitor.history()

    @property
    def available_ram_mb(self) -> float:
        return self.sample().ram_available_mb

    @property
    def level(self) -> str:
        return self.evaluate().level

    # -- evaluation --------------------------------------------------------

    def evaluate(self, *, force: bool = False) -> ResourceState:
        """Evaluate thresholds with sustained-pressure and recovery hysteresis."""
        with self._lock:
            now = self._clock()
            cached = (
                not force
                and self._last_sample is not None
                and self._last_at is not None
                and (now - self._last_at) < self._interval
            )
            sample = self.sample(force=force)
            raw = self._monitor.evaluate(sample, cached=cached)
            metrics = {
                "ram": (
                    sample.ram_percent,
                    self._thresholds.ram_warn_percent,
                    self._thresholds.ram_critical_percent,
                    "RAM",
                ),
                "cpu": (
                    sample.cpu_percent,
                    self._thresholds.cpu_warn_percent,
                    self._thresholds.cpu_critical_percent,
                    "CPU",
                ),
                "disk": (
                    sample.disk_percent,
                    self._thresholds.disk_warn_percent,
                    self._thresholds.disk_critical_percent,
                    "Disk",
                ),
            }
            effective: Dict[str, str] = {}
            reasons: List[str] = []
            for key in RESOURCE_KEYS:
                value, warn, critical, label = metrics[key]
                level = self._apply_hysteresis(key, raw.levels.get(key, "ok"), value)
                effective[key] = level
                if level == "critical":
                    reasons.append(
                        f"{label} at {value:.0f}% (critical {critical:.0f}%)"
                    )
                elif level == "warn":
                    if value >= critical and critical > 0:
                        streak = self._critical_streak.get(key, 0)
                        reasons.append(
                            f"{label} at {value:.0f}% (critical {critical:.0f}%, "
                            f"{streak}/{self._thresholds.sustained_samples} samples)"
                        )
                    else:
                        reasons.append(f"{label} at {value:.0f}% (warn {warn:.0f}%)")
            effective["vram"] = "dedicated" if sample.vram_dedicated else "shared"
            return ResourceState(
                level=_worst(effective),
                reasons=reasons,
                sample=sample,
                levels=effective,
                cached=cached,
            )

    def _apply_hysteresis(self, key: str, observed: str, value: float) -> str:
        """Return the effective level for one resource.

        Escalation to ``critical`` needs ``sustained_samples`` consecutive
        observations. De-escalation needs the value to fall below the threshold
        by ``recovery_margin_percent``.
        """
        previous = self._levels.get(key, "ok")
        margin = max(0.0, self._thresholds.recovery_margin_percent)
        if key == "ram":
            warn = self._thresholds.ram_warn_percent
            critical = self._thresholds.ram_critical_percent
        elif key == "cpu":
            warn = self._thresholds.cpu_warn_percent
            critical = self._thresholds.cpu_critical_percent
        else:
            warn = self._thresholds.disk_warn_percent
            critical = self._thresholds.disk_critical_percent

        if observed == "critical":
            streak = self._critical_streak.get(key, 0) + 1
            self._critical_streak[key] = streak
            if streak >= self._thresholds.sustained_samples:
                level = "critical"
            else:
                # Not yet sustained: the reading is a warning, not a verdict.
                level = "warn" if LEVELS.index(previous) < 2 else previous
        elif observed == "warn":
            self._critical_streak[key] = 0
            if previous == "critical" and critical > 0 and value >= critical - margin:
                level = "critical"
            else:
                level = "warn"
        else:
            self._critical_streak[key] = 0
            if previous == "critical":
                if critical > 0 and value >= critical - margin:
                    level = "critical"
                elif value >= warn - margin:
                    level = "warn"
                else:
                    level = "ok"
            elif previous == "warn":
                level = "warn" if value >= warn - margin else "ok"
            else:
                level = "ok"
        self._levels[key] = level
        return level

    # -- reporting ---------------------------------------------------------

    def summary(self) -> Dict[str, Any]:
        """Return a JSON-ready description without reading anything twice."""
        state = self.evaluate()
        sample = state.sample
        return {
            "level": state.level,
            "levels": dict(state.levels),
            "reasons": list(state.reasons),
            "cached": state.cached,
            "cpu_percent": round(sample.cpu_percent, 1) if sample else 0.0,
            "ram_percent": round(sample.ram_percent, 1) if sample else 0.0,
            "ram_available_mb": round(sample.ram_available_mb, 1) if sample else 0.0,
            "ram_total_mb": round(sample.ram_total_mb, 1) if sample else 0.0,
            "disk_percent": round(sample.disk_percent, 1) if sample else 0.0,
            "disk_free_gb": round(sample.disk_free_gb, 1) if sample else 0.0,
            "gpu_memory": sample.gpu_memory if sample else "unknown",
            "vram_dedicated": bool(sample.vram_dedicated) if sample else False,
            "vram_total_mb": round(sample.vram_total_mb, 1) if sample else 0.0,
            "sampled_at": sample.at if sample else 0.0,
            "thresholds": {
                "ram_warn_percent": self._thresholds.ram_warn_percent,
                "ram_critical_percent": self._thresholds.ram_critical_percent,
                "cpu_warn_percent": self._thresholds.cpu_warn_percent,
                "cpu_critical_percent": self._thresholds.cpu_critical_percent,
                "disk_warn_percent": self._thresholds.disk_warn_percent,
                "disk_critical_percent": self._thresholds.disk_critical_percent,
                "recovery_margin_percent": self._thresholds.recovery_margin_percent,
                "sustained_samples": self._thresholds.sustained_samples,
                "sample_interval_seconds": self._interval,
            },
        }

    def reset(self) -> None:
        """Forget the cached sample and the hysteresis state (tests, reconfig)."""
        with self._lock:
            self._last_sample = None
            self._last_at = None
            self._levels = {key: "ok" for key in RESOURCE_KEYS}
            self._critical_streak = {key: 0 for key in RESOURCE_KEYS}


__all__ = [
    "LEVELS",
    "RESOURCE_KEYS",
    "ResourceGovernor",
    "ResourceMonitor",
    "ResourceSample",
    "ResourceState",
    "ResourceThresholds",
    "sample_once",
]
