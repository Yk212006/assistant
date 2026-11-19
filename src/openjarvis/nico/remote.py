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
from typing import Any, Callable, Dict, List, Optional, Sequence

from openjarvis.core.paths import get_config_dir

logger = logging.getLogger("openjarvis.nico.remote")

#: Tailscale hands out addresses from the carrier-grade NAT range.
TAILSCALE_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_LOCAL_HOSTS = {"", "localhost", "localhost.localdomain"}
_TOKEN_PREFIX = "nico_"
_TOKEN_RE = re.compile(r"^nico_[A-Za-z0-9_\-]{20,80}$")
_LABEL_RE = re.compile(r"^[\w .@'()\-]{1,64}$")
_TAILSCALE_TIMEOUT = 5.0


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
        return BindDecision(
            True, str(address), "tailscale", "tailnet-only bind"
        )

    if is_tailscale:
        return BindDecision(
            True, str(address), "tailscale", "tailnet address"
        )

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
# Device tokens
# ---------------------------------------------------------------------------


def device_registry_path(config: Any = None) -> Path:
    """Return the device registry path for *config*."""
    nico = getattr(config, "nico", None) if config is not None else None
    configured = str(getattr(nico, "device_registry_file", "") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return get_config_dir() / "nico_devices.db"


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _now_iso(moment: Optional[float] = None) -> str:
    stamp = time.time() if moment is None else moment
    return datetime.fromtimestamp(stamp, tz=timezone.utc).isoformat()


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
    ) -> None:
        self._db_path = (
            Path(db_path) if db_path is not None else device_registry_path(config)
        )
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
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
                revoked_at TEXT NOT NULL DEFAULT ''
            );
            """
        )
        self._conn.commit()

    @property
    def db_path(self) -> Path:
        return self._db_path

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
        created = _now_iso(self._clock())
        with self._lock:
            self._conn.execute(
                "INSERT INTO devices(id, label, token_hash, created_at)"
                " VALUES(?, ?, ?, ?)",
                (device_id, text, _hash_token(token), created),
            )
            self._conn.commit()
        return {
            "id": device_id,
            "label": text,
            "token": token,
            "created_at": created,
        }

    def verify(self, token: Any) -> Optional[Dict[str, Any]]:
        """Return the device for *token*, or ``None`` if unknown or revoked."""
        candidate = str(token or "").strip()
        if not _TOKEN_RE.fullmatch(candidate):
            return None
        digest = _hash_token(candidate)
        with self._lock:
            row = self._conn.execute(
                "SELECT id, label, token_hash, created_at, revoked_at"
                " FROM devices WHERE token_hash = ?",
                (digest,),
            ).fetchone()
            if row is None or row[4]:
                return None
            if not hmac.compare_digest(str(row[2]), digest):
                return None
            seen = _now_iso(self._clock())
            self._conn.execute(
                "UPDATE devices SET last_seen = ? WHERE id = ?", (seen, row[0])
            )
            self._conn.commit()
        return {"id": row[0], "label": row[1], "created_at": row[3], "last_seen": seen}

    def list(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, label, created_at, last_seen, revoked_at"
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
            }
            for row in rows
        ]

    def revoke(self, device_id: Any) -> bool:
        ident = str(device_id or "").strip()
        if not ident:
            raise NicoRemoteError("A device id is required.")
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE devices SET revoked_at = ?"
                " WHERE id = ? AND revoked_at = ''",
                (_now_iso(self._clock()), ident),
            )
            self._conn.commit()
        return bool(cursor.rowcount)

    def count(self, *, active_only: bool = True) -> int:
        query = "SELECT COUNT(*) FROM devices"
        if active_only:
            query += " WHERE revoked_at = ''"
        with self._lock:
            return int(self._conn.execute(query).fetchone()[0])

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
            "tailscale_only": bool(
                getattr(nico, "remote_tailscale_only", False)
            ),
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
    "DeviceRegistry",
    "NicoRemoteError",
    "TAILSCALE_NETWORK",
    "device_registry_path",
    "evaluate_bind",
    "find_tailscale_ipv4",
    "is_tailscale_address",
    "local_addresses",
    "remote_status",
    "tailscale_report",
]
