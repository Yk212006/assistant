"""Desktop tools — narrow Windows operations behind the permission gateway."""

from __future__ import annotations

import json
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
            lines = [f"{item.pid}\t{item.process}\t{item.title}" for item in windows]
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


def _controller(config: Any) -> Any:
    from openjarvis.nico.desktop_control import DesktopController

    return DesktopController(_config(config))


@ToolRegistry.register("desktop_apps")
class DesktopAppsTool(BaseTool):
    """List launchable applications by friendly name."""

    tool_id = "desktop_apps"

    def __init__(self, config: Optional[Any] = None) -> None:
        self._config = config

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description="List applications NICO can launch by name.",
            parameters={"type": "object", "properties": {}},
            category="desktop",
            required_capabilities=["desktop:read"],
        )

    def execute(self, **params: Any) -> ToolResult:
        from openjarvis.nico.desktop_control import NicoDesktopControlError

        try:
            apps = _controller(self._config).list_apps()
        except NicoDesktopControlError as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content="\n".join(item["name"] for item in apps),
            success=True,
            metadata={"count": len(apps), "apps": apps},
        )


@ToolRegistry.register("desktop_launch")
class DesktopLaunchTool(BaseTool):
    """Launch a known application."""

    tool_id = "desktop_launch"

    def __init__(self, config: Optional[Any] = None) -> None:
        self._config = config

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Launch an application by friendly name (see desktop_apps) or "
                "by an absolute .exe path inside security.allowed_dirs. Returns "
                "the new process id."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "app": {
                        "type": "string",
                        "description": "Application name or path.",
                    },
                    "args": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional launch arguments.",
                    },
                },
                "required": ["app"],
            },
            category="desktop",
            requires_confirmation=True,
            required_capabilities=["desktop:control"],
        )

    def execute(self, **params: Any) -> ToolResult:
        from openjarvis.nico.desktop_control import NicoDesktopControlError

        args = params.get("args") or []
        try:
            result = _controller(self._config).launch(
                params.get("app", ""),
                *[str(item) for item in args],
            )
        except NicoDesktopControlError as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=f"Launched {result['app']} (pid {result['pid']})",
            success=True,
            metadata=result,
        )


@ToolRegistry.register("desktop_processes")
class DesktopProcessesTool(BaseTool):
    """List running processes."""

    tool_id = "desktop_processes"

    def __init__(self, config: Optional[Any] = None) -> None:
        self._config = config

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description="List running processes with pid, memory and window title.",
            parameters={
                "type": "object",
                "properties": {
                    "filter": {"type": "string", "description": "Name/title filter."}
                },
            },
            category="desktop",
            required_capabilities=["desktop:read"],
        )

    def execute(self, **params: Any) -> ToolResult:
        from openjarvis.nico.desktop_control import NicoDesktopControlError

        try:
            processes = _controller(self._config).list_processes(
                str(params.get("filter", ""))
            )
        except NicoDesktopControlError as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content="\n".join(
                f"{item.pid}\t{item.name}\t{item.memory_mb} MB" for item in processes
            )
            or "(no processes)",
            success=True,
            metadata={
                "count": len(processes),
                "processes": [item.to_dict() for item in processes],
            },
        )


@ToolRegistry.register("desktop_process_stop")
class DesktopProcessStopTool(BaseTool):
    """Stop one process by exact pid or name."""

    tool_id = "desktop_process_stop"

    def __init__(self, config: Optional[Any] = None) -> None:
        self._config = config

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Stop one running process by exact pid or exact image name. "
                "Protected system processes are refused."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "pid": {"type": "integer", "description": "Exact process id."},
                    "name": {"type": "string", "description": "Exact image name."},
                    "force": {"type": "boolean", "default": False},
                },
                "required": [],
            },
            category="desktop",
            requires_confirmation=True,
            required_capabilities=["desktop:control"],
        )

    def execute(self, **params: Any) -> ToolResult:
        from openjarvis.nico.desktop_control import NicoDesktopControlError

        pid = params.get("pid")
        try:
            result = _controller(self._config).close_process(
                pid=int(pid) if pid is not None else None,
                name=str(params.get("name", "")) or None,
                force=bool(params.get("force", False)),
            )
        except (NicoDesktopControlError, ValueError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=f"Stopped {result['stopped']}",
            success=True,
            metadata=result,
        )


