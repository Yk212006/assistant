"""Single-owner ownership of a WhatsApp auth directory.

Baileys keeps one live socket per authenticated session. Two processes opening
the same auth directory do not "share" the session: they fight over the same
credential files, and WhatsApp frequently invalidates the login as a result.
That is a data-loss bug, not a resource-contention bug, so ownership has to be
exclusive and it has to fail closed.

This module provides the two pieces that exclusivity needs:

* :class:`AuthDirLock` -- an atomic, stale-aware inter-process lock file in the
  auth directory. Ownership records the pid, the owning process's start token
  (so a recycled pid is not mistaken for the original owner) and a random
  token, and is written with owner-only permissions where the platform
  supports it.
* :func:`write_bridge_status` / :func:`read_bridge_status` -- a coarse,
  versioned, log-safe status file so a *different* process (``jarvis health``,
  ``jarvis doctor``, ``jarvis whatsapp status``) can report what the serving
  process's bridge is doing without starting one of its own.

Neither file ever contains credentials, QR payloads, message text, full phone
numbers or raw JIDs. The status file is written atomically, carries a
heartbeat timestamp, and is interpreted fail-closed: an unreadable, corrupt or
stale file means "unknown", never "connected".
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

#: Schema version of both files. A reader that does not understand the version
#: refuses the file instead of guessing at its fields.
SCHEMA_VERSION = 1

LOCK_NAME = ".openjarvis-bridge.lock"
STATUS_NAME = ".openjarvis-bridge-status.json"

#: A status file older than this is not evidence of anything: the owner may
#: have been suspended, killed, or simply stopped heart-beating.
STATUS_TTL_SECONDS = 90.0

#: The same coarse states a caller may report. ``error`` never means "the
#: process is gone"; ``process`` is reported separately.
STATE_CONNECTED = "connected"
STATE_CONNECTING = "connecting"
STATE_DISCONNECTED = "disconnected"
STATE_ERROR = "error"
STATE_UNKNOWN = "unknown"

_COARSE_STATES = frozenset(
    {STATE_CONNECTED, STATE_CONNECTING, STATE_DISCONNECTED, STATE_ERROR}
)

#: Only these fields ever leave the owning process. Anything else in the file
#: is ignored by the reader, so a future writer cannot leak through it.
_SAFE_STATUS_FIELDS = (
    "state",
    "logged_out",
    "error",
    "account",
    "bridge_pid",
    "last_connected_at",
    "owner_pid",
    "role",
)


class AuthDirBusy(RuntimeError):
    """Raised when another live process already owns the auth directory."""

    def __init__(self, owner_pid: Optional[int], role: str = "") -> None:
        self.owner_pid = owner_pid
        self.role = role
        where = f"pid {owner_pid}" if owner_pid else "another process"
        kind = f" ({role})" if role else ""
        super().__init__(
            f"The WhatsApp auth directory is already owned by {where}{kind}."
            " Two bridges on one login invalidate the session, so the second"
            " one is refused."
        )


def _restrict(path: Path) -> None:
    """Best-effort owner-only permissions. Windows ACLs are inherited."""
    try:
        os.chmod(path, 0o600)
    except OSError:  # pragma: no cover - platform without POSIX modes
        pass


def _process_alive(pid: int) -> bool:
    """Return whether *pid* names a live process we may inspect."""
    if pid <= 0:
        return False
    if os.name == "nt":  # pragma: no cover - exercised on Windows only
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle:
            return False
        try:
            kernel32.CloseHandle(handle)
            return True
        except Exception:
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Someone else's process: it exists, and it is not ours to signal.
        return True
    except OSError:  # pragma: no cover - defensive
        return False
    return True


def _process_start_token(pid: int) -> Optional[str]:
    """Return a start-time token for *pid*, or ``None`` when unavailable.

    A pid alone is not identity: pids are reused. Comparing the recorded start
    token with the current one turns a recycled pid into an obvious mismatch
    instead of a false "still running". Linux exposes it in ``/proc``; on
    Windows ``GetProcessTimes`` is used when ctypes can reach it. Anywhere
    else this returns ``None`` and the lock falls back to a liveness check,
    which is documented as the weaker guarantee.
    """
    if pid <= 0:
        return None
    try:
        if os.name == "nt":  # pragma: no cover - exercised on Windows only
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
            if not handle:
                return None
            created = wintypes.FILETIME()
            exited = wintypes.FILETIME()
            kernel = wintypes.FILETIME()
            user = wintypes.FILETIME()
            try:
                ok = kernel32.GetProcessTimes(
                    handle,
                    ctypes.byref(created),
                    ctypes.byref(exited),
                    ctypes.byref(kernel),
                    ctypes.byref(user),
                )
            finally:
                kernel32.CloseHandle(handle)
            if not ok:
                return None
            ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
            return f"win:{ticks}"
        stat = Path(f"/proc/{pid}/stat")
        fields = stat.read_text(encoding="utf-8", errors="replace").split()
        # Field 22 of /proc/<pid>/stat is starttime in clock ticks since boot.
        starttime = fields[21]
        boot = Path("/proc/sys/kernel/random/boot_id")
        boot_id = boot.read_text(encoding="utf-8").strip() if boot.is_file() else ""
        return f"posix:{boot_id}:{starttime}"
    except Exception:  # noqa: BLE001 - no token is a documented fallback
        return None


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


class AuthDirLock:
    """An atomic, stale-aware lock for one WhatsApp auth directory.

    The lock is a file created with ``O_CREAT | O_EXCL``, which is atomic on
    every supported platform. Reclaiming a stale lock renames it aside first
    (also atomic) and re-verifies the content it read, so two processes cannot
    both believe they reclaimed the same stale owner.
    """

    def __init__(self, auth_dir: str | Path, *, role: str = "serve") -> None:
        self._dir = Path(str(auth_dir)).expanduser()
        self._path = self._dir / LOCK_NAME
        self._role = str(role or "serve")
        self._token = uuid.uuid4().hex
        self._held = False

    @property
    def path(self) -> Path:
        return self._path

    @property
    def held(self) -> bool:
        return self._held

    def owner(self) -> Optional[Dict[str, Any]]:
        """Return the recorded owner record, or ``None`` when unlocked."""
        return _read_json(self._path)

    def owner_is_stale(self, record: Dict[str, Any]) -> bool:
        """Return whether *record* names an owner that is gone or recycled."""
        try:
            pid = int(record.get("pid") or 0)
        except (TypeError, ValueError):
            return True
        if not _process_alive(pid):
            return True
        recorded = str(record.get("start") or "")
        if recorded:
            current = _process_start_token(pid)
            if current is not None and current != recorded:
                # The pid exists but belongs to a different process.
                return True
        return False

    def acquire(self) -> bool:
        """Try to take the lock; ``False`` when a live owner holds it."""
        if self._held:
            return True
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.debug("Cannot create the WhatsApp auth directory: %s", exc)
            return False

        record = {
            "version": SCHEMA_VERSION,
            "token": self._token,
            "pid": os.getpid(),
            "start": _process_start_token(os.getpid()) or "",
            "role": self._role,
            "created_at": time.time(),
        }
        payload = json.dumps(record, sort_keys=True)
        if self._create(payload):
            return True

        existing = self.owner()
        if existing is None:
            # Unreadable but present: a half-written or corrupt file. It is not
            # proof of a live owner, but it is also not ours to delete blindly.
            try:
                raw = self._path.read_bytes()
            except OSError:
                raw = b""
            if raw:
                logger.debug("Discarding an unreadable bridge lock file")
                if not self._set_aside(None, raw):
                    return False
                if self._create(payload):
                    return True
            return False

        if not self.owner_is_stale(existing):
            return False
        # Reclaiming is only safe while the file still holds the record that was
        # judged stale: a fresh owner may have replaced it in the meantime.
        if not self._set_aside(existing, None):
            return False
        return self._create(payload)

    def release(self) -> None:
        """Drop the lock, but only when this process still owns it."""
        if not self._held:
            return
        self._held = False
        record = self.owner()
        if record is not None and str(record.get("token") or "") != self._token:
            # Someone else reclaimed it after we were presumed dead. Never
            # delete a lock we no longer own.
            return
        try:
            self._path.unlink()
        except OSError:
            logger.debug("Could not remove the bridge lock file", exc_info=True)

    def __enter__(self) -> "AuthDirLock":
        if not self.acquire():
            raise AuthDirBusy((self.owner() or {}).get("pid"), self._role)
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()

    # -- internals ----------------------------------------------------------

    def _create(self, payload: str) -> bool:
        try:
            fd = os.open(
                str(self._path),
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
            )
        except FileExistsError:
            return False
        except OSError as exc:  # pragma: no cover - unwritable directory
            logger.debug("Could not create the bridge lock file: %s", exc)
            return False
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:  # pragma: no cover - short write on a hostile filesystem
            try:
                self._path.unlink()
            except OSError:
                pass
            return False
        _restrict(self._path)
        self._held = True
        return True

    def _set_aside(
        self,
        expected: Optional[Dict[str, Any]],
        raw: Optional[bytes] = None,
    ) -> bool:
        """Rename a stale/corrupt lock aside, verifying it is still the same.

        Comparing *content* rather than bytes keeps the check stable across a
        key re-ordering or a formatting difference, and still refuses to move a
        file another process has just replaced.
        """
        try:
            current = self._path.read_bytes()
        except OSError:
            return False
        if expected is not None:
            try:
                if json.loads(current) != expected:
                    return False
            except (json.JSONDecodeError, ValueError):
                return False
        elif raw is not None and current != raw:
            return False
        aside = self._path.with_name(
            f"{LOCK_NAME}.stale.{os.getpid()}.{uuid.uuid4().hex[:8]}"
        )
        try:
            os.replace(self._path, aside)
        except OSError:
            return False
        try:
            aside.unlink()
        except OSError:  # pragma: no cover - best-effort cleanup
            logger.debug("Could not remove a stale bridge lock", exc_info=True)
        return True


def _status_path(auth_dir: str | Path) -> Path:
    return Path(str(auth_dir)).expanduser() / STATUS_NAME


def write_bridge_status(
    auth_dir: str | Path,
    *,
    state: str,
    logged_out: bool = False,
    error: bool = False,
    account: str = "",
    bridge_pid: Optional[int] = None,
    last_connected_at: Optional[float] = None,
    role: str = "serve",
) -> bool:
    """Atomically publish coarse bridge state for other processes.

    Returns ``False`` when the file could not be written; that is not an error
    the caller has to act on, because the local channel remains authoritative
    for its own process.
    """
    target = _status_path(auth_dir)
    payload = {
        "version": SCHEMA_VERSION,
        "state": state if state in _COARSE_STATES else STATE_UNKNOWN,
        "logged_out": bool(logged_out),
        "error": bool(error),
        "account": str(account or "")[:32],
        "bridge_pid": int(bridge_pid) if bridge_pid else 0,
        "last_connected_at": float(last_connected_at or 0.0),
        "owner_pid": os.getpid(),
        "role": str(role or "serve")[:32],
        "updated_at": time.time(),
    }
    temp = target.with_name(f"{STATUS_NAME}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        _restrict(temp)
        os.replace(temp, target)
        return True
    except OSError as exc:  # pragma: no cover - unwritable auth directory
        logger.debug("Could not publish the bridge status file: %s", exc)
        try:
            temp.unlink()
        except OSError:
            pass
        return False


def read_bridge_status(
    auth_dir: str | Path,
    *,
    ttl_seconds: float = STATUS_TTL_SECONDS,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Return the shared bridge state, or ``{}`` when it cannot be trusted.

    Fail-closed by construction: a missing, corrupt, future-dated, stale or
    dead-owner file yields an empty mapping, and every caller treats that as
    "unknown" rather than as a connection.
    """
    record = _read_json(_status_path(auth_dir))
    if not record:
        return {}
    try:
        if int(record.get("version") or 0) != SCHEMA_VERSION:
            return {}
        state = str(record.get("state") or "")
        if state not in _COARSE_STATES:
            return {}
        updated = float(record.get("updated_at") or 0.0)
    except (TypeError, ValueError):
        return {}
    moment = time.time() if now is None else float(now)
    if updated <= 0 or updated > moment + 60.0:
        return {}
    if moment - updated > max(float(ttl_seconds), 1.0):
        return {}
    try:
        owner_pid = int(record.get("owner_pid") or 0)
    except (TypeError, ValueError):
        return {}
    if not _process_alive(owner_pid):
        return {}
    result: Dict[str, Any] = {"updated_at": updated, "owner_pid": owner_pid}
    for key in _SAFE_STATUS_FIELDS:
        if key in record:
            result[key] = record[key]
    result["age_seconds"] = round(moment - updated, 3)
    return result


def clear_bridge_status(auth_dir: str | Path) -> None:
    """Remove the shared status file at a clean shutdown."""
    try:
        _status_path(auth_dir).unlink()
    except OSError:
        pass


def describe_owner(auth_dir: str | Path) -> Dict[str, Any]:
    """Return ``{"owned": bool, "pid": int, "role": str, "stale": bool}``."""
    lock = AuthDirLock(auth_dir)
    record = lock.owner()
    if record is None:
        return {"owned": False, "pid": 0, "role": "", "stale": False}
    stale = lock.owner_is_stale(record)
    return {
        "owned": not stale,
        "pid": int(record.get("pid") or 0),
        "role": str(record.get("role") or ""),
        "stale": stale,
    }


__all__ = [
    "AuthDirBusy",
    "AuthDirLock",
    "LOCK_NAME",
    "SCHEMA_VERSION",
    "STATE_CONNECTED",
    "STATE_CONNECTING",
    "STATE_DISCONNECTED",
    "STATE_ERROR",
    "STATE_UNKNOWN",
    "STATUS_NAME",
    "STATUS_TTL_SECONDS",
    "clear_bridge_status",
    "describe_owner",
    "read_bridge_status",
    "write_bridge_status",
]
