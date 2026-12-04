"""``nico autonomy`` — inspect and run scheduled work under NICO's tiers."""

from __future__ import annotations

import json
import time
from typing import Any, Optional

import click


def _config() -> Any:
    from openjarvis.core.config import load_config
    from openjarvis.nico.profile import NicoConfigurationError

    try:
        return load_config()
    except NicoConfigurationError as exc:
        raise click.ClickException(str(exc)) from exc


def _scheduler(
    config: Any,
    *,
    system: Any = None,
    poll_interval: Optional[int] = None,
) -> Any:
    from openjarvis.nico.scheduler import nico_scheduler

    return nico_scheduler(config, system=system, poll_interval=poll_interval)


def _system(config: Any) -> Any:
    from openjarvis.system import SystemBuilder

    try:
        return SystemBuilder(config).build()
    except Exception as exc:  # noqa: BLE001 - report the startup failure plainly
        raise click.ClickException(
            f"NICO could not start its local inference engine: {exc}"
        ) from exc


@click.group("autonomy")
def autonomy() -> None:
    """Inspect and run NICO's scheduled autonomy."""


@autonomy.command("add")
@click.argument("prompt")
@click.option(
    "--type",
    "schedule_type",
    required=True,
    type=click.Choice(["cron", "interval", "once"]),
    help="Schedule type.",
)
@click.option(
    "--value",
    "schedule_value",
    required=True,
    help="Cron expression, interval seconds, or ISO datetime.",
)
@click.option("--agent", default="simple", show_default=True)
@click.option("--tools", default="", help="Comma-separated tool names.")
@click.option(
    "--notify/--no-notify",
    default=True,
    show_default=True,
    help="Record a notification for each run.",
)
def autonomy_add(
    prompt: str,
    schedule_type: str,
    schedule_value: str,
    agent: str,
    tools: str,
    notify: bool,
) -> None:
    """Schedule a task inside the autonomy tier."""
    from openjarvis.nico.autonomy import NicoAutonomyError
    from openjarvis.nico.scheduler import NicoSchedulerError

    config = _config()
    scheduler = _scheduler(config)
    try:
        task = scheduler.create_task(
            prompt,
            schedule_type,
            schedule_value,
            agent=agent,
            tools=tools,
            metadata={"notify": notify},
        )
    except (NicoAutonomyError, NicoSchedulerError) as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        if getattr(scheduler, "_owns_store", False):
            scheduler.store.close()
    click.echo(f"Scheduled {task.id} ({task.schedule_type} {task.schedule_value}).")
    click.echo(f"  next run: {task.next_run or 'N/A'}")
    click.echo(f"  tools: {task.tools or 'agent default'}")


@autonomy.command("status")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def autonomy_status(as_json: bool) -> None:
    """Show the autonomy tier, quiet hours and blocked work."""
    from openjarvis.nico.autonomy import NicoAutonomyError

    config = _config()
    scheduler = _scheduler(config)
    try:
        report = scheduler.status()
    except NicoAutonomyError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        if getattr(scheduler, "_owns_store", False):
            scheduler.store.close()

    if as_json:
        click.echo(json.dumps(report, indent=2))
        return
    gateway = "installed" if report["gateway_installed"] else "MISSING"
    click.echo(
        f"Autonomy tier: {report['tier']} "
        f"(auto-approve through {report['auto_approve_max_risk']} risk)"
    )
    click.echo(f"Permission gateway: {gateway}")
    quiet = report["quiet_hours"]
    state = "active now" if quiet["active_now"] else "not active"
    click.echo(f"Notifications: {quiet['window']}; {state}")
    tasks = report["tasks"]
    if tasks:
        summary = ", ".join(
            f"{status}: {count}" for status, count in sorted(tasks.items())
        )
        click.echo(f"Tasks: {summary}")
    else:
        click.echo("Tasks: none")
    click.echo(f"Held notifications: {report['pending_notifications']}")
    for blocked in report["blocked_tasks"]:
        click.echo(f"  paused {blocked['task_id']}: {blocked['reason']}")