@ToolRegistry.register("desktop_window")
class DesktopWindowTool(BaseTool):
    """Minimise, maximise, restore, focus or close one window."""

    tool_id = "desktop_window"

    def __init__(self, config: Optional[Any] = None) -> None:
        self._config = config

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Change one visible window: minimize, maximize, restore, focus "
                "or close (close asks the app to exit and may prompt to save)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["minimize", "maximize", "restore", "focus", "close"],
                    },
                    "title": {"type": "string", "description": "Title substring."},
                    "handle": {"type": "integer", "description": "Window handle."},
                },
                "required": ["action"],
            },
            category="desktop",
            requires_confirmation=True,
            required_capabilities=["desktop:control"],
        )

    def execute(self, **params: Any) -> ToolResult:
        from openjarvis.nico.desktop_control import NicoDesktopControlError

        handle = params.get("handle")
        try:
            result = _controller(self._config).window_action(
                str(params.get("action", "")),
                title=str(params.get("title", "")) or None,
                handle=int(handle) if handle else None,
            )
        except (NicoDesktopControlError, ValueError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=f"{result['action']}: {result['window']['title']}",
            success=True,
            metadata=result,
        )


@ToolRegistry.register("desktop_keys")
class DesktopKeysTool(BaseTool):
    """Press a key combination."""

    tool_id = "desktop_keys"

    def __init__(self, config: Optional[Any] = None) -> None:
        self._config = config

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description="Press a key combination such as 'ctrl+s' or 'alt+tab'.",
            parameters={
                "type": "object",
                "properties": {
                    "combo": {"type": "string", "description": "e.g. ctrl+alt+n"}
                },
                "required": ["combo"],
            },
            category="desktop",
            requires_confirmation=True,
            required_capabilities=["desktop:input"],
        )

    def execute(self, **params: Any) -> ToolResult:
        from openjarvis.nico.desktop_control import NicoDesktopControlError

        try:
            result = _controller(self._config).press(params.get("combo", ""))
        except NicoDesktopControlError as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=f"Pressed {result['hotkey']}",
            success=True,
            metadata=result,
        )


@ToolRegistry.register("desktop_type")
class DesktopTypeTool(BaseTool):
    """Type literal text into the focused window."""

    tool_id = "desktop_type"

    def __init__(self, config: Optional[Any] = None) -> None:
        self._config = config

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description="Type literal text into the focused window.",
            parameters={
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Text to type."}
                },
                "required": ["text"],
            },
            category="desktop",
            requires_confirmation=True,
            required_capabilities=["desktop:input"],
        )

    def execute(self, **params: Any) -> ToolResult:
        from openjarvis.nico.desktop_control import NicoDesktopControlError

        try:
            result = _controller(self._config).type_text(params.get("text", ""))
        except NicoDesktopControlError as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=f"Typed {result['chars']} characters",
            success=True,
            metadata=result,
        )


@ToolRegistry.register("desktop_mouse")
class DesktopMouseTool(BaseTool):
    """Move, click, scroll or drag the mouse."""

    tool_id = "desktop_mouse"

    def __init__(self, config: Optional[Any] = None) -> None:
        self._config = config

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Control the mouse: action=move|click|scroll|drag. Coordinates "
                "are physical screen pixels; omit them to use the current "
                "pointer position."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["move", "click", "scroll", "drag"],
                    },
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                    "x2": {"type": "integer"},
                    "y2": {"type": "integer"},
                    "button": {"type": "string", "enum": ["left", "right", "middle"]},
                    "double": {"type": "boolean"},
                    "clicks": {"type": "integer"},
                },
                "required": ["action"],
            },
            category="desktop",
            requires_confirmation=True,
            required_capabilities=["desktop:input"],
        )

    def execute(self, **params: Any) -> ToolResult:
        from openjarvis.nico.desktop_control import NicoDesktopControlError

        control = _controller(self._config)
        action = str(params.get("action", "")).lower()
        x = params.get("x")
        y = params.get("y")
        try:
            if action == "move":
                if x is None or y is None:
                    raise NicoDesktopControlError("move needs x and y")
                result = control.mouse_move(int(x), int(y))
            elif action == "click":
                result = control.click(
                    button=str(params.get("button", "left") or "left"),
                    double=bool(params.get("double", False)),
                    x=int(x) if x is not None else None,
                    y=int(y) if y is not None else None,
                )
            elif action == "scroll":
                result = control.scroll(
                    int(params.get("clicks", 1) or 1),
                    x=int(x) if x is not None else None,
                    y=int(y) if y is not None else None,
                )
            elif action == "drag":
                result = control.drag(
                    int(x if x is not None else 0),
                    int(y if y is not None else 0),
                    int(params.get("x2", 0) or 0),
                    int(params.get("y2", 0) or 0),
                )
            else:
                raise NicoDesktopControlError(
                    "action must be move, click, scroll or drag"
                )
        except (NicoDesktopControlError, ValueError, TypeError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=str(result),
            success=True,
            metadata=result,
        )


