"""``jarvis doctor`` — run diagnostic checks on the OpenJarvis installation."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional

import click
from rich.console import Console
from rich.table import Table

from openjarvis.core._network import endpoint_is_loopback
from openjarvis.core.config import DEFAULT_CONFIG_PATH, load_config


@dataclass
class CheckResult:
    """Result of a single diagnostic check."""

    name: str
    status: str  # "ok", "warn", "fail"
    message: str
    details: Optional[str] = None


@dataclass
class _EngineProbe:
    """One engine instance and the result of its single health probe."""

    engine: Any | None
    healthy: bool
    error: str | None = None
    skipped: bool = False


# -- Individual checks -------------------------------------------------------


def _check_python_version() -> CheckResult:
    """Check the supported Python 3.11–3.13 range."""
    ver = sys.version_info
    version_str = f"{ver.major}.{ver.minor}.{ver.micro}"
    if (3, 11) <= (ver.major, ver.minor) < (3, 14):
        return CheckResult("Python version", "ok", version_str)
    return CheckResult(
        "Python version", "fail", f"{version_str} (requires Python 3.11–3.13)"
    )


def _check_config_exists() -> CheckResult:
    """Check that the config file exists."""
    if DEFAULT_CONFIG_PATH.exists():
        return CheckResult("Config file", "ok", str(DEFAULT_CONFIG_PATH))
    return CheckResult(
        "Config file",
        "warn",
        f"Not found at {DEFAULT_CONFIG_PATH}",
        details="Run `jarvis init` to generate a config file.",
    )


def _check_config_parses() -> CheckResult:
    """Check that the config file parses successfully."""
    if not DEFAULT_CONFIG_PATH.exists():
        return CheckResult("Config parsing", "warn", "Skipped (no config file)")
    try:
        load_config()
        return CheckResult("Config parsing", "ok", "Config loaded successfully")
    except Exception as exc:
        return CheckResult("Config parsing", "fail", f"Parse error: {exc}")


def _ensure_engines_imported() -> None:
    """Import engine modules to trigger registration decorators."""
    try:
        import openjarvis.engine  # noqa: F401
    except Exception:
        pass


def _get_config() -> Any:
    """Load config or return a default if parsing fails."""
    try:
        return load_config()
    except Exception:
        from openjarvis.core.config import JarvisConfig

        return JarvisConfig()


def _is_local_endpoint(engine: Any) -> bool:
    """Recognize on-device endpoints without DNS or network requests."""
    try:
        host = getattr(engine, "_host", None) or getattr(engine, "host", None)
        if host is not None:
            return endpoint_is_loopback(host)
        # Hostless in-process engines are local; cloud SDK engines are not.
        return not bool(getattr(engine, "is_cloud", True))
    except Exception:
        return False


def _configured_endpoint_is_local(key: str, config: Any) -> bool:
    """Check factory configuration before constructing a remote client."""
    from openjarvis.core.registry import EngineRegistry
    from openjarvis.engine._discovery import _HOST_MAP

    cls = EngineRegistry.get(key)
    host_attr = _HOST_MAP.get(key)
    host = getattr(config.engine, host_attr, None) if host_attr else None
    if not host:
        prefix = getattr(cls, "engine_id", key).upper().replace("-", "_")
        host = os.environ.get(f"{prefix}_HOST") or getattr(
            cls, "_default_host", getattr(cls, "_DEFAULT_HOST", None)
        )
    if host is not None:
        return endpoint_is_loopback(host)
    return not bool(getattr(cls, "is_cloud", True))


def _probe_engines(
    config: Any | None = None, *, probe_remote: bool = False
) -> Dict[str, _EngineProbe]:
    """Instantiate and health-check every engine once, concurrently.

    Remote endpoints are skipped unless *probe_remote* is set.
    """
    _ensure_engines_imported()

    from openjarvis.core.registry import EngineRegistry
    from openjarvis.engine import _discovery

    resolved_config = config or _get_config()
    keys = sorted(EngineRegistry.keys())

    def probe(key: str) -> tuple[str, _EngineProbe]:
        engine = None
        try:
            if not probe_remote and not _configured_endpoint_is_local(
                key, resolved_config
            ):
                return key, _EngineProbe(engine=None, healthy=False, skipped=True)
            engine = _discovery._make_engine(key, resolved_config)
            if not probe_remote and not _is_local_endpoint(engine):
                return key, _EngineProbe(engine=engine, healthy=False, skipped=True)
            return key, _EngineProbe(engine=engine, healthy=bool(engine.health()))
        except Exception as exc:
            return key, _EngineProbe(
                engine=engine, healthy=False, error=type(exc).__name__
            )

    if not keys:
        return {}
    with ThreadPoolExecutor(max_workers=min(8, len(keys))) as pool:
        return dict(pool.map(probe, keys))


def _check_engines(
    probes: Optional[Dict[str, _EngineProbe]] = None,
) -> List[CheckResult]:
    """Probe each registered engine for health."""
    results: List[CheckResult] = []

    resolved_probes = probes if probes is not None else _probe_engines()

    for key, probe in resolved_probes.items():
        if probe.skipped:
            results.append(
                CheckResult(
                    f"Engine: {key}",
                    "info",
                    "Remote or unknown endpoint — not probed (use --probe-remote)",
                )
            )
        elif probe.healthy:
            results.append(CheckResult(f"Engine: {key}", "ok", "Reachable"))
        elif probe.error:
            results.append(
                CheckResult(f"Engine: {key}", "warn", f"Unreachable ({probe.error})")
            )
        else:
            results.append(CheckResult(f"Engine: {key}", "warn", "Unreachable"))

    if not results:
        results.append(CheckResult("Engines", "warn", "No engines registered"))

    return results


def _check_models(
    probes: Optional[Dict[str, _EngineProbe]] = None,
) -> List[CheckResult]:
    """List models from healthy engines."""
    results: List[CheckResult] = []

    resolved_probes = probes if probes is not None else _probe_engines()

    for key, probe in resolved_probes.items():
        try:
            if probe.healthy and probe.engine is not None:
                models = probe.engine.list_models()
                if models:
                    model_list = ", ".join(models[:5])
                    suffix = f" (+{len(models) - 5} more)" if len(models) > 5 else ""
                    results.append(
                        CheckResult(
                            f"Models: {key}",
                            "ok",
                            f"{model_list}{suffix}",
                        )
                    )
                else:
                    results.append(
                        CheckResult(
                            f"Models: {key}",
                            "warn",
                            "No models available",
                            details="Pull a model (e.g. `ollama pull qwen3.5:2b`).",
                        )
                    )
        except Exception:
            continue

    return results


def _check_default_model(
    probes: Optional[Dict[str, _EngineProbe]] = None,
) -> CheckResult:
    """Check whether the configured default model is available."""
    try:
        config = load_config()
    except Exception:
        return CheckResult("Default model", "warn", "Skipped (config unavailable)")

    default_model = config.intelligence.default_model
    if not default_model:
        return CheckResult(
            "Default model",
            "ok",
            "Not configured (auto-routing enabled)",
            details="Router will select a model dynamically.",
        )

    from openjarvis.intelligence.model_catalog import resolve_model_id_for_engine

    preferred = config.intelligence.preferred_engine or config.engine.default
    resolved_probes = probes if probes is not None else _probe_engines(config)
    preferred_probe = resolved_probes.get(preferred)
    if preferred_probe is not None and preferred_probe.skipped:
        return CheckResult(
            "Default model",
            "info",
            f"{default_model} not checked (use --probe-remote)",
        )
    check_order = []
    if preferred:
        check_order.append(preferred)
    check_order += [k for k in resolved_probes if k != preferred]

    for key in check_order:
        try:
            probe = resolved_probes.get(key)
            if probe is not None and probe.healthy and probe.engine is not None:
                models = probe.engine.list_models()
                resolved_model = resolve_model_id_for_engine(default_model, key)
                if resolved_model in models:
                    return CheckResult(
                        "Default model",
                        "ok",
                        f"{default_model} (on {key})",
                    )
        except Exception:
            continue

    return CheckResult(
        "Default model",
        "warn",
        f"{default_model} not found on probed engines",
    )


def _check_optional_deps() -> List[CheckResult]:
    """Check availability of optional dependency packages."""
    results: List[CheckResult] = []
    optional_packages = [
        ("fastapi", "openjarvis[server]", "REST API server"),
        ("torch", "pip install torch", "SFT/GRPO training"),
        ("pynvml", "openjarvis[gpu-metrics]", "NVIDIA energy monitoring"),
        ("amdsmi", "openjarvis[energy-amd]", "AMD energy monitoring"),
        ("colbert", "openjarvis[memory-colbert]", "ColBERT memory backend"),
        (
            "zeus_apple_silicon",
            "openjarvis[energy-apple]",
            "Apple Silicon energy monitoring",
        ),
        ("apple_fm_sdk", "openjarvis[afm]", "Apple Foundation Models (AFM 3)"),
    ]
    for pkg, install_hint, description in optional_packages:
        try:
            __import__(pkg)
            results.append(CheckResult(f"Optional: {description}", "ok", "Installed"))
        except Exception:
            results.append(
                CheckResult(
                    f"Optional: {description}",
                    "warn",
                    f"Not installed ({install_hint})",
                )
            )
    return results


def _check_speech_backend() -> CheckResult:
    """Check whether the configured speech backend can load."""
    try:
        from openjarvis.speech._discovery import get_speech_backend

        config = _get_config()
        backend = get_speech_backend(config)
        if backend is None:
            return CheckResult(
                "Speech backend",
                "warn",
                "Not configured",
                details="Install desktop dependencies with `uv sync --extra desktop`.",
            )

        if backend.health():
            return CheckResult(
                "Speech backend",
                "ok",
                f"{backend.backend_id} ready",
            )

        details = None
        last_error = getattr(backend, "last_error", None)
        if callable(last_error):
            details = last_error()
        return CheckResult(
            "Speech backend",
            "warn",
            f"{backend.backend_id} unavailable",
            details=details
            or "Install desktop dependencies with `uv sync --extra desktop`.",
        )
    except Exception as exc:
        return CheckResult(
            "Speech backend",
            "warn",
            f"Could not check: {exc}",
        )


def _check_security_profile() -> CheckResult:
    """Report the security profile and whether its RBAC actually applies."""
    try:
        from openjarvis.core.config import known_security_profiles, load_config
        from openjarvis.nico.rbac import rbac_enforced

        config = load_config()
        profile = str(config.security.profile or "").strip().lower()
        if not profile:
            return CheckResult(
                name="Security profile",
                status="warn",
                message="No security profile set",
                details=(
                    "Recommended: security.profile = 'supervised' in config.toml"
                    f" (one of {', '.join(known_security_profiles())})."
                ),
            )
        if profile not in known_security_profiles():
            return CheckResult(
                name="Security profile",
                status="fail",
                message=f"Unknown profile '{profile}'",
                details=(
                    "Valid profiles: "
                    + ", ".join(known_security_profiles())
                    + ". NICO refuses to start with an unknown profile."
                ),
            )
        rbac = rbac_enforced(config)
        return CheckResult(
            name="Security profile",
            status="ok",
            message=(
                f"Profile '{profile}' active; RBAC "
                + ("enforced" if rbac else "off (no role ceilings)")
            ),
            details=None
            if rbac
            else "Assign roles and use 'supervised' if role ceilings are wanted.",
        )
    except Exception as exc:
        return CheckResult(
            name="Security profile",
            status="fail",
            message=f"Could not check: {exc}",
        )


def _check_nico_configuration() -> CheckResult:
    """Report NICO configuration facts with the same model as `install`."""
    try:
        from openjarvis.nico.status import evaluate_status, read_config_facts

        facts = read_config_facts()
        status = evaluate_status(facts)
        if facts.error or not facts.parses:
            return CheckResult(
                "NICO configuration",
                "fail",
                f"{facts.path}: {facts.error or 'cannot be parsed'}",
                details="Fix the TOML syntax, then run `nico doctor` again.",
            )
        if facts.problems:
            return CheckResult(
                "NICO configuration",
                "fail",
                f"{facts.path}: " + "; ".join(facts.problems),
                details=(
                    "Fix these settings; NICO will not start while they are invalid."
                ),
            )
        if not facts.exists or not facts.section_present:
            return CheckResult(
                "NICO configuration",
                "warn",
                f"No [nico] section at {facts.path}",
                details="Run `nico install apply --dry-run`, then without --dry-run.",
            )
        if not facts.profile_enabled:
            reason = (
                "this process is NICO, but the file does not enable it"
                if facts.identity_active
                else "the profile is disabled"
            )
            return CheckResult(
                "NICO configuration",
                "warn",
                f"{facts.path}: [nico] enabled is not set ({reason})",
                details=(
                    "Set [nico] enabled = true so the server, scheduler and"
                    " watchdog load NICO too."
                ),
            )
        return CheckResult(
            "NICO configuration",
            "ok",
            f"{facts.path}: {status.state}",
            details=(
                f"engine={facts.engine or 'unset'}, model={facts.model or 'unset'},"
                f" security.profile={facts.security_profile or 'unset'}"
            ),
        )
    except Exception as exc:
        return CheckResult("NICO configuration", "fail", f"Could not check: {exc}")


def _check_nico_tool_security() -> List[CheckResult]:
    """Verify every registered tool has a risk tier and capability body."""
    try:
        from openjarvis.security.capabilities import DEFAULT_TOOL_CAPABILITIES
        from openjarvis.security.permission_gateway import (
            TOOL_RISK,
            UNKNOWN_TOOL_RISK,
        )
        from openjarvis.tools.inventory import tool_inventory

        names = sorted(tool_inventory())
    except Exception as exc:
        return [
            CheckResult(
                "Tool security inventory",
                "fail",
                f"Could not load the tool registry: {exc}",
            )
        ]
    if not names:
        return [CheckResult("Tool security inventory", "fail", "No tools registered")]
    results: List[CheckResult] = []
    missing_risk = [name for name in names if name not in TOOL_RISK]
    results.append(
        CheckResult(
            "Tool risk coverage",
            "fail" if missing_risk else "ok",
            (
                f"{len(names) - len(missing_risk)}/{len(names)} tools classified"
                if not missing_risk
                else f"{len(missing_risk)}/{len(names)} tools have no risk tier"
            ),
            details=(
                "Missing: " + ", ".join(missing_risk)
                if missing_risk
                else f"Unknown tools fail closed at {UNKNOWN_TOOL_RISK.label} or above."
            ),
        )
    )
    missing_caps = [name for name in names if name not in DEFAULT_TOOL_CAPABILITIES]
    results.append(
        CheckResult(
            "Tool capability coverage",
            "fail" if missing_caps else "ok",
            (
                f"{len(names) - len(missing_caps)}/{len(names)} tools declare"
                " capabilities"
                if not missing_caps
                else f"{len(missing_caps)}/{len(names)} tools have no declaration"
            ),
            details=(
                "Missing: " + ", ".join(missing_caps)
                if missing_caps
                else "Unknown built-ins fail closed as system:admin."
            ),
        )
    )
    return results


def _check_nico_approvals() -> CheckResult:
    """Report the permission gateway and pending approvals."""
    try:
        from openjarvis.core.config import GATEWAY_REQUIRED_PROFILES, load_config
        from openjarvis.security.permission_gateway import get_default_gateway

        config = load_config()
        profile = str(config.security.profile or "").strip().lower()
        gateway = get_default_gateway()
        if gateway is None:
            required = profile in GATEWAY_REQUIRED_PROFILES
            return CheckResult(
                "Approval gateway",
                "fail" if required else "warn",
                (
                    f"Not installed in this process; profile '{profile}' requires it"
                    if required
                    else "Not installed in this process (NICO profile is off)"
                ),
                details=(
                    "Enable the NICO profile so every tool call is authorized."
                    if required
                    else None
                ),
            )
        pending = gateway.pending()
        return CheckResult(
            "Approval gateway",
            "ok",
            f"Active; auto-approve through {gateway.auto_approve_max_risk.label}"
            f" risk; {len(pending)} pending",
            details=(
                "Pending: " + ", ".join(record.tool for record in pending[:5])
                if pending
                else None
            ),
        )
    except Exception as exc:
        return CheckResult("Approval gateway", "fail", f"Could not check: {exc}")


def _check_nico_notifications(
    config: Any = None,
    *,
    facts: Any = None,
    runtime: Optional[Dict[str, Any]] = None,
) -> CheckResult:
    """Report whether NICO can deliver its scheduled notifications.

    Reported from ``nico.notifier.evaluate_delivery``, the same decision
    ``jarvis health`` uses: a plain installation, where NICO is disabled or
    never configured, skips this check instead of warning about a delivery
    channel it does not need.
    """
    try:
        from openjarvis.nico.notifier import evaluate_delivery

        if config is None:
            from openjarvis.core.config import load_config

            config = load_config()
        view = evaluate_delivery(config, facts=facts, runtime=runtime)
        level = str(view.get("level") or "warn")
        status = level if level in {"ok", "warn", "fail"} else "info"
        details = str(view.get("details") or "") or None
        queue = dict(view.get("queue") or {})
        if queue.get("counts"):
            # Counts only: never the message text, recipient or JID.
            summary = (
                f"Queue: {queue.get('pending', 0)} pending,"
                f" {queue.get('awaiting_approval', 0)} awaiting approval,"
                f" {queue.get('retrying', 0)} retrying,"
                f" {queue.get('uncertain', 0)} uncertain,"
                f" {queue.get('failed', 0)} failed"
            )
            if queue.get("next_retry_at"):
                summary += f"; next retry {queue['next_retry_at']}"
            if queue.get("last_error"):
                summary += f"; last error {queue['last_error']}"
            details = f"{details}\n{summary}" if details else summary
        return CheckResult(
            "Notification delivery",
            status,
            str(view.get("message") or "Notification delivery state is unknown"),
            details=details,
        )
    except Exception as exc:
        return CheckResult("Notification delivery", "warn", f"Could not check: {exc}")


def _check_nico_audit() -> CheckResult:
    """Verify the audit log, its retention progress and its archives.

    Read-only: this used to construct ``AuditLogger``, which creates tables and
    collapses duplicate anchors on open. A diagnostic must not write to the log
    it is inspecting, so it reads through the same shared retention diagnostic
    that ``nico health`` reports from.
    """
    try:
        from pathlib import Path

        from openjarvis.core.config import load_config
        from openjarvis.security.audit_retention import diagnose, retention_view

        config = load_config()
        path = str(getattr(config.security, "audit_log_path", "") or "")
        if not path:
            return CheckResult(
                "Audit log",
                "fail",
                "security.audit_log_path is empty",
                details="Approvals would not be auditable; set a writable path.",
            )
        target = Path(path).expanduser()
        if not target.is_file() and not target.parent.is_dir():
            return CheckResult(
                "Audit log",
                "fail",
                f"Directory missing for {target}",
                details="Create it, or fix security.audit_log_path.",
            )
        days = int(getattr(config.security, "audit_retention_days", 0) or 0)
        diagnostic = diagnose(target, days, archives_limit=1)
        view = retention_view(diagnostic)
        if diagnostic.chain_ok is False:
            return CheckResult(
                "Audit log",
                "fail",
                f"Merkle chain broken at row {diagnostic.chain_broken_at}",
                details="Do not prune; investigate the audit database first.",
            )
        if view["level"] == "fail":
            return CheckResult(
                "Audit log",
                "fail",
                str(view["message"]),
                details=(
                    "Retention and archive inspection stay blocked until this"
                    " is resolved; nothing was changed."
                ),
            )
        if target.is_file():
            message = f"{diagnostic.total_rows} event(s), chain valid ({path})"
            if diagnostic.held_back_rows:
                message += (
                    f"; {diagnostic.held_back_rows} record(s) held back by ordering"
                )
        else:
            message = f"No events yet at {path}; directory is writable"
        details = (
            "Retention: keep everything"
            if days <= 0
            else f"Retention: {days} day(s), archived"
        )
        if diagnostic.held_back_rows:
            details += f". {diagnostic.message}"
        return CheckResult(
            "Audit log",
            "warn" if view["level"] == "warn" else "ok",
            message,
            details=details,
        )
    except Exception as exc:
        return CheckResult("Audit log", "fail", f"Could not check: {exc}")


def _check_nico_installation() -> CheckResult:
    """Report installation, startup and watchdog state without changing it."""
    try:
        from openjarvis.nico.installer import Installer, resolve_paths
        from openjarvis.nico.status import (
            FAILED,
            READY_STATES,
            evaluate_status,
            read_config_facts,
        )

        paths = resolve_paths()
        supervision = Installer(paths=paths).supervision_status()
        installation = {
            "shim": paths.shim.is_file(),
            "service_wrapper": paths.service_wrapper.is_file(),
            "startup_entry": paths.startup_entry.is_file(),
        }
        installation["installed"] = installation["shim"]
        runtime = {"running": bool(supervision.get("running"))}
        status = evaluate_status(
            read_config_facts(paths.config_path),
            installation=installation,
            runtime=runtime,
        )
        if status.state == FAILED:
            return CheckResult("NICO installation", "fail", status.explain())
        if status.state not in READY_STATES and not installation["installed"]:
            return CheckResult(
                "NICO installation",
                "warn",
                status.explain(),
                details=(
                    "Install later with `nico install apply --startup` after"
                    " acceptance."
                ),
            )
        return CheckResult(
            "NICO installation",
            "ok" if runtime["running"] else "warn",
            status.explain(),
            details=(
                f"shim={installation['shim']}, startup={installation['startup_entry']},"
                f" service wrapper={installation['service_wrapper']}"
            ),
        )
    except Exception as exc:
        return CheckResult("NICO installation", "warn", f"Could not check: {exc}")


def _check_nico_logging() -> CheckResult:
    """Report the supervised log files and their rotation window."""
    try:
        from openjarvis.nico.installer import SERVICE_LOG_MAX_BYTES, resolve_paths
        from openjarvis.nico.log_rotation import log_size

        paths = resolve_paths()
        app_size = log_size(paths.log_path)
        console_size = log_size(paths.console_log_path)
        wrapper = paths.service_wrapper
        unrotated = False
        if wrapper.is_file():
            body = wrapper.read_text(encoding="utf-8", errors="replace")
            unrotated = ">>" in body and "GEQ" not in body and "wc -c" not in body
        details = (
            f"server log {app_size // 1024} KiB (rotating handler, 5 MiB x3),"
            f" startup capture {console_size // 1024} KiB"
        )
        if unrotated:
            return CheckResult(
                "Log rotation",
                "warn",
                "The installed wrapper appends without rotating",
                details=(
                    "Re-run `nico install apply --service --yes` to replace the"
                    " wrapper; the current one can grow without bound."
                ),
            )
        return CheckResult(
            "Log rotation",
            "ok",
            f"Configured (rotate at {SERVICE_LOG_MAX_BYTES // (1024 * 1024)} MiB)",
            details=details,
        )
    except Exception as exc:
        return CheckResult("Log rotation", "warn", f"Could not check: {exc}")


def _check_nodejs() -> CheckResult:
    """Check Node.js version for Node-backed integrations."""
    node_path = shutil.which("node")
    if not node_path:
        return CheckResult(
            "Node.js",
            "warn",
            "Not found",
            details=(
                "Node.js 22+ is required for ClaudeCodeAgent and the "
                "WhatsApp Baileys channel bridge."
            ),
        )
    try:
        result = subprocess.run(
            ["node", "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        version_str = result.stdout.strip()
        # Parse "v22.1.0" -> (22, 1, 0)
        parts = version_str.lstrip("v").split(".")
        major = int(parts[0])
        if major >= 22:
            return CheckResult("Node.js", "ok", version_str)
        return CheckResult(
            "Node.js",
            "warn",
            f"{version_str} (requires >= v22)",
            details=(
                "Upgrade Node.js for ClaudeCodeAgent and WhatsApp Baileys support."
            ),
        )
    except Exception as exc:
        return CheckResult("Node.js", "warn", f"Error checking version: {exc}")


# -- Main command -------------------------------------------------------------

_STATUS_ICONS = {
    "ok": "[green]\u2713[/green]",
    "info": "[blue]i[/blue]",
    "warn": "[yellow]![/yellow]",
    "fail": "[red]\u2717[/red]",
    "skipped": "[dim]-[/dim]",
}


def _run_all_checks(*, probe_remote: bool = False) -> List[CheckResult]:
    """Run all diagnostic checks and return results."""
    checks: List[CheckResult] = []
    checks.append(_check_python_version())
    checks.append(_check_config_exists())
    checks.append(_check_config_parses())
    engine_probes = _probe_engines(probe_remote=probe_remote)
    try:
        checks.extend(_check_engines(engine_probes))
        checks.extend(_check_models(engine_probes))
        checks.append(_check_default_model(engine_probes))
    finally:
        for probe in engine_probes.values():
            if probe.engine is not None:
                try:
                    probe.engine.close()
                except Exception:
                    pass
    checks.extend(_check_optional_deps())
    checks.append(_check_speech_backend())
    checks.append(_check_nodejs())
    checks.append(_check_security_profile())
    checks.append(_check_nico_configuration())
    checks.extend(_check_nico_tool_security())
    checks.append(_check_nico_approvals())
    checks.append(_check_nico_notifications())
    checks.append(_check_nico_audit())
    checks.append(_check_nico_installation())
    checks.append(_check_nico_logging())
    return checks


def _results_to_dicts(checks: List[CheckResult]) -> List[Dict[str, Any]]:
    """Convert CheckResult list to JSON-serializable dicts."""
    return [asdict(c) for c in checks]


@click.command()
@click.option("--json", "as_json", is_flag=True, help="Output results as JSON.")
@click.option(
    "--probe-remote",
    is_flag=True,
    help="Also probe engines outside this device (including LAN endpoints).",
)
def doctor(as_json: bool, probe_remote: bool) -> None:
    """Run diagnostic checks on your OpenJarvis installation."""
    checks = _run_all_checks(probe_remote=probe_remote)

    if as_json:
        click.echo(json.dumps(_results_to_dicts(checks), indent=2))
        return

    console = Console()
    console.print()
    console.print("[bold]OpenJarvis Doctor[/bold]")
    console.print()

    table = Table(show_header=True, header_style="bold")
    table.add_column("Status", width=3, justify="center")
    table.add_column("Check")
    table.add_column("Result")

    for check in checks:
        icon = _STATUS_ICONS.get(check.status, "?")
        message = check.message
        if check.details:
            message += f"\n  [dim]{check.details}[/dim]"
        table.add_row(icon, check.name, message)

    console.print(table)

    ok_count = sum(1 for c in checks if c.status == "ok")
    warn_count = sum(1 for c in checks if c.status == "warn")
    fail_count = sum(1 for c in checks if c.status == "fail")
    console.print()
    console.print(f"  {ok_count} passed, {warn_count} warnings, {fail_count} failures")
    console.print()

    # Background tasks section
    from openjarvis.cli._bg_state import get_status
    from openjarvis.core.paths import get_config_dir

    scripts_dir = get_config_dir() / ".scripts"
    console.print("[bold]Background tasks[/bold]")
    bg = get_status()
    bg_failed = False

    if bg.rust_extension == "ready":
        console.print("  [green]✓[/green] Rust extension: ready")
    elif bg.rust_extension == "failed":
        console.print(f"  [red]✗[/red] Rust extension: failed — {bg.rust_error[:80]}")
        console.print(
            f"    retry: {scripts_dir}/install-rust.sh && "
            f"{scripts_dir}/build-extension.sh"
        )
        bg_failed = True
    else:
        console.print(
            "  [yellow]…[/yellow] Rust extension: building (run in background)"
        )

    if not bg.models:
        console.print("  [dim]no model downloads tracked[/dim]")
    for model_id, state in bg.models.items():
        if state == "ready":
            console.print(f"  [green]✓[/green] {model_id}: ready")
        elif state == "failed":
            console.print(f"  [red]✗[/red] {model_id}: failed")
            console.print(f"    retry: {scripts_dir}/pull-model.sh {model_id}")
            bg_failed = True
        else:
            console.print(f"  [yellow]…[/yellow] {model_id}: downloading")

    if bg_failed:
        raise click.exceptions.Exit(code=1)
