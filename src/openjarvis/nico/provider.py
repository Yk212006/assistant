"""NICO provider diagnostics and safe configuration repair.

The installer writes a working Ollama configuration, but an existing
``config.toml`` can point at an engine that is not running (the audit found a
``llamacpp`` selection with no server). NICO must never silently switch
providers or fall back to the cloud, so this module diagnoses the configured
engine, verifies that the selected model actually exists, and repairs the
configuration only when the user explicitly applies the change.

Repair always backs up the previous file first and only writes the engine,
host and model keys it owns; every other section is preserved.
"""

from __future__ import annotations

import json
import logging
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("openjarvis.nico.provider")

LOCAL_ENGINES = frozenset(
    {
        "ollama",
        "llamacpp",
        "vllm",
        "sglang",
        "mlx",
        "lmstudio",
        "exo",
        "nexa",
        "uzu",
        "apple_fm",
        "afm",
        "gemma_cpp",
        "lemonade",
    }
)
CLOUD_ENGINES = frozenset({"openai", "anthropic", "claude", "gemini", "groq", "grok"})
DEFAULT_OLLAMA_HOST = "http://localhost:11434"


class NicoProviderError(RuntimeError):
    """Raised when a provider check or repair cannot proceed."""


def config_path() -> Path:
    import os

    from openjarvis.core.paths import get_config_path

    override = os.environ.get("OPENJARVIS_CONFIG", "")
    return Path(override) if override else get_config_path()


def probe_ollama(host: str, *, timeout: float = 3.0) -> Dict[str, Any]:
    """Return ``{reachable, models, error}`` for an Ollama host."""
    result: Dict[str, Any] = {"reachable": False, "models": [], "error": ""}
    try:
        import httpx

        response = httpx.get(f"{host.rstrip('/')}/api/tags", timeout=timeout)
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:  # network, JSON and HTTP errors all mean unusable
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result
    result["reachable"] = True
    result["models"] = [
        str(item.get("name", ""))
        for item in payload.get("models", []) or []
        if item.get("name")
    ]
    return result


def _selected_model(config: Any) -> str:
    nico = getattr(config, "nico", None)
    intelligence = getattr(config, "intelligence", None)
    return str(
        getattr(nico, "default_model", "")
        or getattr(intelligence, "default_model", "")
        or ""
    )


def _model_present(selected: str, installed: List[str]) -> bool:
    if not selected:
        return False

    def normalise(value: str) -> str:
        text = str(value or "").strip().lower()
        return text if ":" in text else text + ":latest"

    return any(normalise(name) == normalise(selected) for name in installed)


def report(config: Any) -> Dict[str, Any]:
    """Diagnose the configured provider and selected model."""
    engine = str(getattr(getattr(config, "engine", None), "default", "") or "")
    nico = getattr(config, "nico", None)
    local_only = bool(getattr(nico, "local_only", True))
    selected = _selected_model(config)
    issues: List[str] = []
    suggestions: List[str] = []
    host = str(
        getattr(getattr(getattr(config, "engine", None), "ollama", None), "host", "")
        or DEFAULT_OLLAMA_HOST
    )

    installed: List[str] = []
    reachable: Optional[bool] = None
    detail = ""
    if engine == "ollama":
        probe = probe_ollama(host)
        reachable = bool(probe["reachable"])
        installed = list(probe["models"])
        detail = str(probe.get("error", ""))
        if not reachable:
            issues.append(
                f"Ollama at {host} is not reachable ({detail or 'no response'})."
            )
            suggestions.append("Start Ollama (`ollama serve`) and retry.")
    elif engine in CLOUD_ENGINES:
        if local_only:
            issues.append(
                f"The configured engine {engine!r} is a cloud provider, but "
                "nico.local_only is true."
            )
            suggestions.append(
                "Select a local engine with `nico provider repair`, or set "
                "nico.local_only = false explicitly."
            )
    elif engine in LOCAL_ENGINES:
        issues.append(
            f"The configured engine {engine!r} does not expose a health probe "
            "here; NICO cannot confirm it is running."
        )
        suggestions.append(
            "Start that engine's server, or switch to Ollama with "
            "`nico provider repair`."
        )

    if not selected:
        issues.append("No model is selected (nico.default_model is empty).")
        suggestions.append("Run `nico model use <model>` after listing models.")
    elif reachable and not _model_present(selected, installed):
        issues.append(
            f"The selected model {selected!r} is not installed on {engine!r}."
        )
        suggestions.append(f"Run `nico model pull {selected}`.")

    if reachable and not installed:
        issues.append("The engine is running but reports no installed models.")
        suggestions.append("Pull a model, for example `ollama pull qwen2.5:3b`.")

    healthy = not issues
    return {
        "healthy": healthy,
        "engine": engine,
        "engine_kind": (
            "cloud"
            if engine in CLOUD_ENGINES
            else "local"
            if engine in LOCAL_ENGINES
            else "unknown"
        ),
        "local_only": local_only,
        "reachable": reachable,
        "host": host if engine == "ollama" else "",
        "selected_model": selected,
        "model_installed": _model_present(selected, installed) if selected else False,
        "installed_models": installed,
        "issues": issues,
        "suggestions": suggestions,
        "config_path": str(config_path()),
    }


