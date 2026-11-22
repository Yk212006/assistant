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
    from openjarvis.security.audit_retention import diagnose

    config = load_config()
    path = _audit_path(config)
    days = int(getattr(config.security, "audit_retention_days", 0) or 0)
    # Read-only: this used to open the log through AuditLogger, which creates
    # tables and collapses duplicate anchors. A report must not write.
    diagnostic = diagnose(Path(path).expanduser(), days, verify_archives=False)
    payload: dict[str, Any] = {
        "path": path,
        "retention_days": days,
        "policy": (
            "keep everything (retention disabled)"
            if days <= 0
            else f"archive and remove rows older than {days} day(s)"
        ),
        "rows": diagnostic.total_rows,
        "oldest": diagnostic.oldest_at,
        "newest": diagnostic.newest_at,
        "archives": diagnostic.history,
        "state": diagnostic.state,
        "held_back_rows": diagnostic.held_back_rows,
        "progress": diagnostic.progress,
    }
    if as_json:
        click.echo(json.dumps(payload, indent=2))
        return
    click.echo(f"audit log: {path or '(unset)'}")
    click.echo(f"policy: {payload['policy']}")
    click.echo(f"rows: {payload['rows']}")
    if diagnostic.held_back_rows:
        click.echo(
            f"held back: {diagnostic.held_back_rows} record(s)"
            f" ({diagnostic.progress}); see `nico audit held-back`"
        )
    for entry in payload["archives"]:
        click.echo(
            f"  archived through row {entry['archived_through_id']}"
            f" ({entry['rows_archived']} row(s)) -> {entry['archive_path']}"
        )


def _print_retention_status(diagnostic: Any) -> None:
    """Render the shared retention diagnostic for a person."""
    click.echo(f"audit log: {diagnostic.db_path}")
    if diagnostic.state == "disabled":
        click.echo("policy: keep everything (retention disabled)")
    else:
        click.echo(
            "policy: archive and remove rows older than"
            f" {diagnostic.window_days} day(s)"
        )
    click.echo(f"state: {diagnostic.state}")
    click.echo(f"  {diagnostic.message}")
    click.echo(
        f"records: {diagnostic.total_rows} total,"
        f" {diagnostic.recent_rows} newer than the window,"
        f" {diagnostic.eligible_rows} older"
    )
    click.echo(f"archivable now: {diagnostic.archivable_rows} record(s)")
    if diagnostic.held_back_rows:
        spans = ", ".join(
            f"{start}" if start == end else f"{start}-{end}"
            for start, end in diagnostic.held_back_ranges
        )
        click.echo(f"held back: {diagnostic.held_back_rows} record(s) (rows {spans})")
        age = diagnostic.oldest_held_back_age_days or 0.0
        click.echo(f"  oldest: {age:.1f} day(s) ago")
        click.echo(f"  progress: {diagnostic.progress}")
        if diagnostic.held_back_since_last_prune:
            click.echo("  it survived at least one retention cycle")
    if diagnostic.unarchived_rows:
        click.echo(
            "pending delete from an interrupted prune:"
            f" {diagnostic.unarchived_rows} record(s)"
        )
    if diagnostic.chain_ok is None:
        click.echo("chain: not checked")
    elif diagnostic.chain_ok:
        click.echo("chain: valid")
    else:
        click.echo(f"chain: BROKEN at row {diagnostic.chain_broken_at}")
    click.echo(
        f"archives: {diagnostic.archives_checked} verified,"
        f" {diagnostic.archives_not_checked} not read,"
        f" {len(diagnostic.archives_invalid)} invalid,"
        f" {len(diagnostic.archives_missing)} missing"
    )
    if diagnostic.temporaries:
        click.echo(
            f"temporaries: {diagnostic.temporaries} present"
            f" ({diagnostic.leased_temporaries} leased; not probed here)"
        )
    else:
        click.echo("temporaries: none")


