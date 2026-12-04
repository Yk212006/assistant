"""NICO health checks — configuration, local model, gateway, storage, speech.

Checks are explicit about the difference between *verified* and *not
measurable here*: a missing optional dependency or an unreachable engine is
reported as ``skipped`` or ``fail``, never silently upgraded to ``ok``.
"""

from __future__ import annotations

import json
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

OK = "ok"
WARN = "warn"
FAIL = "fail"
SKIPPED = "skipped"


@dataclass(slots=True)
class HealthCheck:
    name: str
    status: str
    detail: str
    required: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "required": self.required,
        }


@dataclass(slots=True)
class HealthReport:
    checks: List[HealthCheck] = field(default_factory=list)
    #: NICO configuration facts, shared with ``nico install status``.
    config: Dict[str, Any] = field(default_factory=dict)
    #: The configuration-derived state (not-configured/disabled/failed/ready).
    state: str = ""
    #: Counts-only summary of the held notification queue, when NICO is active.
    #: Never contains message text, recipients or JIDs.
    queue: Dict[str, Any] = field(default_factory=dict)

    @property
    def failed(self) -> List[HealthCheck]:
        return [c for c in self.checks if c.status == FAIL and c.required]

    @property
    def ok(self) -> bool:
        return not self.failed

    def summary(self) -> Dict[str, int]:
        summary = {OK: 0, WARN: 0, FAIL: 0, SKIPPED: 0}
        for check in self.checks:
            summary[check.status] = summary.get(check.status, 0) + 1
        return summary

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "state": self.state,
            "config": dict(self.config),
            "summary": self.summary(),
            "queue": dict(self.queue),
            "checks": [check.to_dict() for check in self.checks],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)


def _check_desktop(config: Any) -> HealthCheck:
    """Report whether the Windows desktop surface and screen opt-in exist."""
    import os

    if os.name != "nt":
        return HealthCheck(
            "desktop",
            SKIPPED,
            "Windows desktop operations are unavailable on this platform",
            required=False,
        )
    powershell = shutil.which("powershell") or shutil.which("pwsh")
    if powershell is None:
        return HealthCheck(
            "desktop",
            WARN,
            "Windows desktop detected, but PowerShell is not on PATH; "
            "window listing and screen capture are unavailable",
            required=False,
        )
    awareness = bool(getattr(getattr(config, "nico", None), "screen_awareness", False))
    return HealthCheck(
        "desktop",
        OK,
        "Windows desktop available; screen awareness "
        + ("enabled" if awareness else "disabled (opt-in)"),
        required=False,
    )


def _writable(directory: Path) -> bool:
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=str(directory), delete=True):
            return True
    except OSError:
        return False