@ToolRegistry.register("desktop_clipboard")
class DesktopClipboardTool(BaseTool):
    """Read or write the Windows clipboard."""

    tool_id = "desktop_clipboard"

    def __init__(self, config: Optional[Any] = None) -> None:
        self._config = config

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Read the clipboard (action=read) or replace it (action=write "
                "with text). Credentials are never written to the clipboard."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["read", "write"]},
                    "text": {"type": "string"},
                },
                "required": ["action"],
            },
            category="desktop",
            requires_confirmation=True,
            required_capabilities=["desktop:input"],
        )

    def execute(self, **params: Any) -> ToolResult:
        from openjarvis.nico.desktop_control import NicoDesktopControlError

        control = _controller(self._config)
        action = str(params.get("action", "read")).lower()
        try:
            if action == "read":
                result = control.clipboard_get()
                content = result["text"]
            elif action == "write":
                result = control.clipboard_set(params.get("text", ""))
                content = f"Wrote {result['chars']} characters to the clipboard"
            else:
                raise NicoDesktopControlError("action must be read or write")
        except NicoDesktopControlError as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id, content=content, success=True, metadata=result
        )


@ToolRegistry.register("desktop_file_search")
class DesktopFileSearchTool(BaseTool):
    """Search approved directories for files."""

    tool_id = "desktop_file_search"

    def __init__(self, config: Optional[Any] = None) -> None:
        self._config = config

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Search files by name, extension or content inside "
                "security.allowed_dirs. Sensitive files are skipped."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "root": {
                        "type": "string",
                        "description": "Directory inside allowed_dirs.",
                    },
                    "extension": {"type": "string", "description": "e.g. .pdf"},
                    "content": {"type": "boolean", "default": False},
                    "max_results": {"type": "integer", "default": 50},
                },
                "required": ["query"],
            },
            category="files",
            required_capabilities=["filesystem:read"],
        )

    def execute(self, **params: Any) -> ToolResult:
        from openjarvis.nico.desktop_control import NicoDesktopControlError

        try:
            results = _controller(self._config).file_search(
                str(params.get("query", "")),
                root=str(params.get("root", "")) or None,
                extension=str(params.get("extension", "")),
                content=bool(params.get("content", False)),
                max_results=int(params.get("max_results", 50) or 50),
            )
        except (NicoDesktopControlError, OSError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content="\n".join(item["path"] for item in results) or "(no matches)",
            success=True,
            metadata={"count": len(results), "results": results},
        )


@ToolRegistry.register("desktop_file_read")
class DesktopFileReadTool(BaseTool):
    """Read a text file inside approved directories."""

    tool_id = "desktop_file_read"

    def __init__(self, config: Optional[Any] = None) -> None:
        self._config = config

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Read a UTF-8 text file inside security.allowed_dirs (up to 1 MB)."
            ),
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
            category="files",
            required_capabilities=["filesystem:read"],
        )

    def execute(self, **params: Any) -> ToolResult:
        from openjarvis.nico.desktop_control import NicoDesktopControlError

        try:
            result = _controller(self._config).read_file(str(params.get("path", "")))
        except (NicoDesktopControlError, OSError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=result["content"],
            success=True,
            metadata={key: value for key, value in result.items() if key != "content"},
        )


@ToolRegistry.register("desktop_file_manage")
class DesktopFileManageTool(BaseTool):
    """Create, append, copy, move, rename or delete approved files."""

    tool_id = "desktop_file_manage"

    def __init__(self, config: Optional[Any] = None) -> None:
        self._config = config

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Manage files inside security.allowed_dirs: write, append, "
                "copy, move, rename or delete. Delete needs nico."
                "desktop_file_delete_enabled and confirm=true."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["write", "append", "copy", "move", "rename", "delete"],
                    },
                    "path": {"type": "string"},
                    "destination": {"type": "string"},
                    "content": {"type": "string"},
                    "confirm": {"type": "boolean", "default": False},
                },
                "required": ["action", "path"],
            },
            category="files",
            requires_confirmation=True,
            required_capabilities=["filesystem:write"],
        )

    def execute(self, **params: Any) -> ToolResult:
        from openjarvis.nico.desktop_control import NicoDesktopControlError

        control = _controller(self._config)
        action = str(params.get("action", "")).lower()
        path = str(params.get("path", ""))
        destination = str(params.get("destination", ""))
        try:
            if action == "write":
                result = control.write_file(
                    path, params.get("content", ""), overwrite=True
                )
            elif action == "append":
                result = control.write_file(
                    path, params.get("content", ""), append=True
                )
            elif action == "copy":
                result = control.copy_file(path, destination)
            elif action == "move":
                result = control.move_file(path, destination)
            elif action == "rename":
                result = control.rename_file(path, destination)
            elif action == "delete":
                result = control.delete_file(
                    path, confirm=bool(params.get("confirm", False))
                )
            else:
                raise NicoDesktopControlError(f"Unknown file action: {action}")
        except (NicoDesktopControlError, OSError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=str(result),
            success=True,
            metadata=result,
        )


