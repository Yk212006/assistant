"""``nico watchdog`` — restart the server daemon when it stops answering."""

from __future__ import annotations

import json
from typing import Any

import click


def _config() -> Any:
    from openjarvis.core.config import load_config

    return load_config()


def _server_url(config: Any) -> str:
    server = getattr(config, "server", None)
    host = str(getattr(server, "host", "127.0.0.1") or "127.0.0.1")
    port = int(getattr(server, "port", 8000) or 8000)
    if host in {"0.0.0.0", "::"}:
        host = "127.0.0.1"
    return f"http://{host}:{port}"


@click.command("watchdog")
@click.option(
    "--url", default="", help="Server base URL; defaults to server.host/port."
)
@click.option("--interval", type=float, default=15.0, show_default=True)
@click.option("--max-restarts", type=int, default=10, show_default=True)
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

    Uses `nico start` for the restart, so all normal launch checks still apply.
    Stop the watchdog with Ctrl+C; it never stops the server itself.
    """
    from openjarvis.nico.recovery import RecoverySupervisor

    config = _config()
    target = url or _server_url(config)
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
        f"(max {max_restarts} restarts, journal at {supervisor._journal})"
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
