"""Scheduled NICO backups with external-drive awareness and rotation.

``nico.backup_interval_hours`` enables the schedule; zero disables it. A
backup is only written to a configured ``nico.backup_dir`` and every run is
verified before older archives are rotated, so a corrupt archive is never
allowed to replace a good one.
"""

from __future__ import annotations

import logging
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from openjarvis.nico.backup import (
    NicoBackupError,
    create_backup,
    resolve_passphrase,
    verify_backup,
)

logger = logging.getLogger("openjarvis.nico.backup_schedule")

_PREFIX = "nico-backup-"
_SUFFIX = ".nico"

#: One backup at a time per backup directory. The systemd oneshot unit never
#: overlaps itself, but a manual `jarvis backup schedule` beside the timer
#: would write two archives and rotate twice; the lock makes the second run
#: report that a backup is already running instead of racing the first.
_LOCK_NAME = ".nico-backup.lock"
_LOCK_STALE_SECONDS = 6 * 3600


class BackupScheduleError(RuntimeError):
    """Raised when the backup schedule is misconfigured."""


def backup_dir(config: Any = None) -> Optional[Path]:
    nico = getattr(config, "nico", None)
    raw = str(getattr(nico, "backup_dir", "") or "").strip()
    return Path(raw).expanduser() if raw else None


def interval_hours(config: Any = None) -> float:
    nico = getattr(config, "nico", None)
    try:
        return max(0.0, float(getattr(nico, "backup_interval_hours", 0.0) or 0.0))
    except (TypeError, ValueError):
        return 0.0


def keep_count(config: Any = None) -> int:
    nico = getattr(config, "nico", None)
    try:
        return max(1, min(int(getattr(nico, "backup_keep", 7) or 7), 365))
    except (TypeError, ValueError):
        return 7


#: Mount points a Linux/macOS desktop uses for removable media. There is no
#: portable "is removable" flag: Linux mount options do not carry one, so the
#: path is the only reliable signal outside Windows.
_POSIX_EXTERNAL_PREFIXES = ("/media/", "/mnt/", "/run/media/", "/Volumes/")


def _is_external_mount(device: str, mount: str, opts: str, *, windows: bool) -> bool:
    """Whether the volume at *mount* looks like removable media.

    Windows reports removable drives through the drive letter; POSIX systems
    mount them under a conventional directory instead. The platform is passed
    in so both branches are testable without faking ``os.name``.
    """
    if "removable" in opts:
        return True
    if windows:
        return bool(device) and str(device).upper().startswith(("E:", "F:", "G:", "H:"))
    return str(mount).startswith(_POSIX_EXTERNAL_PREFIXES)


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _acquire_lock(lock: Path) -> Optional[int]:
    """Create the lock file exclusively; break a stale one at most once.

    A lock older than ``_LOCK_STALE_SECONDS`` is presumed left by a killed
    backup: without that escape a crash would block every later backup
    forever. It is never broken while it is still fresh.
    """
    for attempt in (0, 1):
        try:
            return os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            try:
                age = time.time() - lock.stat().st_mtime
            except OSError:
                return None
            if attempt or age < _LOCK_STALE_SECONDS:
                return None
            logger.warning(
                "Removing a stale backup lock (%s, %d s old)", lock, int(age)
            )
            _unlink(lock)
        except OSError as exc:
            raise BackupScheduleError(
                f"Could not create the backup lock {lock}: {exc}"
            ) from exc
    return None


@contextmanager
def exclusive(directory: Path) -> Iterator[None]:
    """Hold the backup lock for *directory*, or report who holds it."""
    lock = directory / _LOCK_NAME
    descriptor = _acquire_lock(lock)
    if descriptor is None:
        raise BackupScheduleError(
            f"Another backup is already running ({lock}). NICO does not "
            "start a second one: wait for the first to finish, then re-run."
        )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(f"{os.getpid()} {int(time.time())}\n")
        yield
    finally:
        _unlink(lock)


def _drive_info(directory: Path) -> Dict[str, Any]:
    """Describe the volume holding *directory* without assuming it exists."""
    info: Dict[str, Any] = {
        "path": str(directory),
        "exists": directory.exists(),
        "is_external": None,
        "device": "",
        "filesystem": "",
        "free_gb": None,
    }
    try:
        import psutil
    except ImportError:
        return info
    try:
        partitions = psutil.disk_partitions(all=False)
    except Exception:  # pragma: no cover - platform dependent
        return info
    target = str(directory.resolve()) if directory.exists() else str(directory)
    best: Any = None
    for partition in partitions:
        mount = partition.mountpoint.rstrip("\\/") or partition.mountpoint
        if target.lower().startswith(str(mount).lower()):
            if best is None or len(str(mount)) > len(str(best.mountpoint)):
                best = partition
    if best is None:
        return info
    info["device"] = best.device
    info["filesystem"] = best.fstype
    opts = (best.opts or "").lower()
    info["is_external"] = _is_external_mount(
        str(best.device or ""),
        str(best.mountpoint or ""),
        opts,
        windows=os.name == "nt",
    )
    try:
        usage = psutil.disk_usage(best.mountpoint)
        info["free_gb"] = round(usage.free / (1024**3), 2)
    except Exception:  # pragma: no cover - platform dependent
        pass
    return info


