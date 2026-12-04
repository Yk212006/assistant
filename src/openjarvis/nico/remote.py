"""NICO remote access — bind policy, Tailscale discovery and device tokens.

Phase 14 starts from the same premise as the rest of NICO: nothing is exposed
until the user asks for it, and exposure is never silent.

* :func:`evaluate_bind` decides whether a host is safe to bind. Loopback is
  always local, a Tailscale address (``100.64.0.0/10``) is remote-but-private,
  a LAN address needs an explicit opt-in, and a wildcard bind is never quiet
  about what it means.
* :func:`tailscale_report` reads ``tailscale status --json`` when the CLI is
  installed and otherwise reports the truth ("not installed") instead of
  pretending a private network exists.
* :class:`DeviceRegistry` issues per-device tokens so one phone (or laptop) can
  be revoked without invalidating every other paired device. Only SHA-256
  digests are stored.

No command in this module elevates privileges, opens a tunnel or configures
Tailscale. It reports and enforces; the user still installs and logs in.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from openjarvis.core.paths import get_config_dir

logger = logging.getLogger("openjarvis.nico.remote")

#: Tailscale hands out addresses from the carrier-grade NAT range.
TAILSCALE_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_LOCAL_HOSTS = {"", "localhost", "localhost.localdomain"}
_TOKEN_PREFIX = "nico_"
_TOKEN_RE = re.compile(r"^nico_[A-Za-z0-9_\-]{20,80}$")
_LABEL_RE = re.compile(r"^[\w .@'()\-]{1,64}$")
_TAILSCALE_TIMEOUT = 5.0

#: Default lifetime of one device token. NICO is a personal assistant, so a
#: phone either renews from the app while its token is still valid or enrolls
#: again; no credential stays valid forever. Override with
#: ``nico.device_token_ttl_days``.
DEVICE_TOKEN_TTL_SECONDS = 30 * 24 * 60 * 60
#: Floor for a configured lifetime, so a rounding slip cannot issue a token
#: that is already expired when the response is written.
_MIN_TTL_SECONDS = 60.0


class NicoRemoteError(RuntimeError):
    """Raised when a remote-access request is invalid or refused."""


# ---------------------------------------------------------------------------
# Tailscale and local addresses
# ---------------------------------------------------------------------------


def is_tailscale_address(value: Any) -> bool:
    """Return whether *value* is a Tailscale IPv4 address."""
    try:
        address = ipaddress.ip_address(str(value or "").strip())
    except ValueError:
        return False
    if address.version != 4:
        return False
    return address in TAILSCALE_NETWORK


def tailscale_report(
    *,
    runner: Optional[Callable[[Sequence[str]], str]] = None,
    executable: Optional[str] = None,
) -> Dict[str, Any]:
    """Return what Tailscale reports on this machine, without guessing.

    ``runner`` is injectable so the parser is testable without Tailscale. A
    missing CLI is reported as ``installed: False``; a CLI that cannot answer
    keeps its error text so the user can see why.
    """
    binary = executable or shutil.which("tailscale") or ""
    report: Dict[str, Any] = {
        "installed": bool(binary),
        "state": "not-installed" if not binary else "unknown",
        "hostname": "",
        "dns_name": "",
        "ips": [],
        "error": "",
    }
    if not binary:
        report["error"] = (
            "Tailscale is not installed. Install it and log in on both devices "
            "before binding NICO to a tailnet address."
        )
        return report

    def _default_runner(argv: Sequence[str]) -> str:
        completed = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=_TAILSCALE_TIMEOUT,
            check=False,
        )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()
            raise NicoRemoteError(
                f"`tailscale status` exited {completed.returncode}: {detail[:200]}"
            )
        return completed.stdout

    run = runner or _default_runner
    try:
        raw = run([binary, "status", "--json"])
        payload = json.loads(raw or "{}")
    except FileNotFoundError:
        report["state"] = "not-installed"
        report["error"] = "The tailscale executable disappeared."
        return report
    except (NicoRemoteError, subprocess.SubprocessError) as exc:
        report["state"] = "error"
        report["error"] = str(exc)
        return report
    except (ValueError, TypeError) as exc:
        report["state"] = "error"
        report["error"] = f"Tailscale returned unreadable status: {exc}"
        return report

    self_info = payload.get("Self") or {}
    ips = [str(ip) for ip in (self_info.get("TailscaleIPs") or [])]
    report["state"] = str(payload.get("BackendState") or "unknown")
    report["hostname"] = str(self_info.get("HostName") or "")
    # MagicDNS name (trailing dot trimmed) lets clients use a stable name even
    # when Tailscale hands this machine a new 100.x address.
    report["dns_name"] = str(self_info.get("DNSName") or "").strip().rstrip(".")
    report["ips"] = ips
    if report["state"] != "Running":
        report["error"] = (
            f"Tailscale is {report['state']}; the tailnet is not reachable."
        )
    return report


def local_addresses() -> List[str]:
    """Return this machine's own IPv4 addresses (best effort, no network I/O)."""
    import socket

    addresses: List[str] = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            address = str(info[4][0])
            if address not in addresses:
                addresses.append(address)
    except OSError as exc:  # pragma: no cover - depends on host resolution
        logger.debug("Could not enumerate local addresses: %s", exc)
    return addresses