def run_health_checks(
    config: Any,
    *,
    probe_network: bool = True,
    timeout: float = 2.0,
) -> HealthReport:
    """Run NICO's startup health checks against *config*."""
    from openjarvis.nico.profile import LOCAL_ENGINES, describe_identity
    from openjarvis.nico.status import evaluate_status, facts_for_config

    report = HealthReport()
    identity = describe_identity(config)
    facts = facts_for_config(config)
    report.config = facts.to_dict()
    report.state = evaluate_status(facts).state
    if facts.effective_enabled:
        # Counts only, and only when delivery is actually required. Reading the
        # queue is a diagnostics query: it never creates the database.
        from openjarvis.nico.notifier import notification_queue_summary

        try:
            report.queue = notification_queue_summary(config)
        except Exception:  # noqa: BLE001 - diagnostics never fail the report
            report.queue = {}

    report.checks.append(_config_status(facts))

    if facts.profile_enabled:
        if facts.path is None or not facts.exists:
            where = " in the loaded configuration"
        else:
            where = f" in {facts.path}"
        report.checks.append(
            HealthCheck(
                "identity",
                OK,
                f"{identity['assistant']} profile enabled{where}"
                f" on {identity['foundation']}",
                required=False,
            )
        )
    elif facts.identity_active:
        # Honest distinction: this process is NICO, the installation is not.
        where = f"{facts.path}" if facts.path is not None else "config.toml"
        report.checks.append(
            HealthCheck(
                "identity",
                WARN,
                "This process runs under the `nico` command identity, but"
                f" [nico] enabled is not set in {where}; servers, scheduled"
                " tasks and the watchdog will not load NICO.",
                required=False,
            )
        )
    else:
        report.checks.append(
            HealthCheck(
                "identity",
                WARN,
                "NICO profile not enabled; OpenJarvis defaults are active",
                required=False,
            )
        )

    engine = identity["engine"]
    if not engine:
        report.checks.append(
            HealthCheck("engine", FAIL, "No inference engine configured")
        )
    elif engine not in LOCAL_ENGINES:
        report.checks.append(
            HealthCheck(
                "engine",
                FAIL if identity["local_only"] else WARN,
                (
                    f"engine.default={engine!r} is a cloud provider while "
                    "nico.local_only is true"
                ),
            )
        )
    else:
        report.checks.append(
            HealthCheck("engine", OK, f"Local inference engine: {engine}")
        )

    model = identity["model"]
    if not model:
        report.checks.append(
            HealthCheck("model", WARN, "No default model configured", required=False)
        )
    else:
        report.checks.append(
            HealthCheck("model", OK, f"Default model: {model}", required=False)
        )

    if engine == "ollama":
        report.checks.extend(_check_ollama(config, model, probe_network, timeout))
    else:
        report.checks.append(
            HealthCheck(
                "ollama",
                SKIPPED,
                f"Skipped: engine.default is {engine!r}, not ollama",
                required=False,
            )
        )

    report.checks.append(_check_model_lifecycle(config, model, probe_network, timeout))
    report.checks.append(_check_desktop(config))

    gateway = _gateway_status(config, facts=facts)
    report.checks.append(gateway)

    security = getattr(config, "security", None)
    audit_path = getattr(security, "audit_log_path", "") or ""
    if not audit_path:
        report.checks.append(
            HealthCheck("audit_log", FAIL, "security.audit_log_path is empty")
        )
    elif _writable(Path(audit_path).expanduser().parent):
        report.checks.append(
            HealthCheck("audit_log", OK, f"Audit log directory writable: {audit_path}")
        )
    else:
        report.checks.append(
            HealthCheck("audit_log", FAIL, f"Cannot write audit log at {audit_path}")
        )

    report.checks.append(_check_audit_retention(config))

    config_dir = _config_dir(config)
    if _writable(config_dir):
        report.checks.append(
            HealthCheck("storage", OK, f"State directory writable: {config_dir}")
        )
    else:
        report.checks.append(
            HealthCheck("storage", FAIL, f"Cannot write state at {config_dir}")
        )

    report.checks.append(_check_speech(config))
    report.checks.append(_check_notifications(config, facts=facts))
    report.checks.append(_check_resources(config))
    report.checks.append(_check_hardware(config))
    return report


def _check_resources(config: Any) -> HealthCheck:
    """Report machine pressure and the admission level, without failing health.

    A busy machine is not a broken installation: this is a warning that
    explains why background work may be waiting. The reading comes from the
    shared governor, so it costs no extra sample.
    """
    try:
        from openjarvis.nico.admission import get_admission_controller

        summary = get_admission_controller(config).governor.summary()
    except Exception as exc:  # noqa: BLE001 - a diagnostic must not crash health
        return HealthCheck(
            "resources",
            SKIPPED,
            f"Resource sampling unavailable: {type(exc).__name__}",
            required=False,
        )
    level = str(summary.get("level") or "ok")
    detail = (
        f"CPU {summary.get('cpu_percent', 0):.0f}%, "
        f"RAM {summary.get('ram_percent', 0):.0f}% "
        f"({summary.get('ram_available_mb', 0) / 1024:.1f} GB available), "
        f"disk {summary.get('disk_percent', 0):.0f}% "
        f"({summary.get('disk_free_gb', 0):.1f} GB free); admission {level}"
    )
    if summary.get("gpu_memory") == "shared":
        detail += "; integrated GPU shares system RAM (no dedicated VRAM)"
    if summary.get("vram_dedicated"):
        detail += f"; dedicated VRAM {summary.get('vram_total_mb', 0):.0f} MB"
    reasons = summary.get("reasons") or []
    if reasons:
        detail += " (" + "; ".join(str(item) for item in reasons) + ")"
    return HealthCheck(
        "resources",
        OK if level == "ok" else WARN,
        detail,
        required=False,
    )


