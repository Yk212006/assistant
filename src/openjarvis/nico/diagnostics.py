"""NICO resource-management diagnostics.

One place that answers "what is the machine doing, what may run, and what is
waiting" from the artefacts the execution path already keeps. It reads; it never
samples twice, never starts anything, never creates a database and never
includes message text, recipients, prompts beyond a bounded label, API keys or
credentials.

Sections:

``resources``   CPU/RAM/disk/GPU levels, availability and thresholds.
``admission``   active workloads, deferred workloads with reasons, recent
                decisions, resource-related failures and the configured budgets.
``models``      resident local models, memory estimates, references, evictions
                and failures; remote models are listed as excluded.
``tasks``       task counts by status and priority, overdue tasks and deferred
                tasks with the reason and retry time.
``storage``     free space where NICO keeps its state.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any, Dict, List, Optional

#: Bound on the task detail lists, so a long queue cannot flood a diagnostic.
MAX_TASK_ENTRIES = 25


def _priority_key(value: Any, default: int = 3) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _task_summary(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    counts: Dict[str, int] = {}
    by_priority: Dict[str, int] = {}
    deferred: List[Dict[str, Any]] = []
    overdue: List[Dict[str, Any]] = []
    for row in rows:
        status = str(row.get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
        priority = _priority_key(row.get("priority"))
        by_priority[str(priority)] = by_priority.get(str(priority), 0) + 1
        metadata = row.get("metadata") or {}
        record = metadata.get("deferred") or {}
        if record:
            deferred.append(
                {
                    "task_id": str(row.get("id") or ""),
                    "priority": priority,
                    "reason": str(record.get("reason") or "")[:300],
                    "deferrals": int(record.get("count") or 0),
                    "retry_at": str(record.get("retry_at") or ""),
                }
            )
        deadline = str(row.get("deadline") or "").strip()
        if deadline and status == "active":
            try:
                moment = dt.datetime.fromisoformat(deadline)
            except ValueError:
                moment = None
            if moment is not None:
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=dt.timezone.utc)
                if moment < dt.datetime.now(dt.timezone.utc):
                    overdue.append(
                        {
                            "task_id": str(row.get("id") or ""),
                            "priority": priority,
                            "deadline": deadline,
                        }
                    )
    return {
        "counts": counts,
        "by_priority": dict(sorted(by_priority.items())),
        "deferred": deferred[:MAX_TASK_ENTRIES],
        "deferred_count": len(deferred),
        "overdue": overdue[:MAX_TASK_ENTRIES],
        "overdue_count": len(overdue),
        "total": len(rows),
    }


def resource_diagnostics(
    config: Any = None,
    *,
    admission: Any = None,
    lifecycle: Any = None,
    store: Any = None,
    scheduler: Any = None,
    include_models: bool = True,
    include_tasks: bool = True,
) -> Dict[str, Any]:
    """Return the current resource-management picture as a plain dictionary."""
    from openjarvis.nico.admission import get_admission_controller

    controller = admission or get_admission_controller(config)
    report: Dict[str, Any] = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "resources": controller.governor.summary(),
        "admission": controller.diagnostics(),
    }

    if include_models:
        try:
            if lifecycle is None:
                from openjarvis.nico.model_lifecycle import get_model_lifecycle

                lifecycle = get_model_lifecycle(config)
            report["models"] = lifecycle.diagnostics()
        except Exception as exc:  # noqa: BLE001 - a diagnostic never raises
            report["models"] = {
                "error": f"model lifecycle unavailable: {type(exc).__name__}",
            }

    if include_tasks:
        rows: Optional[List[Dict[str, Any]]] = None
        owner = store
        if owner is None and scheduler is not None:
            owner = getattr(scheduler, "store", None)
        if owner is None:
            owner = _open_store(config)
        if owner is not None:
            try:
                rows = owner.list_tasks()
            except Exception as exc:  # noqa: BLE001 - never fail a diagnostic
                report["tasks"] = {
                    "error": f"task store unavailable: {type(exc).__name__}",
                }
        if rows is not None:
            report["tasks"] = _task_summary(rows)

    report["storage"] = _storage_summary(config)
    return report


def _open_store(config: Any = None) -> Any:
    """Open the scheduler store read-only when its database already exists.

    A diagnostic must not create a database: a machine that never scheduled
    anything has no task state, and creating the file would be a side effect.
    """
    from openjarvis.nico.scheduler import scheduler_db_path

    try:
        path = Path(scheduler_db_path(config)).expanduser()
    except Exception:  # noqa: BLE001 - an unreadable config has no tasks
        return None
    if not path.exists():
        return None
    from openjarvis.scheduler.store import SchedulerStore

    try:
        return SchedulerStore(path)
    except Exception:  # noqa: BLE001 - locked or unreadable database
        return None


def _storage_summary(config: Any = None) -> Dict[str, Any]:
    import shutil

    try:
        from openjarvis.core.paths import get_config_dir

        directory: Optional[Path] = get_config_dir()
    except Exception:  # noqa: BLE001 - fall back to the home directory
        directory = None
    target = directory or Path.home()
    try:
        usage = shutil.disk_usage(str(target))
    except OSError as exc:
        return {"directory": str(target), "error": str(exc)}
    return {
        "directory": str(target),
        "free_gb": round(usage.free / (1024**3), 1),
        "total_gb": round(usage.total / (1024**3), 1),
        "used_percent": round(usage.used / usage.total * 100, 1)
        if usage.total
        else 0.0,
    }


def render(report: Dict[str, Any]) -> str:
    """Format a diagnostics report for a terminal (never for a message body)."""
    lines: List[str] = []
    resources = report.get("resources") or {}
    lines.append(f"Resources: {resources.get('level', 'unknown')}")
    lines.append(
        f"  CPU {resources.get('cpu_percent', 0):.0f}%   "
        f"RAM {resources.get('ram_percent', 0):.0f}% "
        f"({resources.get('ram_available_mb', 0) / 1024:.1f} GB available of "
        f"{resources.get('ram_total_mb', 0) / 1024:.1f} GB)   "
        f"Disk {resources.get('disk_percent', 0):.0f}% "
        f"({resources.get('disk_free_gb', 0):.1f} GB free)"
    )
    lines.append(f"  GPU memory: {resources.get('gpu_memory', 'unknown')}")
    for reason in resources.get("reasons") or []:
        lines.append(f"  - {reason}")

    admission = report.get("admission") or {}
    lines.append(
        f"Conversations active: {admission.get('conversation_active', 0)}; "
        f"admitted workloads: {admission.get('total_active', 0)}"
    )
    active = admission.get("active") or {}
    if active:
        lines.append("  active: " + ", ".join(f"{k}={v}" for k, v in active.items()))
    deferred = admission.get("deferred") or {}
    if deferred:
        lines.append("Deferred workloads:")
        for name, record in deferred.items():
            lines.append(
                f"  - {name}: {record.get('reason', '')} "
                f"(attempt {record.get('attempts', 0)})"
            )

    models = report.get("models") or {}
    if models and not models.get("error"):
        lines.append(
            f"Local models: {models.get('resident_count', 0)} resident "
            f"({models.get('estimated_gb', 0):.1f} GB estimated), "
            f"{models.get('references', 0)} reference(s); "
            f"engine {models.get('engine') or 'unset'}"
        )
        for entry in models.get("resident") or []:
            if not entry.get("loaded"):
                continue
            lines.append(
                f"  - {entry['model']}: {entry.get('estimated_gb', 0):.1f} GB, "
                f"{entry.get('references', 0)} reference(s), "
                f"{entry.get('load_mode', 'unknown')}"
            )
        if models.get("remote_models"):
            lines.append(
                "  remote (no local residency): " + ", ".join(models["remote_models"])
            )
        for failure in (models.get("failures") or [])[-3:]:
            lines.append(f"  ! {failure.get('model')}: {failure.get('failure')}")
    elif models.get("error"):
        lines.append(f"Local models: {models['error']}")

    tasks = report.get("tasks") or {}
    if tasks and not tasks.get("error"):
        lines.append(
            f"Tasks: {tasks.get('total', 0)} total by priority "
            + ", ".join(
                f"P{priority}={count}"
                for priority, count in (tasks.get("by_priority") or {}).items()
            )
        )
        if tasks.get("deferred_count"):
            lines.append(f"  deferred: {tasks['deferred_count']}")
            for item in tasks["deferred"][:5]:
                lines.append(
                    f"  - P{item['priority']} {item['task_id'][:8]}: "
                    f"{item['reason']} (retry {item['retry_at'] or 'soon'})"
                )
        if tasks.get("overdue_count"):
            lines.append(f"  overdue: {tasks['overdue_count']}")
    elif tasks.get("error"):
        lines.append(f"Tasks: {tasks['error']}")

    storage = report.get("storage") or {}
    if storage.get("free_gb") is not None:
        lines.append(
            f"Storage: {storage['free_gb']:.1f} GB free of "
            f"{storage['total_gb']:.1f} GB in {storage['directory']}"
        )
    return "\n".join(lines)


__all__ = [
    "MAX_TASK_ENTRIES",
    "render",
    "resource_diagnostics",
]
