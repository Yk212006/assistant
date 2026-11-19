"""NICO power monitoring and UPS safety.

No specific UPS brand is assumed. Power state is read from the operating
system's battery interface (``Win32_Battery`` on Windows, ``psutil`` elsewhere),
which is what most USB/HID UPS drivers expose. The module also accepts a
simulated state so the whole low-battery path can be tested without hardware.

Safety rules
------------
* Monitoring is off unless ``nico.ups_enabled`` is true.
* A shutdown is only ever attempted when the owner configured
  ``nico.ups_shutdown_command``. There is no built-in destructive default.
* ``nico.ups_dry_run`` defaults to true, so the first runs report the action
  they would take instead of taking it.
* Before a shutdown, NICO checkpoints every SQLite state file so a power loss
  cannot leave a WAL behind.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("openjarvis.nico.power")

_SQLITE_HEADER = b"SQLite format 3\x00"


class NicoPowerError(RuntimeError):
    """Raised when a power operation is invalid or cannot run."""


@dataclass(frozen=True)
class PowerStatus:
    """A point-in-time view of the machine's power state."""

    on_battery: bool
    percent: Optional[int] = None
    seconds_left: Optional[int] = None
    source: str = "unknown"
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "on_battery": self.on_battery,
            "percent": self.percent,
            "seconds_left": self.seconds_left,
            "source": self.source,
            "detail": self.detail,
        }


_BATTERY_PS = r"""
$ErrorActionPreference = 'Stop'
$battery = Get-CimInstance -ClassName Win32_Battery -ErrorAction Stop |
    Select-Object -First 1
if ($null -eq $battery) { '{}' }
else {
    [PSCustomObject]@{
        percent  = [int]$battery.EstimatedChargeRemaining
        # BatteryStatus 2 means the system is on AC power.
        on_ac    = ([int]$battery.BatteryStatus -eq 2)
        runtime  = [int]$battery.EstimatedRunTime
    } | ConvertTo-Json -Compress
}
"""


def simulation_path(config: Any = None) -> Path:
    from openjarvis.core.paths import get_config_dir

    override = os.environ.get("NICO_POWER_STATE", "")
    if override:
        return Path(override)
    return get_config_dir() / "nico_power_sim.json"


def simulate(
    config: Any = None,
    *,
    percent: int,
    on_battery: bool = True,
    seconds_left: Optional[int] = None,
) -> Path:
    """Write a simulated power state for testing the low-battery path."""
    value = int(percent)
    if not 0 <= value <= 100:
        raise NicoPowerError("Battery percent must be between 0 and 100.")
    path = simulation_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "percent": value,
                "on_battery": bool(on_battery),
                "seconds_left": seconds_left,
                "written_at": time.time(),
            }
        ),
        encoding="utf-8",
    )
    return path


def clear_simulation(config: Any = None) -> bool:
    path = simulation_path(config)
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


def _read_simulation(config: Any) -> Optional[PowerStatus]:
    path = simulation_path(config)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise NicoPowerError(f"Cannot read the simulated power state: {exc}") from exc
    return PowerStatus(
        on_battery=bool(raw.get("on_battery", True)),
        percent=int(raw["percent"]) if raw.get("percent") is not None else None,
        seconds_left=(
            int(raw["seconds_left"]) if raw.get("seconds_left") is not None else None
        ),
        source="simulated",
        detail=f"simulation file {path}",
    )


