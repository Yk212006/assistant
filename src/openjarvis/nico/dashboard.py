"""One honest snapshot of NICO for the PWA and desktop dashboard.

Every section is collected independently and reports its own error instead of
taking the whole snapshot down. Nothing here is decorative: each value comes
from the same store, config or probe the CLI uses.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List

logger = logging.getLogger("openjarvis.nico.dashboard")

INTEGRATIONS = (
    "gmail",
    "gcalendar",
    "gdrive",
    "google_tasks",
    "github",
    "home_assistant",
    "whatsapp_baileys",
)


def _safe(section: str, fn: Callable[[], Any], fallback: Any = None) -> Any:
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - a dashboard must always answer
        logger.debug("Dashboard section %s failed: %s", section, exc)
        return (
            {"error": f"{type(exc).__name__}: {exc}"} if fallback is None else fallback
        )


def _system_metrics() -> Dict[str, Any]:
    metrics: Dict[str, Any] = {
        "cpu_percent": None,
        "ram_percent": None,
        "ram_used_gb": None,
        "ram_total_gb": None,
        "disk_percent": None,
        "disk_free_gb": None,
        "battery": None,
    }
    try:
        import psutil

        metrics["cpu_percent"] = psutil.cpu_percent(interval=None)
        memory = psutil.virtual_memory()
        metrics["ram_percent"] = memory.percent
        metrics["ram_used_gb"] = round(memory.used / (1024**3), 2)
        metrics["ram_total_gb"] = round(memory.total / (1024**3), 2)
        disk = psutil.disk_usage(str(__import__("pathlib").Path.home()))
        metrics["disk_percent"] = disk.percent
        metrics["disk_free_gb"] = round(disk.free / (1024**3), 2)
        battery = psutil.sensors_battery()
        if battery is not None:
            metrics["battery"] = {
                "percent": battery.percent,
                "plugged": bool(battery.power_plugged),
            }
    except Exception:
        # Fall back to the standard library for disk only.
        import shutil
        from pathlib import Path

        try:
            usage = shutil.disk_usage(Path.home())
            metrics["disk_free_gb"] = round(usage.free / (1024**3), 2)
            metrics["disk_percent"] = round(usage.used / usage.total * 100, 1)
        except OSError:
            pass
    return metrics


def _model_section(config: Any) -> Dict[str, Any]:
    from openjarvis.nico.models import NicoModelManager

    manager = NicoModelManager(config)
    status = manager.status()
    return {
        "model": status.model_id,
        "engine": status.engine,
        "installed": status.installed,
        "loaded": status.loaded,
        "fits": status.fits,
        "detail": status.fit_reason,
        "device": status.device,
    }


def _health_section(config: Any) -> Dict[str, Any]:
    from openjarvis.nico.health import run_health_checks

    report = run_health_checks(config, probe_network=False)
    return {
        "ok": report.ok(),
        "summary": report.summary(),
        "checks": [check.to_dict() for check in report.checks],
    }


def _approvals_section(config: Any) -> Dict[str, Any]:
    from openjarvis.security.permission_gateway import get_default_gateway

    gateway = get_default_gateway()
    if gateway is None:
        return {"pending": 0, "installed": False}
    pending = gateway.store.list_pending()
    return {
        "installed": True,
        "pending": len(pending),
        "items": [
            {
                "id": item.id,
                "tool": item.tool,
                "risk": int(item.risk),
                "created_at": item.created_at,
            }
            for item in pending[:10]
        ],
    }


def _scheduler_section(config: Any) -> Dict[str, Any]:
    from openjarvis.nico.scheduler import nico_scheduler

    scheduler = nico_scheduler(config)
    status = scheduler.status()
    return {
        "tasks": status.get("counts", status.get("tasks", {})),
        "tier": status.get("tier", ""),
        "quiet_hours": status.get("quiet_hours", {}),
        "gateway_installed": status.get("gateway_installed", False),
    }


def _backup_section(config: Any) -> Dict[str, Any]:
    from openjarvis.nico.backup_schedule import status

    report = status(config)
    return {
        "enabled": report["enabled"],
        "directory": report["directory"],
        "count": report["count"],
        "latest": report["latest"],
        "due": report["due"],
    }


def _integration_section() -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    for connector_id in INTEGRATIONS:
        entry: Dict[str, Any] = {"id": connector_id, "connected": False}
        try:
            from openjarvis.core.registry import ConnectorRegistry

            if not ConnectorRegistry.contains(connector_id):
                entry["state"] = "unavailable"
                results.append(entry)
                continue
            connector = ConnectorRegistry.create(connector_id)
            entry["connected"] = bool(connector.is_connected())
            entry["state"] = "connected" if entry["connected"] else "not-connected"
        except Exception as exc:  # noqa: BLE001 - report, never crash
            entry["state"] = f"error: {type(exc).__name__}"
        results.append(entry)
    return results


def _security_section(config: Any) -> Dict[str, Any]:
    from openjarvis.nico.rbac import load_policy

    policy = load_policy(config)
    return {
        "rbac_enforced": bool(
            getattr(getattr(config, "nico", None), "rbac_enforce", False)
        ),
        "locked_down": policy.locked_down,
        "revoked": list(policy.revoked),
        "recent_decisions": policy.history(5),
    }


def _whatsapp_section(config: Any) -> Dict[str, Any]:
    from openjarvis.nico.whatsapp import NicoWhatsApp

    status = NicoWhatsApp().status()
    return {
        "enabled": status["enabled"],
        "allowlist": len(status["allowlist"]),
        "accounts": status["accounts"],
    }


def snapshot(config: Any = None) -> Dict[str, Any]:
    """Return the complete dashboard payload."""
    if config is None:
        from openjarvis.core.config import load_config

        config = load_config()
    nico = getattr(config, "nico", None)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "assistant": {
            "name": str(getattr(nico, "assistant_name", "NICO") or "NICO"),
            "enabled": bool(getattr(nico, "enabled", False)),
            "local_only": bool(getattr(nico, "local_only", True)),
            "user_id": str(getattr(nico, "user_id", "") or ""),
        },
        "model": _safe("model", lambda: _model_section(config)),
        "system": _safe("system", _system_metrics, {}),
        "health": _safe("health", lambda: _health_section(config), {}),
        "approvals": _safe("approvals", lambda: _approvals_section(config), {}),
        "scheduler": _safe("scheduler", lambda: _scheduler_section(config), {}),
        "backups": _safe("backups", lambda: _backup_section(config), {}),
        "integrations": _safe("integrations", _integration_section, []),
        "security": _safe("security", lambda: _security_section(config), {}),
        "whatsapp": _safe("whatsapp", lambda: _whatsapp_section(config), {}),
    }


__all__ = ["INTEGRATIONS", "snapshot"]
