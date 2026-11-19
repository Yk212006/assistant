"""``nico remote`` — bind policy, Tailscale discovery and device tokens."""

from __future__ import annotations

import json
from typing import Any, Optional

import click


def _config() -> Any:
    from openjarvis.core.config import load_config
    from openjarvis.nico.profile import NicoConfigurationError

    try:
        return load_config()
    except NicoConfigurationError as exc:
        raise click.ClickException(str(exc)) from exc


def _registry(config: Any) -> Any:
    from openjarvis.nico.remote import DeviceRegistry

    return DeviceRegistry(config=config)


@click.group("remote")
def remote() -> None:
    """Check remote-access safety and manage per-device tokens."""


@remote.command("status")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def remote_status_cmd(as_json: bool) -> None:
    """Report Tailscale, bind addresses, pairing and device tokens."""
    from openjarvis.nico.remote import remote_status

    config = _config()
    payload = remote_status(config)
    if as_json:
        click.echo(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    tailscale = payload["tailscale"]
    if not tailscale["installed"]:
        click.echo("Tailscale: not installed")
    elif tailscale.get("error"):
        click.echo(f"Tailscale: {tailscale['state']} ({tailscale['error']})")
    else:
        click.echo(f"Tailscale: {tailscale['state']} on {tailscale['hostname']}")
        for address in tailscale.get("ips") or []:
            marker = " (IPv4)" if payload["tailscale_bind"] == address else ""
            click.echo(f"  {address}{marker}")

    click.echo(
        "Tailnet-only binds: "
        + ("required" if payload["tailscale_only"] else "optional")
    )
    click.echo(
        "Local addresses: " + (", ".join(payload["local_addresses"]) or "none detected")
    )
    pairing = payload["pairing"]
    click.echo("Mobile pairing: " + ("paired" if pairing["paired"] else "not paired"))
    devices = payload["devices"]
    click.echo(f"Device tokens: {payload['active_devices']} active")
    for device in devices:
        state = "revoked" if device["revoked"] else "active"
        click.echo(f"  {device['id']}  {device['label']} ({state})")
    if not tailscale["installed"]:
        click.echo(
            "\nInstall Tailscale on this machine and the phone, then use "
            "`nico mobile web --tailscale`."
        )


@remote.command("check")
@click.option("--host", required=True, help="Address you intend to bind.")
@click.option("--allow-network", is_flag=True, help="Permit a LAN bind.")
@click.option("--tailscale-only", is_flag=True, help="Require a tailnet address.")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def remote_check(
    host: str, allow_network: bool, tailscale_only: bool, as_json: bool
) -> None:
    """Explain whether an address may be bound, without binding it."""
    from openjarvis.nico.remote import evaluate_bind, tailscale_report

    _config()
    decision = evaluate_bind(
        host,
        allow_network=allow_network,
        tailscale_only=tailscale_only,
        report=tailscale_report(),
    )
    if as_json:
        click.echo(json.dumps(decision.to_dict(), indent=2))
        if not decision.allowed:
            raise click.exceptions.Exit(1)
        return
    verdict = "allowed" if decision.allowed else "REFUSED"
    click.echo(f"{verdict}: {decision.host} ({decision.kind}) — {decision.reason}")
    if decision.warning:
        click.echo(f"Warning: {decision.warning}")
    if not decision.allowed:
        raise click.exceptions.Exit(1)


@remote.group("devices")
def devices() -> None:
    """Issue and revoke per-device access tokens."""


@devices.command("list")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def devices_list(as_json: bool) -> None:
    """List issued tokens (never the tokens themselves)."""
    registry = _registry(_config())
    try:
        rows = registry.list()
    finally:
        registry.close()
    if as_json:
        click.echo(json.dumps(rows, indent=2))
        return
    if not rows:
        click.echo("No device tokens have been issued.")
        return
    for row in rows:
        state = "revoked" if row["revoked"] else "active"
        seen = row["last_seen"] or "never"
        click.echo(f"{row['id']}  {state:<8} {row['label']}  last seen: {seen}")


@devices.command("issue")
@click.argument("label")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def devices_issue(label: str, as_json: bool) -> None:
    """Create a token for one device and show it once."""
    from openjarvis.nico.remote import NicoRemoteError

    registry = _registry(_config())
    try:
        issued = registry.issue(label)
    except NicoRemoteError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        registry.close()
    if as_json:
        click.echo(json.dumps(issued, indent=2))
        return
    click.echo(f"Device '{issued['label']}' issued ({issued['id']}).")
    click.echo("\nEnter this token in the NICO mobile app instead of the code:\n")
    click.echo(f"    {issued['token']}\n")
    click.echo("It is stored only as a digest and cannot be shown again.")
    click.echo(f"Revoke it with: nico remote devices revoke {issued['id']}")


@devices.command("revoke")
@click.argument("device_id")
def devices_revoke(device_id: str) -> None:
    """Revoke one device without touching the others."""
    from openjarvis.nico.remote import NicoRemoteError

    registry = _registry(_config())
    try:
        revoked = registry.revoke(device_id)
    except NicoRemoteError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        registry.close()
    if not revoked:
        raise click.ClickException(
            f"No active device with id {device_id!r}. Use `nico remote devices "
            "list` to see them."
        )
    click.echo(f"Revoked device {device_id}. Its next request will be refused.")


@remote.group("tls")
def tls_group() -> None:
    """Create or inspect the HTTPS certificate used by the mobile server."""


@tls_group.command("generate")
@click.option("--out-dir", default=None, help="Directory for cert.pem and key.pem.")
@click.option("--host", "hosts", multiple=True, help="DNS name or IP for the SAN.")
@click.option("--force", is_flag=True)
def tls_generate(out_dir: Optional[str], hosts: tuple[str, ...], force: bool) -> None:
    """Generate a self-signed certificate for this machine."""
    from pathlib import Path

    from openjarvis.nico.tls import TlsError, create_self_signed

    target = Path(out_dir).expanduser() if out_dir else None
    if target is None:
        click.echo(
            "Give --out-dir so the certificate lands where you can inspect it.",
            err=True,
        )
        raise SystemExit(1)
    names = list(hosts) or ["localhost", "127.0.0.1", "::1"]
    try:
        result = create_self_signed(
            target / "cert.pem", target / "key.pem", hosts=names, force=force
        )
    except TlsError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Certificate: {result['cert_file']}")
    click.echo(f"Key:         {result['key_file']}")
    click.echo(
        "Set nico.tls_cert_file and nico.tls_key_file to these paths, then "
        "restart the mobile server. Devices must trust this certificate."
    )


@tls_group.command("show")
@click.argument("cert_file", required=False, type=click.Path())
def tls_show(cert_file: Optional[str]) -> None:
    """Show the configured certificate's names and validity."""
    from openjarvis.nico.tls import TlsError, describe_certificate

    path = cert_file or str(getattr(_config().nico, "tls_cert_file", "") or "")
    if not path:
        raise click.ClickException(
            "No certificate given and nico.tls_cert_file is empty."
        )
    try:
        info = describe_certificate(path)
    except TlsError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(info, indent=2))


__all__ = ["remote"]
