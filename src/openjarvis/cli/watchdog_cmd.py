"""``nico watchdog`` — keep the server daemon answering, at logon too."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import click

from openjarvis.cli.daemon_cmd import _bound_address, _server_url
from openjarvis.nico.recovery import (
    DAEMON_ENV,
    DEFAULT_BUDGET_WINDOW,
    DEFAULT_INTERVAL,
    DEFAULT_JOURNAL,
    DEFAULT_MAX_RESTARTS,
    RecoverySupervisor,
    clear_watchdog_pid,
    recent_restarts,
    record_watchdog_pid,
    start_watchdog,
    stop_watchdog,
    watchdog_state,
)


def _supervision_options(command: Any) -> Any:
    """Options shared by the foreground watcher and the detached daemon."""
    command = click.option(
        "--url",
        default="",
        help="Server base URL; defaults to the running/configured one.",
    )(command)
    command = click.option(
        "--interval", type=float, default=DEFAULT_INTERVAL, show_default=True
    )(command)
    command = click.option(
        "--max-restarts", type=int, default=DEFAULT_MAX_RESTARTS, show_default=True
    )(command)
    command = click.option(
        "--budget-window",
        type=float,
        default=DEFAULT_BUDGET_WINDOW,
        show_default=True,
        help="Seconds a spent restart stays spent across watchdog restarts.",
    )(command)
    return command


def _target(url: str) -> str:
    """Resolve the watched URL, defaulting to the running/configured address."""
    return url or _server_url(*_bound_address())


def _supervisor(
    url: str, max_restarts: int, budget_window: float
) -> RecoverySupervisor:
    try:
        return RecoverySupervisor(
            _target(url), max_restarts=max_restarts, budget_window=budget_window
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc


def _window_text(seconds: float) -> str:
    if seconds <= 0:
        return "off"
    if seconds >= 3600 and seconds % 3600 == 0:
        return f"{seconds / 3600:g}h"
    if seconds >= 60:
        return f"{seconds / 60:g}m"
    return f"{seconds:g}s"


@click.group("watchdog", invoke_without_command=True)
@_supervision_options
@click.option("--once", is_flag=True, help="Probe once and exit.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def watchdog(
    ctx: click.Context,
    url: str,
    interval: float,
    max_restarts: int,
    budget_window: float,
    once: bool,
    as_json: bool,
) -> None:
    """Watch the server and restart it after a crash.

    Run it in the foreground (plain ``nico watchdog``), or detached with
    ``nico watchdog start``. The installer's service task runs the detached
    form at logon, so recovery survives a reboot.

    Restarts go through ``nico start`` on the watched host and port, so all
    normal launch checks still apply. The restart budget is journal-backed, so
    relaunching the watchdog does not reset it. Stop it with
    ``nico watchdog stop``; it never stops the server itself.
    """
    if ctx.invoked_subcommand is not None:
        return
    supervisor = _supervisor(url, max_restarts, budget_window)
    # `watchdog start` cannot know which PID will really run this loop, so the
    # detached child registers itself before watching anything.
    detached = os.environ.pop(DAEMON_ENV, "") == "1"
    if detached:
        record_watchdog_pid(os.getpid())
    try:
        if once:
            report = supervisor.check_once()
            if as_json:
                click.echo(json.dumps(report.to_dict(), indent=2))
            else:
                state = "healthy" if report.healthy else "down"
                click.echo(f"{supervisor.url}: {state}")
                if report.detail:
                    click.echo(report.detail)
            raise SystemExit(0 if report.healthy else 1)

        click.echo(
            f"Watching {supervisor.url} every {interval:g}s "
            f"(max {max_restarts} restarts, journal at {supervisor.journal})"
        )
        try:
            reports = supervisor.run(interval=interval)
        except KeyboardInterrupt:
            click.echo("Watchdog stopped.")
            return
        restarts = sum(1 for report in reports if report.restarted)
        click.echo(
            f"Watchdog finished after {len(reports)} checks and {restarts} restarts."
        )
    finally:
        if detached:
            clear_watchdog_pid(os.getpid())


@watchdog.command("start")
@_supervision_options
def watchdog_start(
    url: str, interval: float, max_restarts: int, budget_window: float
) -> None:
    """Start the watchdog as a detached background process."""
    target = _target(url)
    try:
        pid = start_watchdog(
            target,
            interval=interval,
            max_restarts=max_restarts,
            budget_window=budget_window,
        )
    except (RuntimeError, ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Watchdog started (PID {pid}) for {target}")
    click.echo(f"  Journal: {DEFAULT_JOURNAL}")


@watchdog.command("stop")
def watchdog_stop() -> None:
    """Stop the detached watchdog; the server keeps running."""
    pid = stop_watchdog()
    if pid is None:
        click.echo("No watchdog is running.")
        raise SystemExit(1)
    click.echo(f"Watchdog stopped (PID {pid}). The server was left running.")


@watchdog.command("status")
@click.option("--json", "as_json", is_flag=True)
def watchdog_status(as_json: bool) -> None:
    """Show whether the detached watchdog is running."""
    state = watchdog_state()
    if state is None:
        if as_json:
            click.echo(json.dumps({"running": False}, indent=2))
        else:
            click.echo("Watchdog is not running.")
        return

    window = float(state.get("budget_window", DEFAULT_BUDGET_WINDOW) or 0.0)
    maximum = int(state.get("max_restarts", DEFAULT_MAX_RESTARTS) or 0)
    journal = Path(str(state.get("journal") or DEFAULT_JOURNAL))
    spent = recent_restarts(journal, window_seconds=window)
    if as_json:
        click.echo(
            json.dumps(
                {
                    "running": True,
                    "pid": state["pid"],
                    "url": state.get("url", ""),
                    "interval": state.get("interval"),
                    "max_restarts": maximum,
                    "budget_window": window,
                    "restarts_in_window": spent,
                    "journal": str(journal),
                },
                indent=2,
            )
        )
        return

    click.echo(f"Watchdog is running (PID {state['pid']})")
    click.echo(f"  URL:     {state.get('url', '')}")
    click.echo(
        f"  Every:   {float(state.get('interval') or 0):g}s "
        f"(max {maximum} restarts, budget window {_window_text(window)})"
    )
    if window > 0:
        window_text = _window_text(window)
        click.echo(f"  Spent:   {spent} of {maximum} restarts in {window_text}")
    else:
        click.echo("  Spent:   budget history disabled")
    click.echo(f"  Journal: {journal}")


__all__ = ["watchdog"]