def list_backups(config: Any = None) -> List[Path]:
    directory = backup_dir(config)
    if directory is None or not directory.is_dir():
        return []
    archives = [
        path
        for path in directory.iterdir()
        if path.is_file() and path.name.startswith(_PREFIX) and path.suffix == _SUFFIX
    ]
    archives.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    return archives


def destination_for(config: Any = None, *, now: Optional[float] = None) -> Path:
    directory = backup_dir(config)
    if directory is None:
        raise BackupScheduleError(
            "No backup directory is configured. Set nico.backup_dir to the "
            "external SSD folder."
        )
    moment = time.time() if now is None else float(now)
    stamp = datetime.fromtimestamp(moment, tz=timezone.utc).strftime("%Y%m%d-%H%M%S")
    candidate = directory / f"{_PREFIX}{stamp}{_SUFFIX}"
    counter = 1
    while candidate.exists():
        candidate = directory / f"{_PREFIX}{stamp}-{counter}{_SUFFIX}"
        counter += 1
    return candidate


def is_due(config: Any = None, *, now: Optional[float] = None) -> bool:
    span = interval_hours(config)
    if span <= 0:
        return False
    archives = list_backups(config)
    if not archives:
        return True
    moment = time.time() if now is None else float(now)
    newest = archives[0].stat().st_mtime
    return (moment - newest) >= span * 3600


def rotate(config: Any = None) -> List[str]:
    """Delete the oldest archives beyond ``nico.backup_keep``."""
    archives = list_backups(config)
    keep = keep_count(config)
    removed: List[str] = []
    for path in archives[keep:]:
        try:
            path.unlink()
            removed.append(str(path))
        except OSError as exc:
            logger.warning("Could not remove old backup %s: %s", path, exc)
    return removed


def status(config: Any = None) -> Dict[str, Any]:
    directory = backup_dir(config)
    archives = list_backups(config)
    latest = archives[0] if archives else None
    span = interval_hours(config)
    next_due = None
    if latest is not None and span > 0:
        next_due = datetime.fromtimestamp(
            latest.stat().st_mtime + span * 3600, tz=timezone.utc
        ).isoformat()
    return {
        "enabled": span > 0,
        "interval_hours": span,
        "keep": keep_count(config),
        "directory": str(directory) if directory else "",
        "drive": _drive_info(directory) if directory else None,
        "count": len(archives),
        "latest": str(latest) if latest else "",
        "latest_at": (
            datetime.fromtimestamp(latest.stat().st_mtime, tz=timezone.utc).isoformat()
            if latest
            else ""
        ),
        "due": is_due(config),
        "next_due": next_due,
    }


def run_scheduled(
    config: Any = None,
    *,
    passphrase: str = "",
    force: bool = False,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Create and verify a backup when the schedule says it is due."""
    if not force and not is_due(config, now=now):
        return {"ran": False, "reason": "not due", "status": status(config)}
    directory = backup_dir(config)
    if directory is None:
        raise BackupScheduleError(
            "No backup directory is configured. Set nico.backup_dir first."
        )
    if not directory.exists():
        raise BackupScheduleError(
            f"The backup directory does not exist (is the SSD connected?): {directory}"
        )
    # Windows can fall back to DPAPI without a passphrase; nothing else can, so
    # resolve the environment/file source here instead of making every caller
    # remember that NICO_BACKUP_PASSPHRASE exists.
    passphrase = passphrase or resolve_passphrase()
    with exclusive(directory):
        target = destination_for(config, now=now)
        created = create_backup(target, passphrase=passphrase, config=config, now=now)
        verified = verify_backup(target, passphrase=passphrase)
        if not verified.get("verified", False):
            raise NicoBackupError(
                "The new backup failed verification; it was left in place for "
                "inspection and rotation was skipped."
            )
        removed = rotate(config)
    logger.info("Scheduled backup written to %s", target)
    return {
        "ran": True,
        "backup": created,
        "verified": verified,
        "rotated": removed,
        "status": status(config),
    }


__all__ = [
    "BackupScheduleError",
    "backup_dir",
    "exclusive",
    "destination_for",
    "interval_hours",
    "is_due",
    "keep_count",
    "list_backups",
    "rotate",
    "run_scheduled",
    "status",
]
