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
  refuses to overwrite existing state unless ``--force`` is explicit;
* the selection is a coverage contract (``KNOWN_STATE``): a file under a
  runtime directory whose name is persistent state is still copied (see
  ``PROTECTED_STATE_NAMES``), a file the contract does not name is copied
  and reported for review, and a state-looking file inside a runtime
  directory is reported (``shadowed``) instead of silently trusted.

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
import shutil
import sqlite3
import time
import zipfile
import zlib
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
#: One entry that is larger than this is skipped (and reported), not zipped
#: into the payload, so a stray model file cannot make the payload huge.
MAX_ENTRY_BYTES = 256 * 1024 * 1024
MAX_ENTRIES = 4096

#: A backup is written to a temporary file beside its destination and the
#: container carries the payload base64-encoded, so the bytes it needs on
#: disk are larger than the state it holds: base64 alone grows the payload
#: by a third, and the ciphertext, the manifest and the temporary copy
#: exist at the same time. The factor is deliberately conservative; an
#: estimate that is too tight silently leaves a half-written backup behind.
_BACKUP_SPACE_FACTOR = 1.6
#: Never write a backup with less than this much room left over: a
#: filesystem filled to its last byte cannot hold the temporary files the
#: run itself needs while it is still writing.
_MIN_FREE_SPACE = 64 * 1024 * 1024
#: A restore stages every entry beside its destination and keeps the
#: previous version of a replaced file until the whole set has landed, so
#: it needs roughly twice the payload before it can replace anything.
_RESTORE_SPACE_FACTOR = 2.0

#: scrypt is the only KDF this format writes. These bounds apply when an
#: archive is *read*: the stored parameters are honoured (so an archive made
#: with other parameters still opens), but a hostile container cannot make
#: restoring it allocate unbounded memory or spend minutes deriving a key.
SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
MIN_SCRYPT_N = 1024
MAX_SCRYPT_N = 1 << 20
MAX_SCRYPT_R = 32
MAX_SCRYPT_P = 16
MAX_SCRYPT_MEMORY = 256 * 1024 * 1024

#: Directories under the NICO home that hold runtime data. Logs, caches, the
#: model runtime, the backup directory itself and the WhatsApp bridge's
#: ``node_modules`` are re-created on demand (or are the archives
#: themselves), so a backup excludes them instead of copying gigabytes of
#: derived files.
EXCLUDED_DIRECTORIES = (
    "backups",
    "cache",
    "logs",
    "runtime",
    "skill-cache",
    "whatsapp_baileys_bridge/node_modules",
)
#: Runtime files: SQLite WAL sidecars are copied through the backup API
#: instead, a ``.pid`` names a live process, the version-check cache is
#: disposable and temporary files belong to a backup/restore in progress.
EXCLUDED_SUFFIXES = (
    "-wal",
    "-shm",
    "-journal",
    ".pid",
    ".nico-tmp",
    ".nico-snapshot",
    ".nico-restore",
    ".nico-pre-restore",
)
EXCLUDED_NAMES = (
    "version-check.json",
    "imessage-agent.pid",
    "slack-daemon.pid",
)

