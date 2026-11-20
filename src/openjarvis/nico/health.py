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
from typing import Any, Dict, List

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

    gateway = _gateway_status(config)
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
    report.checks.append(_check_hardware(config))
    return report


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


def _gateway_status(config: Any) -> HealthCheck:
    from openjarvis.security.permission_gateway import get_default_gateway

    nico = getattr(config, "nico", None)
    enabled = bool(getattr(nico, "gateway_enabled", True))
    if not enabled:
        return HealthCheck(
            "permission_gateway",
            WARN,
            "Permission gateway disabled in config (nico.gateway_enabled=false)",
            required=False,
        )
    gateway = get_default_gateway()
    if gateway is None:
        return HealthCheck(
            "permission_gateway",
            FAIL,
            "Permission gateway is enabled but not installed in this process",
        )
    pending = len(gateway.pending())
    return HealthCheck(
        "permission_gateway",
        OK,
        f"Gateway active; auto-approve through "
        f"{gateway.auto_approve_max_risk.label} risk; {pending} pending approval(s)",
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
