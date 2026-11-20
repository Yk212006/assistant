"""Crash recovery for the NICO server daemon.

The daemon launcher starts ``openjarvis.cli serve`` as a detached process and
exits; nothing watches it. This module is that watcher: a small, opt-in process
that probes the server's health endpoint and restarts it when it disappears,
with bounded retries and a journal so a restart loop cannot hide.

Restarts reuse the host and port from the watched URL. Without that, a daemon
started with ``nico start --port 8898`` would come back on the configured
default port and the watchdog would keep declaring it down.

The restart budget is journal-backed. Every entry records the running count,
and a new watchdog seeds itself from the highest count still inside the budget
window, so killing and relaunching the watchdog does not hand a crash loop a
fresh allowance.

It is deliberately additive. ``nico start``/``stop``/``status`` keep their
existing semantics. ``start_watchdog``/``stop_watchdog`` run the watcher itself
as a detached process, which is what the installer's logon task registers.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple
from urllib.parse import urlsplit

from openjarvis.core.config import DEFAULT_CONFIG_DIR
from openjarvis.core.utils import process_alive, terminate_process
from openjarvis.security.file_utils import secure_write_json, secure_write_text

logger = logging.getLogger("openjarvis.nico.recovery")

DEFAULT_INTERVAL = 15.0
DEFAULT_MAX_RESTARTS = 10
#: How long a spent restart stays spent. Without it, relaunching the watchdog
#: would reset the budget and a persistent crash loop would retry forever.
DEFAULT_BUDGET_WINDOW = 3600.0
DEFAULT_JOURNAL = DEFAULT_CONFIG_DIR / "watchdog.log"
#: The journal is append-only; only its tail can matter inside a budget window.
_JOURNAL_TAIL_BYTES = 256 * 1024

_WATCHDOG_PID = DEFAULT_CONFIG_DIR / "watchdog.pid"
_WATCHDOG_STATE = DEFAULT_CONFIG_DIR / "watchdog.json"
_WATCHDOG_LOG = DEFAULT_CONFIG_DIR / "watchdog.daemon.log"
#: Set on the detached child so it records its own PID. A venv ``python.exe``
#: is a launcher stub whose PID can exit while the interpreter that does the
#: work keeps running, so the parent's Popen PID is not a usable handle.
DAEMON_ENV = "OPENJARVIS_WATCHDOG_DAEMON"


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


def recent_restarts(
    journal: Any, *, window_seconds: float, now: Optional[datetime] = None
) -> int:
    """Return the restart count already spent inside the budget window.

    Each journal entry carries the running count, so the highest count in the
    window is the budget that is already gone. Entries written by an older
    version or a damaged line are ignored rather than guessed at.
    """
    if window_seconds <= 0:
        return 0
    path = Path(journal).expanduser()
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > _JOURNAL_TAIL_BYTES:
                handle.seek(size - _JOURNAL_TAIL_BYTES)
            raw = handle.read().decode("utf-8", "replace")
    except OSError:
        return 0

    lines = raw.splitlines()
    if size > _JOURNAL_TAIL_BYTES and lines:
        # The first line is probably a partial record cut at the seek offset.
        lines = lines[1:]

    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    cutoff = reference - timedelta(seconds=float(window_seconds))

    spent = 0
    for line in lines:
        try:
            entry = json.loads(line)
            checked_at = datetime.fromisoformat(str(entry["checked_at"]))
            count = int(entry["restarts"])
        except (ValueError, KeyError, TypeError):
            continue
        if checked_at.tzinfo is None:
            checked_at = checked_at.replace(tzinfo=timezone.utc)
        if checked_at >= cutoff and 0 <= count and count > spent:
            spent = count
    return spent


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
        budget_window: float = DEFAULT_BUDGET_WINDOW,
        wait_seconds: float = 60.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.url = str(url or "").strip()
        self.host, self.port = parse_target(self.url)
        self._starter = starter or self._cli_start
        self._probe = probe_fn or probe
        self._sleep = sleep
        self.max_restarts = max(1, int(max_restarts))
        self.budget_window = max(0.0, float(budget_window))
        self.wait_seconds = max(0.0, float(wait_seconds))
        self.journal = (
            Path(journal_path).expanduser() if journal_path else DEFAULT_JOURNAL
        )
        self.restarts = recent_restarts(self.journal, window_seconds=self.budget_window)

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


# -- daemon lifecycle -------------------------------------------------------


def _read_pid_file() -> Optional[int]:
    try:
        pid = int(_WATCHDOG_PID.read_text().strip())
    except (OSError, ValueError):
        return None
    return pid if pid > 0 else None


def record_watchdog_pid(pid: int) -> None:
    """Record the PID of the process that is really watching.

    Called by the detached child itself rather than by its launcher: a venv
    ``python.exe`` is a stub whose PID can exit while the real interpreter
    keeps running, which would leave an orphan that no `stop` could find.
    """
    _WATCHDOG_PID.parent.mkdir(parents=True, exist_ok=True)
    secure_write_text(_WATCHDOG_PID, str(int(pid)))


def clear_watchdog_pid(pid: int) -> None:
    """Drop the registration on exit, but only if it still points at *pid*."""
    if _read_pid_file() != pid:
        return
    _WATCHDOG_PID.unlink(missing_ok=True)
    _WATCHDOG_STATE.unlink(missing_ok=True)


def watchdog_pid() -> Optional[int]:
    """Return the running watchdog's PID, clearing a stale registration."""
    pid = _read_pid_file()
    if pid is None:
        return None
    if not process_alive(pid):
        _WATCHDOG_PID.unlink(missing_ok=True)
        _WATCHDOG_STATE.unlink(missing_ok=True)
        return None
    return pid