#: The backup coverage contract: every persistent component NICO keeps and the
#: paths it lives at under the home. A component added later that keeps its
#: state at a new name is still copied (the walk includes every file that is
#: not runtime data), but it is reported under ``review`` so the contract is
#: updated deliberately instead of being assumed to be a cache forever.
KNOWN_STATE: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("configuration", ("config.toml",)),
    ("identity", ("SOUL.md", "USER.md", "MEMORY.md", "personas/", "prompts/")),
    ("memory", ("memory.db", "memory_facts.jsonl", "memory/")),
    (
        "conversations",
        ("sessions.db", "nico_shared.db", "nico_outbox.db"),
    ),
    ("approvals", ("approvals.db", "approvals_gateway.db")),
    ("agents", ("agents.db", "agents/")),
    ("scheduler", ("scheduler.db", "operators/")),
    (
        "devices",
        ("nico_devices.db", "nico_mobile.db", "nico_pairing.json"),
    ),
    ("access-control", ("nico_rbac.json",)),
    (
        "integrations",
        ("credentials.toml", "cloud-keys.env", ".vault_key", "connectors/"),
    ),
    ("skills", ("skills/", "learning/")),
    (
        "whatsapp",
        ("whatsapp_baileys_bridge/auth/", "nico_whatsapp_seen.json"),
    ),
    ("recipes", ("recipes/", "templates/")),
    ("automation", (".state/", "experiments/", ".scripts/")),
    (
        "diagnostics",
        ("telemetry.db", "anon_id", "traces.db", "audit.db", "digest.db", "digests/"),
    ),
    (
        "connector-state",
        ("sync_state.db", "knowledge.db", "attachments.db", "optimize.db"),
    ),
    ("power", ("nico_power_sim.json", "nico_power_journal.jsonl")),
)
#: Persistent state that is never runtime data, even under a directory this
#: module excludes. A database or credential here is what a restore cannot
#: re-create, so excluding it by location would silently break a restore.
PROTECTED_STATE_NAMES = frozenset(
    {
        "config.toml",
        "credentials.toml",
        "cloud-keys.env",
        ".vault_key",
        "MEMORY.md",
        "USER.md",
        "SOUL.md",
        "memory_facts.jsonl",
        "memory.db",
        "sessions.db",
        "approvals.db",
        "approvals_gateway.db",
        "agents.db",
        "scheduler.db",
        "nico_devices.db",
        "nico_mobile.db",
        "nico_shared.db",
        "nico_outbox.db",
        "audit.db",
        "traces.db",
        "digest.db",
        "telemetry.db",
        "optimize.db",
        "sync_state.db",
        "knowledge.db",
        "attachments.db",
        "nico_pairing.json",
        "nico_rbac.json",
    }
)
#: Application trees are never NICO state: a vendored dependency set (the
#: WhatsApp bridge's node_modules, a virtual environment) is pruned by name
#: instead of being walked, because it holds thousands of third-party files.
#: Every other directory is walked: runtime directories are cheap to scan
#: (names only) and a known state file stored inside one must still be found.
_RUNTIME_TREES = ("node_modules", ".venv", "venv", "site-packages", "__pycache__")
#: A file under a runtime directory with one of these suffixes looks like
#: state a component stored in the wrong place. It is not copied (the
#: directory is regenerable), but it is reported for review.
_REVIEW_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".jsonl")
_REVIEW_SCAN_LIMIT = 256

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
            f"The backup passphrase must be at least {MIN_PASSPHRASE_CHARS} characters."
        )
    return passphrase


# ---------------------------------------------------------------------------
# Ciphers
# ---------------------------------------------------------------------------


def _is_windows() -> bool:
    """Whether this process runs on Windows.

    A function rather than an inline ``os.name`` check so the platform branch
    (and the guidance it produces) is testable on every host.
    """
    return os.name == "nt"


def _aesgcm():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:  # pragma: no cover - depends on the installed extras
        return None
    return AESGCM


def _derive_key(
    passphrase: str,
    salt: bytes,
    *,
    n: int = SCRYPT_N,
    r: int = SCRYPT_R,
    p: int = SCRYPT_P,
) -> bytes:
    return hashlib.scrypt(
        passphrase.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=32,
        maxmem=MAX_SCRYPT_MEMORY,
    )


def _kdf_parameters(container: Dict[str, Any]) -> tuple[int, int, int]:
    """Return the scrypt parameters stored in *container*, within bounds.

    Older archives omit nothing (the fields were written from the first
    format), but a missing or partial ``kdf`` falls back to the current
    defaults instead of failing, so an existing archive keeps opening.
    """
    kdf = container.get("kdf")
    kdf = kdf if isinstance(kdf, dict) else {}
    name = str(kdf.get("name") or "scrypt")
    if name != "scrypt":
        raise NicoBackupError(
            f"This backup uses an unsupported key-derivation function "
            f"({name!r}); it needs a newer NICO build or a different tool."
        )

    def _bounded(key: str, default: int, low: int, high: int) -> int:
        try:
            value = int(kdf.get(key, default))
        except (TypeError, ValueError) as exc:
            raise NicoBackupError(
                f"The backup's scrypt {key} parameter is not a number: {kdf.get(key)!r}"
            ) from exc
        if not low <= value <= high:
            raise NicoBackupError(
                f"The backup's scrypt {key} parameter is out of range "
                f"({value}); refusing to derive a key with it."
            )
        return value

    n = _bounded("n", SCRYPT_N, MIN_SCRYPT_N, MAX_SCRYPT_N)
    r = _bounded("r", SCRYPT_R, 1, MAX_SCRYPT_R)
    p = _bounded("p", SCRYPT_P, 1, MAX_SCRYPT_P)
    if n & (n - 1):
        raise NicoBackupError(
            f"The backup's scrypt n parameter ({n}) is not a power of two."
        )
    # scrypt allocates roughly 128 * r * n bytes; refuse before allocating.
    if 128 * r * n * p > MAX_SCRYPT_MEMORY:
        raise NicoBackupError(
            "The backup's scrypt parameters would need more than "
            f"{MAX_SCRYPT_MEMORY // (1024 * 1024)} MB to derive a key; "
            "refusing a container that cannot be restored safely."
        )
    return n, r, p


