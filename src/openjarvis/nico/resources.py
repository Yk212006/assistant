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
from typing import Any, Callable, Deque, Dict, List, Optional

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

    def to_dict(self) -> Dict[str, Any]:
        return {
            "at": self.at,
            "cpu_percent": round(self.cpu_percent, 1),
            "ram_used_mb": round(self.ram_used_mb, 1),
            "ram_total_mb": round(self.ram_total_mb, 1),
            "ram_percent": round(self.ram_percent, 1),
            "disk_free_gb": round(self.disk_free_gb, 1),
            "disk_percent": round(self.disk_percent, 1),
            "vram_used_mb": round(self.vram_used_mb, 1),
            "vram_total_mb": round(self.vram_total_mb, 1),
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


def sample_once() -> ResourceSample:
    """Read CPU, RAM, disk and (when available) VRAM once."""
    import psutil

    memory = psutil.virtual_memory()
    disk = psutil.disk_usage(str(__import__("pathlib").Path.home()))
    hardware_vram = 0.0
    try:
        from openjarvis.core.config import detect_hardware

        hardware = detect_hardware()
        if hardware.gpu is not None:
            hardware_vram = float(hardware.gpu.vram_gb) * 1024.0
    except Exception:  # pragma: no cover - hardware probing is best effort
        logger.debug("GPU detection failed", exc_info=True)
    return ResourceSample(
        at=time.time(),
        cpu_percent=float(psutil.cpu_percent(interval=None)),
        ram_used_mb=float(memory.used) / (1024 * 1024),
        ram_total_mb=float(memory.total) / (1024 * 1024),
        ram_percent=float(memory.percent),
        disk_free_gb=float(disk.free) / (1024**3),
        disk_percent=float(disk.percent),
        vram_used_mb=_vram_used_mb(),
        vram_total_mb=hardware_vram,
    )


@dataclass(slots=True)
class ResourceThresholds:
    ram_warn_percent: float = 85.0
    ram_critical_percent: float = 95.0
    cpu_warn_percent: float = 90.0
    disk_warn_percent: float = 92.0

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
            disk_warn_percent=value("resource_disk_warn_percent", 92.0),
        )


@dataclass(slots=True)
class ResourceState:
    level: str
    reasons: List[str] = field(default_factory=list)
    sample: Optional[ResourceSample] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "level": self.level,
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

    def evaluate(self, sample: Optional[ResourceSample] = None) -> ResourceState:
        current = sample or self.sample()
        thresholds = self._thresholds
        level = "ok"
        reasons: List[str] = []

        def raise_level(candidate: str) -> None:
            nonlocal level
            if LEVELS.index(candidate) > LEVELS.index(level):
                level = candidate

        if current.ram_percent >= thresholds.ram_critical_percent:
            raise_level("critical")
            reasons.append(
                f"RAM at {current.ram_percent:.0f}% "
                f"(critical {thresholds.ram_critical_percent:.0f}%)"
            )
        elif current.ram_percent >= thresholds.ram_warn_percent:
            raise_level("warn")
            reasons.append(
                f"RAM at {current.ram_percent:.0f}% "
                f"(warn {thresholds.ram_warn_percent:.0f}%)"
            )
        if current.cpu_percent >= thresholds.cpu_warn_percent:
            raise_level("warn")
            reasons.append(
                f"CPU at {current.cpu_percent:.0f}% "
                f"(warn {thresholds.cpu_warn_percent:.0f}%)"
            )
        if current.disk_percent >= thresholds.disk_warn_percent:
            raise_level("warn")
            reasons.append(
                f"Disk at {current.disk_percent:.0f}% "
                f"(warn {thresholds.disk_warn_percent:.0f}%)"
            )
        return ResourceState(level=level, reasons=reasons, sample=current)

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


__all__ = [
    "LEVELS",
    "ResourceMonitor",
    "ResourceSample",
    "ResourceState",
    "ResourceThresholds",
    "sample_once",
]