def _check_audit_retention(config: Any) -> HealthCheck:
    """Report whether retention is progressing, and what it is holding back.

    The verdict comes from ``audit_retention.retention_view``, the same
    function ``jarvis doctor`` uses, so the two surfaces cannot disagree. The
    probe is read-only (``mode=ro``), never prunes or cleans, verifies only the
    newest archive and never takes a lease lock: a slow diagnostic must not
    look like a system-health outage.
    """
    from openjarvis.security.audit_retention import diagnose, retention_view

    security = getattr(config, "security", None)
    raw = str(getattr(security, "audit_log_path", "") or "").strip()
    if not raw:
        return HealthCheck(
            "audit_retention",
            SKIPPED,
            "Skipped: security.audit_log_path is empty",
            required=False,
        )
    days = int(getattr(security, "audit_retention_days", 0) or 0)
    try:
        diagnostic = diagnose(Path(raw).expanduser(), days, archives_limit=1)
        view = retention_view(diagnostic)
    except Exception as exc:  # noqa: BLE001 - a diagnostic must not crash health
        return HealthCheck(
            "audit_retention",
            FAIL,
            f"Audit retention could not be evaluated: {exc}",
        )
    status = {"ok": OK, "warn": WARN, "fail": FAIL}.get(view["level"], SKIPPED)
    return HealthCheck(
        "audit_retention",
        status,
        str(view["message"]),
        required=status == FAIL,
    )


def _config_status(facts: Any) -> HealthCheck:
    """Report the configuration file itself, from shared facts."""
    if facts.path is None:
        return HealthCheck(
            "config",
            SKIPPED,
            "No configuration file is in use (in-memory config)",
            required=False,
        )
    path = str(facts.path)
    if not facts.exists:
        return HealthCheck(
            "config",
            WARN,
            f"No NICO configuration at {path}; only this process is affected",
            required=False,
        )
    if not facts.parses or facts.error:
        return HealthCheck(
            "config",
            FAIL,
            f"{path} cannot be read as TOML: {facts.error or 'parse error'}",
            required=True,
        )
    if not facts.section_present:
        return HealthCheck(
            "config",
            WARN,
            f"{path} has no [nico] section; NICO is not configured persistently",
            required=False,
        )
    if facts.problems:
        return HealthCheck(
            "config",
            FAIL,
            f"{path} has invalid NICO settings: " + "; ".join(facts.problems),
            required=True,
        )
    detail = f"{path} ([nico] {facts.profile_state}"
    if facts.security_profile:
        detail += f", security.profile={facts.security_profile}"
    detail += ")"
    return HealthCheck("config", OK, detail)


def _config_dir(config: Any) -> Path:
    try:
        from openjarvis.core.paths import get_config_dir

        return get_config_dir()
    except Exception:
        return Path.home() / ".openjarvis"