def find_tailscale_ipv4(report: Optional[Dict[str, Any]] = None) -> str:
    """Return the first Tailscale IPv4 address, or an empty string."""
    data = report if report is not None else tailscale_report()
    for value in data.get("ips") or []:
        if is_tailscale_address(value):
            return str(value).strip()
    if data.get("installed") and data.get("state") != "Running":
        return ""
    for value in local_addresses():
        if is_tailscale_address(value):
            return value
    return ""


# ---------------------------------------------------------------------------
# Bind policy
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BindDecision:
    """Whether a host may be bound, and what the user should know about it."""

    allowed: bool
    host: str
    kind: str
    reason: str
    warning: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "allowed": self.allowed,
            "host": self.host,
            "kind": self.kind,
            "reason": self.reason,
            "warning": self.warning,
        }


def evaluate_bind(
    host: Any,
    *,
    allow_network: bool = False,
    tailscale_only: bool = False,
    report: Optional[Dict[str, Any]] = None,
) -> BindDecision:
    """Decide whether *host* may be bound under the current policy.

    Loopback is always allowed. ``tailscale_only`` restricts remote binds to a
    detected tailnet address. A LAN address needs ``allow_network``. A wildcard
    bind is refused unless ``allow_network`` was explicit, and even then it
    carries a warning naming what it exposes.
    """
    raw = str(host or "").strip()
    lowered = raw.lower()
    if lowered in _LOCAL_HOSTS:
        return BindDecision(True, "127.0.0.1", "loopback", "loopback only")

    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return BindDecision(
            False,
            raw,
            "invalid",
            f"{raw!r} is not a loopback address or an IP address. Use an "
            "explicit address so the exposure is unambiguous.",
        )

    if address.is_loopback:
        return BindDecision(True, str(address), "loopback", "loopback only")

    if address.is_unspecified:
        if not allow_network:
            return BindDecision(
                False,
                str(address),
                "wildcard",
                "Refusing a wildcard bind: it would expose NICO on every "
                "interface. Pass --allow-network, or bind a specific address "
                "or --tailscale.",
            )
        return BindDecision(
            True,
            str(address),
            "wildcard",
            "explicit --allow-network",
            warning=(
                "Binding every interface. NICO is reachable from any network "
                "this machine joins, including public Wi-Fi."
            ),
        )

    tailscale_ips = [str(ip) for ip in (report or {}).get("ips") or []]
    is_tailscale = is_tailscale_address(address)
    if is_tailscale and tailscale_ips and str(address) not in tailscale_ips:
        return BindDecision(
            False,
            str(address),
            "tailscale",
            f"{address} looks like a tailnet address but Tailscale does not "
            "report it on this machine.",
        )

    if tailscale_only:
        if not is_tailscale:
            return BindDecision(
                False,
                str(address),
                "tailscale",
                "Tailscale-only mode requires a 100.64.0.0/10 address; "
                f"{address} is not one.",
            )
        return BindDecision(True, str(address), "tailscale", "tailnet-only bind")

    if is_tailscale:
        return BindDecision(True, str(address), "tailscale", "tailnet address")

    if not allow_network:
        return BindDecision(
            False,
            str(address),
            "lan",
            "Refusing to bind a LAN address without --allow-network: that "
            "exposes NICO to your local network. Use --tailscale for a "
            "tailnet-only bind.",
        )
    return BindDecision(
        True,
        str(address),
        "lan",
        "explicit --allow-network",
        warning="Binding a LAN address; NICO is reachable by every device on it.",
    )


