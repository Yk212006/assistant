"""``nico remote`` — bind policy, Tailscale discovery and device tokens."""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Optional

import click

logger = logging.getLogger("openjarvis.cli.remote")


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


@remote.command("diagnose")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
@click.option(
    "--probe",
    is_flag=True,
    help="Also make live HTTPS requests and check API authentication.",
)
@click.option("--timeout", default=5.0, type=float, show_default=True)
def remote_diagnose(as_json: bool, probe: bool, timeout: float) -> None:
    """Explain why a remote client can or cannot reach this server."""
    from openjarvis.nico.remote import probe_https_api, remote_diagnostics
    from openjarvis.server.auth_middleware import resolve_api_key

    config = _config()
    payload = remote_diagnostics(config)
    ok = bool(payload["ok"])

    if probe:
        api_key = resolve_api_key(config)
        live = probe_https_api(
            payload["probe_host"],
            payload["port"],
            api_key=api_key,
            cert_file=payload["cert_file"],
            timeout=timeout,
        )
        problems = []
        if live["error"]:
            problems.append(live["error"])
        if live["health_status"] != 200:
            problems.append(f"/health returned {live['health_status']!r}")
        if api_key:
            if live["unauthenticated_status"] != 401:
                problems.append(
                    "an unauthenticated /v1/models request was not refused with 401"
                )
            if live["authenticated_status"] != 200:
                problems.append(
                    "an authenticated /v1/models request returned "
                    f"{live['authenticated_status']!r}"
                )
        live["ok"] = not problems and bool(live["reachable"])
        live["problems"] = problems
        payload["probe"] = live
        ok = ok and live["ok"]

    payload["ok"] = ok
    if as_json:
        click.echo(json.dumps(payload, indent=2, ensure_ascii=False))
        if not ok:
            raise click.exceptions.Exit(1)
        return

    for check in payload["checks"]:
        click.echo(f"[{check['status']:<4}] {check['id']}: {check['message']}")
    click.echo(f"\nClient URL: {payload['url']}")
    if probe:
        live = payload["probe"]
        click.echo(f"Live probe: {'ok' if live['ok'] else 'FAILED'}")
        click.echo(
            f"  TLS verified: {live['tls_verified']}; /health: {live['health_status']}"
        )
        click.echo(
            f"  /v1/models unauthenticated: {live['unauthenticated_status']}; "
            f"authenticated: {live['authenticated_status']}"
        )
        for problem in live["problems"]:
            click.echo(f"  {problem}")
    if not ok:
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
        expires = row.get("expires_at") or "never"
        click.echo(
            f"{row['id']}  {state:<8} {row['label']}  last seen: {seen}"
            f"  expires: {expires}"
        )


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

    config = _config()
    registry = _registry(config)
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
    _audit_revocation(config, device_id)
    click.echo(f"Revoked device {device_id}. Its next request will be refused.")


def _audit_revocation(config: Any, device_id: str) -> None:
    """Record the revocation as the owner's own local action.

    No token, digest or pairing code is written, and a failure to audit is
    reported rather than pretending the revocation did not happen — the device
    is already locked out by the time this runs.
    """
    try:
        from openjarvis.nico.maintenance import audit_database_path
        from openjarvis.security.actor import owner_actor
        from openjarvis.security.audit import AuditLogger
        from openjarvis.security.types import SecurityEvent, SecurityEventType

        owner = str(getattr(getattr(config, "nico", None), "user_id", "") or "")
        actor = owner_actor(owner, surface="cli")
        audit = AuditLogger(db_path=audit_database_path(config))
        try:
            audit.log(
                SecurityEvent(
                    event_type=SecurityEventType.DEVICE_REVOKED,
                    timestamp=time.time(),
                    findings=[],
                    content_preview=f"device {device_id}"[:512],
                    action_taken="revoked",
                    **actor.audit_fields(),
                )
            )
        finally:
            audit.close()
    except Exception:  # noqa: BLE001 - the revocation has already happened
        logger.warning("Could not record the device revocation", exc_info=True)


@remote.group("tls")
def tls_group() -> None:
    """Create or inspect the HTTPS certificate used by the mobile and API servers."""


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
        "Mobile server: set nico.tls_cert_file and nico.tls_key_file to these "
        "paths, then restart `nico mobile web`."
    )
    click.echo(
        "API server:    set server.tls_cert_file and server.tls_key_file to "
        "these paths, then restart `jarvis serve`."
    )
    click.echo("Clients must trust this certificate (it is self-signed).")


@tls_group.command("show")
@click.argument("cert_file", required=False, type=click.Path())
def tls_show(cert_file: Optional[str]) -> None:
    """Show the configured certificate's names and validity."""
    from openjarvis.nico.tls import TlsError, describe_certificate

    config = _config()
    path = cert_file or str(
        getattr(config.nico, "tls_cert_file", "")
        or getattr(getattr(config, "server", None), "tls_cert_file", "")
        or ""
    )
    if not path:
        raise click.ClickException(
            "No certificate given and nico.tls_cert_file/server.tls_cert_file "
            "are both empty."
        )
    try:
        info = describe_certificate(path)
    except TlsError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(info, indent=2))


__all__ = ["remote"]
