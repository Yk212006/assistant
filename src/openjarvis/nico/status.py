"""One source of truth for NICO configuration facts and readiness.

Both ``nico health`` and ``nico install status`` used to answer "is NICO
enabled?" differently: the installer parsed ``config.toml`` directly, while
health read the *loaded* configuration, which the ``nico`` entry point
enables for its own process. A checkout could therefore report
``identity: NICO profile enabled`` while the installer reported
``config: missing ([nico] disabled)``.

This module separates the facts that were being conflated:

* whether a configuration file exists, parses and contains ``[nico]``;
* whether the profile is enabled *persistently* in that file;
* whether this process merely runs under the ``nico`` command identity;
* which runtime prerequisites and installation components are present.

Readiness is then derived from those facts once, in :func:`evaluate_status`,
so every command reports the same underlying state. Nothing here writes
configuration, installs anything or starts a process.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import tomllib

# Terminal states. They are ordered from "nothing to run" to "working".
NOT_CONFIGURED = "not-configured"
CONFIGURED = "configured"
DISABLED = "disabled"
READY = "ready"
INSTALLED = "installed"
RUNNING = "running"
DEGRADED = "degraded"
FAILED = "failed"

#: States in which the configuration and its runtime prerequisites are sound.
READY_STATES = frozenset({READY, INSTALLED, RUNNING, DEGRADED})

_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_RISK_LEVELS = frozenset(
    {
        "read_only",
        "readonly",
        "read",
        "low",
        "medium",
        "high",
        "critical",
        "none",
        "off",
    }
)
_EMBEDDING_BACKENDS = frozenset({"auto", "ollama", "transformers"})


def config_path(path: Optional[Any] = None) -> Path:
    """Resolve the configuration file the way :func:`load_config` does."""
    if path is not None:
        return Path(path).expanduser()
    configured = os.environ.get("OPENJARVIS_CONFIG")
    if configured:
        return Path(configured).expanduser()
    from openjarvis.core.paths import get_config_path

    return get_config_path()


@dataclass(slots=True)
class ConfigFacts:
    """What is actually true of the NICO configuration on disk."""

    path: Optional[Path]
    exists: bool
    parses: bool
    section_present: bool
    profile_enabled: bool
    identity_active: bool
    engine: str = ""
    model: str = ""
    local_only: bool = True
    security_profile: str = ""
    rbac_enforce: bool = False
    gateway_enabled: bool = True
    auto_approve_max_risk: str = "low"
    error: str = ""
    problems: Tuple[str, ...] = ()
    warnings: Tuple[str, ...] = ()

    @property
    def configured(self) -> bool:
        """True when a valid ``[nico]`` section exists and needs no repair."""
        return (
            self.exists
            and self.parses
            and self.section_present
            and not self.error
            and not self.problems
        )

    @property
    def effective_enabled(self) -> bool:
        """True when NICO is enabled for this process, by file or identity."""
        return self.profile_enabled or self.identity_active

    @property
    def profile_state(self) -> str:
        """A short, honest description of how NICO is enabled."""
        if self.profile_enabled:
            return "enabled"
        if self.identity_active:
            return "identity-only"
        return "disabled"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": str(self.path) if self.path is not None else "",
            "exists": self.exists,
            "parses": self.parses,
            "section_present": self.section_present,
            "configured": self.configured,
            "profile_enabled": self.profile_enabled,
            "identity_active": self.identity_active,
            "profile_state": self.profile_state,
            "engine": self.engine,
            "model": self.model,
            "local_only": self.local_only,
            "security_profile": self.security_profile,
            "rbac_enforce": self.rbac_enforce,
            "gateway_enabled": self.gateway_enabled,
            "auto_approve_max_risk": self.auto_approve_max_risk,
            "error": self.error,
            "problems": list(self.problems),
            "warnings": list(self.warnings),
        }


@dataclass(slots=True)
class Requirement:
    """One prerequisite, with enough detail to act on a failure."""

    key: str
    label: str
    ok: bool
    required: bool = True
    detail: str = ""
    remedy: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "ok": self.ok,
            "required": self.required,
            "detail": self.detail,
            "remedy": self.remedy,
        }


@dataclass(slots=True)
class NicoStatus:
    """Configuration facts plus prerequisites, installation and runtime."""

    facts: ConfigFacts
    state: str
    requirements: List[Requirement] = field(default_factory=list)
    installation: Dict[str, Any] = field(default_factory=dict)
    runtime: Dict[str, Any] = field(default_factory=dict)

    @property
    def ready(self) -> bool:
        return self.state in READY_STATES

    @property
    def installed(self) -> bool:
        return bool(self.installation.get("installed"))

    @property
    def running(self) -> bool:
        return bool(self.runtime.get("running"))

    @property
    def failed_requirements(self) -> List[Requirement]:
        return [r for r in self.requirements if r.required and not r.ok]

    @property
    def unmet_optional(self) -> List[Requirement]:
        return [r for r in self.requirements if not r.required and not r.ok]

    def explain(self) -> str:
        """Return one sentence describing *state*, with the decisive fact."""
        facts = self.facts
        if self.state == NOT_CONFIGURED:
            if facts.path is None:
                return "No NICO configuration file is in use."
            if not facts.exists:
                return f"No NICO configuration at {facts.path}."
            return f"{facts.path} has no [nico] section."
        if self.state == FAILED:
            reason = facts.error or "; ".join(facts.problems)
            if not reason:
                reason = "; ".join(
                    f"{r.label}: {r.detail}" for r in self.failed_requirements
                )
            return f"NICO cannot run as configured: {reason}"
        if self.state == DISABLED:
            if facts.identity_active:
                return (
                    "This process runs under the `nico` command identity, but"
                    f" [nico] enabled is not set in {facts.path}; servers,"
                    " scheduled tasks and the watchdog will not load NICO."
                )
            return f"NICO is disabled in {facts.path}."
        if self.state == DEGRADED:
            missing = ", ".join(r.label for r in self.unmet_optional)
            return f"NICO is running with reduced capability: {missing}."
        if self.state == RUNNING:
            return "NICO is installed and its server is answering."
        if self.state == INSTALLED:
            return "NICO is installed but its server is not running."
        if self.state == READY:
            return (
                "Configuration and prerequisites are satisfied; NICO is not"
                " installed yet."
            )
        return f"NICO state: {self.state}."

    def to_dict(self) -> Dict[str, Any]:
        return {
            "state": self.state,
            "ready": self.ready,
            "installed": self.installed,
            "running": self.running,
            "explanation": self.explain(),
            "config": self.facts.to_dict(),
            "requirements": [r.to_dict() for r in self.requirements],
            "installation": dict(self.installation),
            "runtime": dict(self.runtime),
        }


def _is_hhmm(value: Any) -> bool:
    return bool(_HHMM.match(str(value or "").strip()))


def _section_problems(section: Dict[str, Any], *, engine: str) -> List[str]:
    """Return configuration errors that make NICO unsafe to start."""
    problems: List[str] = []

    enabled = section.get("enabled", False)
    if not isinstance(enabled, bool):
        problems.append(f"nico.enabled must be true or false, got {enabled!r}")

    local_only = section.get("local_only", True)
    if not isinstance(local_only, bool):
        problems.append(f"nico.local_only must be true or false, got {local_only!r}")
    elif local_only and engine:
        from openjarvis.nico.profile import LOCAL_ENGINES

        if engine not in LOCAL_ENGINES:
            problems.append(
                f"engine.default={engine!r} is a cloud provider while nico.local_only"
                " is true"
            )

    backend = str(section.get("embedding_backend", "auto") or "auto").strip().lower()
    if backend not in _EMBEDDING_BACKENDS:
        problems.append(
            f"nico.embedding_backend must be one of"
            f" {', '.join(sorted(_EMBEDDING_BACKENDS))}; got {backend!r}"
        )

    risk = str(section.get("auto_approve_max_risk", "low") or "low").strip().lower()
    if risk.replace("-", "_").replace(" ", "_") not in _RISK_LEVELS:
        problems.append(
            f"nico.auto_approve_max_risk={risk!r} is not a risk level"
            " (read-only, low, medium, high or critical)"
        )

    ttl = section.get("approval_ttl_seconds", 900)
    try:
        if float(ttl) <= 0:
            problems.append("nico.approval_ttl_seconds must be greater than zero")
    except (TypeError, ValueError):
        problems.append(f"nico.approval_ttl_seconds must be a number, got {ttl!r}")

    history = section.get("mobile_max_history", 20)
    try:
        limit = int(history)
    except (TypeError, ValueError):
        problems.append(f"nico.mobile_max_history must be a number, got {history!r}")
    else:
        if not 0 <= limit <= 200:
            problems.append(
                f"nico.mobile_max_history must be between 0 and 200; got {limit}"
            )

    if bool(section.get("quiet_hours_enabled", True)):
        for key in ("quiet_hours_start", "quiet_hours_end"):
            value = section.get(key, "22:00" if key.endswith("start") else "07:00")
            if not _is_hhmm(value):
                problems.append(f"nico.{key}={value!r} is not a HH:MM time")

    return problems


def _section_warnings(
    section: Dict[str, Any], *, security_profile: str, gateway_enabled: bool
) -> List[str]:
    """Return advisory findings that do not make the configuration invalid."""
    del section, security_profile, gateway_enabled
    return []


def read_config_facts(path: Optional[Any] = None) -> ConfigFacts:
    """Read NICO configuration facts without applying the profile.

    This is deliberately side-effect free: it never installs a permission
    gateway, opens the approvals database or creates a directory. The
    installer and diagnostics can therefore inspect configuration that they
    are also allowed to replace or delete.
    """
    target = config_path(path)
    facts = ConfigFacts(
        path=target,
        exists=target.is_file(),
        parses=True,
        section_present=False,
        profile_enabled=False,
        identity_active=_identity_active(),
    )
    if not facts.exists:
        return facts

    try:
        raw = tomllib.loads(target.read_text(encoding="utf-8"))
    except OSError as exc:
        return replace(facts, parses=False, error=f"unreadable: {exc}")
    except (ValueError, tomllib.TOMLDecodeError) as exc:
        return replace(facts, parses=False, error=f"invalid TOML: {exc}")

    if not isinstance(raw, dict):
        return replace(facts, parses=False, error="the file is not a TOML table")

    section = raw.get("nico")
    if section is None:
        return replace(facts, section_present=False)
    if not isinstance(section, dict):
        return replace(
            facts,
            section_present=False,
            error="[nico] must be a table",
        )

    engine_raw = raw.get("engine")
    engine = ""
    if isinstance(engine_raw, dict):
        engine = str(engine_raw.get("default", "") or "")
    security_raw = raw.get("security")
    security = security_raw if isinstance(security_raw, dict) else {}
    intelligence_raw = raw.get("intelligence")
    intelligence = intelligence_raw if isinstance(intelligence_raw, dict) else {}

    security_profile = str(security.get("profile", "") or "").strip().lower()
    problems = _section_problems(section, engine=engine)
    gateway_enabled = bool(section.get("gateway_enabled", True))
    if security_profile:
        from openjarvis.core.config import (
            GATEWAY_REQUIRED_PROFILES,
            known_security_profiles,
        )

        if security_profile not in known_security_profiles():
            problems.append(
                f"security.profile={security_profile!r} is not a known profile"
                f" ({', '.join(known_security_profiles())})"
            )
        elif security_profile in GATEWAY_REQUIRED_PROFILES and not gateway_enabled:
            # The profile promises approvals; without the gateway there is no
            # boundary at all, so this is invalid rather than advisory.
            problems.append(
                f"security.profile={security_profile!r} requires the permission"
                " gateway, but nico.gateway_enabled is false"
            )
    return replace(
        facts,
        section_present=True,
        profile_enabled=bool(section.get("enabled", False)),
        engine=engine,
        model=str(
            section.get("default_model", "") or intelligence.get("default_model", "")
        ),
        local_only=bool(section.get("local_only", True)),
        security_profile=security_profile,
        rbac_enforce=bool(section.get("rbac_enforce", False)),
        gateway_enabled=gateway_enabled,
        auto_approve_max_risk=str(section.get("auto_approve_max_risk", "low") or "low"),
        problems=tuple(problems),
        warnings=tuple(
            _section_warnings(
                section,
                security_profile=security_profile,
                gateway_enabled=gateway_enabled,
            )
        ),
    )


def facts_for_config(config: Any) -> ConfigFacts:
    """Return configuration facts for an already-loaded :class:`JarvisConfig`.

    The loaded object is authoritative for values (it has defaults applied),
    while the file on disk is authoritative for *persistent* enablement. That
    distinction is exactly what ``health`` was missing.
    """
    nico = getattr(config, "nico", None)
    engine = str(getattr(getattr(config, "engine", None), "default", "") or "")
    security = getattr(config, "security", None)
    intelligence = getattr(config, "intelligence", None)
    model = str(
        getattr(nico, "default_model", "")
        or getattr(intelligence, "default_model", "")
        or ""
    )
    profile_enabled = bool(getattr(nico, "enabled", False))
    explicit_path = getattr(config, "_config_path", None)

    if explicit_path is None:
        # A config object built in memory (tests, embedders): there is no file
        # to disagree with, so its own values are the facts.
        return ConfigFacts(
            path=None,
            exists=True,
            parses=True,
            section_present=nico is not None,
            profile_enabled=profile_enabled,
            identity_active=_identity_active(),
            engine=engine,
            model=model,
            local_only=bool(getattr(nico, "local_only", True)),
            security_profile=str(getattr(security, "profile", "") or "")
            .strip()
            .lower(),
            rbac_enforce=bool(getattr(nico, "rbac_enforce", False)),
            gateway_enabled=bool(getattr(nico, "gateway_enabled", True)),
            auto_approve_max_risk=str(
                getattr(nico, "auto_approve_max_risk", "low") or "low"
            ),
        )

    facts = read_config_facts(explicit_path)
    if not facts.exists:
        # No file to consult: the object in hand is the only configuration, so
        # its own enablement is the truth (embedders, tests, `nico` on a
        # machine that never ran `install apply`).
        return replace(
            facts,
            parses=True,
            section_present=nico is not None,
            profile_enabled=profile_enabled,
            engine=engine or facts.engine,
            model=model or facts.model,
            local_only=bool(getattr(nico, "local_only", facts.local_only)),
            security_profile=str(getattr(security, "profile", "") or "")
            .strip()
            .lower(),
            rbac_enforce=bool(getattr(nico, "rbac_enforce", facts.rbac_enforce)),
            gateway_enabled=bool(
                getattr(nico, "gateway_enabled", facts.gateway_enabled)
            ),
            auto_approve_max_risk=str(
                getattr(nico, "auto_approve_max_risk", facts.auto_approve_max_risk)
            ),
        )
    # A config loaded under the `nico` identity reports enabled=True in memory;
    # the file still decides whether that is persistent.
    return replace(
        facts,
        engine=engine or facts.engine,
        model=model or facts.model,
        local_only=bool(getattr(nico, "local_only", facts.local_only)),
        security_profile=(
            str(getattr(security, "profile", "") or "").strip().lower()
            or facts.security_profile
        ),
        rbac_enforce=bool(getattr(nico, "rbac_enforce", facts.rbac_enforce)),
        gateway_enabled=bool(getattr(nico, "gateway_enabled", facts.gateway_enabled)),
        auto_approve_max_risk=str(
            getattr(nico, "auto_approve_max_risk", facts.auto_approve_max_risk)
        ),
    )


def _identity_active() -> bool:
    try:
        from openjarvis.nico.identity import is_nico_identity

        return bool(is_nico_identity())
    except Exception:  # pragma: no cover - identity module always ships
        return False


def evaluate_status(
    facts: ConfigFacts,
    requirements: Iterable[Requirement] = (),
    *,
    installation: Optional[Dict[str, Any]] = None,
    runtime: Optional[Dict[str, Any]] = None,
) -> NicoStatus:
    """Combine facts, prerequisites, installation and runtime into one state."""
    reqs = list(requirements)
    install = dict(installation or {})
    live = dict(runtime or {})
    status = NicoStatus(
        facts=facts,
        state=CONFIGURED,
        requirements=reqs,
        installation=install,
        runtime=live,
    )

    if not facts.exists:
        status.state = NOT_CONFIGURED
    elif facts.error or not facts.parses:
        status.state = FAILED
    elif not facts.section_present:
        status.state = NOT_CONFIGURED
    elif facts.problems:
        status.state = FAILED
    elif not facts.profile_enabled:
        # Deliberately keyed to the file, not to this process: a `nico`
        # invocation must not hide that no other entry point loads NICO.
        status.state = DISABLED
    elif status.failed_requirements:
        status.state = FAILED
    elif live.get("running") and status.unmet_optional:
        status.state = DEGRADED
    elif live.get("running"):
        status.state = RUNNING
    elif install.get("installed"):
        status.state = INSTALLED
    else:
        status.state = READY
    return status


__all__ = [
    "CONFIGURED",
    "ConfigFacts",
    "DEGRADED",
    "DISABLED",
    "FAILED",
    "INSTALLED",
    "NOT_CONFIGURED",
    "NicoStatus",
    "READY",
    "READY_STATES",
    "RUNNING",
    "Requirement",
    "config_path",
    "evaluate_status",
    "facts_for_config",
    "read_config_facts",
]