# ---------------------------------------------------------------------------
# Live bind monitoring and diagnostics
# ---------------------------------------------------------------------------


class TailnetBindWatcher:
    """Detect a bound tailnet address disappearing and ask the server to stop.

    Tailscale can hand a machine a new ``100.x`` address (re-auth, key expiry,
    a moved node) while the listener keeps the old one and silently becomes
    unreachable. This watcher re-reads Tailscale's own status on an interval
    and, after a few consecutive misses, requests shutdown so a supervisor can
    restart the server against the current address. A single miss is treated
    as a transient blip and only logged.

    ``probe`` is injectable so the policy is testable without Tailscale, and
    ``run`` waits on an event instead of sleeping, so stopping is immediate.
    """

    def __init__(
        self,
        host: Any,
        *,
        probe: Optional[Callable[[], Dict[str, Any]]] = None,
        interval: float = 30.0,
        threshold: int = 3,
    ) -> None:
        self.host = str(host or "").strip()
        self._probe = probe or tailscale_report
        self._interval = max(1.0, float(interval))
        self._threshold = max(1, int(threshold))
        self._misses = 0
        self.triggered = False
        self.last_current = ""
        self.last_error = ""

    def observe(self) -> bool:
        """Check once; return whether the bound address is still advertised."""
        try:
            report = self._probe()
        except Exception as exc:  # noqa: BLE001 - a probe failure is a miss
            self.last_error = str(exc)
            report = {"installed": True, "state": "error", "ips": []}
        self.last_error = str(report.get("error") or "")
        addresses = [
            str(value)
            for value in report.get("ips") or []
            if is_tailscale_address(value)
        ]
        self.last_current = addresses[0] if addresses else ""
        if self.host in addresses:
            if self._misses:
                logger.info("Tailnet address %s is advertised again", self.host)
            self._misses = 0
            return True

        self._misses += 1
        if self._misses == 1:
            current = f" (current: {self.last_current})" if self.last_current else ""
            logger.warning(
                "Tailnet address %s is no longer advertised%s; a supervisor "
                "will be asked to rebind after %d consecutive misses",
                self.host,
                current,
                self._threshold,
            )
        if self._misses >= self._threshold and not self.triggered:
            self.triggered = True
            logger.error(
                "Tailnet address %s disappeared%s; stopping the listener so it "
                "can be restarted on the current address",
                self.host,
                f" (now {self.last_current})" if self.last_current else "",
            )
        return False

    def run(
        self,
        stop_event: threading.Event,
        request_shutdown: Callable[[], None],
    ) -> None:
        """Watch until *stop_event* is set or the address is declared lost."""
        while not stop_event.wait(self._interval):
            if self.observe():
                continue
            if self.triggered:
                request_shutdown()
                return


def probe_https_api(
    host: str,
    port: int,
    *,
    api_key: str = "",
    cert_file: str = "",
    timeout: float = 5.0,
) -> Dict[str, Any]:
    """Make real HTTPS requests to a running NICO API and report what happened.

    ``/health`` proves reachability and certificate validation, ``/v1/models``
    without a key proves the API rejects anonymous callers, and the same route
    with the key proves the credential works. The configured certificate is
    used as the trust anchor (NICO's default certificate is self-signed).
    """
    import http.client
    import ssl

    result: Dict[str, Any] = {
        "reachable": False,
        "tls_verified": False,
        "health_status": None,
        "unauthenticated_status": None,
        "authenticated_status": None,
        "error": "",
    }
    context = ssl.create_default_context()
    if cert_file:
        try:
            context.load_verify_locations(cafile=str(cert_file))
        except (OSError, ssl.SSLError) as exc:
            result["error"] = f"Cannot load {cert_file} as a trust anchor: {exc}"
            return result

    def _get(path: str, key: str) -> int:
        connection = http.client.HTTPSConnection(
            host, int(port), context=context, timeout=timeout
        )
        try:
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            response.read(4096)
            return int(response.status)
        finally:
            connection.close()

    try:
        result["health_status"] = _get("/health", "")
        result["tls_verified"] = True
        result["reachable"] = True
        result["unauthenticated_status"] = _get("/v1/models", "")
        if api_key:
            result["authenticated_status"] = _get("/v1/models", api_key)
    except ssl.SSLError as exc:
        result["error"] = (
            f"TLS verification failed: {exc}. Use the certificate this server "
            "serves as --cert-file, or add its names to the certificate."
        )
    except OSError as exc:
        result["error"] = f"Connection failed: {exc}"
    return result


