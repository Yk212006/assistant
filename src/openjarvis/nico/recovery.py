"""Crash recovery for the NICO server daemon.

The daemon launcher starts ``openjarvis.cli serve`` as a detached process and
exits; nothing watches it. This module is that watcher: a small, opt-in process
that probes the server's health endpoint and restarts it when it disappears,
with bounded retries and a journal so a restart loop cannot hide.

Restarts reuse the host and port from the watched URL. Without that, a daemon
started with ``nico start --port 8898`` would come back on the configured
default port and the watchdog would keep declaring it down.

It is deliberately additive. ``nico start``/``stop``/``status`` keep their
existing semantics, so an operator can pair the watchdog with Task Scheduler,
NSSM or any other supervisor.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple
from urllib.parse import urlsplit

logger = logging.getLogger("openjarvis.nico.recovery")

DEFAULT_INTERVAL = 15.0
DEFAULT_MAX_RESTARTS = 10


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def probe(url: str, *, timeout: float = 3.0) -> bool:
    """Return whether the server answers its health endpoint."""
    endpoint = url.rstrip("/") + "/health"
    try:
        with urllib.request.urlopen(endpoint, timeout=timeout) as response:
            return 200 <= int(response.status) < 300
    except (OSError, ValueError):
        return False


def parse_target(url: str) -> Tuple[str, int]:
    """Return the host and port a restart must bind to."""
    text = str(url or "").strip()
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("The watchdog URL must be an http(s) URL with a host.")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"The watchdog URL has an invalid port: {text}") from exc
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    return parts.hostname, port


@dataclass(slots=True)
class RecoveryReport:
    checked_at: str
    healthy: bool
    restarted: bool
    detail: str = ""
    restarts: int = 0

    def to_dict(self) -> dict[str, Any]:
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
        self.host, self.port = parse_target(self.url)
        self._starter = starter or self._cli_start
        self._probe = probe_fn or probe
        self._sleep = sleep
        self.max_restarts = max(1, int(max_restarts))
        self.wait_seconds = max(0.0, float(wait_seconds))
        self.restarts = 0
        self.journal = (
            Path(journal_path).expanduser()
            if journal_path
            else Path.home() / ".openjarvis" / "watchdog.log"
        )

    # -- actions -----------------------------------------------------------
    @property
    def start_command(self) -> List[str]:
        """The `nico start` invocation that restores the watched address."""
        return [
            sys.executable,
            "-m",
            "openjarvis.cli",
            "start",
            "--host",
            self.host,
            "--port",
            str(self.port),
        ]

    def _cli_start(self) -> int:
        result = subprocess.run(  # noqa: S603 - fixed argv, no shell
            self.start_command,
            capture_output=True,
            text=True,
            timeout=120,
        )
        return int(result.returncode)

    def _emit(
        self, *, healthy: bool, restarted: bool, detail: str = ""
    ) -> RecoveryReport:
        report = RecoveryReport(
            checked_at=_now(),
            healthy=healthy,
            restarted=restarted,
            detail=detail,
            restarts=self.restarts,
        )
        try:
            self.journal.parent.mkdir(parents=True, exist_ok=True)
            with self.journal.open("a", encoding="utf-8") as handle:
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
            self._sleep(min(1.0, deadline - now))
            if self._probe(self.url):
                return True

    def check_once(self) -> RecoveryReport:
        """Probe once, restarting when the server is down."""
        if self._probe(self.url):
            return self._emit(healthy=True, restarted=False)
        if self.restarts >= self.max_restarts:
            return self._emit(
                healthy=False,
                restarted=False,
                detail=(
                    f"restart budget exhausted ({self.restarts}/"
                    f"{self.max_restarts}); leaving the server down"
                ),
            )
        self.restarts += 1
        try:
            code = self._starter()
        except Exception as exc:  # noqa: BLE001 - report, never crash the loop
            return self._emit(
                healthy=False,
                restarted=False,
                detail=f"restart failed: {type(exc).__name__}: {exc}",
            )
        if self._await_health():
            return self._emit(
                healthy=True,
                restarted=True,
                detail="server restarted and answered its health check",
            )
        detail = "restart did not become healthy in time"
        if code not in (0, None):
            detail = f"restart command exited {code}"
        return self._emit(healthy=False, restarted=False, detail=detail)

    def run(
        self,
        *,
        interval: float = DEFAULT_INTERVAL,
        max_ticks: Optional[int] = None,
        stop_flag: Optional[Callable[[], bool]] = None,
    ) -> List[RecoveryReport]:
        """Check until stopped, ``max_ticks`` times, or the budget is spent."""
        wait = max(1.0, float(interval))
        limit = None if max_ticks is None else max(1, int(max_ticks))
        reports: List[RecoveryReport] = []
        while True:
            if stop_flag is not None and stop_flag():
                break
            reports.append(self.check_once())
            if limit is not None and len(reports) >= limit:
                break
            self._sleep(wait)
        return reports


__all__ = [
    "DEFAULT_INTERVAL",
    "DEFAULT_MAX_RESTARTS",
    "RecoveryReport",
    "RecoverySupervisor",
    "parse_target",
    "probe",
]
