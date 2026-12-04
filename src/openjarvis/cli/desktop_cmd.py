"""``nico desktop`` — constrained Windows desktop inspections and actions."""

from __future__ import annotations

import json
from typing import Any

import click


def _desktop(config: Any = None):
    from openjarvis.core.config import load_config
    from openjarvis.nico.desktop import NicoDesktop

    return NicoDesktop(config if config is not None else load_config())


def _authorize(config: Any, tool_name: str, params: dict[str, Any]) -> None:
    from openjarvis.nico.desktop import authorize_desktop_action

    decision = authorize_desktop_action(config, tool_name, params)
    if decision.allowed:
        return
    click.echo(decision.describe(), err=True)
    if decision.approval_id:
        click.echo(
            f"Approve with: nico permissions approve {decision.approval_id}",
            err=True,
        )
    raise SystemExit(1)


@click.group("desktop")
def desktop() -> None:
    """Inspect and act on this Windows desktop through the permission gateway."""


@desktop.command("info")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def desktop_info(as_json: bool) -> None:
    """Show OS, CPU, disk and screen information (read-only)."""
    config = _desktop_config()
    _authorize(config, "desktop_system", {})
    info = _desktop(config).info()
    if as_json:
        click.echo(json.dumps(info, indent=2))
        return
    click.echo(f"Platform: {info['platform']} {info['release']}")
    click.echo(f"Machine:  {info['machine']} ({info['cpu_count']} CPUs)")
    click.echo(
        f"Screen:   {info['screen']['width']}x{info['screen']['height']} "
        f"across {info['screen']['monitors']} monitor(s)"
    )
    click.echo(f"Disk:     {info['disk']['free_gb']} GB free")
    state = "on" if info["screen_awareness"] else "off"
    click.echo(f"Screen awareness: {state}")


@desktop.command("windows")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def desktop_windows(as_json: bool) -> None:
    """List visible top-level windows (read-only)."""
    config = _desktop_config()
    _authorize(config, "desktop_windows", {})
    windows = _desktop(config).windows()
    if as_json:
        click.echo(json.dumps([item.to_dict() for item in windows], indent=2))
        return
    if not windows:
        click.echo("No visible windows.")
        return
    for item in windows:
        click.echo(f"{item.pid:>7}  {item.process:<24} {item.title}")


@desktop.command("screen")
@click.option(
    "--output",
    "output_path",
    default=None,
    type=click.Path(dir_okay=False),
    help="Write the PNG here instead of a temporary file.",
)
def desktop_screen(output_path: str | None) -> None:
    """Capture the primary screen (requires screen awareness)."""
    from openjarvis.nico.desktop import (
        NicoDesktopError,
        nic_desktop_active,
        screen_awareness_enabled,
    )

    config = _desktop_config()
    if nic_desktop_active(config) and not screen_awareness_enabled(config):
        raise click.ClickException(
            "Screen awareness is off. Set nico.screen_awareness = true in "
            "config.toml and retry."
        )
    _authorize(config, "desktop_screen", {"output_path": output_path})
    try:
        path = _desktop(config).capture_screen(output_path)
    except NicoDesktopError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(path)


@desktop.command("open")
@click.argument("path", type=click.Path())
def desktop_open(path: str) -> None:
    """Open a document, folder or media file with its Windows handler."""
    from openjarvis.nico.desktop import NicoDesktopError

    config = _desktop_config()
    _authorize(config, "desktop_open", {"path": path})
    try:
        target = _desktop(config).open_path(path)
    except NicoDesktopError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Opened {target}")


def _control(config: Any):
    from openjarvis.nico.desktop_control import DesktopController

    return DesktopController(config)


@desktop.command("apps")
@click.option("--json", "as_json", is_flag=True)
def desktop_apps(as_json: bool) -> None:
    """List applications NICO can launch by name (read-only)."""
    config = _desktop_config()
    _authorize(config, "desktop_apps", {})
    apps = _control(config).list_apps()
    if as_json:
        click.echo(json.dumps(apps, indent=2))
        return
    for item in apps:
        click.echo(f"{item['name']:<24} {item.get('source', '')}")


