"""``nico watchdog`` — restart the server daemon when it stops answering."""

from __future__ import annotations

import json

import click

from openjarvis.cli.daemon_cmd import _bound_address, _server_url
from openjarvis.nico.recovery import (
    DEFAULT_INTERVAL,
    DEFAULT_MAX_RESTARTS,
    RecoverySupervisor,
)


@click.command("watchdog")
@click.option(
    "--url", default="", help="Server base URL; defaults to the running/configured one."
)
@click.option("--interval", type=float, default=DEFAULT_INTERVAL, show_default=True)
@click.option(
    "--max-restarts", type=int, default=DEFAULT_MAX_RESTARTS, show_default=True
)
@click.option("--once", is_flag=True, help="Probe once and exit.")
@click.option("--json", "as_json", is_flag=True)
def watchdog(
    url: str,
    interval: float,
    max_restarts: int,
    once: bool,
    as_json: bool,
) -> None:
    """Watch the server and restart it after a crash.

    Restarts go through `nico start` on the same host and port that is being
    watched, so all normal launch checks still apply. Stop the watchdog with
    Ctrl+C; it never stops the server itself.
    """
    target = url or _server_url(*_bound_address())
    try:
        supervisor = RecoverySupervisor(target, max_restarts=max_restarts)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    if once:
        report = supervisor.check_once()
        if as_json:
            click.echo(json.dumps(report.to_dict(), indent=2))
        else:
            state = "healthy" if report.healthy else "down"
            click.echo(f"{target}: {state}")
            if report.detail:
                click.echo(report.detail)
        raise SystemExit(0 if report.healthy else 1)

    click.echo(
        f"Watching {target} every {interval:g}s "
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


__all__ = ["watchdog"]
