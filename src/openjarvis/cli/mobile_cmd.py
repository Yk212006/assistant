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
            json.dumps({"status": "paired", "code": created, "path": str(store.path)})
        )
        return
    click.echo("Paired. Enter this code in the NICO mobile app:\n")
    click.echo(f"    {created}\n")
    info = store.status()
    click.echo(
        "Each device exchanges this code once for its own token; list them "
        "with `nico remote devices list`."
    )
    click.echo(
        f"This code enrolls devices for {info['ttl_minutes']} minutes "
        f"(until {info['expires_at']}); after that run "
        "`nico mobile pair --rotate` for a new one."
    )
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
    from openjarvis.nico.remote import DeviceRegistry

    config = _config()
    pairing = PairingStore(config=config)
    chat = NicoMobileChat(config)
    registry = DeviceRegistry(config=config)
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
        payload["devices"] = registry.list()
        payload["active_devices"] = registry.count()
        try:
            payload.update(chat.status())
        except NicoMobileError as exc:
            payload["error"] = str(exc)
    finally:
        registry.close()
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
        if pairing_info.get("expired"):
            click.echo(
                "  EXPIRED — no device can enroll with it. Run "
                "`nico mobile pair --rotate` for a new code."
            )
        else:
            click.echo(f"  expires {pairing_info.get('expires_at', '')}")
    click.echo(f"Conversations: {payload.get('conversations', 0)}")
    click.echo(f"Pending approvals: {payload.get('pending_approvals', 0)}")
    click.echo(f"Device tokens: {payload.get('active_devices', 0)} active")
    whatsapp = payload["whatsapp"]
    contacts = whatsapp["allowlist"]
    click.echo(
        f"WhatsApp chat: {'enabled' if whatsapp['enabled'] else 'disabled'}; "
        f"{len(contacts)} allow-listed contact(s)"
    )
    if not payload["enabled"]:
        click.echo("\nEnable with: nico config set nico.mobile_enabled true")
    elif not pairing_info["paired"]:
        click.echo("\nPair a device with: nico mobile pair")
    elif pairing_info.get("expired"):
        click.echo(
            "\nThe pairing code has expired; replace it with: nico mobile pair --rotate"
        )


@mobile.command("web")
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8787, show_default=True, type=click.IntRange(1, 65535))
@click.option(
    "--allow-network",
    is_flag=True,
    help="Permit binding beyond loopback so a phone on the same network can connect.",
)
@click.option(
    "--tailscale",
    "tailscale_bind",
    is_flag=True,
    help="Bind the detected Tailscale address (tailnet-only, no LAN exposure).",
)
@click.option(
    "--allow-insecure-plaintext",
    is_flag=True,
    help=(
        "Permit a non-loopback bind without TLS; device tokens then travel "
        "in clear text."
    ),
)
def mobile_web(
    host: str,
    port: int,
    allow_network: bool,
    tailscale_bind: bool,
    allow_insecure_plaintext: bool,
) -> None:
    """Serve the installable mobile web app."""
    from openjarvis.nico.mobile import NicoMobileChat, PairingStore
    from openjarvis.nico.mobile_web import create_mobile_server
    from openjarvis.nico.remote import (
        DeviceRegistry,
        evaluate_bind,
        find_tailscale_ipv4,
        tailscale_report,
    )

    config = _config()
    _require_mobile(config)
    pairing = PairingStore(config=config)
    if not pairing.exists():
        raise click.ClickException(
            "No device is paired yet. Run `nico mobile pair` and enter the code "
            "in the app."
        )

    bind_host = host
    if tailscale_bind:
        if host != "127.0.0.1":
            raise click.ClickException(
                "Use either --host or --tailscale, not both: the Tailscale "
                "address is detected for you."
            )
        bind_host = find_tailscale_ipv4()
        if not bind_host:
            report = tailscale_report()
            raise click.ClickException(
                "No Tailscale address was detected. "
                + (report.get("error") or "Install Tailscale and log in first.")
            )

    decision = evaluate_bind(
        bind_host,
        allow_network=allow_network,
        tailscale_only=tailscale_bind
        or bool(getattr(config.nico, "remote_tailscale_only", False)),
    )
    if not decision.allowed:
        raise click.ClickException(decision.reason)
    if decision.warning:
        click.echo(f"Warning: {decision.warning}")

    from openjarvis.nico.tls import TlsError

    chat = NicoMobileChat(config)
    devices = DeviceRegistry(config=config)
    try:
        server = create_mobile_server(
            chat,
            pairing,
            host=decision.host,
            port=port,
            devices=devices,
            allow_insecure_plaintext=allow_insecure_plaintext,
        )
    except TlsError as exc:
        devices.close()
        chat.close()
        raise click.ClickException(str(exc)) from exc

    # Build the assistant in the background so the first request from a phone
    # doesn't pay the one-time system-build cost on the request path.
    def _warm_assistant() -> None:
        try:
            chat._ensure_system()
        except Exception:  # noqa: BLE001 - surfaced on the first real request
            pass

    import threading

    threading.Thread(
        target=_warm_assistant, name="nico-mobile-warmup", daemon=True
    ).start()

    # The printed scheme has to match the listener: presenting an `https://`
    # URL for a plain HTTP socket (or the reverse) sends the phone down the
    # wrong transport and hides whether TLS is actually on.
    scheme = "https" if server.origin.startswith("https://") else "http"
    click.echo("NICO mobile is running.")
    click.echo(f"  On this computer: http://127.0.0.1:{port}/m/")
    if decision.kind != "loopback":
        click.echo(f"  Reachable on:     {scheme}://{decision.host}:{port}/m/")
        if decision.kind == "lan" and not tailscale_bind:
            address = _lan_address()
            if address and address != decision.host:
                click.echo(f"  This machine's LAN IP: {scheme}://{address}:{port}/m/")
        if scheme == "https":
            click.echo("  Each enrolled device presents its own token over HTTPS.")
        else:
            click.echo("  PLAIN HTTP: each device's token is readable on this network.")
    click.echo(f"  Active device tokens: {devices.count()}")
    click.echo("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        click.echo("\nStopping NICO mobile.")
    finally:
        server.shutdown()
        server.server_close()
        devices.close()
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
        click.echo(f"Allow-listed contacts: {len(payload.get('allowlist') or [])}")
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
