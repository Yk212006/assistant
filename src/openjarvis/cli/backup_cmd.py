"""``nico backup`` — encrypted, verified backups of NICO state.

The passphrase is only ever read from a file or ``NICO_BACKUP_PASSPHRASE`` so
it never appears in shell history or a process listing.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import click


def _config() -> Any:
    from openjarvis.core.config import load_config
    from openjarvis.nico.profile import NicoConfigurationError

    try:
        return load_config()
    except NicoConfigurationError as exc:
        raise click.ClickException(str(exc)) from exc


def _passphrase(passphrase_file: Optional[str]) -> str:
    from openjarvis.nico.backup import NicoBackupError, resolve_passphrase

    try:
        return resolve_passphrase(passphrase_file)
    except NicoBackupError as exc:
        raise click.ClickException(str(exc)) from exc


@click.group("backup")
def backup() -> None:
    """Create and restore encrypted NICO state backups."""


@backup.command("create")
@click.option(
    "--out",
    "destination",
    default=None,
    help="Archive path (default: nico.backup_dir or <home>/backups).",
)
@click.option(
    "--passphrase-file",
    default=None,
    help="File whose first line is the passphrase (portable AES-256-GCM).",
)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def backup_create(
    destination: Optional[str], passphrase_file: Optional[str], as_json: bool
) -> None:
    """Encrypt the config, approvals, memory, scheduler and mobile state."""
    from openjarvis.nico.backup import NicoBackupError, create_backup

    config = _config()
    passphrase = _passphrase(passphrase_file)
    if not destination:
        from openjarvis.core.paths import get_config_dir

        configured = str(getattr(config.nico, "backup_dir", "") or "").strip()
        base = (
            Path(configured).expanduser()
            if configured
            else get_config_dir() / "backups"
        )
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        destination = str(base / f"nico-{stamp}.nico-backup")
    from openjarvis.nico.admission import P_INTERACTIVE

    try:
        # A backup the user typed is interactive work (P2): it is admitted
        # ahead of routine scheduled work, but it still never displaces an
        # active conversation.
        report = create_backup(
            destination,
            passphrase=passphrase,
            config=config,
            admission_priority=P_INTERACTIVE,
        )
    except NicoBackupError as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        click.echo(json.dumps(report, indent=2))
        return
    click.echo(f"Backup written: {report['path']}")
    click.echo(f"  cipher: {report['cipher']}")
    click.echo(f"  files:  {report['entries']} ({report['bytes']} bytes)")
    for name in report.get("skipped") or []:
        # Named, not silent: a backup that left a file out must say so.
        click.echo(f"  skipped: {name} (over the per-file size limit)")
    if report["cipher"] == "dpapi":
        click.echo(
            "  Windows DPAPI: this archive only opens for this Windows user "
            "on this machine."
        )
    else:
        click.echo("  AES-256-GCM with a scrypt-derived key.")


@backup.command("inspect")
@click.argument("archive")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def backup_inspect(archive: str, as_json: bool) -> None:
    """Show cipher and metadata without decrypting anything."""
    from openjarvis.nico.backup import NicoBackupError, inspect_backup

    try:
        report = inspect_backup(archive)
    except NicoBackupError as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(json.dumps(report, indent=2))
        return
    click.echo(f"{report['path']}")
    click.echo(f"  format:  {report['format']} v{report['version']}")
    click.echo(f"  cipher:  {report['cipher']}")
    click.echo(f"  created: {report['created_at']}")
    click.echo(f"  size:    {report['bytes']} bytes")


@backup.command("verify")
@click.argument("archive")
@click.option("--passphrase-file", default=None)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def backup_verify(archive: str, passphrase_file: Optional[str], as_json: bool) -> None:
    """Decrypt and hash-check an archive without restoring it."""
    from openjarvis.nico.backup import NicoBackupError, verify_backup

    _config()
    passphrase = _passphrase(passphrase_file)
    try:
        report = verify_backup(archive, passphrase=passphrase)
    except NicoBackupError as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(json.dumps(report, indent=2))
        return
    click.echo(f"Verified {report['entries']} file(s), {report['bytes']} bytes.")
    for name in report["files"]:
        click.echo(f"  {name}")


@backup.command("restore")
@click.argument("archive")
@click.option("--passphrase-file", default=None)
@click.option(
    "--home",
    default=None,
    help="Target NICO home (default: the active config directory).",
)
@click.option(
    "--force",
    is_flag=True,
    help="Replace existing state files instead of refusing.",
)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def backup_restore(
    archive: str,
    passphrase_file: Optional[str],
    home: Optional[str],
    force: bool,
    as_json: bool,
) -> None:
    """Restore an archive after verifying every entry."""
    from openjarvis.nico.backup import NicoBackupError, restore_backup

    _config()
    passphrase = _passphrase(passphrase_file)
    try:
        report = restore_backup(
            archive, passphrase=passphrase, target_home=home, force=force
        )
    except NicoBackupError as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(json.dumps(report, indent=2))
        return
    click.echo(f"Restored {report['entries']} file(s) into {report['home']}.")
    for name in report["restored"]:
        click.echo(f"  {name}")
    click.echo("Every restored file was hash-verified after writing.")


@backup.command("status")
@click.option("--json", "as_json", is_flag=True)
def backup_status(as_json: bool) -> None:
    """Show the backup directory, drive and schedule state."""
    from openjarvis.nico import backup_schedule

    report = backup_schedule.status(_config())
    if as_json:
        click.echo(json.dumps(report, indent=2))
        return
    click.echo(f"Directory: {report['directory'] or '(not configured)'}")
    click.echo(f"Enabled:   {'yes' if report['enabled'] else 'no'}")
    if report["interval_hours"]:
        click.echo(f"Interval:  every {report['interval_hours']} hour(s)")
    click.echo(f"Archives:  {report['count']} (keep {report['keep']})")
    if report["latest"]:
        click.echo(f"Latest:    {report['latest']}")
    if report["next_due"]:
        click.echo(f"Next due:  {report['next_due']}")
    drive = report.get("drive") or {}
    if drive:
        external = drive.get("is_external")
        label = "unknown" if external is None else ("yes" if external else "no")
        click.echo(
            f"Drive:     {drive.get('device') or drive.get('path')} "
            f"external={label} free={drive.get('free_gb')} GB"
        )


@backup.command("schedule")
@click.option("--passphrase-file", default=None)
@click.option("--force", is_flag=True, help="Run even when not due.")
@click.option("--json", "as_json", is_flag=True)
def backup_schedule_run(
    passphrase_file: Optional[str], force: bool, as_json: bool
) -> None:
    """Create and verify a backup when the schedule says it is due."""
    from openjarvis.nico.backup import NicoBackupError
    from openjarvis.nico.backup_schedule import BackupScheduleError, run_scheduled

    config = _config()
    try:
        report = run_scheduled(
            config, passphrase=_passphrase(passphrase_file), force=force
        )
    except (NicoBackupError, BackupScheduleError) as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(json.dumps(report, indent=2))
        return
    if not report["ran"]:
        click.echo(f"No backup needed: {report['reason']}")
        return
    click.echo(f"Backup written and verified: {report['backup']['path']}")
    if report["rotated"]:
        click.echo(f"Rotated {len(report['rotated'])} old archive(s).")


__all__ = ["backup"]