@desktop.command("launch")
@click.argument("app")
def desktop_launch(app: str) -> None:
    """Launch an application by friendly name or allowed .exe path."""
    from openjarvis.nico.desktop_control import NicoDesktopControlError

    config = _desktop_config()
    _authorize(config, "desktop_launch", {"app": app})
    try:
        result = _control(config).launch(app)
    except NicoDesktopControlError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Launched {result['app']} (pid {result['pid']})")


@desktop.command("processes")
@click.argument("filter_text", required=False, default="")
@click.option("--json", "as_json", is_flag=True)
def desktop_processes(filter_text: str, as_json: bool) -> None:
    """List running processes (read-only)."""
    from openjarvis.nico.desktop_control import NicoDesktopControlError

    config = _desktop_config()
    _authorize(config, "desktop_processes", {"filter": filter_text})
    try:
        processes = _control(config).list_processes(filter_text)
    except NicoDesktopControlError as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(json.dumps([item.to_dict() for item in processes], indent=2))
        return
    for item in processes:
        click.echo(
            f"{item.pid:>7}  {item.name:<24} {item.memory_mb:>8.1f} MB  {item.title}"
        )


@desktop.command("stop")
@click.option("--pid", type=int, default=None, help="Exact process id.")
@click.option("--name", default=None, help="Exact image name.")
@click.option("--force", is_flag=True)
def desktop_stop(pid: int | None, name: str | None, force: bool) -> None:
    """Stop one process by exact pid or name."""
    from openjarvis.nico.desktop_control import NicoDesktopControlError

    config = _desktop_config()
    _authorize(config, "desktop_process_stop", {"pid": pid, "name": name})
    try:
        result = _control(config).close_process(pid=pid, name=name, force=force)
    except NicoDesktopControlError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Stopped {result['stopped']}")


@desktop.command("window")
@click.argument(
    "action", type=click.Choice(["minimize", "maximize", "restore", "focus", "close"])
)
@click.option("--title", default=None, help="Title substring.")
@click.option("--handle", type=int, default=None, help="Window handle.")
def desktop_window(action: str, title: str | None, handle: int | None) -> None:
    """Change one visible window."""
    from openjarvis.nico.desktop_control import NicoDesktopControlError

    config = _desktop_config()
    _authorize(
        config, "desktop_window", {"action": action, "title": title, "handle": handle}
    )
    try:
        result = _control(config).window_action(action, title=title, handle=handle)
    except NicoDesktopControlError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"{result['action']}: {result['window']['title']}")


@desktop.command("keys")
@click.argument("combo")
def desktop_keys(combo: str) -> None:
    """Press a key combination, for example ctrl+s."""
    from openjarvis.nico.desktop_control import NicoDesktopControlError

    config = _desktop_config()
    _authorize(config, "desktop_keys", {"combo": combo})
    try:
        _control(config).press(combo)
    except NicoDesktopControlError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Pressed {combo}")


@desktop.command("type")
@click.argument("text")
def desktop_type(text: str) -> None:
    """Type literal text into the focused window."""
    from openjarvis.nico.desktop_control import NicoDesktopControlError

    config = _desktop_config()
    _authorize(config, "desktop_type", {"text": text})
    try:
        result = _control(config).type_text(text)
    except NicoDesktopControlError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Typed {result['chars']} characters")


