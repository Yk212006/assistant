"""Crash recovery for the NICO server daemon.

The daemon launcher starts ``openjarvis.cli serve`` as a detached process and
exits; nothing watches it. This module is that watcher: a small, opt-in process
that probes the server's health endpoint and restarts it when it disappears,
with bounded retries and a journal so a restart loop cannot hide.

It is deliberately additive. ``nico start``/``stop``/``status`` keep their
existing semantics, so an operator can pair the watchdog with Task Scheduler,
NSSM or any other supervisor.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("openjarvis.nico.recovery")

DEFAULT_INTERVAL = 15.0
DEFAULT_MAX_RESTARTS = 10
RESTART_COOLDOWN = 5.0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def probe(url: str, *, timeout: float = 3.0) -> bool:
    """Return whether the server answers its health endpoint."""
    endpoint = url.rstrip("/") + "/health"
    try:
        with urllib.request.urlopen(endpoint, timeout=timeout) as response:
            return 200 <= int(response.status) < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


@dataclass(slots=True)
class RecoveryReport:
    checked_at: str
    healthy: bool
    restarted: bool
    detail: str = ""
    restarts: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "checked_at": self.checked_at,
            "healthy": self.healthy,
            "restarted": self.restarted,
            "detail": self.detail,
            "restarts": self.restarts,
        }


class RecoverySupervisor:
    """Probe the server and restart it when it stops answering."""

    def __init__(
        self,
        url: str,
        *,
        starter: Optional[Callable[[], Any]] = None,
        probe_fn: Optional[Callable[[str], bool]] = None,
        journal_path: Any = None,
        max_restarts: int = DEFAULT_MAX_RESTARTS,
        wait_seconds: float = 60.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.url = str(url or "").strip()
        if not self.url.startswith(("http://", "https://")):
            raise ValueError("The watchdog URL must be an http(s) URL.")
        self._starter = starter or self._cli_start
        self._probe = probe_fn or probe
        self._sleep = sleep
        self.max_restarts = max(1, int(max_restarts))
        self.wait_seconds = max(0.0, float(wait_seconds))
        self.restarts = 0
        self._journal = (
            Path(journal_path).expanduser()
            if journal_path
            else Path.home() / ".openjarvis" / "watchdog.log"
        )
        self.history: List[RecoveryReport] = []

    # -- actions -----------------------------------------------------------
    @staticmethod
    def _cli_start() -> int:
        import subprocess
        import sys

        result = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [sys.executable, "-m", "openjarvis.cli", "start"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        return int(result.returncode)

    def _record(self, report: RecoveryReport) -> RecoveryReport:
        self.history.append(report)
        try:
            self._journal.parent.mkdir(parents=True, exist_ok=True)
            with self._journal.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(report.to_dict()) + "\n")
        except OSError:  # pragma: no cover - journaling must not stop recovery
            logger.debug("Could not write the watchdog journal", exc_info=True)
        return report

    def _await_health(self) -> bool:
        """Give a freshly started server time to answer before judging it."""
        if self._probe(self.url):
            return True
        deadline = time.monotonic() + self.wait_seconds
        while True:
            now = time.monotonic()
            if now >= deadline:
                return False
            self._sleep(min(1.0, max(0.0, deadline - now)))
            if self._probe(self.url):
                return True

    def check_once(self) -> RecoveryReport:
        """Probe once, restarting when the server is down."""
        if self._probe(self.url):
            return self._record(
                RecoveryReport(
                    checked_at=_now(),
                    healthy=True,
                    restarted=False,
                    restarts=self.restarts,
                )
            )
        if self.restarts >= self.max_restarts:
            return self._record(
                RecoveryReport(
                    checked_at=_now(),
                    healthy=False,
                    restarted=False,
                    detail=(
                        f"restart budget exhausted ({self.restarts}/"
                        f"{self.max_restarts}); leaving the server down"
                    ),
                    restarts=self.restarts,
                )
            )
        try:
            result = self._starter()
        except Exception as exc:  # noqa: BLE001 - report, never crash the loop
            return self._record(
                RecoveryReport(
                    checked_at=_now(),
                    healthy=False,
                    restarted=False,
                    detail=f"restart failed: {type(exc).__name__}: {exc}",
                    restarts=self.restarts,
                )
            )
        healthy_after = self._await_health()
        if healthy_after:
            self.restarts += 1
            return self._record(
                RecoveryReport(
                    checked_at=_now(),
                    healthy=True,
                    restarted=True,
                    detail="server restarted and answered its health check",
                    restarts=self.restarts,
                )
            )
        detail = "restart did not become healthy in time"
        if isinstance(result, int) and result not in (0, None):
            detail = f"restart command exited {result}"
        return self._record(
            RecoveryReport(
                checked_at=_now(),
                healthy=False,
                restarted=False,
                detail=detail,
                restarts=self.restarts,
            )
        )

    def run(
        self,
        *,
        interval: float = DEFAULT_INTERVAL,
        max_ticks: Optional[int] = None,
        stop_flag: Optional[Callable[[], bool]] = None,
    ) -> List[RecoveryReport]:
        """Check forever (or ``max_ticks`` times) until stopped."""
        wait = max(1.0, float(interval))
        ticks = 0
        while True:
            if stop_flag is not None and stop_flag():
                break
            report = self.check_once()
            ticks += 1
            if max_ticks is not None and ticks >= max(1, int(max_ticks)):
                break
            if report.restarted:
                self._sleep(RESTART_COOLDOWN)
            else:
                self._sleep(wait)
        return self.history


__all__ = [
    "DEFAULT_INTERVAL",
    "DEFAULT_MAX_RESTARTS",
    "RESTART_COOLDOWN",
    "RecoveryReport",
    "RecoverySupervisor",
    "probe",
]
