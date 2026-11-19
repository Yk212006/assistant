"""NICO encrypted backups — snapshot state, verify it, restore it.

A backup is only worth having if the restore is tested, so this module treats
the archive as an authenticated container:

* state files are copied through SQLite's backup API (no torn database copied
  mid-write) or read directly for plain files;
* the payload is a ZIP whose ``manifest.json`` lists every entry with its
  SHA-256 and size;
* the whole ZIP is encrypted with AES-256-GCM under a scrypt-derived key when
  a passphrase is supplied, or with Windows DPAPI (user-scoped) when it is not;
* restoring decrypts, verifies every hash, writes through a temporary file and
  refuses to overwrite existing state unless ``--force`` is explicit.

Ciphertext that fails authentication is reported, never "restored anyway".
There is no plaintext backup mode: an unencrypted archive of NICO's config,
approvals, memory and pairing data is not a backup this project will produce.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from openjarvis.core.paths import get_config_dir

logger = logging.getLogger("openjarvis.nico.backup")

BACKUP_FORMAT = "nico-backup"
BACKUP_VERSION = 1
PAYLOAD_MARKER = "nico-state"
MIN_PASSPHRASE_CHARS = 12
MAX_PAYLOAD_BYTES = 512 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024

_AAD_PREFIX = f"{BACKUP_FORMAT}|{BACKUP_VERSION}|"
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.\-]+(/[A-Za-z0-9_.\-]+)*$")
_SQLITE_HEADER = b"SQLite format 3\x00"
_DPAPI_ENTROPY = b"nico-backup-v1"


class NicoBackupError(RuntimeError):
    """Raised when a backup cannot be created, read or restored."""


# ---------------------------------------------------------------------------
# Passphrase handling
# ---------------------------------------------------------------------------


def resolve_passphrase(
    passphrase_file: Optional[Any] = None,
    *,
    env_var: str = "NICO_BACKUP_PASSPHRASE",
) -> str:
    """Return the backup passphrase from a file or the environment.

    A passphrase is never accepted as a command-line argument: arguments are
    visible in process listings and shell history.
    """
    raw = ""
    if passphrase_file:
        path = Path(passphrase_file).expanduser()
        try:
            raw = path.read_text(encoding="utf-8").splitlines()[0]
        except (OSError, IndexError) as exc:
            raise NicoBackupError(
                f"Could not read the passphrase file {path}: {exc}"
            ) from exc
    else:
        raw = os.environ.get(env_var, "")
    passphrase = raw.strip()
    if passphrase and len(passphrase) < MIN_PASSPHRASE_CHARS:
        raise NicoBackupError(
            "The backup passphrase must be at least "
            f"{MIN_PASSPHRASE_CHARS} characters."
        )
    return passphrase


# ---------------------------------------------------------------------------
# Ciphers
# ---------------------------------------------------------------------------


def _aesgcm():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:  # pragma: no cover - depends on the installed extras
        return None
    return AESGCM


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    return hashlib.scrypt(
        passphrase.encode("utf-8"),
        salt=salt,
        n=16384,
        r=8,
        p=1,
        dklen=32,
        maxmem=64 * 1024 * 1024,
    )


def _dpapi(protect: bool, data: bytes) -> bytes:
    """Encrypt or decrypt *data* with Windows DPAPI (user scope)."""
    if os.name != "nt":  # pragma: no cover - guarded by callers
        raise NicoBackupError("DPAPI is only available on Windows.")
    import ctypes
    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    def _blob(payload: bytes) -> DataBlob:
        buffer = ctypes.create_string_buffer(payload, len(payload))
        return DataBlob(
            len(payload), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))
        )

    entropy = _blob(_DPAPI_ENTROPY)
    source = _blob(data)
    result = DataBlob()
    flags = 0x1  # CRYPTPROTECT_UI_FORBIDDEN: never prompt from a library call.
    crypt32 = ctypes.windll.crypt32
    if protect:
        ok = crypt32.CryptProtectData(
            ctypes.byref(source),
            None,
            ctypes.byref(entropy),
            None,
            None,
            flags,
            ctypes.byref(result),
        )
    else:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(source),
            None,
            ctypes.byref(entropy),
            None,
            None,
            flags,
            ctypes.byref(result),
        )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(result.pbData)


def _seal(payload: bytes, passphrase: str) -> Dict[str, Any]:
    """Return the cipher fields for one payload."""
    if passphrase:
        cipher = _aesgcm()
        if cipher is None:
            raise NicoBackupError(
                "Passphrase-encrypted backups need the `security-signing` "
                "extra (AES-256-GCM). Run: uv sync --extra security-signing. "
                "Omit the passphrase to use Windows DPAPI instead."
            )
        salt = secrets.token_bytes(16)
        nonce = secrets.token_bytes(12)
        key = _derive_key(passphrase, salt)
        sealed = cipher(key).encrypt(
            nonce, payload, _AAD_PREFIX.encode("ascii") + b"aes-256-gcm"
        )
        return {
            "cipher": "aes-256-gcm",
            "kdf": {
                "name": "scrypt",
                "salt": base64.b64encode(salt).decode("ascii"),
                "n": 16384,
                "r": 8,
                "p": 1,
            },
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ciphertext": base64.b64encode(sealed).decode("ascii"),
        }
    if os.name != "nt":
        raise NicoBackupError(
            "This platform has no built-in backup encryption. Supply a "
            "passphrase file (uv sync --extra security-signing) so the archive "
            "is encrypted with AES-256-GCM."
        )
    return {
        "cipher": "dpapi",
        "data": base64.b64encode(_dpapi(True, payload)).decode("ascii"),
    }


def _open(container: Dict[str, Any], passphrase: str) -> bytes:
    """Return the decrypted payload or raise a clear error."""
    cipher = str(container.get("cipher") or "")
    if cipher == "aes-256-gcm":
        implementation = _aesgcm()
        if implementation is None:
            raise NicoBackupError(
                "This archive needs the `security-signing` extra to decrypt. "
                "Run: uv sync --extra security-signing"
            )
        if not passphrase:
            raise NicoBackupError(
                "This archive is passphrase-encrypted; supply "
                "--passphrase-file (or NICO_BACKUP_PASSPHRASE)."
            )
        kdf = container.get("kdf") or {}
        try:
            salt = base64.b64decode(str(kdf.get("salt") or ""))
            nonce = base64.b64decode(str(container.get("nonce") or ""))
            sealed = base64.b64decode(str(container.get("ciphertext") or ""))
        except (ValueError, TypeError) as exc:
            raise NicoBackupError(
                f"The backup container is malformed: {exc}"
            ) from exc
        key = _derive_key(passphrase, salt)
        try:
            return implementation(key).decrypt(
                nonce, sealed, _AAD_PREFIX.encode("ascii") + b"aes-256-gcm"
            )
        except Exception as exc:  # InvalidTag and friends
            raise NicoBackupError(
                "Could not decrypt the backup: wrong passphrase or the archive "
                f"was modified ({type(exc).__name__})."
            ) from exc
    if cipher == "dpapi":
        if os.name != "nt":
            raise NicoBackupError(
                "This backup was encrypted with Windows DPAPI and can only be "
                "restored by the same Windows user on this machine."
            )
        try:
            sealed = base64.b64decode(str(container.get("data") or ""))
        except (ValueError, TypeError) as exc:
            raise NicoBackupError(
                f"The backup container is malformed: {exc}"
            ) from exc
        try:
            return _dpapi(False, sealed)
        except OSError as exc:
            raise NicoBackupError(
                "DPAPI could not decrypt this backup. It belongs to a different "
                f"Windows user or machine ({exc})."
            ) from exc
    raise NicoBackupError(f"Unsupported backup cipher: {cipher or 'missing'}")


# ---------------------------------------------------------------------------
# State discovery and snapshotting
# ---------------------------------------------------------------------------


def _home(config: Any = None) -> Path:
    return get_config_dir()


def _config_paths(config: Any) -> List[Path]:
    """Return the candidate NICO state files for *config*."""
    home = _home(config)
    paths: List[Path] = [home / "config.toml"]

    def _attr(obj: Any, name: str, default: Any = "") -> Any:
        return getattr(obj, name, default) if obj is not None else default

    nico = getattr(config, "nico", None)
    scheduler = getattr(config, "scheduler", None)
    memory = getattr(config, "memory", None)
    sessions = getattr(config, "sessions", None)
    traces = getattr(config, "traces", None)
    security = getattr(config, "security", None)

    for candidate in (
        _attr(nico, "approvals_db_path") or home / "approvals_gateway.db",
        _attr(nico, "mobile_db_path") or home / "nico_mobile.db",
        _attr(nico, "mobile_pairing_file") or home / "nico_pairing.json",
        _attr(nico, "device_registry_file") or home / "nico_devices.db",
        _attr(scheduler, "db_path"),
        _attr(memory, "db_path"),
        _attr(sessions, "db_path"),
        _attr(traces, "db_path"),
        _attr(security, "audit_log_path"),
    ):
        if candidate:
            paths.append(Path(str(candidate)).expanduser())
    return paths


def state_files(config: Any = None) -> List[Path]:
    """Return existing state files that live inside the NICO home.

    Files configured outside the home directory are skipped on purpose: a
    backup should not silently copy arbitrary paths the user pointed at.
    """
    home = _home(config).resolve()
    selected: List[Path] = []
    seen: set[str] = set()
    for path in _config_paths(config):
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if not resolved.is_file():
            continue
        if not resolved.is_relative_to(home):
            logger.info("Skipping NICO state outside the home directory: %s", path)
            continue
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)
        selected.append(resolved)
    return selected


def _looks_like_sqlite(path: Path) -> bool:
    try:
        with open(path, "rb") as handle:
            return handle.read(16) == _SQLITE_HEADER
    except OSError:
        return False


def _snapshot(path: Path) -> bytes:
    """Return a consistent copy of *path* (SQLite backup API for databases)."""
    if not _looks_like_sqlite(path):
        try:
            return path.read_bytes()
        except OSError as exc:
            raise NicoBackupError(f"Could not read {path.name}: {exc}") from exc

    snapshot_path = path.with_name(f".{path.name}.nico-snapshot")
    try:
        try:
            source = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        except sqlite3.Error as exc:
            raise NicoBackupError(
                f"Could not open {path.name} for backup: {exc}"
            ) from exc
        try:
            target = sqlite3.connect(str(snapshot_path))
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()
        return snapshot_path.read_bytes()
    finally:
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(str(snapshot_path) + suffix).unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Create / inspect / verify
# ---------------------------------------------------------------------------


def _build_payload(config: Any, *, now: float) -> tuple[bytes, List[Dict[str, Any]]]:
    files = state_files(config)
    entries: List[Dict[str, Any]] = []
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            data = _snapshot(path)
            name = path.relative_to(_home(config).resolve()).as_posix()
            entries.append(
                {
                    "name": name,
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "kind": "sqlite" if data[:16] == _SQLITE_HEADER else "file",
                }
            )
            archive.writestr(f"files/{name}", data)
        manifest = {
            "payload": PAYLOAD_MARKER,
            "format": BACKUP_FORMAT,
            "version": BACKUP_VERSION,
            "created_at": _now_iso(now),
            "entries": entries,
        }
        archive.writestr(
            "manifest.json", json.dumps(manifest, indent=2, sort_keys=True)
        )
    return buffer.getvalue(), entries


def create_backup(
    destination: Any,
    *,
    passphrase: str = "",
    config: Any = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Write an encrypted backup of the NICO state and return its metadata."""
    moment = time.time() if now is None else now
    target = Path(destination).expanduser()
    if target.exists():
        raise NicoBackupError(
            f"{target} already exists; choose a new path so an older backup is "
            "never silently overwritten."
        )
    payload, entries = _build_payload(config, now=moment)
    if not entries:
        raise NicoBackupError(
            "There is no NICO state to back up in "
            f"{_home(config)}. Start NICO once so its config exists."
        )
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise NicoBackupError("The NICO state is too large for a single backup.")
    container: Dict[str, Any] = {
        "format": BACKUP_FORMAT,
        "version": BACKUP_VERSION,
        "created_at": _now_iso(moment),
        **_seal(payload, passphrase),
    }
    text = json.dumps(container, indent=2) + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".nico-tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass
    logger.info(
        "NICO backup created (%s, %d file(s), %d bytes)",
        container["cipher"],
        len(entries),
        target.stat().st_size,
    )
    return {
        "path": str(target),
        "format": BACKUP_FORMAT,
        "version": BACKUP_VERSION,
        "cipher": container["cipher"],
        "created_at": container["created_at"],
        "bytes": target.stat().st_size,
        "files": [entry["name"] for entry in entries],
        "entries": len(entries),
    }