@desktop.command("mouse")
@click.argument("action", type=click.Choice(["move", "click", "scroll", "drag"]))
@click.option("--x", type=int, default=None)
@click.option("--y", type=int, default=None)
@click.option("--x2", type=int, default=None)
@click.option("--y2", type=int, default=None)
@click.option(
    "--button", type=click.Choice(["left", "right", "middle"]), default="left"
)
@click.option("--double", is_flag=True)
@click.option("--clicks", type=int, default=1)
def desktop_mouse(
    action: str,
    x: int | None,
    y: int | None,
    x2: int | None,
    y2: int | None,
    button: str,
    double: bool,
    clicks: int,
) -> None:
    """Move, click, scroll or drag the mouse."""
    from openjarvis.nico.desktop_control import NicoDesktopControlError

    config = _desktop_config()
    params = {"action": action, "x": x, "y": y, "x2": x2, "y2": y2}
    _authorize(config, "desktop_mouse", params)
    control = _control(config)
    try:
        if action == "move":
            if x is None or y is None:
                raise NicoDesktopControlError("move needs --x and --y")
            result = control.mouse_move(x, y)
        elif action == "click":
            result = control.click(button=button, double=double, x=x, y=y)
        elif action == "scroll":
            result = control.scroll(clicks, x=x, y=y)
        else:
            if None in {x, y, x2, y2}:
                raise NicoDesktopControlError("drag needs --x --y --x2 --y2")
            result = control.drag(int(x), int(y), int(x2), int(y2))
    except NicoDesktopControlError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(result))


@desktop.command("clipboard")
@click.argument("action", type=click.Choice(["read", "write"]))
@click.argument("text", required=False, default="")
def desktop_clipboard(action: str, text: str) -> None:
    """Read or write the Windows clipboard."""
    from openjarvis.nico.desktop_control import NicoDesktopControlError

    config = _desktop_config()
    _authorize(config, "desktop_clipboard", {"action": action})
    control = _control(config)
    try:
        if action == "read":
            click.echo(control.clipboard_get()["text"])
            return
        result = control.clipboard_set(text)
    except NicoDesktopControlError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Wrote {result['chars']} characters to the clipboard")


