"""TLS for NICO's mobile and remote HTTP surfaces.

Tailscale encrypts traffic between tailnet nodes, but the audit correctly
called out that NICO still spoke plain HTTP on the tailnet and that device
authentication is not transport security. This module adds authenticated
server TLS with a certificate the owner controls:

* load an existing certificate/key pair for the server;
* generate a self-signed certificate with the right SANs for a tailnet name,
  ``localhost`` and the LAN address when the owner has no CA;
* describe a certificate before trusting it.

TLS 1.2 is the floor; older protocols are refused. A certificate that cannot be
loaded stops the server instead of silently serving plain HTTP.
"""

from __future__ import annotations

import ipaddress
import ssl
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

__all__ = [
    "TlsError",
    "build_context",
    "create_self_signed",
    "describe_certificate",
    "is_loopback_host",
    "resolve_config_tls",
    "resolve_server_tls",
]


class TlsError(RuntimeError):
    """Raised when a certificate or key cannot be used."""


def build_context(cert_file: Any, key_file: Any) -> ssl.SSLContext:
    """Return a server TLS context, refusing a missing or invalid pair."""
    cert = Path(str(cert_file or "")).expanduser()
    key = Path(str(key_file or "")).expanduser()
    if not cert.is_file():
        raise TlsError(f"TLS certificate not found: {cert}")
    if not key.is_file():
        raise TlsError(f"TLS private key not found: {key}")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.options |= ssl.OP_NO_COMPRESSION
    try:
        context.load_cert_chain(certfile=str(cert), keyfile=str(key))
    except (ssl.SSLError, OSError) as exc:
        raise TlsError(f"Cannot load the TLS certificate/key: {exc}") from exc
    return context


def resolve_config_tls(config: Any) -> Optional[ssl.SSLContext]:
    """Return a context when the NICO config names a certificate pair."""
    nico = getattr(config, "nico", None)
    cert = str(getattr(nico, "tls_cert_file", "") or "").strip()
    key = str(getattr(nico, "tls_key_file", "") or "").strip()
    if not cert and not key:
        return None
    if not cert or not key:
        raise TlsError(
            "Both nico.tls_cert_file and nico.tls_key_file are required for HTTPS."
        )
    return build_context(cert, key)


def resolve_server_tls(config: Any) -> Optional[ssl.SSLContext]:
    """Return a context when the ``[server]`` section names a TLS pair.

    ``jarvis serve`` answers the OpenAI-compatible API, whose ``Authorization``
    header carries the per-install key. A certificate that cannot be loaded
    stops the server instead of quietly serving plain HTTP.
    """
    server = getattr(config, "server", None)
    cert = str(getattr(server, "tls_cert_file", "") or "").strip()
    key = str(getattr(server, "tls_key_file", "") or "").strip()
    if not cert and not key:
        return None
    if not cert or not key:
        raise TlsError(
            "Both server.tls_cert_file and server.tls_key_file are required for HTTPS."
        )
    return build_context(cert, key)


def is_loopback_host(host: Any) -> bool:
    """Return whether *host* only accepts connections from this machine.

    Only a loopback listener can carry a bearer credential in plain HTTP;
    anything else is readable by the network, so callers refuse it unless the
    owner explicitly accepts that exposure.
    """
    text = str(host or "").strip().lower()
    if text in {"", "localhost"}:
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def _san_entries(hosts: Iterable[str], x509: Any) -> List[Any]:
    """Build x509 GeneralName entries for DNS names and IP addresses."""
    entries: List[Any] = []
    seen: set[str] = set()
    for raw in hosts:
        host = str(raw or "").strip()
        if not host or host in seen:
            continue
        seen.add(host)
        try:
            entries.append(x509.IPAddress(ipaddress.ip_address(host)))
        except ValueError:
            entries.append(x509.DNSName(host))
    return entries


def create_self_signed(
    cert_file: Any,
    key_file: Any,
    *,
    hosts: Iterable[str] = ("localhost", "127.0.0.1", "::1"),
    common_name: str = "nico.local",
    days: int = 825,
    force: bool = False,
) -> Dict[str, Any]:
    """Create a self-signed certificate/key pair for the given hostnames."""
    cert_path = Path(str(cert_file)).expanduser()
    key_path = Path(str(key_file)).expanduser()
    if (cert_path.exists() or key_path.exists()) and not force:
        raise TlsError(
            "A certificate or key already exists; pass force=True to replace it."
        )
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
    except ImportError as exc:  # pragma: no cover - declared extra missing
        raise TlsError(
            "Certificate generation needs the `security-signing` extra (cryptography)."
        ) from exc

    hostnames = _san_entries(hosts, x509) or [x509.DNSName("localhost")]
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "NICO"),
            x509.NameAttribute(NameOID.COMMON_NAME, str(common_name)),
        ]
    )
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=max(1, int(days))))
        .add_extension(x509.SubjectAlternativeName(hostnames), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    try:
        key_path.chmod(0o600)
    except OSError:
        pass
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    return {
        "cert_file": str(cert_path),
        "key_file": str(key_path),
        "hosts": [str(item) for item in hosts],
        "not_after": certificate.not_valid_after_utc.isoformat()
        if hasattr(certificate, "not_valid_after_utc")
        else certificate.not_valid_after.isoformat(),
    }


def describe_certificate(cert_file: Any) -> Dict[str, Any]:
    """Return the subject, SANs and validity of a PEM certificate."""
    path = Path(str(cert_file or "")).expanduser()
    if not path.is_file():
        raise TlsError(f"TLS certificate not found: {path}")
    try:
        from cryptography import x509
    except ImportError as exc:  # pragma: no cover
        raise TlsError(
            "Reading a certificate needs the `security-signing` extra."
        ) from exc
    data = x509.load_pem_x509_certificate(path.read_bytes())
    try:
        san = data.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        hosts = [str(item.value) for item in san]
    except x509.ExtensionNotFound:
        hosts = []
    return {
        "subject": data.subject.rfc4514_string(),
        "issuer": data.issuer.rfc4514_string(),
        "serial": format(data.serial_number, "x"),
        "not_before": data.not_valid_before_utc.isoformat(),
        "not_after": data.not_valid_after_utc.isoformat(),
        "hosts": hosts,
        "self_signed": data.subject == data.issuer,
    }
