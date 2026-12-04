"""``nico briefing`` — build, schedule and deliver hourly briefings."""

from __future__ import annotations

import json
from typing import Any

import click


def _config() -> Any:
    from openjarvis.core.config import load_config

    return load_config()


@click.group("briefing")
def briefing() -> None:
    """Hourly briefings from real connected sources."""


@briefing.command("status")
@click.option("--json", "as_json", is_flag=True)
def briefing_status(as_json: bool) -> None:
    """Show the window, schedule and whether delivery is allowed now."""
    from datetime import datetime

    from openjarvis.nico import briefing as module

    config = _config()
    start, end = module.operating_window(config)
    payload = {
        "enabled": module.briefing_enabled(config),
        "window": {
            "start": f"{start // 60:02d}:{start % 60:02d}",
            "end": f"{(end % (24 * 60)) // 60:02d}:{end % 60:02d}",
        },
        "in_window": module.in_operating_window(config, datetime.now().astimezone()),
        "sources": module._sources(config),
        "cron": module.HOURLY_CRON,
    }
    if as_json:
        click.echo(json.dumps(payload, indent=2))
        return
    click.echo(f"Enabled:  {'yes' if payload['enabled'] else 'no'}")
    click.echo(f"Window:   {payload['window']['start']}–{payload['window']['end']}")
    click.echo(f"In window:{' yes' if payload['in_window'] else ' no'}")
    click.echo(f"Schedule: {payload['cron']} (hourly)")
    click.echo(f"Sources:  {', '.join(payload['sources'])}")


@briefing.command("build")
@click.option("--hours", type=float, default=1.0, show_default=True)
@click.option("--critical", is_flag=True, help="Build a critical overnight alert.")
@click.option("--json", "as_json", is_flag=True)
def briefing_build(hours: float, critical: bool, as_json: bool) -> None:
    """Collect and print one briefing without sending it."""
    from openjarvis.nico.briefing import BriefingError, build

    try:
        result = build(_config(), hours_back=hours, critical=critical)
    except BriefingError as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(json.dumps(result, indent=2))
        return
    click.echo(result["text"])
    if result["errors"]:
        click.echo(f"\n({len(result['errors'])} source(s) unavailable)", err=True)


@briefing.command("send")
@click.option("--hours", type=float, default=1.0)
@click.option("--critical", is_flag=True)
def briefing_send(hours: float, critical: bool) -> None:
    """Build and deliver the briefing to the allow-listed WhatsApp contact."""
    from openjarvis.nico.briefing import BriefingError, build, deliver_whatsapp

    config = _config()
    try:
        result = deliver_whatsapp(
            build(config, hours_back=hours, critical=critical), config
        )
    except BriefingError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Delivered to {result['delivery']['contact']}")


@briefing.command("schedule")
def briefing_schedule() -> None:
    """Register the hourly briefing task with the NICO scheduler."""
    from openjarvis.nico.briefing import schedule

    try:
        task = schedule(_config())
    except Exception as exc:  # noqa: BLE001 - scheduler errors are config errors
        raise click.ClickException(str(exc)) from exc
    click.echo(
        f"Scheduled briefing task {getattr(task, 'id', '')} ({task.schedule_value})"
    )


__all__ = ["briefing"]
