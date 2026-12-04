"""``nico power`` — UPS monitoring and simulated low-battery tests."""

from __future__ import annotations

import json
from typing import Any

import click


def _config() -> Any:
    from openjarvis.core.config import load_config

    return load_config()


@click.group("power")
def power() -> None:
    """Monitor power state and test the UPS safe-shutdown path."""


@power.command("status")
@click.option("--json", "as_json", is_flag=True)
def power_status(as_json: bool) -> None:
    """Show battery state and the action NICO would take."""
    from openjarvis.nico.power import PowerMonitor, read_status

    config = _config()
    monitor = PowerMonitor(config)
    status = read_status(config)
    decision = monitor.evaluate(status)
    payload = {
        "status": status.to_dict(),
        "monitoring": monitor.enabled,
        "dry_run": monitor.dry_run,
        "decision": decision,
    }
    if as_json:
        click.echo(json.dumps(payload, indent=2))
        return
    click.echo(f"Source:    {status.source}")
    click.echo(
        f"Power:     {'battery' if status.on_battery else 'AC'}"
        + (f" {status.percent}%" if status.percent is not None else "")
    )
    click.echo(f"Monitoring:{' on' if monitor.enabled else ' off'}")
    click.echo(f"Action:    {decision['action']} ({decision['reason']})")


@power.command("simulate")
@click.option("--percent", type=int, required=True)
@click.option("--on-battery/--on-ac", default=True)
@click.option("--seconds-left", type=int, default=None)
def power_simulate(percent: int, on_battery: bool, seconds_left: int | None) -> None:
    """Write a simulated battery state for testing."""
    from openjarvis.nico.power import NicoPowerError, simulate

    try:
        path = simulate(
            _config(),
            percent=percent,
            on_battery=on_battery,
            seconds_left=seconds_left,
        )
    except NicoPowerError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Simulated power state written to {path}")


@power.command("clear")
def power_clear() -> None:
    """Remove the simulated power state."""
    from openjarvis.nico.power import clear_simulation

    click.echo("cleared" if clear_simulation(_config()) else "no simulation")


@power.command("test")
@click.option("--json", "as_json", is_flag=True)
def power_test(as_json: bool) -> None:
    """Evaluate the current state once and report the action.

    Nothing shuts down unless a shutdown command is configured.
    """
    from openjarvis.nico.power import PowerMonitor

    report = PowerMonitor(_config()).run_once()
    if as_json:
        click.echo(json.dumps(report, indent=2))
        return
    click.echo(f"Action: {report['action']}")
    click.echo(f"Reason: {report['reason']}")
    if report.get("checkpointed"):
        click.echo(f"Checkpointed: {len(report['checkpointed'])} database(s)")


__all__ = ["power"]