def watchdog_state() -> Optional[dict[str, Any]]:
    """Return the running watchdog's recorded settings, or ``None``."""
    pid = watchdog_pid()
    if pid is None:
        return None
    try:
        state = json.loads(_WATCHDOG_STATE.read_text())
    except (OSError, ValueError):
        return {"pid": pid}
    if not isinstance(state, dict):
        return {"pid": pid}
    return {**state, "pid": pid}


def watchdog_start_command(
    url: str,
    *,
    interval: float = DEFAULT_INTERVAL,
    max_restarts: int = DEFAULT_MAX_RESTARTS,
    budget_window: float = DEFAULT_BUDGET_WINDOW,
) -> List[str]:
    """The foreground watch command, pinned to explicit settings."""
    return [
        sys.executable,
        "-m",
        "openjarvis.cli",
        "watchdog",
        "--url",
        url,
        "--interval",
        f"{float(interval):g}",
        "--max-restarts",
        str(int(max_restarts)),
        "--budget-window",
        f"{float(budget_window):g}",
    ]


def _spawn_detached(
    argv: List[str], log_path: Path, *, env: Optional[dict[str, str]] = None
) -> int:
    """Launch *argv* without a console and without inheriting this terminal.

    Mirrors ``cli.daemon_cmd.start``: on Windows a hidden console keeps the
    child alive when the launching terminal closes, and on POSIX a new session
    detaches it from the controlling terminal and its signals.
    """
    log_path.parent.mkdir(parents=True, exist_ok=True)
    from openjarvis.nico.log_rotation import rotate_log

    rotate_log(log_path)
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        kwargs["start_new_session"] = True
    with log_path.open("a") as log_file:
        process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
            env=env,
            **kwargs,
        )
    return int(process.pid)


def _await_registration(*, timeout: float) -> Optional[int]:
    """Wait for the detached child to publish the PID that is really watching."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        pid = _read_pid_file()
        if pid is not None and process_alive(pid):
            return pid
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.1)


def start_watchdog(
    url: str,
    *,
    interval: float = DEFAULT_INTERVAL,
    max_restarts: int = DEFAULT_MAX_RESTARTS,
    budget_window: float = DEFAULT_BUDGET_WINDOW,
    register_timeout: float = 20.0,
) -> int:
    """Start the watchdog as a detached process and record the watched target.

    The returning launcher is not necessarily the watchdog, so the child
    registers itself and this waits for that registration before success.
    """
    existing = watchdog_pid()
    if existing is not None:
        raise RuntimeError(f"A watchdog is already running (PID {existing})")
    parse_target(url)  # refuse to spawn a child that cannot watch anything
    _WATCHDOG_PID.unlink(missing_ok=True)
    _WATCHDOG_STATE.unlink(missing_ok=True)
    launcher = _spawn_detached(
        watchdog_start_command(
            url,
            interval=interval,
            max_restarts=max_restarts,
            budget_window=budget_window,
        ),
        _WATCHDOG_LOG,
        env={**os.environ, DAEMON_ENV: "1"},
    )
    pid = _await_registration(timeout=register_timeout)
    if pid is None:
        terminate_process(launcher, grace_seconds=1.0)
        _WATCHDOG_PID.unlink(missing_ok=True)
        raise RuntimeError(
            f"The watchdog did not start within {register_timeout:g}s; "
            f"see {_WATCHDOG_LOG}"
        )
    secure_write_json(
        _WATCHDOG_STATE,
        {
            "pid": pid,
            "launcher_pid": launcher,
            "url": url,
            "interval": float(interval),
            "max_restarts": int(max_restarts),
            "budget_window": float(budget_window),
            "journal": str(DEFAULT_JOURNAL),
            "started_at": _now(),
        },
    )
    return pid


def stop_watchdog(*, grace_seconds: float = 10.0) -> Optional[int]:
    """Stop the detached watchdog; the server it started keeps running."""
    pid = watchdog_pid()
    if pid is None:
        return None
    terminate_process(pid, grace_seconds=grace_seconds)
    _WATCHDOG_PID.unlink(missing_ok=True)
    _WATCHDOG_STATE.unlink(missing_ok=True)
    return pid


__all__ = [
    "DAEMON_ENV",
    "DEFAULT_BUDGET_WINDOW",
    "DEFAULT_INTERVAL",
    "DEFAULT_JOURNAL",
    "DEFAULT_MAX_RESTARTS",
    "RecoveryReport",
    "RecoverySupervisor",
    "clear_watchdog_pid",
    "parse_target",
    "probe",
    "recent_restarts",
    "record_watchdog_pid",
    "start_watchdog",
    "stop_watchdog",
    "watchdog_pid",
    "watchdog_start_command",
    "watchdog_state",
]