@desktop.command("search")
@click.argument("query")
@click.option("--root", default=None)
@click.option("--extension", default="")
@click.option("--content", is_flag=True)
@click.option("--limit", type=int, default=50)
def desktop_search(
    query: str, root: str | None, extension: str, content: bool, limit: int
) -> None:
    """Search approved directories for files."""
    from openjarvis.nico.desktop_control import NicoDesktopControlError

    config = _desktop_config()
    _authorize(config, "desktop_file_search", {"query": query})
    try:
        results = _control(config).file_search(
            query, root=root, extension=extension, content=content, max_results=limit
        )
    except (NicoDesktopControlError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    for item in results:
        click.echo(item["path"])
    click.echo(f"{len(results)} match(es)")


@desktop.command("read")
@click.argument("path", type=click.Path())
def desktop_read(path: str) -> None:
    """Read a text file inside approved directories."""
    from openjarvis.nico.desktop_control import NicoDesktopControlError

    config = _desktop_config()
    _authorize(config, "desktop_file_read", {"path": path})
    try:
        click.echo(_control(config).read_file(path)["content"])
    except (NicoDesktopControlError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc


@desktop.command("write")
@click.argument("path", type=click.Path())
@click.option("--content", default="", help="File content.")
@click.option("--append", is_flag=True)
def desktop_write(path: str, content: str, append: bool) -> None:
    """Write or append a text file inside approved directories."""
    from openjarvis.nico.desktop_control import NicoDesktopControlError

    config = _desktop_config()
    _authorize(config, "desktop_file_manage", {"action": "write", "path": path})
    try:
        result = _control(config).write_file(
            path, content, append=append, overwrite=True
        )
    except (NicoDesktopControlError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Wrote {result['chars']} characters to {result['path']}")


@desktop.command("file")
@click.argument("action", type=click.Choice(["copy", "move", "rename", "delete"]))
@click.argument("path", type=click.Path())
@click.argument("destination", required=False, default="")
@click.option("--confirm", is_flag=True, help="Required for delete.")
def desktop_file(action: str, path: str, destination: str, confirm: bool) -> None:
    """Copy, move, rename or delete a file inside approved directories."""
    from openjarvis.nico.desktop_control import NicoDesktopControlError

    config = _desktop_config()
    _authorize(config, "desktop_file_manage", {"action": action, "path": path})
    control = _control(config)
    try:
        if action == "copy":
            result = control.copy_file(path, destination)
        elif action == "move":
            result = control.move_file(path, destination)
        elif action == "rename":
            result = control.rename_file(path, destination)
        else:
            result = control.delete_file(path, confirm=confirm)
    except (NicoDesktopControlError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(result))


@desktop.command("elements")
@click.option(
    "--at",
    "point",
    default=None,
    metavar="X,Y",
    help="Report the control under this physical screen point instead.",
)
@click.option("--title", default=None, help="Window title substring.")
@click.option("--handle", type=int, default=None, help="Window handle.")
@click.option("--limit", type=int, default=150, help="Maximum controls to report.")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def desktop_elements(
    point: str | None,
    title: str | None,
    handle: int | None,
    limit: int,
    as_json: bool,
) -> None:
    """List a window's interactive controls (read-only, UI Automation)."""
    from openjarvis.nico.uia import (
        MAX_ELEMENTS,
        UIAProbe,
        UIProbeError,
        point_summary,
        probe_summary,
    )

    config = _desktop_config()
    params: dict[str, Any] = {"title": title, "handle": handle}
    if point:
        try:
            parts = [int(part) for part in point.replace(" ", "").split(",")]
        except ValueError as exc:
            raise click.BadParameter(
                "expected X,Y in physical pixels", param_hint="'--at'"
            ) from exc
        if len(parts) != 2 or min(parts) < 0:
            raise click.BadParameter(
                "expected X,Y in physical pixels", param_hint="'--at'"
            )
        params["x"], params["y"] = parts
    _authorize(config, "desktop_elements", params)

    probe = UIAProbe()
    try:
        if point:
            result = probe.element_at(params["x"], params["y"])
            payload = point_summary(result)
            if as_json:
                click.echo(json.dumps(payload, indent=2))
                return
            _echo_window(result.window)
            if result.element is None:
                click.echo("No interactive control under that point.")
                return
            click.echo(_format_element(result.element))
            return

        resolved = int(handle) if handle else 0
        if not resolved and title:
            resolved = _window_handle(config, title)
        result = probe.elements(resolved, max_elements=limit or MAX_ELEMENTS)
        payload = probe_summary(result)
        if as_json:
            click.echo(json.dumps(payload, indent=2))
            return
        _echo_window(result.window)
        for element in result.elements:
            click.echo(_format_element(element))
        if not result.elements:
            click.echo("No interactive controls found.")
        if result.truncated:
            click.echo(f"(stopped at the {limit or MAX_ELEMENTS}-control limit)")
    except UIProbeError as exc:
        raise click.ClickException(str(exc)) from exc


def _window_handle(config: Any, title: str) -> int:
    from openjarvis.nico.desktop import NicoDesktop, NicoDesktopError

    try:
        windows = NicoDesktop(config).windows()
    except NicoDesktopError as exc:
        raise click.ClickException(str(exc)) from exc
    wanted = title.strip().lower()
    for item in windows:
        if wanted and wanted in item.title.lower():
            return item.handle
    raise click.ClickException(f'No visible window title contains "{title}".')


def _echo_window(window: Any) -> None:
    if window is None:
        return
    if window.rect is None:
        geometry = "no rect"
    else:
        geometry = (
            f"{window.rect.x},{window.rect.y} {window.rect.w}x{window.rect.h}"
        )
    click.echo(
        f'Window 0x{window.handle:X}  {window.process}  "{window.title}"  {geometry}'
    )


def _format_element(element: Any) -> str:
    rect = element.rect
    label = element.name or element.automation_id or "(unnamed)"
    disabled = "" if element.enabled else "  [disabled]"
    return (
        f"{element.id:>3}  {element.type:<12} {label[:40]:<40} "
        f"{rect.x},{rect.y} {rect.w}x{rect.h}{disabled}"
    )


def _desktop_config() -> Any:
    from openjarvis.core.config import load_config
    from openjarvis.nico.profile import NicoConfigurationError

    try:
        return load_config()
    except NicoConfigurationError as exc:
        raise click.ClickException(str(exc)) from exc


__all__ = ["desktop"]