def remote_diagnostics(
    config: Any = None,
    *,
    report: Optional[Dict[str, Any]] = None,
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Explain whether a remote client can reach and authenticate to NICO.

    Returns typed checks (``ok`` / ``warn`` / ``fail``) plus the address a
    client should use. Nothing is probed here: the CLI's ``--probe`` performs
    the live request, so this stays usable while the server is stopped.
    """
    from openjarvis.nico.tls import TlsError, build_context, describe_certificate

    nico = getattr(config, "nico", None)
    server_cfg = getattr(config, "server", None)
    host = str(getattr(server_cfg, "host", "") or "127.0.0.1")
    try:
        port = int(getattr(server_cfg, "port", 8000) or 8000)
    except (TypeError, ValueError):
        port = 8000
    tailscale_only = bool(getattr(nico, "remote_tailscale_only", False))
    cert_file = str(getattr(server_cfg, "tls_cert_file", "") or "").strip()
    key_file = str(getattr(server_cfg, "tls_key_file", "") or "").strip()

    tailscale = report if report is not None else tailscale_report()
    tailnet_ip = find_tailscale_ipv4(tailscale)
    dns_name = str(tailscale.get("dns_name") or "")
    hostname = str(tailscale.get("hostname") or "")
    checks: List[Dict[str, Any]] = []

    def add(check_id: str, status: str, message: str) -> None:
        checks.append({"id": check_id, "status": status, "message": message})

    # 1. Tailscale availability.
    if not tailscale.get("installed"):
        add(
            "tailscale",
            "fail" if tailscale_only else "warn",
            str(tailscale.get("error") or "Tailscale is not installed."),
        )
    elif str(tailscale.get("state")) != "Running":
        add(
            "tailscale",
            "fail" if tailscale_only else "warn",
            f"Tailscale is {tailscale.get('state')}; the tailnet is not reachable."
            + (f" {tailscale.get('error')}" if tailscale.get("error") else ""),
        )
    elif not tailnet_ip:
        add(
            "tailscale",
            "fail" if tailscale_only else "warn",
            "Tailscale is running but reports no IPv4 tailnet address.",
        )
    else:
        add(
            "tailscale",
            "ok",
            f"{tailscale.get('state')} on {hostname or 'this machine'}; "
            f"tailnet IPv4 {tailnet_ip}" + (f" ({dns_name})" if dns_name else ""),
        )

    # 2. Bind plan. allow_network only classifies here; exposure is reported.
    decision = evaluate_bind(
        host,
        allow_network=True,
        tailscale_only=tailscale_only,
        report=tailscale,
    )
    remote = True
    if not decision.allowed:
        add("bind", "fail", decision.reason)
        remote = True
    elif decision.kind == "loopback":
        remote = False
        add(
            "bind",
            "warn" if tailnet_ip else "ok",
            "The server binds loopback only; a phone or laptop on the tailnet "
            "cannot reach it. Run `jarvis serve --tailscale`.",
        )
    elif decision.kind == "tailscale":
        add("bind", "ok", f"Tailnet-only bind on {decision.host}.")
    elif decision.kind == "wildcard":
        add(
            "bind",
            "warn",
            f"Wildcard bind {decision.host}: reachable from every network this "
            "machine joins, not just the tailnet.",
        )
    else:
        add(
            "bind",
            "warn",
            f"LAN bind {decision.host}: reachable by every device on that LAN.",
        )

    # 3. Transport encryption and certificate coverage.
    if not cert_file and not key_file:
        add(
            "tls",
            "fail" if remote else "ok",
            "No server certificate configured; remote clients would send the "
            "API key in clear text."
            if remote
            else "Plain HTTP on loopback only; no certificate needed.",
        )
    elif not cert_file or not key_file:
        add(
            "tls",
            "fail",
            "Both server.tls_cert_file and server.tls_key_file are required.",
        )
    else:
        try:
            build_context(cert_file, key_file)
            info = describe_certificate(cert_file)
        except TlsError as exc:
            add("tls", "fail", str(exc))
        else:
            names = [str(item) for item in info.get("hosts") or []]
            needed = [value for value in (tailnet_ip, dns_name, hostname) if value]
            covered = [value for value in needed if value in names]
            if needed and not covered:
                add(
                    "tls",
                    "fail",
                    f"The certificate names {names} do not cover {needed}; "
                    "clients will reject it. Regenerate it with "
                    "`nico remote tls generate --host <address> --host <name>`.",
                )
            else:
                add(
                    "tls",
                    "ok",
                    f"TLS certificate loads (TLS 1.2+) and covers "
                    f"{', '.join(covered) or names or 'its configured names'}.",
                )

    # 4. Authentication.
    from openjarvis.server.auth_middleware import resolve_api_key

    key = resolve_api_key(config) if api_key is None else str(api_key or "")
    if key:
        add("auth", "ok", "An API key is configured; /v1/* requires a Bearer token.")
    else:
        add(
            "auth",
            "fail" if remote else "warn",
            "No API key configured; a remote bind is refused at startup. Run "
            "`jarvis auth generate-key` and set OPENJARVIS_API_KEY.",
        )

    # 5. The address a client should use.
    scheme = "https" if cert_file else "http"
    client_host = tailnet_ip
    if not client_host:
        try:
            unspecified = ipaddress.ip_address(host).is_unspecified
        except ValueError:
            unspecified = host in ("", "localhost")
        client_host = "127.0.0.1" if unspecified or not remote else host
    url = f"{scheme}://{client_host}:{port}"
    add("url", "warn" if not tailnet_ip and remote else "ok", f"Client URL: {url}")

    return {
        "ok": not any(check["status"] == "fail" for check in checks),
        "checks": checks,
        "tailscale": tailscale,
        "tailnet_ipv4": tailnet_ip,
        "dns_name": dns_name,
        "host": host,
        "port": port,
        "probe_host": client_host,
        "url": url,
        "cert_file": cert_file,
        "tls_enabled": bool(cert_file),
    }


# ---------------------------------------------------------------------------
# Device tokens
# ---------------------------------------------------------------------------


def device_registry_path(config: Any = None) -> Path:
    """Return the device registry path for *config*."""
    nico = getattr(config, "nico", None) if config is not None else None
    configured = str(getattr(nico, "device_registry_file", "") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return get_config_dir() / "nico_devices.db"


def device_token_ttl_seconds(config: Any = None) -> float:
    """Return the configured device-token lifetime in seconds.

    ``nico.device_token_ttl_days`` is the owner-facing knob. An unreadable or
    non-positive value falls back to the default rather than issuing a token
    without an expiry, so a typo shortens access instead of extending it
    indefinitely.
    """
    nico = getattr(config, "nico", None) if config is not None else None
    try:
        days = float(getattr(nico, "device_token_ttl_days", 0) or 0)
    except (TypeError, ValueError):
        days = 0.0
    if days <= 0:
        return DEVICE_TOKEN_TTL_SECONDS
    return max(days * 24 * 60 * 60, _MIN_TTL_SECONDS)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _now_iso(moment: Optional[float] = None) -> str:
    stamp = time.time() if moment is None else moment
    return datetime.fromtimestamp(stamp, tz=timezone.utc).isoformat()


def _parse_iso(value: Any) -> Optional[float]:
    """Return *value* as a POSIX timestamp, or ``None`` when unreadable."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


class DeviceRegistry:
    """Per-device access tokens stored as digests in SQLite.

    Tokens are shown once, at issue time. Revoking one device leaves the
    others working, which is the point of having this in addition to a single
    pairing code.
    """

    def __init__(
        self,
        db_path: Optional[Any] = None,
        *,
        config: Any = None,
        clock: Callable[[], float] = time.time,
        ttl_seconds: Optional[float] = None,
    ) -> None:
        self._db_path = (
            Path(db_path) if db_path is not None else device_registry_path(config)
        )
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        resolved_ttl = ttl_seconds if ttl_seconds else device_token_ttl_seconds(config)
        self._ttl_seconds = (
            float(resolved_ttl) if float(resolved_ttl) > 0 else DEVICE_TOKEN_TTL_SECONDS
        )
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self._db_path), check_same_thread=False, timeout=30.0
        )
        try:
            os.chmod(self._db_path, 0o600)
        except OSError:  # pragma: no cover - Windows best effort
            pass
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout = 30000")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS devices (
                id TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                last_seen TEXT NOT NULL DEFAULT '',
                revoked_at TEXT NOT NULL DEFAULT '',
                expires_at TEXT NOT NULL DEFAULT ''
            );
            """
        )
        self._conn.commit()
        self._migrate()

    def _migrate(self) -> None:
        """Add ``expires_at`` to a database created before P0-2.

        Migrated rows keep ``expires_at = ''``, which :meth:`inspect` reports as
        expired: an unknown lifetime is not evidence of a long one, so the
        device enrolls again. Nothing else about the row is rewritten, and the
        pairing code is untouched.
        """
        with self._lock:
            columns = {
                str(row[1]) for row in self._conn.execute("PRAGMA table_info(devices)")
            }
            if "expires_at" in columns:
                return
            self._conn.execute(
                "ALTER TABLE devices ADD COLUMN expires_at TEXT NOT NULL DEFAULT ''"
            )
            self._conn.commit()
        logger.info(
            "nico_devices.db predates token expiry; added expires_at. Existing "
            "device tokens now require re-enrollment."
        )

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def ttl_seconds(self) -> float:
        return self._ttl_seconds

    def issue(self, label: Any = "") -> Dict[str, Any]:
        """Create a device token and return it once, with its metadata."""
        text = str(label or "").strip()
        if not text:
            text = "device"
        if not _LABEL_RE.fullmatch(text):
            raise NicoRemoteError(
                "A device label may use letters, digits, spaces and '. _ @ - ()'"
                " (1-64 characters)."
            )
        token = _TOKEN_PREFIX + secrets.token_urlsafe(24)
        if not _TOKEN_RE.fullmatch(token):  # pragma: no cover - token_urlsafe shape
            raise NicoRemoteError("Could not generate a device token.")
        device_id = secrets.token_hex(8)
        issued = self._clock()
        created = _now_iso(issued)
        expires = _now_iso(issued + self._ttl_seconds)
        with self._lock:
            self._conn.execute(
                "INSERT INTO devices(id, label, token_hash, created_at, expires_at)"
                " VALUES(?, ?, ?, ?, ?)",
                (device_id, text, _hash_token(token), created, expires),
            )
            self._conn.commit()
        logger.info("Issued a token for device %s", device_id)
        return {
            "id": device_id,
            "label": text,
            "token": token,
            "created_at": created,
            "expires_at": expires,
        }

    def _row(self, digest: str) -> Any:
        with self._lock:
            return self._conn.execute(
                "SELECT id, label, token_hash, created_at, revoked_at, expires_at"
                " FROM devices WHERE token_hash = ?",
                (digest,),
            ).fetchone()

    def _is_expired(self, expires_at: Any) -> bool:
        deadline = _parse_iso(expires_at)
        if deadline is None:
            # No recorded lifetime — a row from before P0-2, or a corrupted
            # value — counts as expired: fail closed and let the device enroll.
            return True
        return self._clock() >= deadline

    def inspect(self, token: Any) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Classify *token* without changing any state.

        Returns ``(state, device)`` with state ``ok``, ``expired``, ``revoked``
        or ``unknown``. The distinction exists so a phone can be told to enroll
        again instead of being shown a guess-failure message, and it never
        carries a digest or a plaintext token.
        """
        candidate = str(token or "").strip()
        if not _TOKEN_RE.fullmatch(candidate):
            return "unknown", None
        digest = _hash_token(candidate)
        row = self._row(digest)
        if row is None or not hmac.compare_digest(str(row[2]), digest):
            return "unknown", None
        device = {
            "id": row[0],
            "label": row[1],
            "created_at": row[3],
            "expires_at": row[5],
        }
        if row[4]:
            return "revoked", device
        if self._is_expired(row[5]):
            return "expired", device
        return "ok", device

    def verify(self, token: Any) -> Optional[Dict[str, Any]]:
        """Return the device for *token*, or ``None`` unless it is usable.

        Expired tokens are refused exactly like unknown or revoked ones, so a
        caller that only needs "may this request proceed" cannot accidentally
        treat an expired credential as live.
        """
        state, device = self.inspect(token)
        if state != "ok" or device is None:
            return None
        seen = _now_iso(self._clock())
        with self._lock:
            self._conn.execute(
                "UPDATE devices SET last_seen = ? WHERE id = ?", (seen, device["id"])
            )
            self._conn.commit()
        return {**device, "last_seen": seen}

    def renew(self, device_id: Any, token: Any) -> Dict[str, Any]:
        """Rotate the token of the device that presented *token*.

        The id comes from the authenticated request, and the update is pinned to
        the presented digest, so a body field cannot rotate another device. A
        refusal writes nothing, leaving the working credential in place, and the
        old token stops matching the instant the single UPDATE commits.
        """
        ident = str(device_id or "").strip()
        state, device = self.inspect(token)
        if state != "ok" or device is None:
            raise NicoRemoteError("That device token cannot be renewed.")
        if not ident or device["id"] != ident:
            raise NicoRemoteError("A device may renew only its own token.")
        presented = str(token or "").strip()
        fresh = _TOKEN_PREFIX + secrets.token_urlsafe(24)
        issued = self._clock()
        expires = _now_iso(issued + self._ttl_seconds)
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE devices SET token_hash = ?, expires_at = ?, last_seen = ?"
                " WHERE id = ? AND token_hash = ? AND revoked_at = ''",
                (
                    _hash_token(fresh),
                    expires,
                    _now_iso(issued),
                    ident,
                    _hash_token(presented),
                ),
            )
            self._conn.commit()
        if not cursor.rowcount:
            raise NicoRemoteError(
                "That device token could not be renewed; enroll the device again."
            )
        logger.info("Rotated the token for device %s", ident)
        return {
            "id": ident,
            "label": device["label"],
            "token": fresh,
            "created_at": device["created_at"],
            "expires_at": expires,
        }

    def list(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, label, created_at, last_seen, revoked_at, expires_at"
                " FROM devices ORDER BY created_at DESC"
            ).fetchall()
        return [
            {
                "id": row[0],
                "label": row[1],
                "created_at": row[2],
                "last_seen": row[3],
                "revoked": bool(row[4]),
                "revoked_at": row[4],
                "expires_at": row[5],
                "expired": self._is_expired(row[5]),
            }
            for row in rows
        ]

    def revoke(self, device_id: Any) -> bool:
        ident = str(device_id or "").strip()
        if not ident:
            raise NicoRemoteError("A device id is required.")
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE devices SET revoked_at = ? WHERE id = ? AND revoked_at = ''",
                (_now_iso(self._clock()), ident),
            )
            self._conn.commit()
        return bool(cursor.rowcount)

    def count(self, *, active_only: bool = True) -> int:
        """Count devices, excluding revoked and (by default) expired ones.

        "Active" means "would authenticate right now": a revoked row and a row
        past its lifetime are both unable to do that, so neither is counted.
        """
        if not active_only:
            with self._lock:
                return int(
                    self._conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
                )
        with self._lock:
            rows = self._conn.execute(
                "SELECT expires_at FROM devices WHERE revoked_at = ''"
            ).fetchall()
        return sum(1 for row in rows if not self._is_expired(row[0]))

    def close(self) -> None:
        with self._lock:
            self._conn.close()


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


