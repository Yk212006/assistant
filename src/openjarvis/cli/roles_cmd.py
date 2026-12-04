"""``nico roles`` — role-based access control."""

from __future__ import annotations

import json
from typing import Any

import click


def _policy() -> Any:
    from openjarvis.core.config import load_config
    from openjarvis.nico.rbac import load_policy

    return load_policy(load_config())


@click.group("roles")
def roles() -> None:
    """Manage NICO roles, assignments and emergency access."""


@roles.command("list")
@click.option("--json", "as_json", is_flag=True)
def roles_list(as_json: bool) -> None:
    """List roles and their risk ceilings."""
    summary = _policy().summary()
    if as_json:
        click.echo(json.dumps(summary, indent=2))
        return
    click.echo(f"Policy: {summary['path']}")
    click.echo(f"Lockdown: {'on' if summary['locked_down'] else 'off'}")
    for name, spec in summary["roles"].items():
        click.echo(f"{name:<18} max_risk={spec['max_risk']:<10} rank={spec['rank']}")


@roles.command("show")
@click.argument("subject")
def roles_show(subject: str) -> None:
    """Show the role assigned to one subject."""
    policy = _policy()
    role = policy.role_for(subject)
    click.echo(
        json.dumps(
            {
                "subject": subject,
                "role": role.name if role else "",
                "revoked": subject in policy.revoked,
                "locked_down": policy.locked_down,
            },
            indent=2,
        )
    )


@roles.command("assign")
@click.argument("subject")
@click.argument("role")
def roles_assign(subject: str, role: str) -> None:
    """Assign a role to a user, device or agent id."""
    from openjarvis.nico.rbac import RbacError

    try:
        result = _policy().assign(subject, role)
    except RbacError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"{result['subject']} -> {result['role']}")


@roles.command("unassign")
@click.argument("subject")
def roles_unassign(subject: str) -> None:
    """Remove one subject's role assignment."""
    click.echo("removed" if _policy().unassign(subject) else "no assignment")


@roles.command("revoke")
@click.argument("subject")
def roles_revoke(subject: str) -> None:
    """Revoke all access for one subject immediately."""
    _policy().revoke(subject)
    click.echo(f"Revoked access for {subject}")


@roles.command("restore")
@click.argument("subject")
def roles_restore(subject: str) -> None:
    """Clear a revocation for one subject."""
    restored = _policy().restore(subject)
    click.echo("restored" if restored else "not revoked")


@roles.command("lockdown")
@click.option("--off", is_flag=True, help="Clear the lockdown.")
def roles_lockdown(off: bool) -> None:
    """Suspend every non-owner subject (emergency access revocation)."""
    result = _policy().set_lockdown(not off)
    click.echo(f"Lockdown {'on' if result['locked_down'] else 'off'}")


@roles.command("audit")
@click.option("--limit", type=int, default=20)
@click.option("--json", "as_json", is_flag=True)
def roles_audit(limit: int, as_json: bool) -> None:
    """Show the most recent role decisions."""
    entries = _policy().history(limit)
    if as_json:
        click.echo(json.dumps(entries, indent=2))
        return
    if not entries:
        click.echo("No role decisions recorded yet.")
        return
    for entry in entries:
        state = "allow" if entry.get("allowed") else "deny"
        click.echo(
            f"{entry.get('subject', ''):<20} {state:<5} "
            f"{entry.get('tool', ''):<28} {entry.get('reason', '')}"
        )


@roles.command("define")
@click.argument("name")
@click.option(
    "--max-risk",
    type=click.Choice(["read_only", "low", "medium", "high", "critical"]),
    required=True,
)
@click.option("--rank", type=int, default=50)
@click.option("--extends", default="")
@click.option("--allow", "allow_tools", multiple=True, default=("*",))
@click.option("--deny", "deny_tools", multiple=True, default=())
@click.option("--integration", "integrations", multiple=True, default=("*",))
def roles_define(
    name: str,
    max_risk: str,
    rank: int,
    extends: str,
    allow_tools: tuple[str, ...],
    deny_tools: tuple[str, ...],
    integrations: tuple[str, ...],
) -> None:
    """Create or replace a custom role."""
    from openjarvis.nico.rbac import RbacError

    try:
        role = _policy().define_role(
            name,
            max_risk=max_risk,
            rank=rank,
            extends=extends,
            allow_tools=allow_tools,
            deny_tools=deny_tools,
            integrations=integrations,
        )
    except RbacError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Defined role {role.name} (max_risk={role.max_risk})")


__all__ = ["roles"]
