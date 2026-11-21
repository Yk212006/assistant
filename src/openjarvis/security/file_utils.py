"""Secure file and directory creation helpers.

All OpenJarvis data files under ``~/.openjarvis/`` should be created
through these helpers to ensure consistent, restrictive permissions.

POSIX has permission bits (``0o700``/``0o600``); Windows does not. ``os.chmod``
on Windows only toggles a read-only flag, so a "private" file created that way
is still readable by every account on the machine. On Windows these helpers
therefore rewrite the DACL with ``icacls``: inheritance is removed and only the
current user is granted access. :func:`acl_is_private` verifies the result with
the actual ACL rather than a mode number, and :func:`windows_acl_sids` exposes
the ACE principals so a test or diagnostic can prove it.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Optional, Set

#: Well-known Windows SIDs that must never hold access to a private file:
#: Everyone, BUILTIN\Users, Authenticated Users and Guests.
_BROAD_WINDOWS_SIDS = frozenset({"S-1-1-0", "S-1-5-32-545", "S-1-5-11", "S-1-5-32-546"})

_ICACLS_TIMEOUT_SECONDS = 15


def _run_quietly(command: list[str]) -> Optional[subprocess.CompletedProcess[str]]:
    try:
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=_ICACLS_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - platform
        return None


def windows_current_user_sid() -> Optional[str]:
    """Return the current account's SID, or ``None`` when it cannot be read.

    A SID (not a localized account name) is used so the resulting ACL is
    identical on an English, German or Japanese Windows install.
    """
    if os.name != "nt":  # pragma: no cover - Windows only
        return None
    # A POSIX ``whoami`` earlier on PATH (Git Bash, MSYS, WSL tools) does not
    # understand ``/user``; address the Windows binary directly.
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    whoami = system_root / "System32" / "whoami.exe"
    command = [str(whoami), "/user", "/fo", "csv", "/nh"]
    if not whoami.is_file():  # pragma: no cover - unusual Windows layout
        command = ["whoami", "/user", "/fo", "csv", "/nh"]
    completed = _run_quietly(command)
    if completed is None or completed.returncode != 0:
        return None
    for line in completed.stdout.splitlines():
        for field in line.split(","):
            candidate = field.strip().strip('"')
            if candidate.startswith("S-1-"):
                return candidate
    return None


def _windows_restrict(path: Path, *, directory: bool) -> bool:
    """Replace *path*'s DACL with a single grant to the current user."""
    sid = windows_current_user_sid()
    icacls = shutil.which("icacls")
    if not sid or not icacls:
        return False
    # Remove explicit broad grants first. A principal that is absent makes this
    # call fail, which is expected and deliberately not treated as an error.
    _run_quietly(
        [icacls, str(path), "/remove:g", *(f"*{s}" for s in _BROAD_WINDOWS_SIDS)]
    )
    grant = f"*{sid}:" + ("(OI)(CI)F" if directory else "F")
    completed = _run_quietly([icacls, str(path), "/inheritance:r", "/grant:r", grant])
    return completed is not None and completed.returncode == 0


def restrict_permissions(path: Path, mode: int = 0o600) -> None:
    """Enforce owner-only access to *path*.

    On POSIX the *mode* is applied exactly. On Windows the DACL is rewritten so
    only the current user keeps access; the mode is still applied as a fallback
    when ACL enforcement is unavailable, because a read-only flag is better
    than nothing even though it is not equivalent to ``0o600``.
    """
    target = Path(path)
    if os.name == "nt":  # pragma: no cover - Windows only
        if _windows_restrict(target, directory=target.is_dir()):
            return
    os.chmod(target, mode)


def windows_acl_sids(path: Path) -> Optional[Set[str]]:
    """Return the SIDs holding access to *path* on Windows, or ``None``.

    ``None`` means the ACL could not be read (not Windows, no PowerShell, an
    unreadable file), which callers treat as "not verified" rather than as
    private.
    """
    if os.name != "nt":  # pragma: no cover - Windows only
        return None
    target = str(Path(path))
    escaped = target.replace("'", "''")
    script = (
        f"$acl = Get-Acl -LiteralPath '{escaped}'; "
        "$acl.Access | ForEach-Object { "
        "try { $_.IdentityReference.Translate("
        "[System.Security.Principal.SecurityIdentifier]).Value } "
        "catch { $_.IdentityReference.Value } }"
    )
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if not shell:
        return None
    completed = _run_quietly(
        [shell, "-NoProfile", "-NonInteractive", "-Command", script]
    )
    if completed is None or completed.returncode != 0:
        return None
    sids = {line.strip() for line in completed.stdout.splitlines() if line.strip()}
    return sids or None


def acl_is_private(path: Path) -> bool:
    """Return whether *path* is readable only by its owner.

    On POSIX this is "no group/other bits". On Windows it is "the DACL exists
    and contains none of the broad well-known principals", which is the
    property ``0o600`` is meant to express.
    """
    target = Path(path)
    if os.name != "nt":
        try:
            return stat.S_IMODE(target.stat().st_mode) & 0o077 == 0
        except OSError:
            return False
    sids = windows_acl_sids(target)
    if not sids:
        return False
    return not (sids & _BROAD_WINDOWS_SIDS)


def secure_mkdir(path: Path, mode: int = 0o700) -> Path:
    """Create a directory with restrictive permissions.

    Creates parent directories as needed, then restricts *mode* on the
    target directory (even if it already exists).
    """
    path.mkdir(parents=True, exist_ok=True)
    restrict_permissions(path, mode)
    return path


def secure_create(path: Path, mode: int = 0o600) -> Path:
    """Ensure a file exists with restrictive permissions.

    Creates the parent directory with ``0o700`` if needed, touches the
    file if it doesn't exist, and restricts *mode* on it.
    """
    secure_mkdir(path.parent, mode=0o700)
    if not path.exists():
        path.touch()
    restrict_permissions(path, mode)
    return path


def secure_write_text(
    path: Path,
    content: str,
    *,
    mode: int = 0o600,
    encoding: str = "utf-8",
) -> Path:
    """Atomically replace *path* with owner-only text content.

    The temporary file is created in the destination directory so
    :func:`os.replace` remains atomic. Permissions are restricted before
    secret bytes are written, then re-applied after replacement for platforms
    whose replace semantics preserve the destination's prior mode.
    """
    secure_mkdir(path.parent, mode=0o700)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    temporary_path = Path(temporary_name)
    try:
        # Windows has no fchmod, so the DACL is rewritten through the path
        # before the secret is written into the file.
        if hasattr(os, "fchmod") and os.name != "nt":
            os.fchmod(fd, mode)
        else:  # pragma: no cover - Windows only
            restrict_permissions(temporary_path, mode)
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        restrict_permissions(path, mode)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        temporary_path.unlink(missing_ok=True)
        raise
    return path


def secure_write_json(path: Path, payload: Any, *, mode: int = 0o600) -> Path:
    """Atomically persist JSON with restrictive permissions."""
    return secure_write_text(
        path,
        json.dumps(payload, indent=2),
        mode=mode,
        encoding="utf-8",
    )


__all__ = [
    "acl_is_private",
    "restrict_permissions",
    "secure_create",
    "secure_mkdir",
    "secure_write_json",
    "secure_write_text",
    "windows_acl_sids",
    "windows_current_user_sid",
]