def remote_status(
    config: Any = None,
    *,
    registry: Optional[DeviceRegistry] = None,
    report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Summarise remote-access readiness without opening any listener."""
    from openjarvis.nico.mobile import PairingStore

    owns_registry = registry is None
    devices = registry or DeviceRegistry(config=config)
    try:
        pairing = PairingStore(config=config)
        tailscale = report if report is not None else tailscale_report()
        nico = getattr(config, "nico", None) if config is not None else None
        return {
            "tailscale": tailscale,
            "tailscale_bind": find_tailscale_ipv4(tailscale),
            "local_addresses": local_addresses(),
            "tailscale_only": bool(getattr(nico, "remote_tailscale_only", False)),
            "pairing": pairing.status(),
            "devices": devices.list(),
            "active_devices": devices.count(),
            "device_registry": str(devices.db_path),
        }
    finally:
        if owns_registry:
            devices.close()


__all__ = [
    "BindDecision",
    "DEVICE_TOKEN_TTL_SECONDS",
    "DeviceRegistry",
    "NicoRemoteError",
    "TAILSCALE_NETWORK",
    "TailnetBindWatcher",
    "device_registry_path",
    "device_token_ttl_seconds",
    "evaluate_bind",
    "find_tailscale_ipv4",
    "is_tailscale_address",
    "local_addresses",
    "probe_https_api",
    "remote_diagnostics",
    "remote_status",
    "tailscale_report",
]