@audit.command("status")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
@click.option(
    "--verify-archives/--no-verify-archives",
    default=True,
    show_default=True,
    help="Read every published archive to confirm it still verifies.",
)
def status(as_json: bool, verify_archives: bool) -> None:
    """Report what retention would do now, including held-back records.

    Read-only: it never prunes, deletes, repairs an archive or touches an
    anchor. Exit code 1 means an integrity check failed (broken chain or a
    missing/invalid archive), not that records are being held back.
    """
    from openjarvis.core.config import load_config
    from openjarvis.security.audit_retention import diagnose

    config = load_config()
    path = _audit_path(config)
    if not path:
        raise click.ClickException("security.audit_log_path is empty.")
    days = int(getattr(config.security, "audit_retention_days", 0) or 0)
    diagnostic = diagnose(
        Path(path).expanduser(),
        days,
        verify_archives=verify_archives,
        archives_limit=None,
    )
    if as_json:
        click.echo(json.dumps(diagnostic.to_dict(), indent=2))
    else:
        _print_retention_status(diagnostic)
    raise SystemExit(1 if diagnostic.integrity_failed else 0)


@audit.command("held-back")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
@click.option(
    "--records",
    is_flag=True,
    help="Also show the withheld records (needs the audit:read capability).",
)
@click.option("--limit", default=50, show_default=True, help="Records to show.")
def held_back(as_json: bool, records: bool, limit: int) -> None:
    """List the records retention is holding back, and why.

    Aggregate by default: counts, row ids and timestamps only. The records
    themselves, including their logged preview text, need ``--records`` and the
    ``audit:read`` capability.
    """
    from openjarvis.core.config import load_config
    from openjarvis.security.audit_archives import iso_time
    from openjarvis.security.audit_retention import diagnose, held_back_records

    config = load_config()
    path = _audit_path(config)
    if not path or not Path(path).expanduser().is_file():
        raise click.ClickException(f"No audit log at {path} yet.")
    days = int(getattr(config.security, "audit_retention_days", 0) or 0)
    diagnostic = diagnose(Path(path).expanduser(), days, verify_archives=False)
    payload: dict[str, Any] = {"retention": diagnostic.to_dict(), "records": None}
    if records and diagnostic.held_back_rows:
        _require_audit_read(config, diagnostic.db_path)
        payload["records"] = held_back_records(path, diagnostic, limit=limit)
    if as_json:
        click.echo(json.dumps(payload, indent=2))
        return
    if not diagnostic.held_back_rows:
        click.echo("No records are held back; retention is not waiting on ordering.")
        return
    click.echo(f"held back: {diagnostic.held_back_rows} record(s)")
    click.echo(f"  {diagnostic.message}")
    for start, end in diagnostic.held_back_ranges:
        click.echo(f"  rows {start}-{end}" if start != end else f"  row {start}")
    age = diagnostic.oldest_held_back_age_days or 0.0
    click.echo(
        f"oldest: {iso_time(diagnostic.oldest_held_back)} ({age:.1f} day(s) ago)"
    )
    click.echo(f"newest: {iso_time(diagnostic.newest_held_back)}")
    for record in payload["records"] or []:
        click.echo(
            f"\n  {iso_time(record['timestamp']) or '-'}  {record['event_type']}"
            f"  {record['action_taken'] or '-'}  id={record['id']}"
            f"  hash={record['row_hash'][:12] or '-'}"
        )
        if record["content_preview"]:
            click.echo(f"    {record['content_preview']}")
    if not records:
        click.echo(
            "Run with --records to show the withheld records"
            " (needs the audit:read capability)."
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


# ---------------------------------------------------------------------------
# Retained archives — read-only inspection
# ---------------------------------------------------------------------------


def _archive_report() -> Any:
    """Inspect the configured log's archives, refusing a missing log by name."""
    from openjarvis.security.audit_archives import inspect

    path = _audit_path()
    if not path:
        raise click.ClickException("security.audit_log_path is empty.")
    if not Path(path).expanduser().is_file():
        raise click.ClickException(f"No audit log at {path} yet.")
    return inspect(Path(path).expanduser())


def _human_size(count: int) -> str:
    size = float(count)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{count} B"  # pragma: no cover - the loop always returns


def _capability_policy(config: Any) -> Any:
    """Build the configured capability policy, or explain why it cannot be."""
    from openjarvis.security.capabilities import CapabilityPolicy

    caps = getattr(getattr(config, "security", None), "capabilities", None)
    policy_path = str(getattr(caps, "policy_path", "") or "")
    try:
        return CapabilityPolicy(
            policy_path=policy_path or None,
            default_deny=bool(getattr(caps, "default_deny", False)),
        )
    except (OSError, ValueError) as exc:
        raise click.ClickException(
            f"The capability policy at {policy_path} could not be loaded: {exc}"
        ) from exc


def _require_audit_read(config: Any, resource: str) -> None:
    """Require the audit:read capability before showing record contents.

    Metadata is ordinary owner activity; reading what was recorded is a
    separate permission that a policy can deny. This uses the project's
    existing capability model rather than a parallel check.
    """
    from openjarvis.security.capabilities import Capability

    policy = _capability_policy(config)
    if policy.check("owner", Capability.AUDIT_READ.value, resource):
        return
    caps = getattr(getattr(config, "security", None), "capabilities", None)
    where = str(getattr(caps, "policy_path", "") or "") or "a capability policy"
    raise click.ClickException(
        "Inspecting audit record contents needs the audit:read capability."
        f" Grant it to owner in {where}, or inspect metadata only."
    )


@audit.group("archives")
def archives() -> None:
    """Inspect retained audit archives (read-only).

    These commands only ever read: they never prune, delete, repair a chain or
    remove a temporary file. Run ``nico audit prune`` for that.
    """


@archives.command("list")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
@click.option(
    "--no-probe",
    is_flag=True,
    help="Do not probe temporary leases (faster; reports them as unprobed).",
)
def archives_list(as_json: bool, no_probe: bool) -> None:
    """List published archives with their size, rows, state and chain link."""
    from openjarvis.security.audit_archives import inspect

    path = _audit_path()
    if not path:
        raise click.ClickException("security.audit_log_path is empty.")
    if not Path(path).expanduser().is_file():
        raise click.ClickException(f"No audit log at {path} yet.")
    report = inspect(Path(path).expanduser(), probe_leases=not no_probe)
    if as_json:
        click.echo(json.dumps(report.to_dict(), indent=2))
        return
    click.echo(f"archives of {report.db_path}")
    if not report.archives:
        click.echo("  (none yet)")
    else:
        header = (
            f"{'name':<46}{'size':>10}{'rows':>7}  {'state':<16}{'chain':<10}anchor"
        )
        click.echo(header)
        click.echo("-" * len(header))
        for entry in report.archives:
            click.echo(
                f"{entry.name:<46}{_human_size(entry.size):>10}"
                f"{entry.rows:>7}  {entry.state:<16}{entry.chain:<10}"
                + (
                    f"rows 1-{entry.anchor_id}"
                    if entry.anchor_id is not None
                    else "unrecorded"
                )
            )
            if entry.detail:
                click.echo(f"    {entry.detail}")
    for item in report.temporaries:
        click.echo(f"  temporary {item.name}: {item.state} — {item.detail}")
    for name in report.malformed:
        click.echo(f"  malformed name ignored: {name}")
    for note in report.notes:
        click.echo(f"  note: {note}")
    click.echo(
        f"\n{len(report.archives)} archive(s);"
        f" chain {'valid' if report.ok else 'needs attention'}"
    )


@archives.command("show")
@click.argument("name")
@click.option(
    "--records",
    is_flag=True,
    help="Also show record contents (needs the audit:read capability).",
)
@click.option("--limit", default=20, show_default=True, help="Records to show.")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def archives_show(name: str, records: bool, limit: int, as_json: bool) -> None:
    """Show one archive: its anchor, verification and chain link."""
    from openjarvis.security.audit_archives import read_records

    report = _archive_report()
    entry = next((item for item in report.archives if item.name == name), None)
    if entry is None:
        known = ", ".join(item.name for item in report.archives) or "none"
        raise click.ClickException(f"No archive named {name}. Known: {known}")
    payload = {"archive": entry.to_dict(), "records": None}
    if records:
        from openjarvis.core.config import load_config

        _require_audit_read(load_config(), entry.path)
        try:
            payload["records"] = read_records(entry.path, limit=limit)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(json.dumps(payload, indent=2))
        return
    click.echo(f"archive: {entry.name}")
    click.echo(f"  path:       {entry.path}")
    click.echo(f"  size:       {_human_size(entry.size)}")
    click.echo(f"  records:    {entry.rows} in file / {entry.rows_recorded} recorded")
    if entry.first_id is not None:
        click.echo(f"  rows:       {entry.first_id}-{entry.last_id}")
    click.echo(f"  state:      {entry.state}")
    click.echo(f"  chain:      {entry.chain}")
    if entry.anchor_id is not None:
        click.echo(
            f"  anchor:     row {entry.anchor_id} (hash {entry.anchor_hash[:12]})"
        )
    if entry.archived_at is not None:
        import time as _time

        when = _time.strftime("%Y-%m-%d %H:%M:%S", _time.localtime(entry.archived_at))
        click.echo(f"  archived:   {when}")
    if entry.detail:
        click.echo(f"  detail:     {entry.detail}")
    for record in payload["records"] or []:
        click.echo(
            f"\n  {record['timestamp_iso'] or '-'}  {record['event_type']}"
            f"  {record['action_taken'] or '-'}  id={record['id']}"
            f"  hash={record['row_hash'][:12] or '-'}"
        )
        if record["content_preview"]:
            click.echo(f"    {record['content_preview']}")


@archives.command("verify")
@click.option(
    "--archive",
    "archive_name",
    default="",
    help="Verify only this archive (its chain link is still checked).",
)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def archives_verify(archive_name: str, as_json: bool) -> None:
    """Verify archive integrity and the chain between them."""
    report = _archive_report()
    entries = report.archives
    if archive_name:
        entries = [item for item in entries if item.name == archive_name]
        if not entries:
            known = ", ".join(item.name for item in report.archives) or "none"
            raise click.ClickException(
                f"No archive named {archive_name}. Known: {known}"
            )
    bad = [
        item
        for item in entries
        if item.state in {"invalid", "unreadable", "missing", "anchor-mismatch"}
        or item.chain == "broken"
    ]
    payload = {
        "archive": archive_name or None,
        "ok": not bad,
        "checked": [item.to_dict() for item in entries],
        "temporaries": [item.to_dict() for item in report.temporaries],
        "malformed": list(report.malformed),
    }
    if as_json:
        click.echo(json.dumps(payload, indent=2))
    else:
        if not entries:
            click.echo("no archives to verify")
        for item in entries:
            healthy = item.state == "valid" and item.chain != "broken"
            click.echo(
                f"{'ok  ' if healthy else 'FAIL'}"
                f"  {item.name}  {item.rows} row(s), chain {item.chain}"
                + (f" — {item.detail}" if item.detail else "")
            )
        for item in report.temporaries:
            click.echo(f"note  {item.name}: {item.state} — {item.detail}")
        for name in report.malformed:
            click.echo(f"note  malformed archive name: {name}")
        click.echo(
            f"\narchive chain {'valid' if not bad else 'INVALID'}"
            f" ({len(entries)} archive(s) checked)"
        )
    raise SystemExit(0 if not bad else 1)


__all__ = ["audit"]