def _atomic_replace(source: Path, target: Path) -> None:
    """Replace *target* with *source* atomically.

    A seam so a test can fail the commit at a chosen point and prove that a
    half-finished restore puts the previous state back.
    """
    os.replace(source, target)


def _occupied(path: Path) -> bool:
    """Whether *path* exists, including a dangling symlink."""
    return path.exists() or path.is_symlink()


def _unlink_if_present(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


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
            fallback = (
                " Omit the passphrase to use Windows DPAPI instead."
                if _is_windows()
                else " There is no other cipher on this platform, so a "
                "passphrase is mandatory here."
            )
            raise NicoBackupError(
                "Passphrase-encrypted backups need the `security-signing` "
                "extra (AES-256-GCM). Run: uv sync --extra security-signing." + fallback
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
                "n": SCRYPT_N,
                "r": SCRYPT_R,
                "p": SCRYPT_P,
            },
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ciphertext": base64.b64encode(sealed).decode("ascii"),
        }
    if not _is_windows():
        raise NicoBackupError(
            "This platform has no built-in backup encryption (Windows DPAPI is "
            "the only one). Set NICO_BACKUP_PASSPHRASE (12 or more characters) "
            "or pass --passphrase-file, with the `security-signing` extra "
            "installed, so the archive is encrypted with AES-256-GCM. On a "
            "headless server put the value in the service's EnvironmentFile."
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
        kdf = kdf if isinstance(kdf, dict) else {}
        try:
            salt = base64.b64decode(str(kdf.get("salt") or ""))
            nonce = base64.b64decode(str(container.get("nonce") or ""))
            sealed = base64.b64decode(str(container.get("ciphertext") or ""))
        except (ValueError, TypeError) as exc:
            raise NicoBackupError(f"The backup container is malformed: {exc}") from exc
        if len(salt) != 16 or len(nonce) != 12:
            raise NicoBackupError(
                "The backup container is malformed: its salt or nonce has "
                "the wrong length."
            )
        if not sealed:
            raise NicoBackupError("The backup container has no ciphertext.")
        # Read the stored parameters instead of assuming the current ones:
        # an archive written with other scrypt parameters still opens, and a
        # hostile container is rejected before it can cost memory or time.
        n, r, p = _kdf_parameters(container)
        key = _derive_key(passphrase, salt, n=n, r=r, p=p)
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
        if not _is_windows():
            raise NicoBackupError(
                "This backup was encrypted with Windows DPAPI and can only be "
                "restored by the same Windows user on this machine. Restore it "
                "there, or re-create the backup with NICO_BACKUP_PASSPHRASE "
                "(AES-256-GCM) so it can be restored on any platform."
            )
        try:
            sealed = base64.b64decode(str(container.get("data") or ""))
        except (ValueError, TypeError) as exc:
            raise NicoBackupError(f"The backup container is malformed: {exc}") from exc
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


def _is_excluded(relative: Path) -> bool:
    """Whether *relative* (under the NICO home) is runtime, not state."""
    if not relative.parts:
        return True
    if relative.name in PROTECTED_STATE_NAMES:
        # The contract wins over the directory: a database that ended up
        # under cache/ is still state, and a backup must not silently drop
        # what a restore needs.
        return False
    posix = relative.as_posix()
    for directory in EXCLUDED_DIRECTORIES:
        if posix == directory or posix.startswith(directory + "/"):
            return True
    if relative.name in EXCLUDED_NAMES:
        return True
    return relative.name.endswith(EXCLUDED_SUFFIXES)


@dataclass(frozen=True, slots=True)
class _Discovery:
    """One traversal of the NICO home, shared by every selection view."""

    home: Path
    files: tuple[Path, ...]
    shadowed: tuple[str, ...]


def _review_candidate(relative: Path) -> bool:
    """Whether *relative* is state-looking but inside a runtime directory.

    The directory itself is regenerable, so its files are not copied: a
    cached benchmark or embedding index stays out. A database there may,
    however, be a component that put its persistent state in the wrong
    place; naming it in the report means the contract is reviewed instead
    of the file being silently trusted as disposable.
    """
    if relative.name in PROTECTED_STATE_NAMES:
        return False
    if not relative.name.endswith(_REVIEW_SUFFIXES):
        return False
    if relative.name in EXCLUDED_NAMES or relative.name.endswith(EXCLUDED_SUFFIXES):
        return False
    posix = relative.as_posix()
    return any(posix.startswith(directory + "/") for directory in EXCLUDED_DIRECTORIES)


def _discover(config: Any = None) -> _Discovery:
    """Walk the NICO home once and return the selection snapshot.

    Inclusion, exclusion, classification and reporting all come from this
    one traversal. Separate walks (one for the selection, another for the
    runtime directories to review) could see a home that changed between
    them and report the same database as both copied and shadowed, or copy
    a file it then reported as excluded.

    The snapshot holds only the selected paths plus the bounded review
    list, never an inventory of every excluded file, so a home with a
    large cache costs one names-only scan and no catalogue of it.

    Symlinks are never followed: a link out of the home is not NICO state,
    and following one could copy an arbitrary file or loop.
    """
    home = _home(config)
    try:
        home = home.resolve()
    except OSError:
        return _Discovery(home, (), ())
    if not home.is_dir():
        return _Discovery(home, (), ())
    selected: List[Path] = []
    shadowed: List[str] = []
    for root, directories, files in os.walk(home, followlinks=False):
        base = Path(root)
        directories[:] = [
            name
            for name in sorted(directories)
            if name not in _RUNTIME_TREES and not (base / name).is_symlink()
        ]
        for name in sorted(files):
            candidate = base / name
            if candidate.is_symlink() or not candidate.is_file():
                continue
            relative = candidate.relative_to(home)
            if _is_excluded(relative):
                if len(shadowed) < _REVIEW_SCAN_LIMIT and _review_candidate(relative):
                    shadowed.append(relative.as_posix())
                continue
            selected.append(candidate)
    return _Discovery(home, tuple(selected), tuple(sorted(shadowed)))


def state_paths(config: Any = None) -> List[Path]:
    """Return every persistent file under the NICO home, sorted.

    The selection is a walk of the home rather than a list of known file
    names: NICO keeps conversations (``nico_shared.db``), memory
    (``memory.db``, ``memory_facts.jsonl``, ``MEMORY.md``), identity
    (``USER.md``), device and pairing state, the task registry
    (``agents.db``), the scheduler (``scheduler.db``), automation settings
    (``operators/``), integration credentials (``credentials.toml``,
    ``cloud-keys.env``, the vault key, the WhatsApp auth directory) and
    learned skills there, and a fixed list silently stopped covering the
    files added later. Runtime data is excluded per file (see
    ``EXCLUDED_DIRECTORIES``), so only state that has to survive a restore
    is copied. The runtime directories themselves are still walked: a known
    state file stored inside one (see ``PROTECTED_STATE_NAMES``) is copied
    rather than silently dropped by a directory-level rule, and the walk is
    names-only, so scanning them costs no reads. Application trees
    (``_RUNTIME_TREES``) are pruned by name.

    Symlinks are never followed: a link out of the home is not NICO state,
    and following one could copy an arbitrary file or loop.

    This is a view over ``_discover``: a backup uses that same snapshot
    (``_build_payload``), so the files it copies are exactly the files
    this returns, and ``coverage`` classifies the same set.
    """
    return list(_discover(config).files)


def _classify(relative: Path) -> str:
    """Return the contract component for *relative*, or ``""`` if unknown."""
    posix = relative.as_posix()
    for component, prefixes in KNOWN_STATE:
        for prefix in prefixes:
            if prefix.endswith("/"):
                if posix.startswith(prefix):
                    return component
            elif posix == prefix:
                return component
    return ""


def coverage(config: Any = None) -> Dict[str, Any]:
    """Report how the backup selection lines up with the contract.

    Every view comes from one ``_discover`` snapshot: a file this calls
    shadowed was not copied by the same run, and a file it calls
    unclassified was copied, even if the home changed while it ran.
    """
    snapshot = _discover(config)
    components: Dict[str, List[str]] = {}
    unclassified: List[str] = []
    for path in snapshot.files:
        name = path.relative_to(snapshot.home).as_posix()
        component = _classify(Path(name))
        if component:
            components.setdefault(component, []).append(name)
        else:
            unclassified.append(name)
    return {
        "files": sum(len(names) for names in components.values()) + len(unclassified),
        "components": dict(sorted(components.items())),
        "unclassified": unclassified,
        "shadowed": list(snapshot.shadowed),
    }


def state_files(config: Any = None) -> List[Path]:
    """Return the existing state files a backup would copy.

    Kept as the public name: ``nico.power`` and the tests ask for files,
    and every file under the home is already state that stays in place.
    Files configured outside the home directory are still not copied: a
    backup should not silently read arbitrary paths the user pointed at.
    """
    return state_paths(config)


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

    snapshot_path = path.with_name(f".{path.name}.{secrets.token_hex(4)}.nico-snapshot")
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
# Disk-space pre-check
# ---------------------------------------------------------------------------


def estimate_backup_size(
    config: Any = None, *, snapshot: Optional[_Discovery] = None
) -> Dict[str, Any]:
    """Estimate the bytes a backup of the NICO state needs.

    The estimate is conservative and cheap: it sums the sizes of the files
    the contract selects (a SQLite snapshot is about the size of its
    database) and grows that by the container's own expansion (the JSON
    container base64-encodes the ZIP payload) plus a safety margin. It does
    not read a single file, so scanning a large home stays fast, and it
    does not count existing backups: they are never touched to make room,
    so they are not part of the space a run needs.
    """
    snapshot = snapshot or _discover(config)
    payload = 0
    for path in snapshot.files:
        try:
            payload += path.stat().st_size
        except OSError:
            # A file that disappeared mid-scan is skipped here; the build
            # reports it as unreadable, so the estimate stays a lower
            # bound instead of failing the whole backup.
            continue
    return {
        "files": len(snapshot.files),
        "payload_bytes": payload,
        "required_bytes": _required_bytes(payload, _BACKUP_SPACE_FACTOR),
    }


def _required_bytes(payload: int, factor: float) -> int:
    """Bytes needed to hold *payload* plus its overhead and a margin."""
    expanded = int(payload * factor)
    return expanded + max(_MIN_FREE_SPACE, expanded // 10)


def _existing_ancestor(path: Path) -> Optional[Path]:
    """Return the nearest existing directory at or above *path*."""
    for candidate in (path, *path.parents):
        if candidate.is_dir():
            return candidate
    return None


def free_bytes(destination: Any) -> Optional[int]:
    """Return the free bytes on the filesystem holding *destination*.

    The destination may not exist yet (a fresh external drive keeps its
    backups in a new directory), so the nearest existing ancestor decides
    which filesystem is measured: a directory on another mount must not be
    checked against the free space of the NICO home. ``None`` means the
    space could not be measured, which a caller treats as "not safe to
    write" instead of assuming there is room.
    """
    try:
        directory = _existing_ancestor(Path(destination).expanduser())
    except OSError:
        return None
    if directory is None:
        return None
    try:
        return int(shutil.disk_usage(str(directory)).free)
    except OSError:
        return None


def check_space(destination: Any, required: int, *, purpose: str) -> Dict[str, Any]:
    """Refuse *purpose* into *destination* unless *required* bytes fit.

    A failure names the directory, the estimate and the free space and
    nothing else: a diagnostic never includes a file's contents or the
    names a user's data lives under. It also never removes an existing
    backup to make room; that decision belongs to the user.

    The free space is checked again by the write itself: a volume can
    fill up between this check and the write, and the failure there is
    reported as a failed backup that leaves no archive behind.
    """
    directory = _existing_ancestor(Path(destination).expanduser())
    if directory is None:
        raise NicoBackupError(
            f"Cannot prepare {purpose} in {destination}: no directory "
            "exists at or above it."
        )
    free = free_bytes(destination)
    if free is None:
        raise NicoBackupError(
            "Could not determine the free space on the filesystem holding "
            f"{directory} for {purpose}; refusing to write without knowing "
            "whether it fits."
        )
    if free < required:
        raise NicoBackupError(
            f"Not enough free space for {purpose} in {directory}: it needs "
            f"about {_mb(required)} and {_mb(free)} is free. Free some "
            "space or choose another destination; NICO never deletes an "
            "existing backup to make room."
        )
    return {
        "directory": str(directory),
        "required_bytes": required,
        "free_bytes": free,
    }


def _mb(count: int) -> str:
    """Format a byte count for a diagnostic (never a file's contents)."""
    return f"{count / (1024 * 1024):.1f} MB"


# ---------------------------------------------------------------------------
# Create / inspect / verify
# ---------------------------------------------------------------------------


def _build_payload(
    config: Any, *, now: float, snapshot: Optional[_Discovery] = None
) -> tuple[bytes, List[Dict[str, Any]], List[str], List[str], List[str]]:
    """Build the ZIP payload for *config* and return it with its entries.

    The last two lists are the coverage review: files that were copied but
    that the contract does not name, and state-looking files inside a
    runtime directory that were not copied. Both are reported, never
    silently trusted.

    A file larger than ``MAX_ENTRY_BYTES`` is skipped and reported instead
    of being zipped: a backup that silently dropped a database would be
    worse than one that names what it left out, and an unbounded payload
    would make the archive unusable.
    """
    # One discovery snapshot feeds the entries, their classification and the
    # two reports: the manifest cannot list a file this run did not
    # classify, or report as shadowed one it copied.
    snapshot = snapshot or _discover(config)
    home = snapshot.home
    files = snapshot.files
    entries: List[Dict[str, Any]] = []
    skipped: List[str] = []
    review: List[str] = []
    shadowed = list(snapshot.shadowed)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            name = path.relative_to(home).as_posix()
            try:
                size = path.stat().st_size
            except OSError:
                skipped.append(name)
                continue
            if size > MAX_ENTRY_BYTES:
                logger.warning(
                    "Skipping an oversized NICO state file (%d bytes): %s",
                    size,
                    path,
                )
                skipped.append(name)
                continue
            data = _snapshot(path)
            if len(data) > MAX_ENTRY_BYTES:
                logger.warning(
                    "Skipping an oversized NICO snapshot (%d bytes): %s",
                    len(data),
                    path,
                )
                skipped.append(name)
                continue
            component = _classify(path.relative_to(home))
            if not component:
                review.append(name)
            entries.append(
                {
                    "name": name,
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "kind": "sqlite" if data[:16] == _SQLITE_HEADER else "file",
                    "component": component or "unclassified",
                }
            )
            archive.writestr(f"files/{name}", data)
            if len(entries) > MAX_ENTRIES:
                raise NicoBackupError(
                    f"The NICO home holds more than {MAX_ENTRIES} state "
                    "files; a backup refuses to grow without bound."
                )
        manifest = {
            "payload": PAYLOAD_MARKER,
            "format": BACKUP_FORMAT,
            "version": BACKUP_VERSION,
            "created_at": _now_iso(now),
            "entries": entries,
            "skipped": skipped,
            "review": review,
            "shadowed": shadowed,
        }
        archive.writestr(
            "manifest.json", json.dumps(manifest, indent=2, sort_keys=True)
        )
    return buffer.getvalue(), entries, skipped, review, shadowed


def create_backup(
    destination: Any,
    *,
    passphrase: str = "",
    config: Any = None,
    now: Optional[float] = None,
    admission_priority: Optional[int] = None,
) -> Dict[str, Any]:
    """Write an encrypted backup of the NICO state and return its metadata.

    A backup is storage-heavy work, so it passes the resource controller's
    ``backup`` budget: a scheduled backup is routine work (P3) and waits while
    the user is in a conversation, while a backup the user asked for is
    interactive work (P2) and may run immediately. Refusing is always explicit
    -- the NICO state is untouched and no archive is written -- and an existing
    backup is never removed to make room.

    Free space is checked twice: before the payload is built (cheap, from file
    sizes) and again against the *actual* container size before the write, so a
    volume that filled up during the snapshot is reported instead of leaving a
    truncated archive.
    """
    moment = time.time() if now is None else now
    target = Path(destination).expanduser()
    if target.exists():
        raise NicoBackupError(
            f"{target} already exists; choose a new path so an older backup is "
            "never silently overwritten."
        )
    snapshot = _discover(config)
    if not snapshot.files:
        raise NicoBackupError(
            "There is no NICO state to back up in "
            f"{_home(config)}. Start NICO once so its config exists."
        )
    # Check before building the payload: a backup that cannot fit must not
    # spend minutes snapshotting databases into memory first.
    required = estimate_backup_size(config, snapshot=snapshot)["required_bytes"]
    check_space(target, required, purpose="a backup")

    from openjarvis.nico.admission import (
        P_ROUTINE,
        Workload,
        get_admission_controller,
    )

    admission = get_admission_controller(config)
    priority = P_ROUTINE if admission_priority is None else int(admission_priority)
    with admission.lease(
        Workload.BACKUP,
        priority=priority,
        disk_gb=required / (1024**3),
        reason="backup",
    ) as decision:
        if not decision.allowed:
            raise NicoBackupError(
                "Backup deferred: "
                + (decision.deferred_reason or "resources are not available")
                + ". The NICO state is unchanged and no archive was written."
            )
        payload, entries, skipped, review, shadowed = _build_payload(
            config, now=moment, snapshot=snapshot
        )
        if not entries:
            raise NicoBackupError(
                f"No NICO state file in {_home(config)} could be read; "
                "nothing was written."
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
        # Recheck with the real container size: the first estimate is built from
        # file sizes and a temporary snapshot can be larger than its database.
        check_space(
            target,
            len(text.encode("utf-8")) + _MIN_FREE_SPACE,
            purpose="the backup archive",
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        # A per-run temporary name: two backups writing the same path (a manual
        # run beside the timer) no longer share one temporary file, so they
        # cannot interleave into a half-written archive.
        temporary = target.with_name(f".{target.name}.{secrets.token_hex(4)}.nico-tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            _atomic_replace(temporary, target)
        except OSError as exc:
            # A full disk or an unplugged SSD must read as a failed backup, not
            # as a traceback, and no half-written file is left under the name
            # of a backup that never finished.
            raise NicoBackupError(
                f"Could not write the backup {target}: {exc}"
            ) from exc
        finally:
            try:
                temporary.unlink()
            except OSError:
                pass
        if review or shadowed:
            logger.warning(
                "NICO backup needs a coverage review: %d file(s) not in the "
                "contract, %d state-looking file(s) inside a runtime directory",
                len(review),
                len(shadowed),
            )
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
            "skipped": skipped,
            "review": review,
            "shadowed": shadowed,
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
    kind: str = "file"

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "BackupEntry":
        name = str(raw.get("name") or "")
        if not _SAFE_NAME.fullmatch(name) or ".." in name.split("/"):
            raise NicoBackupError(f"Refusing an unsafe backup entry name: {name!r}")
        size = int(raw.get("size") or -1)
        digest = str(raw.get("sha256") or "")
        if size < 0 or len(digest) != 64:
            raise NicoBackupError(f"Backup entry {name!r} has no usable hash.")
        kind = str(raw.get("kind") or "file")
        if kind not in {"file", "sqlite"}:
            raise NicoBackupError(
                f"Backup entry {name!r} has an unknown kind: {kind!r}"
            )
        return cls(name=name, size=size, sha256=digest, kind=kind)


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
        raise NicoBackupError("The decrypted payload is not a valid archive.") from exc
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
    if int(manifest.get("version") or 0) != BACKUP_VERSION:
        raise NicoBackupError(
            "The backup payload was written by an incompatible NICO build "
            f"(version {manifest.get('version')!r}); this build reads "
            f"version {BACKUP_VERSION}."
        )
    entries = [BackupEntry.from_dict(raw) for raw in manifest.get("entries") or []]
    if not entries:
        # An archive with nothing in it would "restore" nothing and report
        # success, which hides a truncated backup.
        raise NicoBackupError(
            "The backup has no files to restore; it is empty or truncated."
        )
    if len(entries) > MAX_ENTRIES:
        raise NicoBackupError("The backup lists more files than NICO can restore.")
    names = [entry.name for entry in entries]
    if len(set(names)) != len(names):
        raise NicoBackupError(
            "The backup lists the same file twice; it was not written by "
            "this NICO build."
        )
    # A restore holds every payload in memory at once, so the declared
    # total is bounded before a single entry is read: a manifest that
    # names hundreds of large files cannot make the restore exhaust RAM.
    declared = sum(entry.size for entry in entries)
    if declared > MAX_PAYLOAD_BYTES:
        raise NicoBackupError(
            "The backup declares more state than a restore handles at once "
            f"({declared} bytes); refusing it."
        )
    return archive_file, entries


def _read_entry(archive_file: zipfile.ZipFile, entry: BackupEntry) -> bytes:
    try:
        info = archive_file.getinfo(f"files/{entry.name}")
    except KeyError as exc:
        raise NicoBackupError(
            f"The backup is missing its payload for {entry.name!r}."
        ) from exc
    if entry.size > MAX_ENTRY_BYTES or entry.size > MAX_PAYLOAD_BYTES:
        raise NicoBackupError(f"{entry.name!r} is larger than expected.")
    if info.file_size != entry.size:
        raise NicoBackupError(
            f"The backup declares {entry.size} bytes for {entry.name!r} but "
            f"its archive entry holds {info.file_size}; refusing it."
        )
    # Read in bounded chunks: a crafted ZIP can declare one size and
    # decompress to another, so memory is capped by the declared payload
    # instead of by the header or the compressed stream.
    chunks: List[bytes] = []
    total = 0
    try:
        with archive_file.open(info) as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > entry.size:
                    raise NicoBackupError(
                        f"{entry.name!r} decompresses to more than its "
                        "manifest declares; refusing it."
                    )
                chunks.append(chunk)
    except NicoBackupError:
        raise
    except (zipfile.BadZipFile, zlib.error, OSError, RuntimeError, EOFError) as exc:
        raise NicoBackupError(
            f"Could not read {entry.name!r} from the backup: {exc}"
        ) from exc
    data = b"".join(chunks)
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


def _stage(destination: Path, data: bytes) -> Path:
    """Write *data* to an owner-only staged file beside *destination*."""
    temporary = destination.with_name(
        f".{destination.name}.{secrets.token_hex(4)}.nico-restore"
    )
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        _unlink_if_present(temporary)
        raise
    return temporary


def _discard(staged: List[tuple[Path, Path, "BackupEntry"]]) -> None:
    for temporary, _, _ in staged:
        _unlink_if_present(temporary)


def _verify_file(path: Path, entry: "BackupEntry") -> None:
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise NicoBackupError(f"Could not re-read {entry.name!r}: {exc}") from exc
    if digest != entry.sha256:
        raise NicoBackupError(
            f"Integrity check failed for {entry.name!r}; refusing to keep it."
        )


def _clean_staged(home: Path) -> None:
    """Remove staged files left behind by an interrupted restore.

    Only the ``.nico-restore`` files are removed: a ``.nico-pre-restore``
    file is the previous version of a file that a killed restore had
    already replaced, so it is the copy worth keeping.
    """
    for root, directories, files in os.walk(home, followlinks=False):
        directories[:] = [
            name for name in directories if not (Path(root) / name).is_symlink()
        ]
        for name in files:
            if name.startswith(".") and name.endswith(".nico-restore"):
                _unlink_if_present(Path(root) / name)


def restore_backup(
    archive: Any,
    *,
    passphrase: str = "",
    target_home: Optional[Any] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Restore a backup into *target_home* after verifying every entry.

    The restore is a transaction over files:

    1. every entry is decrypted and hash-checked in memory (nothing on disk
       is touched when the archive is corrupt or the passphrase is wrong);
    2. every entry is written to a staged file beside its destination and
       hash-checked again from disk;
    3. only then is each destination replaced, keeping the previous file
       beside it until the whole set has landed and been read back.

    A failure at any point (a full disk, a locked file, an interrupted
    process) therefore puts the previous state back instead of leaving a
    mix of old and new files in a working installation.
    """
    home = (
        Path(target_home).expanduser().resolve() if target_home else _home().resolve()
    )
    archive_file, entries = _open_payload(archive, passphrase)
    with archive_file:
        payloads = [(entry, _read_entry(archive_file, entry)) for entry in entries]

    total = sum(len(data) for _, data in payloads)
    # The restore stages every entry beside its destination and keeps the
    # previous version of a replaced file until the whole set has landed,
    # so it needs roughly twice the payload before it writes anything.
    check_space(
        home,
        _required_bytes(total, _RESTORE_SPACE_FACTOR),
        purpose="a restore",
    )
    conflicts = [entry.name for entry, _ in payloads if _occupied(home / entry.name)]
    if conflicts and not force:
        raise NicoBackupError(
            "Refusing to overwrite existing NICO state: "
            + ", ".join(conflicts)
            + ". Re-run with --force to replace it."
        )

    staged: List[tuple[Path, Path, BackupEntry]] = []
    try:
        home.mkdir(parents=True, exist_ok=True)
        _clean_staged(home)
        for entry, data in payloads:
            candidate = home / entry.name
            if candidate.is_symlink():
                raise NicoBackupError(
                    f"Refusing to replace the symlink {entry.name!r}."
                )
            destination = candidate.resolve()
            if not destination.is_relative_to(home):
                raise NicoBackupError(
                    f"Refusing to write outside the NICO home: {entry.name!r}"
                )
            destination.parent.mkdir(parents=True, exist_ok=True)
            staged.append((_stage(destination, data), destination, entry))
        for temporary, _, entry in staged:
            _verify_file(temporary, entry)
    except Exception as exc:
        _discard(staged)
        if isinstance(exc, NicoBackupError):
            raise
        raise NicoBackupError(
            f"Could not prepare the restore; nothing was replaced: {exc}"
        ) from exc

    committed: List[tuple[Path, Optional[Path]]] = []
    try:
        for temporary, destination, entry in staged:
            previous: Optional[Path] = None
            if _occupied(destination):
                previous = destination.with_name(
                    f".{destination.name}.{secrets.token_hex(4)}.nico-pre-restore"
                )
                _atomic_replace(destination, previous)
            # Record the pair before installing the new file: if that
            # replace fails, the old file is only at `previous`, so the
            # rollback has to know about it.
            committed.append((destination, previous))
            _atomic_replace(temporary, destination)
            if entry.kind == "sqlite":
                # A WAL left from the replaced database must never be
                # replayed onto the restored file.
                for suffix in ("-wal", "-shm"):
                    _unlink_if_present(Path(str(destination) + suffix))
        # Verify what landed on disk before dropping the previous copies.
        for _, _, entry in staged:
            _verify_file(home / entry.name, entry)
    except Exception as exc:
        for destination, previous in reversed(committed):
            try:
                if previous is not None:
                    _atomic_replace(previous, destination)
                else:
                    _unlink_if_present(destination)
            except OSError:  # pragma: no cover - disk-level failure
                logger.error(
                    "Could not roll back %s; the previous version is %s",
                    destination,
                    previous,
                )
        _discard(staged)
        if isinstance(exc, NicoBackupError):
            raise
        raise NicoBackupError(
            f"Restoring the backup failed and the previous state was put back: {exc}"
        ) from exc

    for _, previous in committed:
        if previous is not None:
            _unlink_if_present(previous)
    _discard(staged)

    logger.info("NICO backup restored into %s (%d file(s))", home, len(entries))
    return {
        "home": str(home),
        "restored": [entry.name for entry in entries],
        "entries": len(entries),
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
    "KNOWN_STATE",
    "PROTECTED_STATE_NAMES",
    "available_ciphers",
    "check_space",
    "coverage",
    "create_backup",
    "estimate_backup_size",
    "inspect_backup",
    "read_container",
    "resolve_passphrase",
    "restore_backup",
    "state_files",
    "state_paths",
    "verify_backup",
]