def _gateway_status(config: Any, *, facts: Any = None) -> HealthCheck:
    """Report the permission gateway against the shared NICO status model.

    ``nico.gateway_enabled`` defaults to true, so reading that flag alone
    reported a missing gateway as a failure even when NICO was disabled or not
    configured: the gateway was never required in that state, and ``doctor``
    (correctly) only warned. Whether the gateway is *required* now comes from
    the same facts ``nico install status`` and ``nico doctor`` use. When it is
    required, a missing or unreadable gateway still fails closed.
    """
    from openjarvis.security.permission_gateway import get_default_gateway

    if facts is None:
        from openjarvis.nico.status import facts_for_config

        facts = facts_for_config(config)

    if not facts.effective_enabled:
        # No entry point loads NICO for this configuration, so no tool call
        # needs an approval boundary. Reporting a failure here was the
        # contradiction the audit found.
        from openjarvis.nico.status import NOT_CONFIGURED, evaluate_status

        state = evaluate_status(facts).state
        if state == NOT_CONFIGURED:
            return HealthCheck(
                "permission_gateway",
                SKIPPED,
                "Skipped: NICO is not configured, so no permission gateway is required",
                required=False,
            )
        return HealthCheck(
            "permission_gateway",
            WARN,
            f"NICO is not active (state: {state}); no permission gateway is required",
            required=False,
        )

    nico = getattr(config, "nico", None)
    enabled = bool(getattr(nico, "gateway_enabled", facts.gateway_enabled))
    if not enabled:
        return HealthCheck(
            "permission_gateway",
            WARN,
            "Permission gateway disabled in config (nico.gateway_enabled=false)",
            required=False,
        )

    try:
        gateway = get_default_gateway()
        if gateway is None:
            return HealthCheck(
                "permission_gateway",
                FAIL,
                "NICO is active but the permission gateway is not installed in"
                " this process; tool calls would run without an approval check",
            )
        pending = len(gateway.pending())
        max_risk = gateway.auto_approve_max_risk.label
    except Exception as exc:
        # An unreadable gateway is not a working gateway: never upgrade this
        # to a warning, because enforcement cannot be proven.
        return HealthCheck(
            "permission_gateway",
            FAIL,
            f"Permission gateway state could not be read; failing closed: {exc}",
        )
    return HealthCheck(
        "permission_gateway",
        OK,
        f"Gateway active; auto-approve through {max_risk} risk; "
        f"{pending} pending approval(s)",
    )


def _check_ollama(
    config: Any,
    model: str,
    probe_network: bool,
    timeout: float,
) -> List[HealthCheck]:
    checks: List[HealthCheck] = []
    engine_cfg = getattr(getattr(config, "engine", None), "ollama", None)
    host = (getattr(engine_cfg, "host", "") or "http://localhost:11434").rstrip("/")
    if not probe_network:
        checks.append(
            HealthCheck(
                "ollama",
                SKIPPED,
                f"Network probe disabled; configured host {host}",
                required=False,
            )
        )
        return checks
    try:
        import httpx

        response = httpx.get(f"{host}/api/tags", timeout=timeout)
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:
        checks.append(
            HealthCheck(
                "ollama",
                FAIL,
                f"Ollama is not reachable at {host}: {exc}. Start it with "
                "`ollama serve`; NICO will not fall back to a cloud provider.",
            )
        )
        return checks

    names = [str(item.get("name", "")) for item in payload.get("models", []) or []]
    checks.append(
        HealthCheck("ollama", OK, f"Ollama reachable at {host} ({len(names)} model(s))")
    )
    if model:
        base = model.split(":")[0]
        available = any(name == model or name.split(":")[0] == base for name in names)
        checks.append(
            HealthCheck(
                "model_available",
                OK if available else WARN,
                (
                    f"Model {model!r} is installed"
                    if available
                    else f"Model {model!r} is not installed; run `ollama pull {model}`"
                ),
                required=False,
            )
        )
    return checks