@autonomy.command("tick")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would run without executing anything.",
)
@click.option(
    "--limit",
    type=click.IntRange(1, 100),
    default=25,
    show_default=True,
    help="Maximum due tasks to handle in this tick.",
)
@click.pass_context
def autonomy_tick(ctx: click.Context, dry_run: bool, limit: int) -> None:
    """Run every due task once, inside the autonomy tier."""
    from openjarvis.nico.scheduler import NicoSchedulerError

    config = _config()
    scheduler = _scheduler(config, system=None if dry_run else _system(config))
    try:
        outcomes = scheduler.tick(dry_run=dry_run, limit=limit)
    except NicoSchedulerError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        if getattr(scheduler, "_owns_store", False):
            scheduler.store.close()

    if not outcomes:
        click.echo("No tasks are due.")
        return
    for outcome in outcomes:
        mark = "ok" if outcome.success else "FAIL"
        executed = "ran" if outcome.executed else "skipped"
        click.echo(f"[{mark:>4}] {outcome.task_id} {executed} ({outcome.status})")
        if outcome.detail:
            click.echo(f"       {outcome.detail}")
    if any(not outcome.success for outcome in outcomes):
        ctx.exit(1)


@autonomy.command("inbox")
@click.option(
    "--all", "show_all", is_flag=True, help="Include delivered notifications."
)
@click.option("--limit", type=click.IntRange(1, 200), default=50, show_default=True)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def autonomy_inbox(show_all: bool, limit: int, as_json: bool) -> None:
    """List held (and optionally delivered) notifications."""
    config = _config()
    scheduler = _scheduler(config)
    try:
        rows = scheduler.store.list_deferred_notifications(
            include_delivered=show_all, limit=limit
        )
    finally:
        if getattr(scheduler, "_owns_store", False):
            scheduler.store.close()

    if as_json:
        click.echo(json.dumps(rows, indent=2, default=str))
        return
    if not rows:
        click.echo("No held notifications.")
        return
    for row in rows:
        state = "delivered" if row.get("delivered_at") else "held"
        click.echo(
            f"{row['id']}  {state:<9} after={row['deliver_after']}  {row['title']}"
        )
        if row.get("body"):
            click.echo(f"    {row['body'][:300]}")


@autonomy.command("flush")
@click.pass_context
def autonomy_flush(ctx: click.Context) -> None:
    """Deliver every held notification now, ignoring quiet hours.

    A notification that cannot be delivered stays queued and this command
    reports the failure instead of reporting success.
    """
    config = _config()
    scheduler = _scheduler(config)
    try:
        delivered = scheduler.flush()
        remaining = len(scheduler.store.list_deferred_notifications())
        # A permanently refused notification is not pending and cannot be
        # retried; counting it keeps the command from reporting a clean flush.
        failed = int(scheduler.store.notification_status_counts().get("failed", 0))
    finally:
        if getattr(scheduler, "_owns_store", False):
            scheduler.store.close()
    if delivered:
        click.echo(f"Delivered {len(delivered)} held notification(s).")
    if remaining:
        click.echo(
            f"{remaining} notification(s) could not be delivered; they are"
            " kept for retry. Run `jarvis doctor` to see why."
        )
    if failed:
        click.echo(
            f"{failed} notification(s) failed permanently and will not be"
            " retried; inspect them with `jarvis autonomy inbox --all`."
        )
    if remaining or failed:
        ctx.exit(1)
    if not delivered:
        click.echo("No held notifications.")


@autonomy.command("start")
@click.option(
    "--poll-interval",
    type=click.IntRange(5, 3600),
    default=60,
    show_default=True,
    help="Seconds between poll cycles.",
)
def autonomy_start(poll_interval: int) -> None:
    """Run the autonomous scheduler until interrupted.

    Interrupted runs are recovered on the next start rather than skipped.
    """
    from openjarvis.nico.scheduler import NicoSchedulerError

    config = _config()
    try:
        system = _system(config)
        scheduler = _scheduler(config, system=system, poll_interval=poll_interval)
        recovered = scheduler.recover()
        scheduler.start()
    except NicoSchedulerError as exc:
        raise click.ClickException(str(exc)) from exc

    if recovered:
        click.echo(f"Recovered {len(recovered)} interrupted task(s).")
    click.echo(f"Autonomy running (poll every {poll_interval}s). Press Ctrl+C to stop.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        scheduler.stop()
        if getattr(scheduler, "_owns_store", False):
            scheduler.store.close()
        click.echo("\nAutonomy stopped.")


__all__ = ["autonomy"]
