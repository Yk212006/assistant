"""NICO command-line surface.

These are the NICO-specific commands (``health``, ``about``, ``permissions``).
They are registered on the existing OpenJarvis Click group, so both ``nico
health`` and ``jarvis health`` work, and every existing OpenJarvis subcommand
stays available under both names.
"""

from __future__ import annotations

import json
import time
from typing import Any, Optional

import click


def _active_config() -> Any:
    from openjarvis.core.config import load_config

    return load_config()


def _active_gateway(config: Optional[Any] = None) -> Any:
    """Return the installed gateway, installing one from config if needed."""
    from openjarvis.security.permission_gateway import (
        gateway_from_config,
        get_default_gateway,
        install_default_gateway,
    )

    gateway = get_default_gateway()
    if gateway is not None:
        return gateway
    cfg = config if config is not None else _active_config()
    try:
        from openjarvis.nico.profile import _build_audit_logger

        audit_logger = _build_audit_logger(cfg)
    except Exception:
        audit_logger = None
    gateway = gateway_from_config(cfg, audit_logger=audit_logger)
    install_default_gateway(gateway)
    return gateway


@click.command("health")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
@click.option(
    "--no-network",
    is_flag=True,
    default=False,
    help="Skip the live Ollama probe.",
)
@click.pass_context
def health(ctx: click.Context, as_json: bool, no_network: bool) -> None:
    """Check NICO's configuration, local model, gateway and storage."""
    from openjarvis.nico.health import FAIL, OK, SKIPPED, WARN, run_health_checks

    config = _active_config()
    # A health run must report a missing gateway, not silently install one.
    report = run_health_checks(config, probe_network=not no_network)
    if as_json:
        click.echo(report.to_json())
    else:
        marks = {OK: "ok", WARN: "warn", FAIL: "FAIL", SKIPPED: "skip"}
        for check in report.checks:
            mark = marks.get(check.status, check.status)
            click.echo(f"[{mark:>4}] {check.name}: {check.detail}")
        summary = report.summary()
        click.echo(
            f"\n{summary['ok']} ok, {summary['warn']} warning(s), "
            f"{summary['fail']} failure(s), {summary['skipped']} skipped"
        )
    if not report.ok:
        ctx.exit(1)


@click.command("about")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def about(as_json: bool) -> None:
    """Show the NICO identity and the OpenJarvis foundation version."""
    import openjarvis
    from openjarvis.nico.identity import FOUNDATION_NAME, PRODUCT_TAGLINE
    from openjarvis.nico.profile import describe_identity

    identity = describe_identity(_active_config())
    payload = {
        "assistant": identity["assistant"],
        "tagline": PRODUCT_TAGLINE,
        "foundation": FOUNDATION_NAME,
        "foundation_version": openjarvis.__version__,
        "engine": identity["engine"],
        "model": identity["model"],
        "local_only": identity["local_only"],
        "voice": identity["voice"],
        "wake_word": identity["wake_word"],
        "profile_enabled": identity["enabled"],
    }
    if as_json:
        click.echo(json.dumps(payload, indent=2))
        return
    click.echo(f"{payload['assistant']} — {payload['tagline']}")
    click.echo(f"Foundation: {payload['foundation']} {payload['foundation_version']}")
    click.echo(
        f"Inference: {payload['engine'] or 'unset'} / {payload['model'] or 'unset'}"
        f" ({'local-only' if payload['local_only'] else 'cloud allowed'})"
    )
    voice = payload["voice"] or "unset"
    wake = payload["wake_word"] or "unset"
    click.echo(f"Voice: {voice} · wake word: {wake}")
    state = "enabled" if payload["profile_enabled"] else "disabled"
    click.echo(f"NICO profile: {state}")


@click.group("permissions")
def permissions() -> None:
    """Inspect and answer NICO permission requests."""


@permissions.command("pending")
def permissions_pending() -> None:
    """List actions waiting for approval."""
    from openjarvis.security.permission_gateway import get_default_gateway

    gateway = get_default_gateway() or _active_gateway()
    pending = gateway.pending()
    if not pending:
        click.echo("No pending approval requests.")
        return
    now = time.time()
    for record in pending:
        remaining = max(0, int(record.expires_at - now))
        click.echo(
            f"{record.id}  {record.risk.label:<8} {record.tool}"
            f"  agent={record.agent_id or '-'}  expires_in={remaining}s"
        )
        click.echo(f"    args: {record.params_preview}")


@permissions.command("approve")
@click.argument("approval_id")
@click.option("--code", default="", help="Confirmation code for critical actions.")
@click.option("--remember", is_flag=True, help="Remember this approval.")
@click.option("--by", default="local-user", help="Approver identity.")
def permissions_approve(
    approval_id: str, code: str, remember: bool, by: str
) -> None:
    """Approve one pending action (single use)."""
    gateway = _active_gateway()
    try:
        record = gateway.approve(
            approval_id, decided_by=by, confirmation=code, remember=remember
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Approved {record.id} ({record.tool}, {record.risk.label}).")


@permissions.command("deny")
@click.argument("approval_id")
@click.option("--remember", is_flag=True, help="Remember this denial.")
@click.option("--by", default="local-user", help="Approver identity.")
def permissions_deny(approval_id: str, remember: bool, by: str) -> None:
    """Deny one pending action."""
    gateway = _active_gateway()
    try:
        record = gateway.deny(approval_id, decided_by=by, remember=remember)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Denied {record.id} ({record.tool}).")


@permissions.command("revoke")
@click.argument("scope")
@click.option("--reason", default="", help="Why this scope is revoked.")
def permissions_revoke(scope: str, reason: str) -> None:
    """Revoke a scope, e.g. 'tool:shell_exec' or 'agent:orchestrator'."""
    gateway = _active_gateway()
    gateway.revoke(scope, reason)
    click.echo(f"Revoked {scope}.")


@permissions.command("rules")
def permissions_rules() -> None:
    """List standing approvals and denials."""
    gateway = _active_gateway()
    rules = gateway.store.list_rules()
    revoked = gateway.store.list_revocations()
    if not rules and not revoked:
        click.echo("No standing rules or revocations.")
        return
    for scope, decision in rules:
        click.echo(f"{decision:<6} {scope}")
    for scope in revoked:
        click.echo(f"revoked {scope}")


@permissions.command("history")
@click.option("--limit", default=20, show_default=True)
def permissions_history(limit: int) -> None:
    """Show recent approval requests and their outcomes."""
    gateway = _active_gateway()
    for record in gateway.store.list_recent(limit=limit):
        click.echo(
            f"{record.id}  {record.status:<9} {record.risk.label:<8} {record.tool}"
            f"  agent={record.agent_id or '-'}"
        )


def main() -> None:
    """Entry point for the ``nico`` console script."""
    from openjarvis.nico.identity import activate_identity

    activate_identity()
    from openjarvis.cli import main as jarvis_main

    jarvis_main(prog_name="nico")


__all__ = [
    "about",
    "health",
    "main",
    "permissions",
]
