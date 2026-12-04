"""Read-only Windows UI Automation probing for NICO.

The sidecar (``uia_probe.ps1``) answers one question per run — what windows
exist, which controls a window exposes, or which control sits under a point.
It cannot act. Clicks and typing stay in :mod:`openjarvis.nico.desktop_control`
where the permission gateway already governs them.

This module is deliberately strict about its inputs: nothing a caller supplies
is ever interpolated into a command string. The script runs with ``-File`` and
numeric arguments only, so the probe cannot become a general command channel.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

PROBE_SCRIPT = Path(__file__).with_name("uia_probe.ps1")

#: Most controls a single read will report. The guide's pointing contract was
#: designed around this ceiling: more candidates measurably hurt choice quality.
MAX_ELEMENTS = 150
MIN_ELEMENTS = 1
HARD_ELEMENT_CAP = 400

#: Depth and time ceilings for the tree walk.
MAX_DEPTH = 18
DEFAULT_BUDGET_MS = 1200

DEFAULT_TIMEOUT_SECONDS = 20.0


class UIProbeError(RuntimeError):
    """Raised when the probe cannot answer."""


class UIProbeUnavailable(UIProbeError):
    """Raised when there is no probe to run on this host."""


@dataclass(frozen=True, slots=True)
class ElementRect:
    """A bounding rectangle in physical screen pixels."""

    x: int
    y: int
    w: int
    h: int

    @property
    def center(self) -> tuple[int, int]:
        return self.x + self.w // 2, self.y + self.h // 2

    def to_dict(self) -> Dict[str, int]:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h}


@dataclass(frozen=True, slots=True)
class UIElement:
    """One interactive control reported by UI Automation."""

    id: int
    name: str
    type: str
    automation_id: str
    rect: ElementRect
    enabled: bool = True
    fallback: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "type": self.type,
            "automationId": self.automation_id,
            "rect": self.rect.to_dict(),
            "enabled": self.enabled,
            "fallback": self.fallback,
        }


@dataclass(frozen=True, slots=True)
class UIAWindow:
    """The window a probe read was scoped to."""

    handle: int
    title: str
    process: str
    pid: int
    rect: Optional[ElementRect] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "hwnd": self.handle,
            "title": self.title,
            "process": self.process,
            "pid": self.pid,
            "rect": self.rect.to_dict() if self.rect else None,
        }


@dataclass(frozen=True, slots=True)
class WindowProbe:
    """The result of listing one window's controls."""

    window: Optional[UIAWindow]
    elements: List[UIElement]
    truncated: bool = False
    visited: int = 0
    elapsed_ms: int = 0


@dataclass(frozen=True, slots=True)
class PointProbe:
    """The result of asking what sits under a screen point."""

    x: int
    y: int
    window: Optional[UIAWindow]
    element: Optional[UIElement]
    searched: int = 0
    truncated: bool = False
    elapsed_ms: int = 0


def _windows() -> bool:
    return os.name == "nt" or sys.platform.startswith("win")


def _powershell() -> Optional[str]:
    return shutil.which("powershell") or shutil.which("pwsh")


def _int_field(raw: Dict[str, Any], key: str, default: int = 0) -> int:
    try:
        return int(raw.get(key, default) or default)
    except (TypeError, ValueError):
        return default


def _rect(raw: Any) -> Optional[ElementRect]:
    if not isinstance(raw, dict):
        return None
    rect = ElementRect(
        x=_int_field(raw, "x"),
        y=_int_field(raw, "y"),
        w=_int_field(raw, "w"),
        h=_int_field(raw, "h"),
    )
    if rect.w <= 0 or rect.h <= 0:
        return None
    return rect


def _element(raw: Any, *, index: int = 0) -> Optional[UIElement]:
    if not isinstance(raw, dict):
        return None
    rect = _rect(raw.get("rect"))
    if rect is None:
        return None
    return UIElement(
        id=_int_field(raw, "id", index),
        name=str(raw.get("name", "") or ""),
        type=str(raw.get("type", "") or ""),
        automation_id=str(raw.get("automationId", "") or ""),
        rect=rect,
        enabled=bool(raw.get("enabled", True)),
        fallback=bool(raw.get("fallback", False)),
    )


def _window(raw: Any) -> Optional[UIAWindow]:
    if not isinstance(raw, dict):
        return None
    handle = _int_field(raw, "hwnd")
    if handle == 0:
        return None
    return UIAWindow(
        handle=handle,
        title=str(raw.get("title", "") or ""),
        process=str(raw.get("process", "") or ""),
        pid=_int_field(raw, "pid"),
        rect=_rect(raw.get("rect")),
    )