def _repair_plan(model: str, host: str) -> Dict[str, Any]:
    return {
        "engine": {"default": "ollama"},
        "engine.ollama": {"host": host},
        "nico": {"default_model": model, "local_only": True},
        "intelligence": {"default_model": model},
    }


def repair(
    *,
    model: str = "qwen2.5:3b",
    host: str = DEFAULT_OLLAMA_HOST,
    apply: bool = False,
    path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Write an Ollama configuration, backing up the previous file.

    ``apply=False`` (the default) only reports what would change.
    """
    import tomlkit

    target = Path(path) if path else config_path()
    cleaned_model = str(model or "").strip()
    cleaned_host = str(host or "").strip().rstrip("/")
    if not cleaned_model:
        raise NicoProviderError("A model name is required for the repair.")
    if not cleaned_host.startswith(("http://", "https://")):
        raise NicoProviderError("The Ollama host must be an http(s) URL.")

    plan = _repair_plan(cleaned_model, cleaned_host)
    if not apply:
        return {
            "applied": False,
            "path": str(target),
            "changes": plan,
            "backup": "",
        }

    backup = ""
    if target.exists():
        backup_path = target.with_name(
            target.name + ".bak-" + time.strftime("%Y%m%d-%H%M%S")
        )
        shutil.copy2(target, backup_path)
        backup = str(backup_path)
        document = tomlkit.parse(target.read_text(encoding="utf-8"))
    else:
        document = tomlkit.document()
        target.parent.mkdir(parents=True, exist_ok=True)

    for dotted, values in plan.items():
        parts = dotted.split(".")
        section = document
        for part in parts:
            if part not in section:
                section.add(part, tomlkit.table())
            section = section[part]
        for key, value in values.items():
            section[key] = value

    target.write_text(tomlkit.dumps(document), encoding="utf-8")
    try:
        from openjarvis.core.config import load_config

        load_config.cache_clear()
    except Exception:  # pragma: no cover - cache API is stable
        logger.debug("Could not clear the config cache", exc_info=True)
    logger.info("Provider configuration repaired at %s", target)
    return {
        "applied": True,
        "path": str(target),
        "changes": plan,
        "backup": backup,
    }


def verify(config: Any = None) -> Dict[str, Any]:
    """Reload configuration and probe it once."""
    if config is None:
        from openjarvis.core.config import load_config

        config = load_config()
    return report(config)


def as_json(report_value: Dict[str, Any]) -> str:
    return json.dumps(report_value, indent=2)


__all__ = [
    "CLOUD_ENGINES",
    "DEFAULT_OLLAMA_HOST",
    "LOCAL_ENGINES",
    "NicoProviderError",
    "as_json",
    "config_path",
    "probe_ollama",
    "repair",
    "report",
    "verify",
]
