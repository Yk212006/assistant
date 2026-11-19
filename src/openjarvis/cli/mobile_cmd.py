"""``nico mobile`` — chat with NICO from a phone (web app or WhatsApp)."""

from __future__ import annotations

import json
import socket
from typing import Any, Dict

import click


def _config() -> Any:
    from openjarvis.core.config import load_config
    from openjarvis.nico.profile import NicoConfigurationError

    try:
        return load_config()
    except NicoConfigurationError as exc:
        raise click.ClickException(str(exc)) from exc


def _require_mobile(config: Any) -> None:
    if not getattr(config.nico, "mobile_enabled", False):
        raise click.ClickException(
            "Mobile access is disabled. Set nico.mobile_enabled = true in "
            "config.toml (or run `nico config set nico.mobile_enabled true`)."
        )


def _lan_address() -> str:
    """Best-effort LAN address for the printed phone URL."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            return str(probe.getsockname()[0])
    except OSError:
        return ""


@click.group("mobile")
def mobile() -> None:
    """Chat with NICO from a phone using the mobile web app or WhatsApp."""


@mobile.command("pair")
@click.option("--rotate", is_flag=True, help="Replace an existing pairing code.")
@click.option(
    "--code", default=None, help="Use a specific code instead of a random one."
)
@click.option("--forget", is_flag=True, help="Remove the pairing code entirely.")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def mobile_pair(rotate: bool, code: str | None, forget: bool, as_json: bool) -> None:
    """Create the code a phone must present.

    The code is printed once and stored only as a SHA-256 digest. Rotating it
    invalidates every device that paired with the old code.
    """
    from openjarvis.nico.mobile import NicoMobileError, PairingStore

    config = _config()
    _require_mobile(config)
    store = PairingStore(config=config)

    if forget:
        removed = store.forget()
        payload: Dict[str, Any] = {"status": "forgotten", "removed": removed}
        if as_json:
            click.echo(json.dumps(payload))
        else:
            click.echo(
                "Pairing code removed; mobile access is now refused."
                if removed
                else "Nothing was paired."
            )
        return

    try:
        created = store.pair(code, rotate=rotate)
    except NicoMobileError as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        click.echo(
            json.dumps(
                {"status": "paired", "code": created, "path": str(store.path)}
            )
        )
        return
    click.echo("Paired. Enter this code in the NICO mobile app:\n")
    click.echo(f"    {created}\n")
    click.echo("On this computer:   http://127.0.0.1:8787/m/")
    click.echo("From your phone:    nico mobile web --allow-network")
    click.echo(f"\nStored as a digest in {store.path}.")
    click.echo("Rotate with `nico mobile pair --rotate`; remove with --forget.")


@mobile.command("status")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def mobile_status(as_json: bool) -> None:
    """Show pairing, conversation and approval state."""
    from openjarvis.nico.mobile import (
        NicoMobileChat,
        NicoMobileError,
        PairingStore,
        mobile_db_path,
    )

    config = _config()
    pairing = PairingStore(config=config)
    chat = NicoMobileChat(config)
    try:
        payload = {
            "enabled": bool(getattr(config.nico, "mobile_enabled", False)),
            "pairing": pairing.status(),
            "database": str(mobile_db_path(config)),
            "whatsapp": {
                "enabled": bool(getattr(config.nico, "whatsapp_enabled", False)),
                "allowlist": [
                    item
                    for item in str(
                        getattr(config.nico, "whatsapp_allowlist", "") or ""
                    ).split(",")
                    if item.strip()
                ],
            },
        }
        try:
            payload.update(chat.status())
        except NicoMobileError as exc:
            payload["error"] = str(exc)
    finally:
        chat.close()

    if as_json:
        click.echo(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    click.echo(f"Mobile access: {'enabled' if payload['enabled'] else 'disabled'}")
    pairing_info = payload["pairing"]
    state = "paired" if pairing_info["paired"] else "not paired"
    click.echo(f"Pairing: {state}")
    if pairing_info["paired"]:
        click.echo(f"  since {pairing_info['created_at']}")
    click.echo(f"Conversations: {payload.get('conversations', 0)}")
    click.echo(f"Pending approvals: {payload.get('pending_approvals', 0)}")
    whatsapp = payload["whatsapp"]
    contacts = whatsapp["allowlist"]
    click.echo(
        f"WhatsApp chat: {'enabled' if whatsapp['enabled'] else 'disabled'}; "
        f"{len(contacts)} allow-listed contact(s)"
    )
    if not payload["enabled"]:
        click.echo(
            "\nEnable with: nico config set nico.mobile_enabled true"
        )
    elif not pairing_info["paired"]:
        click.echo("\nPair a device with: nico mobile pair")


@mobile.command("web")
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8787, show_default=True, type=click.IntRange(1, 65535))
@click.option(
    "--allow-network",
    is_flag=True,
    help="Permit binding beyond loopback so a phone on the same network can connect.",
)
def mobile_web(host: str, port: int, allow_network: bool) -> None:
    """Serve the installable mobile web app."""
    from openjarvis.nico.mobile import NicoMobileChat, PairingStore
    from openjarvis.nico.mobile_web import create_mobile_server, is_loopback_host

    config = _config()
    _require_mobile(config)
    pairing = PairingStore(config=config)
    if not pairing.exists():
        raise click.ClickException(
            "No device is paired yet. Run `nico mobile pair` and enter the code "
            "in the app."
        )
    if not is_loopback_host(host) and not allow_network:
        raise click.ClickException(
            f"Refusing to bind {host} without --allow-network: that would expose "
            "NICO to your network. Re-run with --allow-network (the pairing code "
            "is still required) or keep the default loopback host."
        )

    chat = NicoMobileChat(config)
    server = create_mobile_server(chat, pairing, host=host, port=port)
    click.echo("NICO mobile is running.")
    click.echo(f"  On this computer: http://127.0.0.1:{port}/m/")
    if not is_loopback_host(host):
        address = _lan_address()
        if address:
            click.echo(f"  From your phone:  http://{address}:{port}/m/")
        click.echo("  The pairing code is required; traffic is plain HTTP.")
        click.echo(
            "  For access outside this network, wait for `nico mobile` over "
            "Tailscale (Phase 14)."
        )
    click.echo("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        click.echo("\nStopping NICO mobile.")
    finally:
        server.shutdown()
        server.server_close()
        chat.close()


@mobile.command("whatsapp")
@click.option("--account", default="default", show_default=True)
@click.option(
    "--check",
    is_flag=True,
    help="Report configuration and exit without opening the bridge.",
)
def mobile_whatsapp(account: str, check: bool) -> None:
    """Answer allow-listed WhatsApp messages as a NICO chat."""
    from openjarvis.nico.mobile import NicoMobileChat, WhatsAppChatBridge
    from openjarvis.nico.whatsapp import NicoWhatsApp, NicoWhatsAppError

    config = _config()
    _require_mobile(config)
    if not getattr(config.nico, "whatsapp_enabled", False):
        raise click.ClickException(
            "WhatsApp is disabled. Set nico.whatsapp_enabled = true and list "
            "contacts in nico.whatsapp_allowlist."
        )
    try:
        service = NicoWhatsApp()
    except NicoWhatsAppError as exc:
        raise click.ClickException(str(exc)) from exc
    if not service.allowlist:
        raise click.ClickException(
            "The WhatsApp allow-list is empty, so every message would be "
            "ignored. Add your number to nico.whatsapp_allowlist."
        )

    chat = NicoMobileChat(config)
    bridge = WhatsAppChatBridge(chat, service, account=account)
    if check:
        payload = service.status()
        click.echo(f"WhatsApp enabled: {'yes' if payload['enabled'] else 'no'}")
        click.echo(
            f"Allow-listed contacts: {len(payload.get('allowlist') or [])}"
        )
        for item in payload.get("accounts") or []:
            state = "connected" if item.get("connected") else "not connected"
            click.echo(f"  {item['id']} ({item['role']}): {state}")
        click.echo("Inbound messages from other contacts are ignored.")
        chat.close()
        return

    click.echo("Connecting the WhatsApp bridge (scan the QR code if prompted)…")
    try:
        bridge.run()
    except NicoWhatsAppError as exc:
        raise click.ClickException(str(exc)) from exc
    except KeyboardInterrupt:
        click.echo("\nStopping the WhatsApp chat bridge.")
    finally:
        try:
            service.disconnect_all()
        finally:
            chat.close()


__all__ = ["mobile"]