@ToolRegistry.register("desktop_elements")
class DesktopElementsTool(BaseTool):
    """List a window's interactive controls through UI Automation (read-only)."""

    tool_id = "desktop_elements"

    def __init__(self, config: Optional[Any] = None) -> None:
        self._config = config

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "List the interactive controls of one Windows window with their "
                "physical screen rectangles, using UI Automation. Read-only: it "
                "never clicks, types or focuses anything. Pass x and y instead to "
                "ask which control sits under a screen point."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "window": {
                        "type": "string",
                        "description": (
                            "Window title substring. Defaults to the foreground "
                            "window."
                        ),
                    },
                    "handle": {
                        "type": "integer",
                        "description": "Window handle, as reported by desktop_windows.",
                    },
                    "x": {
                        "type": "integer",
                        "description": "Physical screen x for a point lookup.",
                    },
                    "y": {
                        "type": "integer",
                        "description": "Physical screen y for a point lookup.",
                    },
                    "max_elements": {
                        "type": "integer",
                        "default": 150,
                        "description": "Upper bound on reported controls (1-400).",
                    },
                },
            },
            category="desktop",
            timeout_seconds=30.0,
            required_capabilities=["desktop:read"],
        )

    def _resolve_handle(self, title: str) -> int:
        from openjarvis.nico.desktop import NicoDesktop, NicoDesktopError

        try:
            windows = NicoDesktop(_config(self._config)).windows()
        except NicoDesktopError as exc:
            raise NicoDesktopError(str(exc)) from exc
        wanted = title.strip().lower()
        for item in windows:
            if wanted and wanted in item.title.lower():
                return item.handle
        raise NicoDesktopError(f'No visible window title contains "{title}".')

    def execute(self, **params: Any) -> ToolResult:
        from openjarvis.nico.desktop import NicoDesktopError
        from openjarvis.nico.uia import (
            MAX_ELEMENTS,
            UIAProbe,
            UIProbeError,
            point_summary,
            probe_summary,
        )

        probe = UIAProbe()
        try:
            x, y = params.get("x"), params.get("y")
            if x is not None and y is not None:
                payload = point_summary(probe.element_at(int(x), int(y)))
                found = payload["element"]
                content = json.dumps(payload, sort_keys=True)
                if found is None:
                    content = "No interactive control under that point.\n" + content
                return ToolResult(
                    tool_name=self.tool_id,
                    content=content,
                    success=True,
                    metadata=payload,
                )

            handle = int(params.get("handle") or 0)
            window = params.get("window")
            if not handle and window:
                handle = self._resolve_handle(str(window))
            limit = int(params.get("max_elements") or MAX_ELEMENTS)
            result = probe.elements(handle, max_elements=limit)
        except (UIProbeError, NicoDesktopError, ValueError, TypeError) as exc:
            return _error(self.tool_id, exc)

        payload = probe_summary(result)
        content = json.dumps(payload, sort_keys=True)
        if not result.elements:
            content = "No interactive controls found.\n" + content
        return ToolResult(
            tool_name=self.tool_id,
            content=content,
            success=True,
            metadata=payload,
        )


__all__ = [
    "DesktopAppsTool",
    "DesktopClipboardTool",
    "DesktopElementsTool",
    "DesktopFileManageTool",
    "DesktopFileReadTool",
    "DesktopFileSearchTool",
    "DesktopKeysTool",
    "DesktopLaunchTool",
    "DesktopMouseTool",
    "DesktopOpenTool",
    "DesktopProcessStopTool",
    "DesktopProcessesTool",
    "DesktopScreenTool",
    "DesktopSystemTool",
    "DesktopTypeTool",
    "DesktopWindowTool",
    "DesktopWindowsTool",
]