def _as_list(value: Any) -> Iterable[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


class UIAProbe:
    """Run the read-only UI Automation sidecar.

    One instance is cheap; each call spawns PowerShell once. ``runner`` exists
    for tests and for callers that want to supply their own execution layer.
    """

    def __init__(
        self,
        *,
        script: Path = PROBE_SCRIPT,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        runner: Any = None,
    ) -> None:
        self._script = Path(script)
        self._timeout = float(timeout)
        self._runner = runner

    # -- availability ------------------------------------------------------

    def available(self) -> bool:
        """Return whether this host can run the probe at all."""
        return _windows() and _powershell() is not None and self._script.is_file()

    def require_available(self) -> None:
        """Raise a message a CLI user can act on, not a traceback."""
        if not _windows():
            raise UIProbeUnavailable(
                "UI Automation is a Windows feature; this host is "
                f"{sys.platform}. The probe is unavailable here."
            )
        if _powershell() is None:
            raise UIProbeUnavailable(
                "The UI Automation probe needs PowerShell on PATH "
                "(powershell or pwsh)."
            )
        if not self._script.is_file():
            raise UIProbeUnavailable(
                f"The UI Automation probe script is missing: {self._script}"
            )

    # -- execution ---------------------------------------------------------

    def _argv(self, action: str, options: Dict[str, Any]) -> List[str]:
        executable = _powershell()
        if executable is None:  # pragma: no cover - guarded by require_available
            raise UIProbeUnavailable("PowerShell was not found on PATH.")
        argv = [
            executable,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(self._script),
            "-Action",
            action,
        ]
        for key, value in options.items():
            if value is None:
                continue
            if not isinstance(value, int) or isinstance(value, bool):
                raise UIProbeError(
                    f"Probe argument {key} must be an integer, "
                    f"not {type(value).__name__}."
                )
            argv.extend([f"-{key}", str(value)])
        return argv

    def _run(self, action: str, **options: Any) -> Dict[str, Any]:
        """Run one probe action and return its parsed JSON object."""
        self.require_available()
        argv = self._argv(action, options)
        if self._runner is not None:
            raw = self._runner(argv)
        else:
            try:
                completed = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self._timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise UIProbeError(
                    f"The UI Automation probe timed out after {self._timeout:g}s."
                ) from exc
            except OSError as exc:
                raise UIProbeError(f"Could not start PowerShell: {exc}") from exc
            raw = completed.stdout
            if not (raw or "").strip():
                detail = (completed.stderr or "").strip()
                raise UIProbeError(
                    "The UI Automation probe returned nothing."
                    + (f" {detail}" if detail else "")
                )
        return self._decode(raw)

    @staticmethod
    def _decode(raw: str) -> Dict[str, Any]:
        text = str(raw or "").lstrip("\ufeff").strip()
        if not text:
            raise UIProbeError("The UI Automation probe returned no output.")
        # The script writes exactly one object; tolerate a stray banner line.
        lines = [line for line in text.splitlines() if line.strip()]
        for candidate in (text, lines[-1] if lines else ""):
            try:
                parsed = json.loads(candidate)
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(parsed, dict):
                if not parsed.get("ok", False):
                    raise UIProbeError(
                        str(parsed.get("error") or "The probe refused the request.")
                    )
                return parsed
        raise UIProbeError("The UI Automation probe returned malformed JSON.")

    # -- actions -----------------------------------------------------------

    def foreground(self) -> Optional[UIAWindow]:
        """Return the window the user is currently working in."""
        return _window(self._run("fg").get("window"))

    def elements(
        self,
        handle: int = 0,
        *,
        max_elements: int = MAX_ELEMENTS,
        max_depth: int = MAX_DEPTH,
        budget_ms: int = DEFAULT_BUDGET_MS,
    ) -> WindowProbe:
        """List the interactive controls of one window (0 = foreground)."""
        if handle < 0:
            raise UIProbeError("A window handle must be zero or positive.")
        limit = max(MIN_ELEMENTS, min(int(max_elements), HARD_ELEMENT_CAP))
        payload = self._run(
            "list",
            Handle=int(handle),
            Max=limit,
            MaxDepth=max(1, min(int(max_depth), 32)),
            BudgetMs=max(50, int(budget_ms)),
        )
        elements = [
            element
            for element in (
                _element(raw, index=index + 1)
                for index, raw in enumerate(_as_list(payload.get("elements")))
            )
            if element is not None
        ]
        return WindowProbe(
            window=_window(payload.get("window")),
            elements=elements,
            truncated=bool(payload.get("truncated", False)),
            visited=_int_field(payload, "visited"),
            elapsed_ms=_int_field(payload, "ms"),
        )

    def element_at(
        self,
        x: int,
        y: int,
        *,
        ignore_pid: int = 0,
    ) -> PointProbe:
        """Return the smallest interactive control containing a screen point."""
        try:
            px, py = int(x), int(y)
        except (TypeError, ValueError) as exc:
            raise UIProbeError("A screen point needs integer x and y.") from exc
        if px < 0 or py < 0:
            raise UIProbeError("A screen point needs non-negative x and y.")
        payload = self._run("at", X=px, Y=py, IgnorePid=int(ignore_pid or 0))
        return PointProbe(
            x=px,
            y=py,
            window=_window(payload.get("window")),
            element=_element(payload.get("element")),
            searched=_int_field(payload, "searched"),
            truncated=bool(payload.get("truncated", False)),
            elapsed_ms=_int_field(payload, "ms"),
        )


def probe_summary(result: WindowProbe) -> Dict[str, Any]:
    """Return the JSON shape the tool and CLI share."""
    return {
        "window": result.window.to_dict() if result.window else None,
        "elements": [element.to_dict() for element in result.elements],
        "count": len(result.elements),
        "truncated": result.truncated,
        "visited": result.visited,
        "ms": result.elapsed_ms,
    }


def point_summary(result: PointProbe) -> Dict[str, Any]:
    """Return the JSON shape a point lookup reports."""
    return {
        "x": result.x,
        "y": result.y,
        "window": result.window.to_dict() if result.window else None,
        "element": result.element.to_dict() if result.element else None,
        "searched": result.searched,
        "truncated": result.truncated,
        "ms": result.elapsed_ms,
    }


__all__ = [
    "DEFAULT_BUDGET_MS",
    "DEFAULT_TIMEOUT_SECONDS",
    "ElementRect",
    "HARD_ELEMENT_CAP",
    "MAX_DEPTH",
    "MAX_ELEMENTS",
    "PointProbe",
    "PROBE_SCRIPT",
    "UIAProbe",
    "UIAWindow",
    "UIElement",
    "UIProbeError",
    "UIProbeUnavailable",
    "WindowProbe",
    "point_summary",
    "probe_summary",
]
