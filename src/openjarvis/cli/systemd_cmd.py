"""``jarvis systemd`` — install, inspect and remove NICO's systemd units.

``install`` creates the service user, the state directory and the environment
file, copies the units and enables them; nothing is started unless ``--start``
is given. ``uninstall`` removes the unit files and keeps the user, the
environment file and all NICO data. Both refuse to change anything without
``--yes`` and print the exact steps with ``--dry-run``.
"""

from __future__ import annotations

import json
from typing import Any, List

import click


def _services() -> Any:
    from openjarvis.nico.systemd_services import SystemdServices

    return SystemdServices()


def _error(exc: Exception) -> click.ClickException:
    return click.ClickException(str(exc))


def _print_actions(actions: List[dict]) -> bool:
    """Print one action per line; return whether anything failed."""
    failed = False
    for action in actions:
        detail = f": {action['detail']}" if action.get("detail") else ""
        click.echo(f"[{action['status']:>9}] {action['key']}{detail}")
        if action.get("command"):
            click.echo(
                "            " + " ".join(str(part) for part in action["command"])
            )
        failed = failed or action["status"] in {"failed", "blocked"}
    return failed


@click.group("systemd")
def systemd() -> None:
    """Install, inspect and remove the Linux systemd units."""


@systemd.command("install")
@click.option("--yes", is_flag=True, help="Actually create the user, files and units.")
@click.option("--dry-run", is_flag=True, help="Print the steps without running them.")
@click.option(
    "--start",
    is_flag=True,
    help="Start the server and the backup timer after enabling.",
)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def install_cmd(yes: bool, dry_run: bool, start: bool, as_json: bool) -> None:
    """Install the server, backup service and backup timer units."""
    if not yes and not dry_run:
        raise click.ClickException(
            "refusing to change systemd without --yes (try --dry-run first)"
        )
    from openjarvis.nico.systemd_services import SystemdError

    try:
        report = _services().install(dry_run=dry_run, start=start)
    except SystemdError as exc:
        raise _error(exc) from exc
    if as_json:
        click.echo(json.dumps(report, indent=2, sort_keys=True))
    else:
        failed = _print_actions(report["actions"])
        if not yes:
            click.echo("nothing applied; pass --yes to install the units")
        if not report["started"] and not start:
            click.echo(
                "the units are enabled, not started; add --start or run "
                "`jarvis systemd restart`"
            )
        if failed:
            raise SystemExit(1)


@systemd.command("status")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def status_cmd(as_json: bool) -> None:
    """Show each unit's file, enablement and runtime state."""
    from openjarvis.nico.systemd_services import SystemdError

    try:
        report = _services().status()
    except SystemdError as exc:
        raise _error(exc) from exc
    if as_json:
        click.echo(json.dumps(report, indent=2, sort_keys=True))
    else:
        for unit in report["units"]:
            installed = "installed" if unit["installed"] else "not installed"
            click.echo(
                f"{unit['unit']:<28} {installed:<14} "
                f"enabled={unit['enabled']:<13} active={unit['active']}"
            )
        passphrase = "set" if report["passphrase_present"] else "missing"
        click.echo(f"env: {report['env_file']} (backup passphrase: {passphrase})")
    installed = any(unit["installed"] for unit in report["units"])
    if not installed:
        raise SystemExit(1)


@systemd.command("uninstall")
@click.option("--yes", is_flag=True, help="Stop, disable and remove the units.")
@click.option("--dry-run", is_flag=True, help="Print the steps without running them.")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def uninstall_cmd(yes: bool, dry_run: bool, as_json: bool) -> None:
    """Remove the units; keep the user, the environment file and NICO data."""
    if not yes and not dry_run:
        raise click.ClickException(
            "refusing to remove anything without --yes (try --dry-run first)"
        )
    from openjarvis.nico.systemd_services import SystemdError

    try:
        report = _services().uninstall(dry_run=dry_run)
    except SystemdError as exc:
        raise _error(exc) from exc
    if as_json:
        click.echo(json.dumps(report, indent=2, sort_keys=True))
    else:
        failed = _print_actions(report["actions"])
        click.echo(f"data: {report['data']}")
        if not yes:
            click.echo("nothing removed; pass --yes to remove the units")
        if failed:
            raise SystemExit(1)


@systemd.command("start")
@click.option("--dry-run", is_flag=True, help="Print the command without running it.")
def start_cmd(dry_run: bool) -> None:
    """Start the server and the backup timer."""
    _control("start", dry_run=dry_run)


@systemd.command("stop")
@click.option("--dry-run", is_flag=True, help="Print the command without running it.")
def stop_cmd(dry_run: bool) -> None:
    """Stop the server and the backup timer."""
    _control("stop", dry_run=dry_run)


@systemd.command("restart")
@click.option("--dry-run", is_flag=True, help="Print the command without running it.")
def restart_cmd(dry_run: bool) -> None:
    """Restart the server (the backup timer keeps running)."""
    _control("restart", dry_run=dry_run)


def _control(action: str, *, dry_run: bool) -> None:
    from openjarvis.nico.systemd_services import SystemdError

    try:
        result = _services().control(action, dry_run=dry_run)
    except SystemdError as exc:
        raise _error(exc) from exc
    click.echo(f"[{result.status:>9}] {result.key}: {result.detail}")
    if result.command:
        click.echo("            " + " ".join(str(part) for part in result.command))
    if result.status == "failed":
        raise SystemExit(1)


__all__ = ["systemd"]
