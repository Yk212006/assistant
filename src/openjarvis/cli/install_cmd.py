"""``nico install`` — provisioning, diagnostics and removal.

``apply`` never changes anything unless ``--yes`` is given; ``--dry-run`` prints
the exact steps. Neither the logon task nor the startup entry is registered
unless asked for, and ``uninstall`` keeps NICO state unless ``--purge`` is
explicit. Administrator rights are never required.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import click
import tomllib


def _safe_config() -> Optional[Any]:
    """Read the few profile defaults the installer needs from the TOML file.

    ``load_config()`` applies the NICO profile, which installs the permission
    gateway and opens ``approvals_gateway.db``. An installer must not take a
    lock on the very state it may be asked to delete (Windows then fails with
    ``WinError 32``), and it must still work when the profile is invalid, so
    this reads plain TOML and degrades to defaults.
    """
    from openjarvis.core.paths import get_config_path

    try:
        configured = os.environ.get("OPENJARVIS_CONFIG")
        path = Path(configured).expanduser() if configured else get_config_path()
        data = tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError):
        data = {}
    section = data.get("nico") if isinstance(data, dict) else None
    section = section if isinstance(section, dict) else {}
    intelligence = data.get("intelligence") if isinstance(data, dict) else None
    intelligence = intelligence if isinstance(intelligence, dict) else {}
    return SimpleNamespace(
        nico=SimpleNamespace(
            enabled=bool(section.get("enabled", False)),
            gateway_enabled=bool(section.get("gateway_enabled", True)),
            default_model=str(section.get("default_model", "")),
        ),
        intelligence=SimpleNamespace(
            default_model=str(intelligence.get("default_model", ""))
        ),
    )


def _installer(config: Optional[Any] = None) -> Any:
    from openjarvis.nico.installer import Installer

    return Installer(config=config if config is not None else _safe_config())


@click.group("install")
def install() -> None:
    """Provision, inspect and remove this NICO installation."""


@install.command("status")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
@click.option(
    "--model", default="", help="Check this model instead of the configured one."
)
def status_cmd(as_json: bool, model: str) -> None:
    """Check prerequisites, paths and the logon task without changing anything."""
    from openjarvis.nico.installer import format_report

    payload = _installer().status(model=model)
    if as_json:
        click.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        click.echo(format_report(payload))
    raise SystemExit(0 if payload.get("ready") else 1)


@install.command("apply")
@click.option("--yes", is_flag=True, help="Actually make the changes.")
@click.option("--dry-run", is_flag=True, help="Print the steps without running them.")
@click.option("--model", default="", help="Model to configure and optionally pull.")
@click.option("--force", is_flag=True, help="Replace an existing config or shim.")
@click.option(
    "--pull",
    is_flag=True,
    help="Run `ollama pull` for the model (can be a multi-GB download).",
)
@click.option(
    "--service",
    is_flag=True,
    help="Register the per-user logon task (no administrator rights needed).",
)
@click.option("--startup", is_flag=True, help="Write a logon startup entry instead.")
@click.option(
    "--path", "add_path", is_flag=True, help="Add the shim directory to PATH."
)
def apply_cmd(
    yes: bool,
    dry_run: bool,
    model: str,
    force: bool,
    pull: bool,
    service: bool,
    startup: bool,
    add_path: bool,
) -> None:
    """Write config and shim, and optionally register startup."""
    if not yes and not dry_run:
        raise click.ClickException(
            "refusing to change this machine without --yes (try --dry-run first)"
        )
    if service and startup:
        raise click.ClickException("choose either --service or --startup, not both")

    installer = _installer()
    results = installer.apply(
        model=model,
        force=force,
        service=service,
        startup=startup,
        pull=pull,
        add_path=add_path,
        dry_run=dry_run,
    )
    failed = False
    for result in results:
        detail = f": {result.detail}" if result.detail else ""
        click.echo(f"[{result.status:>7}] {result.key}{detail}")
        if result.command:
            click.echo("          " + " ".join(str(part) for part in result.command))
        failed = failed or result.status == "failed"
    if failed:
        raise SystemExit(1)


@install.command("uninstall")
@click.option("--yes", is_flag=True, help="Remove the shim, task and startup entry.")
@click.option("--purge", is_flag=True, help="Also delete NICO state (irreversible).")
@click.option("--dry-run", is_flag=True, help="Print the steps without running them.")
def uninstall_cmd(yes: bool, purge: bool, dry_run: bool) -> None:
    """Remove the shim and autostart, keeping state unless --purge is given."""
    if not yes and not dry_run:
        raise click.ClickException(
            "refusing to remove anything without --yes (try --dry-run first)"
        )
    report = _installer().uninstall(purge=purge, dry_run=dry_run)
    blocked = False
    for action in report["actions"]:
        detail = f": {action['detail']}" if action["detail"] else ""
        click.echo(f"[{action['status']:>7}] {action['key']}{detail}")
        blocked = blocked or action["status"] == "blocked"
    click.echo(f"data: {report['data']}")
    if blocked:
        raise SystemExit(1)


@install.command("update")
@click.option("--apply", "apply_update", is_flag=True, help="Pull and resync now.")
@click.option("--dry-run", is_flag=True, help="Print the steps without running them.")
def update_cmd(apply_update: bool, dry_run: bool) -> None:
    """Show the checkout version; optionally pull and resync dependencies."""
    from openjarvis.nico.installer import NicoInstallError

    installer = _installer()
    try:
        report = installer.update(apply=apply_update and not dry_run, dry_run=dry_run)
    except NicoInstallError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"installed: {report['installed']}  ({report['repo']})")
    for step in report["steps"]:
        click.echo(f"  [{step['status']:>7}] " + " ".join(step["command"]))
        if step.get("detail"):
            click.echo(f"          {step['detail']}")
    if not apply_update:
        click.echo("nothing applied; pass --apply to pull and resync")


__all__ = ["install"]
