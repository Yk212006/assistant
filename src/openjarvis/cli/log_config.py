"""Global logging configuration for the OpenJarvis CLI."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional, Union

from openjarvis.core.paths import get_config_dir
from openjarvis.security.credential_stripper import CredentialStripper

_stripper = CredentialStripper()


class SanitizingFormatter(logging.Formatter):
    """Formatter that redacts credentials from log messages."""

    def format(self, record: logging.LogRecord) -> str:
        msg = super().format(record)
        return _stripper.strip(msg)


def setup_logging(
    verbose: bool = False,
    quiet: bool = False,
    log_file: Optional[Union[str, Path]] = None,
    *,
    max_bytes: int = 5 * 1024 * 1024,
    backups: int = 3,
    also_loggers: tuple[str, ...] = (),
) -> logging.Logger:
    """Configure the ``openjarvis`` logger.

    Parameters
    ----------
    verbose:
        Set log level to DEBUG.
    quiet:
        Set log level to ERROR (overrides verbose if both set).
    log_file:
        Path for a rotating file handler.  When *verbose* is ``True``
        and no *log_file* is given, defaults to
        ``~/.openjarvis/cli.log``.
    max_bytes, backups:
        Rotation window for the file handler.
    also_loggers:
        Extra logger names that share the same rotating handler. ``serve``
        uses this for ``uvicorn`` so its access log rotates with the
        application log instead of growing the console redirect forever.

    Returns
    -------
    The configured ``openjarvis`` logger.
    """
    logger = logging.getLogger("openjarvis")

    # Clear existing handlers to avoid duplication across calls
    logger.handlers.clear()

    if quiet:
        level = logging.ERROR
    elif verbose:
        level = logging.DEBUG
    else:
        level = logging.WARNING

    logger.setLevel(level)

    # Console handler
    console_handler = logging.StreamHandler()
    console_handler.setLevel(level)
    fmt = SanitizingFormatter("%(levelname)s %(name)s: %(message)s")
    console_handler.setFormatter(fmt)
    logger.addHandler(console_handler)

    # File handler (verbose or explicit path)
    if verbose or log_file is not None:
        if log_file is None:
            from openjarvis.security.file_utils import secure_mkdir

            log_dir = get_config_dir()
            secure_mkdir(log_dir)
            log_file = log_dir / "cli.log"
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            str(log_file),
            maxBytes=max(1, int(max_bytes)),
            backupCount=max(0, int(backups)),
            encoding="utf-8",
        )
        file_handler.setLevel(logging.DEBUG)
        file_fmt = SanitizingFormatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s"
        )
        file_handler.setFormatter(file_fmt)
        logger.addHandler(file_handler)

        for name in also_loggers:
            extra = logging.getLogger(name)
            extra.handlers = [
                handler
                for handler in extra.handlers
                if not isinstance(handler, RotatingFileHandler)
            ]
            extra.addHandler(file_handler)
            extra.setLevel(logging.DEBUG if verbose else logging.INFO)
            # Do not duplicate every line through the root logger.
            extra.propagate = False

    return logger
