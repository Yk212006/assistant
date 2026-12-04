"""Size-based rotation for supervised NICO logs.

The supervised service used to append to ``server.log`` forever. Rotation here
is deliberately cooperation-free: it renames files and never truncates one.
On Windows a file that a live process still holds open cannot be renamed, so a
busy log is left untouched and reported instead of being lost. In-process
growth is handled where the writer owns the file, by the rotating handler that
``jarvis serve --log-file`` installs on the same logging system.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional, Union

logger = logging.getLogger("openjarvis.nico.log_rotation")

DEFAULT_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_BACKUPS = 3


def log_size(path: Union[str, Path]) -> int:
    """Return the current size of *path*, or 0 when it does not exist."""
    try:
        return Path(path).expanduser().stat().st_size
    except OSError:
        return 0


def rotate_log(
    path: Union[str, Path],
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backups: int = DEFAULT_BACKUPS,
    force: bool = False,
) -> Optional[Path]:
    """Rotate *path* when it is at least *max_bytes*.

    Returns the new backup path when a rotation happened, ``None`` when the
    file was missing, empty, small enough, or could not be renamed because it
    is still open. Never raises: logging must not crash the supervisor.
    """
    target = Path(path).expanduser()
    size = log_size(target)
    if size <= 0:
        return None
    if not force and size < max(1, int(max_bytes)):
        return None

    keep = max(0, int(backups))
    try:
        if keep == 0:
            target.unlink()
            return target
        oldest = target.with_name(f"{target.name}.{keep}")
        oldest.unlink(missing_ok=True)
        for index in range(keep - 1, 0, -1):
            source = target.with_name(f"{target.name}.{index}")
            if source.exists():
                source.replace(target.with_name(f"{target.name}.{index + 1}"))
        rotated = target.with_name(f"{target.name}.1")
        target.replace(rotated)
    except OSError as exc:
        # A Windows writer holding the file makes this the normal outcome for
        # a log that is still in use; the rotating handler covers that case.
        logger.warning("Could not rotate %s: %s", target, exc)
        return None
    logger.info("Rotated %s to %s", target, rotated)
    return rotated


__all__ = [
    "DEFAULT_BACKUPS",
    "DEFAULT_MAX_BYTES",
    "log_size",
    "rotate_log",
]