def read_container(archive: Any) -> Dict[str, Any]:
    """Read and validate the outer container without decrypting it."""
    path = Path(archive).expanduser()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise NicoBackupError(f"Could not read the backup {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise NicoBackupError(f"{path} is not a NICO backup container.")
    if payload.get("format") != BACKUP_FORMAT:
        raise NicoBackupError(
            f"{path} is not a NICO backup (format={payload.get('format')!r})."
        )
    if int(payload.get("version") or 0) != BACKUP_VERSION:
        raise NicoBackupError(
            f"Unsupported backup version {payload.get('version')!r}; this NICO "
            f"build reads version {BACKUP_VERSION}."
        )
    return payload


def inspect_backup(archive: Any) -> Dict[str, Any]:
    """Return non-secret metadata: cipher, time, size and file count."""
    path = Path(archive).expanduser()
    container = read_container(path)
    return {
        "path": str(path),
        "format": BACKUP_FORMAT,
        "version": BACKUP_VERSION,
        "cipher": container.get("cipher", ""),
        "created_at": container.get("created_at", ""),
        "bytes": path.stat().st_size,
        "encrypted": True,
    }


# ---------------------------------------------------------------------------
# Verify / restore
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BackupEntry:
    name: str
    size: int
    sha256: str

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "BackupEntry":
        name = str(raw.get("name") or "")
        if not _SAFE_NAME.fullmatch(name) or ".." in name.split("/"):
            raise NicoBackupError(
                f"Refusing an unsafe backup entry name: {name!r}"
            )
        size = int(raw.get("size") or -1)
        digest = str(raw.get("sha256") or "")
        if size < 0 or len(digest) != 64:
            raise NicoBackupError(f"Backup entry {name!r} has no usable hash.")
        return cls(name=name, size=size, sha256=digest)


def _open_payload(
    archive: Any, passphrase: str
) -> tuple[zipfile.ZipFile, List[BackupEntry]]:
    container = read_container(archive)
    payload = _open(container, passphrase)
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise NicoBackupError("The decrypted payload is larger than expected.")
    try:
        archive_file = zipfile.ZipFile(io.BytesIO(payload))
    except zipfile.BadZipFile as exc:
        raise NicoBackupError(
            "The decrypted payload is not a valid archive."
        ) from exc
    try:
        info = archive_file.getinfo("manifest.json")
    except KeyError as exc:
        raise NicoBackupError("The backup has no manifest.") from exc
    if info.file_size > MAX_MANIFEST_BYTES:
        raise NicoBackupError("The backup manifest is unreasonably large.")
    try:
        manifest = json.loads(archive_file.read(info).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise NicoBackupError(f"The backup manifest is unreadable: {exc}") from exc
    if manifest.get("payload") != PAYLOAD_MARKER:
        raise NicoBackupError("The backup manifest belongs to another tool.")
    entries = [BackupEntry.from_dict(raw) for raw in manifest.get("entries") or []]
    return archive_file, entries


def _read_entry(archive_file: zipfile.ZipFile, entry: BackupEntry) -> bytes:
    try:
        info = archive_file.getinfo(f"files/{entry.name}")
    except KeyError as exc:
        raise NicoBackupError(
            f"The backup is missing its payload for {entry.name!r}."
        ) from exc
    if info.file_size > MAX_PAYLOAD_BYTES:
        raise NicoBackupError(f"{entry.name!r} is larger than expected.")
    data = archive_file.read(info)
    actual = hashlib.sha256(data).hexdigest()
    if actual != entry.sha256:
        raise NicoBackupError(
            f"Integrity check failed for {entry.name!r}; refusing to restore it."
        )
    return data


def verify_backup(archive: Any, *, passphrase: str = "") -> Dict[str, Any]:
    """Decrypt and hash-check every entry without writing anything."""
    archive_file, entries = _open_payload(archive, passphrase)
    with archive_file:
        for entry in entries:
            _read_entry(archive_file, entry)
    return {
        "path": str(Path(archive).expanduser()),
        "verified": True,
        "entries": len(entries),
        "files": [entry.name for entry in entries],
        "bytes": sum(entry.size for entry in entries),
    }


def restore_backup(
    archive: Any,
    *,
    passphrase: str = "",
    target_home: Optional[Any] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Restore a backup into *target_home* after verifying every entry."""
    home = (
        Path(target_home).expanduser().resolve()
        if target_home
        else _home().resolve()
    )
    home.mkdir(parents=True, exist_ok=True)
    archive_file, entries = _open_payload(archive, passphrase)
    restored: List[str] = []
    total = 0
    with archive_file:
        payloads: List[tuple[BackupEntry, bytes]] = []
        for entry in entries:
            data = _read_entry(archive_file, entry)
            payloads.append((entry, data))
            total += len(data)

        conflicts = [
            entry.name for entry, _ in payloads if (home / entry.name).exists()
        ]
        if conflicts and not force:
            raise NicoBackupError(
                "Refusing to overwrite existing NICO state: "
                + ", ".join(conflicts)
                + ". Re-run with --force to replace it."
            )

        for entry, data in payloads:
            destination = (home / entry.name).resolve()
            if not destination.is_relative_to(home):
                raise NicoBackupError(
                    f"Refusing to write outside the NICO home: {entry.name!r}"
                )
            destination.parent.mkdir(parents=True, exist_ok=True)
            temporary = destination.with_name(destination.name + ".nico-restore")
            # All NICO state is personal: restore it owner-only.
            mode = 0o600
            descriptor = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode
            )
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                if data[:16] == _SQLITE_HEADER:
                    # A WAL left from the replaced database must never be
                    # replayed onto the restored file.
                    for suffix in ("-wal", "-shm"):
                        try:
                            Path(str(destination) + suffix).unlink()
                        except OSError:
                            pass
                os.replace(temporary, destination)
                try:
                    os.chmod(destination, mode)
                except OSError:  # pragma: no cover - Windows best effort
                    pass
            finally:
                try:
                    temporary.unlink()
                except OSError:
                    pass
            restored.append(entry.name)

    # Verify what landed on disk, not only what was decrypted.
    for entry in entries:
        written = home / entry.name
        actual = hashlib.sha256(written.read_bytes()).hexdigest()
        if actual != entry.sha256:
            raise NicoBackupError(
                f"{entry.name!r} changed while it was being restored."
            )
    logger.info("NICO backup restored into %s (%d file(s))", home, len(restored))
    return {
        "home": str(home),
        "restored": restored,
        "entries": len(restored),
        "bytes": total,
        "verified": True,
    }


def _now_iso(moment: float) -> str:
    return datetime.fromtimestamp(moment, tz=timezone.utc).isoformat()


def available_ciphers() -> Dict[str, bool]:
    """Report which backup modes this installation can actually use."""
    return {
        "aes-256-gcm": _aesgcm() is not None,
        "dpapi": os.name == "nt",
    }


__all__ = [
    "BACKUP_FORMAT",
    "BACKUP_VERSION",
    "MIN_PASSPHRASE_CHARS",
    "NicoBackupError",
    "available_ciphers",
    "create_backup",
    "inspect_backup",
    "read_container",
    "resolve_passphrase",
    "restore_backup",
    "state_files",
    "verify_backup",
]
