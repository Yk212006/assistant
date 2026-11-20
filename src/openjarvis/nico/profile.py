"""NICO configuration profile — local-first defaults and gateway installation.

The profile is applied to an already-loaded :class:`JarvisConfig`. It never
creates a second configuration system: NICO settings live in the ``[nico]``
section of the same ``config.toml`` that OpenJarvis reads.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from openjarvis.nico.identity import (
    ASSISTANT_NAME,
    FOUNDATION_NAME,
    build_system_prompt,
    is_nico_identity,
)

logger = logging.getLogger("openjarvis.nico")

#: Engines that perform inference on the user's own machine. Anything else is
#: a cloud provider and is refused when ``nico.local_only`` is set.
#: Engine registry keys that run the model on the user's own machine. These
#: are the keys ``EngineRegistry`` actually registers (``llamacpp``, not the
#: older ``llama_cpp`` spelling), so a locally detected engine is never
#: mistaken for a cloud provider.
LOCAL_ENGINES = frozenset(
    {
        "ollama",
        "vllm",
        "sglang",
        "llamacpp",
        "llama_cpp",  # legacy alias kept for existing config files
        "mlx",
        "lmstudio",
        "exo",
        "nexa",
        "uzu",
        "apple_fm",
        "gemma_cpp",
        "afm",
        "lemonade",
    }
)


class NicoConfigurationError(RuntimeError):
    """Raised when the NICO profile is enabled with an unsafe configuration."""


def nico_active(config: Any) -> bool:
    """Return whether the NICO identity is enabled for *config*."""
    nico = getattr(config, "nico", None)
    return bool(getattr(nico, "enabled", False)) or is_nico_identity()


def apply_nico_profile(
    config: Any,
    *,
    audit_logger: Any = None,
    bus: Any = None,
    install_gateway: bool = True,
) -> Optional[Any]:
    """Apply the NICO identity to *config* and install the permission gateway.

    Returns the installed :class:`~openjarvis.security.permission_gateway.
    PermissionGateway`, or ``None`` when the profile or the gateway is
    disabled. Raises :class:`NicoConfigurationError` when local-only mode is
    violated: NICO must never silently fall back to cloud inference.
    """
    nico = getattr(config, "nico", None)
    if nico is None:
        raise NicoConfigurationError(
            "This OpenJarvis config has no [nico] section; NICO cannot be enabled"
        )

    nico.enabled = True

    # Personality: only the *default* prompt is replaced. An explicit
    # agent.system_prompt / system_prompt_path always wins.
    agent = getattr(config, "agent", None)
    if agent is not None and getattr(nico, "persona_enabled", True):
        if not getattr(agent, "system_prompt", "") and not getattr(
            agent, "system_prompt_path", ""
        ):
            agent.default_system_prompt = build_system_prompt(
                "", name=getattr(nico, "assistant_name", ASSISTANT_NAME)
            )

    _enforce_local_only(config)
    _validate_autonomy(config)
    _validate_mobile(config)
    _validate_security(config, installing_gateway=install_gateway)

    # Credential material must never become an ordinary memory, on every
    # write path (agent tool, automatic extraction, NICO memory service).
    from openjarvis.security.memory_privacy import enable_memory_privacy

    enable_memory_privacy(bool(getattr(nico, "memory_privacy_enabled", True)))

    gateway = None
    if install_gateway and getattr(nico, "gateway_enabled", True):
        from openjarvis.security.permission_gateway import (
            gateway_from_config,
            install_default_gateway,
        )

        if audit_logger is None:
            audit_logger = _build_audit_logger(config)
        gateway = gateway_from_config(config, audit_logger=audit_logger, bus=bus)
        install_default_gateway(gateway)
        logger.info(
            "%s profile active (foundation %s, auto-approve through %s risk)",
            getattr(nico, "assistant_name", ASSISTANT_NAME),
            FOUNDATION_NAME,
            gateway.auto_approve_max_risk.label,
        )
    return gateway


def _enforce_local_only(config: Any) -> None:
    """Refuse cloud inference unless the user explicitly opted in."""
    nico = getattr(config, "nico", None)
    if not getattr(nico, "local_only", True):
        return
    engine = getattr(getattr(config, "engine", None), "default", "") or ""
    if engine and engine not in LOCAL_ENGINES:
        raise NicoConfigurationError(
            f"NICO is configured as local-first, but engine.default is {engine!r},"
            " which is not a local inference engine. Set a local engine (for"
            " example 'ollama') or explicitly set nico.local_only = false to"
            " authorize cloud inference."
        )


def _validate_autonomy(config: Any) -> None:
    """Refuse a quiet-hours window or timezone NICO cannot interpret."""
    from openjarvis.nico.autonomy import NicoAutonomyError, quiet_hours

    try:
        quiet_hours(config)
    except NicoAutonomyError as exc:
        raise NicoConfigurationError(str(exc)) from exc


def _validate_security(config: Any, *, installing_gateway: bool) -> None:
    """Refuse a security profile that would run without its enforcement.

    ``supervised`` and ``restricted`` promise role ceilings and an approval
    boundary. Silently continuing with the gateway disabled (or with no audit
    log to record approvals) would break that promise, so it is a
    configuration error rather than a warning.
    """
    security = getattr(config, "security", None)
    nico = getattr(config, "nico", None)
    profile = str(getattr(security, "profile", "") or "").strip().lower()
    if not profile:
        return

    from openjarvis.core.config import (
        GATEWAY_REQUIRED_PROFILES,
        known_security_profiles,
    )

    if profile not in known_security_profiles():
        raise NicoConfigurationError(
            f"security.profile={profile!r} is not a known profile; choose one of"
            f" {', '.join(known_security_profiles())}."
        )
    if profile not in GATEWAY_REQUIRED_PROFILES:
        return
    if not installing_gateway or not bool(getattr(nico, "gateway_enabled", True)):
        raise NicoConfigurationError(
            f"security.profile={profile!r} requires the permission gateway, but"
            " nico.gateway_enabled is false. Re-enable the gateway or choose the"
            " development profile explicitly."
        )
    if not str(getattr(security, "audit_log_path", "") or ""):
        raise NicoConfigurationError(
            f"security.profile={profile!r} requires security.audit_log_path so"
            " every approval decision is recorded."
        )


def _validate_mobile(config: Any) -> None:
    """Refuse mobile settings NICO cannot honour."""
    nico = getattr(config, "nico", None)
    if nico is None:
        return
    raw_limit = getattr(nico, "mobile_max_history", 20)
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError) as exc:
        raise NicoConfigurationError(
            f"nico.mobile_max_history must be a number, got {raw_limit!r}."
        ) from exc
    if not 0 <= limit <= 200:
        raise NicoConfigurationError(
            f"nico.mobile_max_history must be between 0 and 200; got {limit}."
        )


def _build_audit_logger(config: Any) -> Any:
    security = getattr(config, "security", None)
    path = getattr(security, "audit_log_path", "") or ""
    try:
        from openjarvis.security.audit import AuditLogger

        return AuditLogger(db_path=path) if path else None
    except Exception as exc:  # pragma: no cover - depends on filesystem
        logger.error("Could not open the NICO audit log: %s", exc)
        raise NicoConfigurationError(
            "The audit log could not be opened, so NICO cannot enforce "
            "auditable approvals. Fix security.audit_log_path and retry."
        ) from exc


def describe_identity(config: Any) -> dict:
    """Return a small identity summary used by CLI commands and health checks."""
    nico = getattr(config, "nico", None)
    engine = getattr(getattr(config, "engine", None), "default", "") or ""
    intelligence = getattr(config, "intelligence", None)
    model = getattr(nico, "default_model", "") or getattr(
        intelligence, "default_model", ""
    )
    return {
        "assistant": getattr(nico, "assistant_name", ASSISTANT_NAME),
        "foundation": FOUNDATION_NAME,
        "engine": engine,
        "model": model,
        "local_only": bool(getattr(nico, "local_only", True)),
        "gateway_enabled": bool(getattr(nico, "gateway_enabled", True)),
        "voice": getattr(nico, "voice", ""),
        "wake_word": getattr(nico, "wake_word", ""),
        "enabled": bool(getattr(nico, "enabled", False)),
    }


__all__ = [
    "LOCAL_ENGINES",
    "NicoConfigurationError",
    "apply_nico_profile",
    "describe_identity",
    "nico_active",
]