def _read_windows_battery() -> Optional[PowerStatus]:
    if os.name != "nt":
        return None
    import shutil

    executable = shutil.which("powershell") or shutil.which("pwsh")
    if executable is None:
        return None
    try:
        proc = subprocess.run(
            [executable, "-NoProfile", "-NonInteractive", "-Command", _BATTERY_PS],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.debug("Battery query failed: %s", exc)
        return None
    if proc.returncode != 0:
        logger.debug("Battery query exit %s: %s", proc.returncode, proc.stderr)
        return None
    raw = (proc.stdout or "").strip()
    if not raw or raw == "{}":
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    runtime = int(data.get("runtime", 0) or 0)
    return PowerStatus(
        on_battery=not bool(data.get("on_ac", True)),
        percent=int(data.get("percent", 0) or 0),
        seconds_left=runtime * 60 if runtime > 0 else None,
        source="windows-battery",
        detail="Win32_Battery",
    )


def _read_psutil() -> Optional[PowerStatus]:
    try:
        import psutil
    except ImportError:
        return None
    try:
        battery = psutil.sensors_battery()
    except Exception:  # pragma: no cover - platform dependent
        return None
    if battery is None:
        return None
    return PowerStatus(
        on_battery=not bool(battery.power_plugged),
        percent=int(battery.percent) if battery.percent is not None else None,
        seconds_left=int(battery.secsleft)
        if isinstance(battery.secsleft, int) and battery.secsleft >= 0
        else None,
        source="psutil",
        detail="psutil.sensors_battery",
    )


def read_status(config: Any = None, *, allow_simulation: bool = True) -> PowerStatus:
    """Return the current power state, preferring an explicit simulation."""
    if allow_simulation:
        simulated = _read_simulation(config)
        if simulated is not None:
            return simulated
    return (
        _read_windows_battery()
        or _read_psutil()
        or PowerStatus(
            on_battery=False,
            percent=None,
            source="unknown",
            detail="no battery interface was detected (desktop or unsupported UPS)",
        )
    )


def _checkpoint_databases(config: Any) -> List[str]:
    """Checkpoint every SQLite state file so a shutdown leaves no open WAL."""
    from openjarvis.nico.backup import state_files

    checkpointed: List[str] = []
    for path in state_files(config):
        try:
            with open(path, "rb") as handle:
                if handle.read(16) != _SQLITE_HEADER:
                    continue
        except OSError:
            continue
        try:
            connection = sqlite3.connect(str(path), timeout=5.0)
            try:
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                connection.commit()
            finally:
                connection.close()
            checkpointed.append(str(path))
        except sqlite3.Error as exc:
            logger.warning("Could not checkpoint %s: %s", path.name, exc)
    return checkpointed


class PowerMonitor:
    """Evaluate power state and run the configured safe-shutdown path."""

    def __init__(
        self,
        config: Any,
        *,
        status_reader: Optional[Callable[[], PowerStatus]] = None,
        runner: Optional[Callable[[List[str]], Any]] = None,
        journal_path: Optional[Path] = None,
    ) -> None:
        self.config = config
        self._nico = getattr(config, "nico", None)
        self._reader = status_reader
        self._runner = runner or self._default_runner
        self._journal_path = journal_path

    # -- configuration -----------------------------------------------------

    @property
    def enabled(self) -> bool:
        return bool(getattr(self._nico, "ups_enabled", False))

    @property
    def dry_run(self) -> bool:
        return bool(getattr(self._nico, "ups_dry_run", True))

    def threshold(self, name: str, default: int) -> int:
        value = int(getattr(self._nico, f"ups_{name}", default) or default)
        return max(1, min(value, 100))

    def shutdown_command(self) -> List[str]:
        raw = str(getattr(self._nico, "ups_shutdown_command", "") or "").strip()
        if not raw:
            return []
        try:
            parts = shlex.split(raw, posix=False)
        except ValueError as exc:
            raise NicoPowerError(f"The UPS shutdown command is invalid: {exc}") from exc
        return [part.strip('"') for part in parts if part]

    # -- journal -----------------------------------------------------------

    def _journal(self, entry: Dict[str, Any]) -> None:
        path = self._journal_path or (
            simulation_path(self.config).with_name("nico_power_journal.jsonl")
        )
        entry = {"at": round(time.time(), 3), **entry}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry) + "\n")
        except OSError as exc:  # pragma: no cover - disk failure
            logger.warning("Could not write the power journal: %s", exc)

    # -- evaluation --------------------------------------------------------

    def read(self) -> PowerStatus:
        if self._reader is not None:
            return self._reader()
        return read_status(self.config)

    def evaluate(self, status: PowerStatus) -> Dict[str, Any]:
        """Return the action the current state calls for."""
        if not self.enabled:
            return {
                "action": "disabled",
                "reason": "UPS monitoring is off (nico.ups_enabled = false)",
                "status": status.to_dict(),
            }
        if not status.on_battery:
            return {
                "action": "none",
                "reason": "on AC power",
                "status": status.to_dict(),
            }
        percent = status.percent
        if percent is None:
            return {
                "action": "unknown",
                "reason": "on battery but the charge level is unavailable",
                "status": status.to_dict(),
            }
        critical = self.threshold("critical_battery_percent", 8)
        low = self.threshold("low_battery_percent", 15)
        if percent <= critical:
            return {
                "action": "shutdown",
                "reason": (
                    f"battery {percent}% is at or below the critical threshold "
                    f"({critical}%)"
                ),
                "status": status.to_dict(),
            }
        if percent <= low:
            return {
                "action": "warn",
                "reason": (
                    f"battery {percent}% is at or below the low threshold ({low}%)"
                ),
                "status": status.to_dict(),
            }
        return {
            "action": "none",
            "reason": f"on battery at {percent}%",
            "status": status.to_dict(),
        }

    # -- actions -----------------------------------------------------------

    def _default_runner(self, command: List[str]) -> Any:
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def run_once(self) -> Dict[str, Any]:
        """Read, evaluate and (when configured) act exactly once."""
        status = self.read()
        decision = self.evaluate(status)
        if decision["action"] != "shutdown":
            self._journal({"action": decision["action"], "reason": decision["reason"]})
            return decision

        command = self.shutdown_command()
        decision["checkpointed"] = _checkpoint_databases(self.config)
        if not command:
            decision["action"] = "warning-only"
            decision["reason"] += (
                "; no nico.ups_shutdown_command is configured, so NICO will not "
                "shut the machine down"
            )
            self._journal(decision)
            return decision
        decision["command"] = command
        if self.dry_run:
            decision["action"] = "shutdown-dry-run"
            decision["reason"] += "; dry run, command not executed"
            self._journal(decision)
            return decision

        self._journal({**decision, "action": "shutdown-starting"})
        try:
            result = self._runner(command)
        except (OSError, subprocess.TimeoutExpired) as exc:
            decision["action"] = "shutdown-failed"
            decision["error"] = str(exc)
            self._journal(decision)
            return decision
        decision["action"] = "shutdown-issued"
        decision["returncode"] = int(getattr(result, "returncode", 0) or 0)
        self._journal(decision)
        return decision

    def loop(self, *, max_iterations: Optional[int] = None) -> List[Dict[str, Any]]:
        """Poll until stopped (or *max_iterations*), sleeping between checks."""
        interval = max(5, int(getattr(self._nico, "ups_poll_seconds", 30) or 30))
        results: List[Dict[str, Any]] = []
        iteration = 0
        while max_iterations is None or iteration < max_iterations:
            results.append(self.run_once())
            iteration += 1
            if max_iterations is not None and iteration >= max_iterations:
                break
            time.sleep(interval)
        return results


def monitor(config: Any) -> PowerMonitor:
    return PowerMonitor(config)


__all__ = [
    "NicoPowerError",
    "PowerMonitor",
    "PowerStatus",
    "clear_simulation",
    "monitor",
    "read_status",
    "simulate",
    "simulation_path",
]
