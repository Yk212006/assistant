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
            "Approve with: nico permissions approve " f"{decision.approval_id}",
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


def _desktop_config() -> Any:
    from openjarvis.core.config import load_config
    from openjarvis.nico.profile import NicoConfigurationError

    try:
        return load_config()
    except NicoConfigurationError as exc:
        raise click.ClickException(str(exc)) from exc


__all__ = ["desktop"]
