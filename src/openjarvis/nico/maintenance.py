"""Housekeeping that must happen without a human typing a command.

Audit retention is opt-in through ``security.audit_retention_days``. The
``audit prune`` CLI still exists for an operator who wants to prune now, but a
supervised NICO must not depend on somebody remembering to run it, so the
scheduler calls :func:`maybe_prune_audit` at most once a day.

The guard has to survive a restart, so it is not a process flag: the newest row
in the audit database's ``audit_retention`` table is the record of the last
archive. A second process, or the same process after a restart, therefore sees
that retention already ran and does nothing.

Pruning itself stays conservative — it verifies the chain and archives before
deleting (see :meth:`openjarvis.security.audit.AuditLogger.prune`). This module
only decides *when* to ask, and never lets a failure escape into a scheduler
tick.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("openjarvis.nico.maintenance")

DEFAULT_PRUNE_INTERVAL_SECONDS = 86400.0

#: How long the scheduler waits before retrying a prune that failed. A daily
#: interval is right for a successful prune and wrong for a transient failure
#: (a locked database, a full disk), which would otherwise wait a whole day.
MAINTENANCE_RETRY_SECONDS = 300.0


def audit_retention_days(config: Any) -> int:
    """The configured retention window in days; zero means keep everything."""
    security = getattr(config, "security", None)
    try:
        return max(0, int(getattr(security, "audit_retention_days", 0) or 0))
    except (TypeError, ValueError):
        return 0


def audit_database_path(config: Any) -> Path:
    """The audit database the rest of the process writes to."""
    security = getattr(config, "security", None)
    raw = str(getattr(security, "audit_log_path", "") or "").strip()
    if raw:
        return Path(raw).expanduser()
    # The config root honours $OPENJARVIS_HOME; hard-coding the home directory
    # would put the audit log outside the installation a test or a portable
    # setup isolated.
    from openjarvis.core.paths import get_config_dir

    return get_config_dir() / "audit.db"


def maybe_prune_audit(
    config: Any,
    *,
    now: Optional[float] = None,
    min_interval_seconds: float = DEFAULT_PRUNE_INTERVAL_SECONDS,
) -> dict:
    """Prune expired audit rows when retention is on and a day has passed.

    Returns a small report; ``pruned`` is the number of rows archived and
    removed. A disabled window, a recent run, a broken chain or an I/O failure
    all return ``pruned: 0`` with a reason instead of raising, so the scheduler
    loop cannot be stopped by housekeeping.
    """
    days = audit_retention_days(config)
    if days <= 0:
        return {"pruned": 0, "reason": "retention disabled"}

    moment = time.time() if now is None else float(now)
    from openjarvis.security.audit import AuditLogger

    audit = None
    try:
        audit = AuditLogger(db_path=audit_database_path(config))
        history = audit.retention_history()
        if history:
            last = max(float(row.get("archived_at") or 0.0) for row in history)
            if last and moment - last < float(min_interval_seconds):
                return {
                    "pruned": 0,
                    "reason": "not due",
                    "last_prune": last,
                }
        result = dict(audit.prune(days, now=moment))
        result["pruned"] = int(result.get("deleted") or 0)
        result.setdefault("retention_days", days)
        return result
    except Exception as exc:  # noqa: BLE001 - housekeeping must not crash a tick
        logger.warning("Scheduled audit pruning failed: %s", exc)
        return {"pruned": 0, "reason": "error", "error": str(exc)}
    finally:
        if audit is not None:
            audit.close()


__all__ = [
    "DEFAULT_PRUNE_INTERVAL_SECONDS",
    "MAINTENANCE_RETRY_SECONDS",
    "audit_database_path",
    "audit_retention_days",
    "maybe_prune_audit",
]
