"""NICO runtime — the single owner of the notification scheduler.

``jarvis serve`` previously never started :class:`NicoTaskScheduler`, so due
tasks and held notifications were only handled when someone ran the
development-only ``jarvis autonomy start`` loop by hand. This module starts
that scheduler inside the server process, exactly once, and stops it on
shutdown.

Startup is explicit about failure: if the scheduler cannot start (no
permission gateway, unreadable database, no usable inference system), the
runtime records the error and reports itself as inactive instead of letting
health, doctor or the UI believe delivery is running.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger("openjarvis.nico.runtime")

_LOCK = threading.Lock()
_RUNTIME: Optional["NicoRuntime"] = None


@dataclass
class NicoRuntime:
    """The process-wide notification runtime and its honest state."""

    scheduler: Any = None
    notifier: Any = None
    started_at: str = ""
    error: str = ""

    @property
    def scheduler_running(self) -> bool:
        """True only while the scheduler's polling thread is alive."""
        thread = getattr(self.scheduler, "_thread", None)
        return bool(thread is not None and thread.is_alive())

    @property
    def active(self) -> bool:
        return self.scheduler is not None and self.scheduler_running

    def status(self) -> Dict[str, Any]:
        describe = getattr(self.notifier, "describe", None)
        if callable(describe):
            try:
                notifier = dict(describe() or {})
            except Exception:  # noqa: BLE001 - diagnostics never raise
                notifier = {"configured": False, "reason": "unreadable notifier"}
        else:
            notifier = {"configured": self.notifier is not None}
        return {
            "active": self.active,
            "scheduler_running": self.scheduler_running,
            "started_at": self.started_at,
            "error": self.error,
            "notifier": notifier,
        }


def _build_system(config: Any) -> Any:  # pragma: no cover - heavy import/build
    from openjarvis.system import SystemBuilder

    return SystemBuilder(config).build()


def start_nico_runtime(
    config: Any,
    system: Any = None,
    *,
    notifier: Any = None,
    build_system: bool = False,
) -> Optional[NicoRuntime]:
    """Start the NICO scheduler once for this process; return its runtime.

    Returns ``None`` when NICO is not active, and also when startup failed —
    in the latter case :func:`runtime_status` carries the reason.
    """
    global _RUNTIME
    with _LOCK:
        existing = _RUNTIME
        if existing is not None and existing.active:
            # A second start (an embedded server, a repeated call) must not
            # create a second scheduler over the same database.
            return existing

        from openjarvis.nico.profile import nico_active

        if config is None or not nico_active(config):
            return None

        started_at = datetime.now(timezone.utc).isoformat()
        if notifier is None:
            from openjarvis.nico.notifier import build_notifier

            notifier = build_notifier(config)

        try:
            runtime_system = system
            if runtime_system is None and build_system:
                runtime_system = _build_system(config)
            from openjarvis.nico.scheduler import nico_scheduler

            scheduler = nico_scheduler(config, runtime_system, notifier=notifier)
            scheduler.start()
        except Exception as exc:  # noqa: BLE001 - reported, never hidden
            logger.warning("NICO notification scheduler did not start: %s", exc)
            _RUNTIME = NicoRuntime(
                notifier=notifier,
                started_at=started_at,
                error=str(exc) or type(exc).__name__,
            )
            return None

        _RUNTIME = NicoRuntime(
            scheduler=scheduler,
            notifier=notifier,
            started_at=started_at,
        )
        logger.info(
            "NICO scheduler started (poll every %ss)",
            getattr(scheduler, "_poll_interval", "?"),
        )
        return _RUNTIME


def stop_nico_runtime() -> None:
    """Stop the process-wide scheduler and release its database handle."""
    global _RUNTIME
    with _LOCK:
        runtime, _RUNTIME = _RUNTIME, None
    if runtime is None or runtime.scheduler is None:
        return
    scheduler = runtime.scheduler
    try:
        scheduler.stop()
    except Exception:  # noqa: BLE001 - shutdown must not raise
        logger.exception("NICO scheduler shutdown failed")
    if getattr(scheduler, "_owns_store", False):
        try:
            scheduler.store.close()
        except Exception:  # noqa: BLE001 - already closed or locked
            logger.debug("NICO scheduler store close failed", exc_info=True)


def current_runtime() -> Optional[NicoRuntime]:
    """Return the running runtime, if any."""
    return _RUNTIME


def runtime_status() -> Dict[str, Any]:
    """Return a diagnostics-safe view of the runtime."""
    runtime = _RUNTIME
    if runtime is None:
        return {
            "active": False,
            "scheduler_running": False,
            "started_at": "",
            "error": "",
            "notifier": {},
        }
    return runtime.status()


__all__ = [
    "NicoRuntime",
    "current_runtime",
    "runtime_status",
    "start_nico_runtime",
    "stop_nico_runtime",
]
