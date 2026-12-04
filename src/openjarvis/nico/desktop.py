"""NICO Windows desktop operations — narrow, explicit and gateway-ready.

This is policy plus a small amount of platform glue, not a general-purpose
automation engine. Every operation is named, validated and auditable:

* system and window listing are read-only;
* screen capture is refused unless ``[nico] screen_awareness = true``;
* opening a path refuses executables, scripts, shortcuts, sensitive files and
  paths outside ``security.allowed_dirs``.

The permission gateway is still the authority. The CLI and tools call it
before reaching this module; this module enforces the checks that must hold
even if a caller forgets to ask.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from openjarvis.nico.identity import is_nico_identity


class NicoDesktopError(RuntimeError):
    """Raised when a desktop operation is unavailable or refused."""


#: File types a desktop open request may hand to the shell association. This
#: is an allow-list: executables, scripts, installers, shortcuts and registry
#: files are deliberately absent.
_OPENABLE_SUFFIXES = frozenset(
    {
        ".bmp",
        ".csv",
        ".doc",
        ".docx",
        ".gif",
        ".htm",
        ".html",
        ".jpeg",
        ".jpg",
        ".json",
        ".log",
        ".m4a",
        ".md",
        ".mkv",
        ".mov",
        ".mp3",
        ".mp4",
        ".odp",
        ".ods",
        ".odt",
        ".pdf",
        ".png",
        ".ppt",
        ".pptx",
        ".rtf",
        ".svg",
        ".txt",
        ".wav",
        ".webp",
        ".xls",
        ".xlsx",
        ".xml",
        ".yaml",
        ".yml",
    }
)

_LIST_WINDOWS_PS = r"""
$ErrorActionPreference = 'Stop'
$windows = @(
    Get-Process |
        Where-Object { $_.MainWindowTitle -and $_.MainWindowHandle -ne 0 } |
        Sort-Object ProcessName, Id |
        ForEach-Object {
            [PSCustomObject]@{
                process = $_.ProcessName
                pid     = $_.Id
                title   = $_.MainWindowTitle
                handle  = [int64]$_.MainWindowHandle
            }
        }
)
if ($windows.Count -eq 0) { '[]' }
else { ConvertTo-Json -InputObject $windows -Compress }
"""


@dataclass(frozen=True, slots=True)
class WindowInfo:
    """One visible top-level window."""

    process: str
    pid: int
    title: str
    handle: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "process": self.process,
            "pid": self.pid,
            "title": self.title,
            "handle": self.handle,
        }


def _windows() -> bool:
    return os.name == "nt" or sys.platform.startswith("win")


def _require_windows(operation: str) -> None:
    if not _windows():
        raise NicoDesktopError(
            f"{operation} is a Windows desktop operation; this host is "
            f"{platform.system() or sys.platform}."
        )


def nic_desktop_active(config: Any) -> bool:
    """Return whether the NICO profile governs desktop policy."""
    nico = getattr(config, "nico", None)
    return bool(getattr(nico, "enabled", False)) or is_nico_identity()


def screen_awareness_enabled(config: Any) -> bool:
    """Return whether the user has opted in to screen capture."""
    nico = getattr(config, "nico", None)
    return bool(getattr(nico, "screen_awareness", False))


def _allowed_dirs(config: Any) -> List[Path]:
    security = getattr(config, "security", None)
    raw = getattr(security, "allowed_dirs", None) or []
    return [Path(item).expanduser().resolve() for item in raw]


def _validate_path(path: Path, config: Any, *, what: str) -> Path:
    """Resolve and constrain a path before a desktop operation touches it."""
    try:
        resolved = path.expanduser().resolve()
    except OSError as exc:
        raise NicoDesktopError(f"Cannot resolve {what}: {exc}") from exc

    allowed = _allowed_dirs(config)
    if allowed and not any(
        resolved == root or resolved.is_relative_to(root) for root in allowed
    ):
        raise NicoDesktopError(
            f"Refusing {what}: {resolved} is outside security.allowed_dirs."
        )
    return resolved


def _gateway_for(config: Any) -> Any:
    """Return the installed gateway, installing one from config if needed."""
    from openjarvis.security.permission_gateway import (
        gateway_from_config,
        get_default_gateway,
        install_default_gateway,
    )

    gateway = get_default_gateway()
    if gateway is not None:
        return gateway
    try:
        from openjarvis.nico.profile import _build_audit_logger

        audit_logger = _build_audit_logger(config)
    except Exception as exc:  # pragma: no cover - configuration dependent
        raise NicoDesktopError(
            "The permission gateway is unavailable and its audit log could "
            f"not be created: {exc}"
        ) from exc
    gateway = gateway_from_config(config, audit_logger=audit_logger)
    install_default_gateway(gateway)
    return gateway


def authorize_desktop_action(
    config: Any,
    tool_name: str,
    params: Dict[str, Any],
    *,
    agent_id: str = "nico.desktop",
) -> Any:
    """Ask the permission gateway before a CLI desktop operation.

    Tools dispatched through ``ToolExecutor`` are authorized there. This
    helper covers the CLI's direct calls, so neither path can skip the gate.
    """
    return _gateway_for(config).authorize_tool_call(
        tool_name,
        params,
        agent_id=agent_id,
    )


def _run_powershell(script: str, *, timeout: float = 20.0) -> str:
    """Run a fixed PowerShell script, never a user-provided command string."""
    _require_windows("PowerShell desktop operation")
    executable = shutil.which("powershell") or shutil.which("pwsh")
    if executable is None:
        raise NicoDesktopError("PowerShell was not found on PATH.")
    try:
        proc = subprocess.run(
            [executable, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise NicoDesktopError(
            f"PowerShell desktop operation timed out after {timeout:g}s."
        ) from exc
    except OSError as exc:
        raise NicoDesktopError(f"Could not start PowerShell: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise NicoDesktopError(
            "PowerShell desktop operation failed: "
            + (detail or f"exit code {proc.returncode}")
        )
    return proc.stdout or ""


class NicoDesktop:
    """Constrained Windows operations bound to one configuration."""

    def __init__(self, config: Any) -> None:
        self.config = config

    def info(self) -> Dict[str, Any]:
        """Return read-only host, disk and screen information."""
        width = height = monitors = 0
        if _windows():
            try:
                user32 = ctypes.windll.user32  # type: ignore[attr-defined]
                width = int(user32.GetSystemMetrics(0))
                height = int(user32.GetSystemMetrics(1))
                monitors = int(user32.GetSystemMetrics(80))
            except Exception:
                width = height = monitors = 0
        disk = shutil.disk_usage(Path.home())
        return {
            "platform": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "machine": platform.machine(),
            "processor": platform.processor(),
            "cpu_count": os.cpu_count() or 0,
            "windows": _windows(),
            "shell": os.environ.get("COMSPEC", ""),
            "home": str(Path.home()),
            "disk": {
                "total_gb": round(disk.total / (1024**3), 2),
                "free_gb": round(disk.free / (1024**3), 2),
            },
            "screen": {
                "width": width,
                "height": height,
                "monitors": monitors,
            },
            "screen_awareness": screen_awareness_enabled(self.config),
        }

    def windows(self) -> List[WindowInfo]:
        """List visible top-level windows via fixed, read-only PowerShell."""
        _require_windows("Window listing")
        raw = _run_powershell(_LIST_WINDOWS_PS).strip()
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise NicoDesktopError(
                f"Could not parse the window list from PowerShell: {exc}"
            ) from exc
        if isinstance(parsed, dict):
            parsed = [parsed]
        if not isinstance(parsed, list):
            raise NicoDesktopError("PowerShell returned an unexpected window list.")
        windows: List[WindowInfo] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            windows.append(
                WindowInfo(
                    process=str(item.get("process", "")),
                    pid=int(item.get("pid", 0) or 0),
                    title=str(item.get("title", "")),
                    handle=int(item.get("handle", 0) or 0),
                )
            )
        return windows

    def capture_screen(self, output_path: Optional[str] = None) -> str:
        """Capture the primary screen, refusing unless screen awareness is on."""
        if nic_desktop_active(self.config) and not screen_awareness_enabled(
            self.config
        ):
            raise NicoDesktopError(
                "Screen awareness is off. Set nico.screen_awareness = true "
                "and restart NICO before capturing the screen."
            )
        # capture_screen_to_temp owns the platform backends: PowerShell on
        # Windows, mss/Pillow elsewhere. NICO's policy is platform-neutral; only
        # window enumeration and shell opening are Windows-only.

        resolved_output: Optional[str] = None
        if output_path:
            target = _validate_path(
                Path(output_path), self.config, what="screen capture path"
            )
            from openjarvis.security.file_policy import is_sensitive_file

            if is_sensitive_file(target):
                raise NicoDesktopError(
                    "Refusing to write a screen capture to a sensitive file."
                )
            if not target.parent.is_dir():
                raise NicoDesktopError(
                    f"Screen capture directory does not exist: {target.parent}"
                )
            resolved_output = str(target)

        from openjarvis.cli._screen import capture_screen_to_temp

        try:
            return capture_screen_to_temp(resolved_output)
        except RuntimeError as exc:
            raise NicoDesktopError(str(exc)) from exc

    def open_path(self, path: str) -> Path:
        """Open an existing document, folder or media file with its handler."""
        if not str(path or "").strip():
            raise NicoDesktopError("A non-empty desktop path is required.")
        _require_windows("Opening a desktop path")
        target = _validate_path(Path(path), self.config, what="desktop path")

        from openjarvis.security.file_policy import is_sensitive_file

        if is_sensitive_file(target):
            raise NicoDesktopError(f"Refusing to open sensitive path: {target}")
        if not target.exists():
            raise NicoDesktopError(f"Path does not exist: {target}")
        if target.is_dir():
            pass
        elif target.is_file():
            if target.suffix.lower() not in _OPENABLE_SUFFIXES:
                raise NicoDesktopError(
                    "Refusing to open executable or unsupported file type "
                    f"{target.suffix or '(none)'}; allowed document and media "
                    "types only."
                )
        else:
            raise NicoDesktopError(f"Unsupported path type: {target}")

        opener = getattr(os, "startfile", None)
        if opener is None:  # pragma: no cover - Windows only
            raise NicoDesktopError("This host has no desktop file opener.")
        try:
            opener(str(target))
        except OSError as exc:
            raise NicoDesktopError(f"Could not open {target}: {exc}") from exc
        return target


def capture_for_ask(config: Any) -> str:
    """Capture for ``ask --screen`` after the NICO screen policy and gateway."""
    if nic_desktop_active(config):
        if not screen_awareness_enabled(config):
            raise NicoDesktopError(
                "Screen awareness is off. Set nico.screen_awareness = true "
                "in config.toml before using `nico ask --screen`."
            )
        decision = authorize_desktop_action(
            config,
            "desktop_screen",
            {"source": "ask --screen"},
            agent_id="nico.ask",
        )
        if not decision.allowed:
            raise NicoDesktopError(decision.describe())
    return NicoDesktop(config).capture_screen()


__all__ = [
    "NicoDesktop",
    "NicoDesktopError",
    "WindowInfo",
    "authorize_desktop_action",
    "capture_for_ask",
    "nic_desktop_active",
    "screen_awareness_enabled",
]
