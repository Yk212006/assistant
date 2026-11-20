"""``nico audit`` — verify, inspect and prune the security audit log.

The audit log is the Merkle-chained SQLite database written by
:class:`openjarvis.security.audit.AuditLogger`. Retention is deliberately
explicit: nothing is deleted unless ``--days`` (or
``security.audit_retention_days``) is set, the chain verifies first, and the
rows are copied to an archive database before the delete.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import click


def _audit_path(config: Any = None) -> str:
    if config is None:
        from openjarvis.core.config import load_config

        config = load_config()
    return str(getattr(getattr(config, "security", None), "audit_log_path", "") or "")


def _open_logger(path: str) -> Any:
    from openjarvis.security.audit import AuditLogger

    return AuditLogger(db_path=path)


@click.group("audit")
def audit() -> None:
    """Verify and maintain the security audit log."""


@audit.command("verify")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def verify(as_json: bool) -> None:
    """Check the Merkle chain of the security audit log."""
    path = _audit_path()
    if not path:
        raise click.ClickException("security.audit_log_path is empty.")
    if not Path(path).expanduser().is_file():
        raise click.ClickException(f"No audit log at {path} yet.")
    logger = _open_logger(path)
    try:
        ok, broken_at = logger.verify_chain()
        payload = {
            "path": path,
            "ok": ok,
            "broken_at": broken_at,
            "rows": logger.count(),
            "anchor": logger.retention_anchor(),
        }
    finally:
        logger.close()
    if as_json:
        click.echo(json.dumps(payload, indent=2))
    else:
        click.echo(
            f"audit chain {'valid' if ok else 'BROKEN at row ' + str(broken_at)}"
            f" — {payload['rows']} row(s) in {path}"
        )
        anchor_id, anchor_hash = payload["anchor"]
        if anchor_id is not None:
            click.echo(
                f"retention anchor: rows 1-{anchor_id} archived"
                f" (hash {str(anchor_hash)[:12]})"
            )
    raise SystemExit(0 if ok else 1)


@audit.command("retention")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def retention(as_json: bool) -> None:
    """Show the retention policy and what has been archived so far."""
    from openjarvis.core.config import load_config

    config = load_config()
    path = _audit_path(config)
    days = int(getattr(config.security, "audit_retention_days", 0) or 0)
    payload: dict[str, Any] = {
        "path": path,
        "retention_days": days,
        "policy": (
            "keep everything (retention disabled)"
            if days <= 0
            else f"archive and remove rows older than {days} day(s)"
        ),
        "rows": 0,
        "oldest": None,
        "newest": None,
        "archives": [],
    }
    if path and Path(path).expanduser().is_file():
        logger = _open_logger(path)
        try:
            payload["rows"] = logger.count()
            payload["archives"] = logger.retention_history()
            events = logger.query(limit=1)
            if events:
                payload["newest"] = events[0].timestamp
            all_events = logger.query(limit=logger.count() or 1)
            if all_events:
                payload["oldest"] = all_events[-1].timestamp
        finally:
            logger.close()
    if as_json:
        click.echo(json.dumps(payload, indent=2))
        return
    click.echo(f"audit log: {path or '(unset)'}")
    click.echo(f"policy: {payload['policy']}")
    click.echo(f"rows: {payload['rows']}")
    for entry in payload["archives"]:
        click.echo(
            f"  archived through row {entry['archived_through_id']}"
            f" ({entry['rows_archived']} row(s)) -> {entry['archive_path']}"
        )


@audit.command("prune")
@click.option(
    "--days",
    type=int,
    default=-1,
    help="Retention window; defaults to security.audit_retention_days.",
)
@click.option("--dry-run", is_flag=True, help="Report what would be archived.")
@click.option("--yes", is_flag=True, help="Actually archive and delete.")
@click.option(
    "--archive",
    "archive_path",
    default="",
    type=click.Path(dir_okay=False),
    help="Archive database to write (must not already exist).",
)
def prune(days: int, dry_run: bool, yes: bool, archive_path: str) -> None:
    """Archive audit rows older than the window, then remove them."""
    from openjarvis.core.config import load_config

    config = load_config()
    configured = int(getattr(config.security, "audit_retention_days", 0) or 0)
    window = configured if days < 0 else int(days)
    if window <= 0:
        raise click.ClickException(
            "Retention is disabled (security.audit_retention_days is 0)."
            " Pass --days N to choose a window explicitly; nothing was deleted."
        )
    if not yes and not dry_run:
        raise click.ClickException(
            "Refusing to delete audit records without --yes (try --dry-run)."
        )
    path = _audit_path(config)
    if not path or not Path(path).expanduser().is_file():
        raise click.ClickException(f"No audit log at {path} yet.")
    logger = _open_logger(path)
    try:
        result = logger.prune(
            window,
            dry_run=dry_run,
            archive_path=archive_path or None,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        logger.close()
    click.echo(
        f"{'would archive' if dry_run else 'archived'} {result.get('deleted', 0)}"
        f" row(s) older than {window} day(s) from {path}"
    )
    if result.get("archive_path"):
        click.echo(f"archive: {result['archive_path']}")
    if result.get("reason"):
        click.echo(result["reason"])


__all__ = ["audit"]
