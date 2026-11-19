"""``nico whatsapp`` — account status, allow-list and gated message sending."""

from __future__ import annotations

import json
from typing import Any

import click


def _service() -> Any:
    from openjarvis.core.config import load_config
    from openjarvis.nico.profile import NicoConfigurationError
    from openjarvis.nico.whatsapp import NicoWhatsApp

    try:
        load_config()
    except NicoConfigurationError as exc:
        raise click.ClickException(str(exc)) from exc
    try:
        return NicoWhatsApp()
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc


def _run_send(account: str, contact: str, message: str) -> Any:
    from openjarvis.core.types import ToolCall
    from openjarvis.tools._stubs import ToolExecutor
    from openjarvis.tools.whatsapp import WhatsAppSendTool

    _service()
    result = ToolExecutor(
        [WhatsAppSendTool()], agent_id="nico.whatsapp.send"
    ).execute(
        ToolCall(
            id="nico-whatsapp-send",
            name="whatsapp_send",
            arguments=json.dumps(
                {
                    "account": account,
                    "contact": contact,
                    "message": message,
                },
                ensure_ascii=False,
            ),
        )
    )
    if not result.success:
        raise click.ClickException(result.content)
    return result


@click.group("whatsapp")
def whatsapp() -> None:
    """Inspect WhatsApp accounts and send approved messages."""


@whatsapp.command("status")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def status(as_json: bool) -> None:
    """Show configuration and connection state without opening the bridge."""
    payload = _service().status()
    if as_json:
        click.echo(json.dumps(payload, ensure_ascii=False))
        return
    click.echo(f"WhatsApp enabled: {'yes' if payload['enabled'] else 'no'}")
    click.echo(f"Group messages allowed: {'yes' if payload['allow_groups'] else 'no'}")
    contacts = payload.get("allowlist") or []
    click.echo(
        f"Allow-listed contacts: {len(contacts)}"
        + (f" ({', '.join(contacts)})" if contacts else " (none — all denied)")
    )
    accounts = payload.get("accounts") or []
    if not accounts:
        click.echo("Accounts: none configured")
        return
    click.echo("Accounts:")
    for account in accounts:
        state = "connected" if account.get("connected") else "not connected"
        enabled = "" if account.get("enabled", True) else " [disabled]"
        click.echo(
            f"  {account.get('id')} ({account.get('role')}, "
            f"{account.get('display_name')}): {state}{enabled}"
        )


@whatsapp.command("contacts")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def contacts(as_json: bool) -> None:
    """List the contacts allowed in either direction."""
    payload = _service().status()
    allowed = payload.get("allowlist") or []
    if as_json:
        click.echo(json.dumps(allowed, ensure_ascii=False))
        return
    if not allowed:
        click.echo("No contacts are allow-listed; all WhatsApp traffic is denied.")
        return
    for contact in allowed:
        click.echo(contact)


@whatsapp.command("send")
@click.argument("contact")
@click.argument("message")
@click.option("--account", default="default", show_default=True)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def send(contact: str, message: str, account: str, as_json: bool) -> None:
    """Send one message to an allow-listed contact (requires approval)."""
    result = _run_send(account, contact, message)
    if as_json:
        click.echo(result.content)
        return
    payload = json.loads(result.content)
    click.echo(
        f"whatsapp.send: {payload.get('status')} — "
        f"{payload.get('contact')} via {payload.get('account')}"
    )


__all__ = ["whatsapp"]