def _check_model_lifecycle(
    config: Any, model: str, probe_network: bool, timeout: float
) -> HealthCheck:
    """Report whether the selected local model is installed and fits."""
    if not probe_network:
        return HealthCheck(
            "model_lifecycle",
            SKIPPED,
            "Network probe disabled; model install/fit check not run",
            required=False,
        )
    from openjarvis.nico.models import NicoModelManager

    try:
        status = NicoModelManager(config).status(model or None)
    except Exception as exc:
        return HealthCheck(
            "model_lifecycle",
            SKIPPED,
            f"Could not inspect the local model lifecycle: {exc}",
            required=False,
        )
    if not status.installed:
        return HealthCheck(
            "model_lifecycle",
            WARN,
            (
                f"{status.model_id!r} is not installed; run "
                f"`nico model pull {status.model_id}`"
            ),
            required=False,
        )
    guard = bool(getattr(getattr(config, "nico", None), "model_memory_guard", True))
    if not status.fits and guard:
        return HealthCheck(
            "model_lifecycle",
            FAIL,
            f"{status.model_id!r} does not fit: {status.fit_reason}",
            required=True,
        )
    if not status.fits:
        return HealthCheck(
            "model_lifecycle",
            WARN,
            f"{status.model_id!r} may not fit (guard disabled): {status.fit_reason}",
            required=False,
        )
    return HealthCheck(
        "model_lifecycle",
        OK,
        f"{status.model_id!r} installed and fits; {status.fit_reason}",
        required=False,
    )


def _check_speech(config: Any) -> HealthCheck:
    """Report the real audio devices and the configured speech backends."""
    from openjarvis.nico.voice import speech_status

    try:
        status = speech_status(config)
    except Exception as exc:  # pragma: no cover - defensive
        return HealthCheck(
            "speech",
            WARN,
            f"Could not inspect the audio stack: {exc}",
            required=False,
        )
    if status.ok:
        return HealthCheck("speech", OK, status.detail, required=False)
    # A missing optional extra must not fail a perfectly usable text session.
    missing_core = not status.inputs and not status.outputs
    return HealthCheck(
        "speech",
        SKIPPED if missing_core else WARN,
        status.detail,
        required=False,
    )


def _check_notifications(
    config: Any,
    *,
    facts: Any = None,
    runtime: Optional[Dict[str, Any]] = None,
) -> HealthCheck:
    """Report whether NICO can actually deliver its notifications.

    Delivery has three independent parts: a channel with a usable account and
    allow-listed contact, a usable WhatsApp session, and the scheduler that
    retries held notifications. nico.notifier.evaluate_delivery decides which
    of them is missing, and ``jarvis doctor`` reports from the same function,
    so the two surfaces cannot contradict each other.

    Delivery is only required when NICO is active. On a plain installation
    this check is *skipped* rather than warned: nothing loads a scheduler and
    no WhatsApp session was ever asked for, so reporting a missing channel
    would be a warning about a capability nobody enabled.
    """
    from openjarvis.nico.notifier import evaluate_delivery

    view = evaluate_delivery(config, facts=facts, runtime=runtime)
    level = str(view.get("level") or "warn")
    status = {"ok": OK, "warn": WARN, "fail": FAIL}.get(level, SKIPPED)
    detail = str(view.get("message") or "Notification delivery state is unknown")
    return HealthCheck(
        "notifications",
        status,
        detail,
        required=status == FAIL,
    )


def _check_hardware(config: Any) -> HealthCheck:
    hardware = getattr(config, "hardware", None)
    ram = float(getattr(hardware, "ram_gb", 0) or 0)
    cpu = getattr(hardware, "cpu_brand", "") or "unknown CPU"
    if not ram:
        return HealthCheck(
            "hardware", WARN, f"RAM not detected ({cpu})", required=False
        )
    if ram < 8:
        return HealthCheck(
            "hardware",
            WARN,
            f"{cpu} with {ram:.0f} GB RAM; small local models only",
            required=False,
        )
    disk_free = shutil.disk_usage(_config_dir(config)).free / (1024**3)
    return HealthCheck(
        "hardware",
        OK,
        f"{cpu}, {ram:.0f} GB RAM, {disk_free:.0f} GB free disk",
        required=False,
    )


__all__ = [
    "FAIL",
    "HealthCheck",
    "HealthReport",
    "OK",
    "SKIPPED",
    "WARN",
    "run_health_checks",
]
