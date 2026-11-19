"""Desktop tools — narrow Windows operations behind the permission gateway."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.tools._stubs import BaseTool, ToolSpec


def _config(config: Any) -> Any:
    if config is not None:
        return config
    from openjarvis.core.config import load_config

    return load_config()


def _error(tool: str, exc: Exception) -> ToolResult:
    return ToolResult(tool_name=tool, content=str(exc), success=False)


@ToolRegistry.register("desktop_system")
class DesktopSystemTool(BaseTool):
    """Report read-only Windows host, disk and screen information."""

    tool_id = "desktop_system"

    def __init__(self, config: Optional[Any] = None) -> None:
        self._config = config

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="desktop_system",
            description=(
                "Report the operating system, CPU count, disk space and screen "
                "geometry of this Windows desktop. Read-only."
            ),
            parameters={"type": "object", "properties": {}},
            category="desktop",
            required_capabilities=["desktop:read"],
        )

    def execute(self, **params: Any) -> ToolResult:
        from openjarvis.nico.desktop import NicoDesktop, NicoDesktopError

        try:
            info = NicoDesktop(_config(self._config)).info()
            return ToolResult(
                tool_name="desktop_system",
                content=str(info),
                success=True,
                metadata={"info": info},
            )
        except NicoDesktopError as exc:
            return _error("desktop_system", exc)


@ToolRegistry.register("desktop_windows")
class DesktopWindowsTool(BaseTool):
    """List visible top-level windows without changing them."""

    tool_id = "desktop_windows"

    def __init__(self, config: Optional[Any] = None) -> None:
        self._config = config

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="desktop_windows",
            description=(
                "List visible top-level Windows processes with their window "
                "titles and process IDs. Read-only."
            ),
            parameters={"type": "object", "properties": {}},
            category="desktop",
            required_capabilities=["desktop:read"],
        )

    def execute(self, **params: Any) -> ToolResult:
        from openjarvis.nico.desktop import NicoDesktop, NicoDesktopError

        try:
            windows = NicoDesktop(_config(self._config)).windows()
            lines = [
                f"{item.pid}\t{item.process}\t{item.title}" for item in windows
            ]
            return ToolResult(
                tool_name="desktop_windows",
                content="\n".join(lines) if lines else "(no visible windows)",
                success=True,
                metadata={
                    "count": len(windows),
                    "windows": [item.to_dict() for item in windows],
                },
            )
        except NicoDesktopError as exc:
            return _error("desktop_windows", exc)


@ToolRegistry.register("desktop_screen")
class DesktopScreenTool(BaseTool):
    """Capture the primary screen when screen awareness is explicitly enabled."""

    tool_id = "desktop_screen"

    def __init__(self, config: Optional[Any] = None) -> None:
        self._config = config

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="desktop_screen",
            description=(
                "Capture the primary screen to a PNG and return its absolute "
                "path. Requires [nico] screen_awareness = true."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "output_path": {
                        "type": "string",
                        "description": (
                            "Optional destination PNG path. Defaults to a "
                            "temporary file."
                        ),
                    }
                },
            },
            category="desktop",
            timeout_seconds=60.0,
            required_capabilities=["screen:capture"],
        )

    def execute(self, **params: Any) -> ToolResult:
        from openjarvis.nico.desktop import NicoDesktop, NicoDesktopError

        try:
            path = NicoDesktop(_config(self._config)).capture_screen(
                params.get("output_path") or None
            )
            size = Path(path).stat().st_size if Path(path).exists() else 0
            return ToolResult(
                tool_name="desktop_screen",
                content=path,
                success=True,
                metadata={"path": path, "size_bytes": size},
            )
        except (NicoDesktopError, OSError) as exc:
            return _error("desktop_screen", exc)


@ToolRegistry.register("desktop_open")
class DesktopOpenTool(BaseTool):
    """Open a safe document or folder with its Windows handler."""

    tool_id = "desktop_open"

    def __init__(self, config: Optional[Any] = None) -> None:
        self._config = config

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="desktop_open",
            description=(
                "Open an existing document, folder or media file with its "
                "default Windows application. Refuses executables, scripts, "
                "shortcuts and sensitive files."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Path to an existing document or folder.",
                    }
                },
                "required": ["path"],
            },
            category="desktop",
            required_capabilities=["desktop:control"],
        )

    def execute(self, **params: Any) -> ToolResult:
        from openjarvis.nico.desktop import NicoDesktop, NicoDesktopError

        try:
            path = NicoDesktop(_config(self._config)).open_path(
                str(params.get("path", ""))
            )
            return ToolResult(
                tool_name="desktop_open",
                content=f"Opened {path}",
                success=True,
                metadata={"path": str(path)},
            )
        except NicoDesktopError as exc:
            return _error("desktop_open", exc)


__all__ = [
    "DesktopOpenTool",
    "DesktopScreenTool",
    "DesktopSystemTool",
    "DesktopWindowsTool",
]
