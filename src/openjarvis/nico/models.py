"""NICO local model lifecycle — discovery, fit checks, pull, switch and unload.

The lifecycle is deliberately thin. It does not introduce a second model
registry or a second engine layer: it asks the existing engine for its
installed models, reads metadata from the existing model catalog, and asks the
existing permission gateway before any action that downloads or changes the
active model.

Invariants
----------
* Local-first: while ``nico.local_only`` is enabled, a cloud engine is refused.
* No silent substitution: a missing model is reported, never replaced with a
  different installed model or a cloud fallback.
* Memory guard: a model that cannot fit in the available VRAM/unified memory or
  RAM is refused before it is pulled or selected. The guard is an estimate and
  says so; an undetectable machine is reported, not guessed into a failure.
* Gateway: ``model_pull``, ``model_switch`` and ``model_unload`` are authorized
  by the universal permission gateway before they run.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("openjarvis.nico.models")

_GB = 1024**3

# Q4_K_M weights are roughly 0.55 GB per billion parameters; runtime/KV-cache
# overhead adds a fixed amount and a load factor. These are intentionally
# conservative estimates, not measurements of every quantization.
_GB_PER_BILLION_Q4 = 0.55
_LOAD_FACTOR = 1.15
_CONTEXT_OVERHEAD_GB = 1.5


class NicoModelError(RuntimeError):
    """Base error for model lifecycle operations."""


class NicoModelNotInstalled(NicoModelError):
    """The requested local model is not installed."""


class NicoModelMemoryError(NicoModelError):
    """The requested model does not fit in the detected local memory."""


class NicoModelPermissionError(NicoModelError):
    """The permission gateway did not authorize the model action."""

    def __init__(self, message: str, decision: Any = None) -> None:
        super().__init__(message)
        self.decision = decision


@dataclass(slots=True)
class ModelStatus:
    """A point-in-time view of one model on the configured local engine."""

    model_id: str
    engine: str
    installed: bool = False
    active: bool = False
    loaded: bool = False
    parameter_count_b: float = 0.0
    quantization: str = ""
    size_gb: float = 0.0
    required_gb: float = 0.0
    available_gb: float = 0.0
    device: str = "unknown"
    fits: bool = True
    fit_reason: str = ""
    source: str = "unknown"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model": self.model_id,
            "engine": self.engine,
            "installed": self.installed,
            "active": self.active,
            "loaded": self.loaded,
            "parameters_b": self.parameter_count_b,
            "quantization": self.quantization,
            "size_gb": round(self.size_gb, 2),
            "required_gb": round(self.required_gb, 2),
            "available_gb": round(self.available_gb, 2),
            "device": self.device,
            "fits": self.fits,
            "fit_reason": self.fit_reason,
            "source": self.source,
        }


@dataclass(slots=True)
class PullResult:
    model: str
    installed: bool
    downloaded: bool
    detail: str


def _normalise(model_id: str) -> str:
    return (model_id or "").strip().lower()


def _same_model(left: str, right: str) -> bool:
    """Compare model ids, treating an omitted Ollama tag as ``:latest``."""
    a = _normalise(left)
    b = _normalise(right)
    if not a or not b:
        return False
    if ":" not in a:
        a += ":latest"
    if ":" not in b:
        b += ":latest"
    return a == b


def _parse_parameter_count(model_id: str, parameter_size: str = "") -> float:
    for text in (parameter_size, model_id):
        match = re.search(r"(?<![\d.])(\d+(?:\.\d+)?)\s*[bB](?![a-zA-Z])", text)
        if match:
            try:
                return float(match.group(1))
            except ValueError:
                continue
    return 0.0


def _parse_quantization(model_id: str) -> str:
    for text in (model_id,):
        match = re.search(r"(?i)(?:^|[:\-_.])(q\d(?:_[a-z0-9]+)*)", text)
        if match:
            return match.group(1).upper()
    return ""


def _catalog_spec(model_id: str) -> Any:
    try:
        from openjarvis.core.registry import ModelRegistry
        from openjarvis.intelligence import register_builtin_models

        register_builtin_models()
        if ModelRegistry.contains(model_id):
            return ModelRegistry.get(model_id)
    except Exception:  # pragma: no cover - catalog is optional metadata
        logger.debug("Could not read the model catalog for %s", model_id)
    return None


def _estimate_required_gb(
    parameter_count_b: float,
    size_gb: float = 0.0,
    min_vram_gb: float = 0.0,
) -> float:
    weights = size_gb if size_gb > 0 else parameter_count_b * _GB_PER_BILLION_Q4
    if weights <= 0:
        return 0.0
    required = weights * _LOAD_FACTOR + _CONTEXT_OVERHEAD_GB
    if min_vram_gb > 0:
        required = max(required, float(min_vram_gb))
    return round(required, 2)


def _memory_budget(config: Any) -> Tuple[float, str]:
    """Return ``(available_gb, device)`` from the detected hardware."""
    hardware = getattr(config, "hardware", None)
    if hardware is None or not (
        getattr(hardware, "ram_gb", 0) or getattr(hardware, "gpu", None)
    ):
        try:
            from openjarvis.core.config import detect_hardware

            hardware = detect_hardware()
        except Exception as exc:  # pragma: no cover - platform dependent
            logger.debug("Hardware detection failed: %s", exc)
            return 0.0, "unknown"

    gpu = getattr(hardware, "gpu", None)
    ram_gb = float(getattr(hardware, "ram_gb", 0) or 0)
    if gpu is not None and float(getattr(gpu, "vram_gb", 0) or 0) > 0:
        total = float(gpu.vram_gb) * max(int(getattr(gpu, "count", 1) or 1), 1)
        if str(getattr(gpu, "vendor", "")).lower() == "apple":
            return round(total * 0.75, 2), "unified"
        return round(total * 0.9, 2), "gpu"
    if ram_gb > 0:
        return round(max(ram_gb - 4.0, 0.0) * 0.8, 2), "cpu"
    return 0.0, "unknown"


def _raw_engine(engine: Any) -> Any:
    """Unwrap telemetry/security decorators to the engine that owns metadata."""
    seen: set[int] = set()
    current = engine
    while id(current) not in seen:
        seen.add(id(current))
        inner = getattr(current, "_inner", None)
        if inner is None:
            # GuardrailsEngine names its wrapped engine ``_engine``.
            inner = getattr(current, "_engine", None)
        if inner is None:
            break
        current = inner
    return current


def _memory_guard_enabled(config: Any) -> bool:
    """The memory guard belongs to NICO and is off for plain OpenJarvis."""
    from openjarvis.nico.profile import nico_active

    return nico_active(config) and bool(
        getattr(getattr(config, "nico", None), "model_memory_guard", True)
    )


def _config_path() -> Path:
    from openjarvis.core.paths import get_config_path

    override = os.environ.get("OPENJARVIS_CONFIG", "")
    return Path(override) if override else get_config_path()


def _persist_model_choice(model_id: str, config_path: Optional[Path] = None) -> Path:
    """Write the selected model to ``[nico]`` and ``[intelligence]``.

    Comments and unrelated keys are preserved. The ``nico`` value is the
    NICO-facing selection; the ``intelligence`` value keeps the foundation
    (chat, server, ask) using the same local model.
    """
    import tomlkit

    path = config_path or _config_path()
    if path.exists():
        document = tomlkit.parse(path.read_text(encoding="utf-8"))
    else:
        document = tomlkit.document()
        path.parent.mkdir(parents=True, exist_ok=True)

    for section_name in ("nico", "intelligence"):
        if section_name not in document:
            document.add(section_name, tomlkit.table())
        section = document[section_name]
        if not hasattr(section, "add") or not hasattr(section, "__setitem__"):
            raise NicoModelError(
                f"Cannot update {section_name} in {path}: it is not a TOML table"
            )
        section["default_model"] = model_id

    path.write_text(tomlkit.dumps(document), encoding="utf-8")
    try:
        from openjarvis.core.config import load_config

        load_config.cache_clear()
    except Exception:  # pragma: no cover - cache API is stable
        logger.debug("Could not clear the config cache", exc_info=True)
    return path


class NicoModelManager:
    """Model lifecycle for the configured local engine."""

    def __init__(
        self,
        config: Any,
        *,
        engine: Any = None,
        engine_name: str = "",
        gateway: Any = None,
    ) -> None:
        self.config = config
        self._engine = engine
        self._engine_name = engine_name
        self._gateway = gateway

    # -- engine and identity ----------------------------------------------

    @property
    def engine_name(self) -> str:
        if self._engine_name:
            return self._engine_name
        configured = getattr(getattr(self.config, "engine", None), "default", "") or ""
        if self._engine is not None and not configured:
            configured = getattr(_raw_engine(self._engine), "engine_id", "") or ""
        return configured

    @property
    def engine(self) -> Any:
        if self._engine is not None:
            self._enforce_local_engine()
            return self._engine
        from openjarvis.engine import get_engine

        selected = get_engine(self.config, self.engine_name or None)
        if selected is None:
            raise NicoModelError(
                f"Local engine {self.engine_name or '(unset)'!r} is not reachable. "
                "Start the engine (for example `ollama serve`) and retry; "
                "NICO will not fall back to a cloud provider."
            )
        key, engine = selected
        self._engine_name = key
        self._engine = engine
        self._enforce_local_engine()
        return engine

    def _enforce_local_engine(self) -> None:
        from openjarvis.nico.profile import nico_active

        nico = getattr(self.config, "nico", None)
        if not nico_active(self.config) or not bool(getattr(nico, "local_only", True)):
            return
        name = self.engine_name.lower()
        engine = _raw_engine(self._engine)
        if getattr(engine, "is_cloud", False) or name not in {
            e.lower() for e in _local_engine_names()
        }:
            raise NicoModelError(
                f"NICO is local-only, but the model engine is {name or '(unset)'!r}. "
                "Select a local engine or set nico.local_only = false explicitly."
            )

    @property
    def gateway(self) -> Any:
        if self._gateway is not None:
            return self._gateway
        from openjarvis.security.permission_gateway import get_default_gateway

        return get_default_gateway()

    # -- discovery --------------------------------------------------------

    def _inventory(self) -> Dict[str, Dict[str, Any]]:
        """Return installed model metadata keyed by id.

        Ollama exposes size and quantization through ``/api/tags``. Other
        engines only guarantee ``list_models()``; their entries carry no size,
        so the catalog/name estimate is used instead.
        """
        engine = _raw_engine(self.engine)
        names = [str(name) for name in engine.list_models()]
        inventory: Dict[str, Dict[str, Any]] = {
            name: {"size_bytes": 0, "parameter_size": "", "quantization": ""}
            for name in names
        }
        if getattr(engine, "engine_id", "") != "ollama" or not hasattr(engine, "_host"):
            return inventory
        try:
            import httpx

            response = httpx.get(f"{engine._host}/api/tags", timeout=3.0)
            response.raise_for_status()
            for item in response.json().get("models", []) or []:
                name = str(item.get("name", ""))
                if not name:
                    continue
                details = item.get("details", {}) or {}
                inventory[name] = {
                    "size_bytes": int(item.get("size", 0) or 0),
                    "parameter_size": str(details.get("parameter_size", "") or ""),
                    "quantization": str(details.get("quantization_level", "") or ""),
                }
        except Exception as exc:  # pragma: no cover - live engine metadata
            logger.debug("Could not read Ollama model details: %s", exc)
        return inventory

    def _loaded(self) -> Dict[str, Dict[str, Any]]:
        engine = _raw_engine(self.engine)
        if getattr(engine, "engine_id", "") != "ollama" or not hasattr(engine, "_host"):
            return {}
        try:
            import httpx

            response = httpx.get(f"{engine._host}/api/ps", timeout=3.0)
            response.raise_for_status()
            return {
                str(item.get("name", "")): item
                for item in response.json().get("models", []) or []
                if item.get("name")
            }
        except Exception as exc:  # pragma: no cover - live engine metadata
            logger.debug("Could not read loaded Ollama models: %s", exc)
            return {}

    def _status_from(
        self,
        model_id: str,
        *,
        inventory: Optional[Dict[str, Dict[str, Any]]] = None,
        loaded: Optional[Dict[str, Dict[str, Any]]] = None,
        active: Optional[str] = None,
    ) -> ModelStatus:
        inv = inventory if inventory is not None else self._inventory()
        loaded_models = loaded if loaded is not None else self._loaded()
        match = next((name for name in inv if _same_model(name, model_id)), "")
        entry = inv.get(match, {})
        active_model = active if active is not None else self.active_model()
        spec = _catalog_spec(model_id)

        size_gb = float(entry.get("size_bytes", 0) or 0) / _GB
        parameters = (
            float(getattr(spec, "parameter_count_b", 0) or 0)
            if spec is not None
            else 0.0
        )
        if parameters <= 0:
            parameters = _parse_parameter_count(
                model_id, str(entry.get("parameter_size", ""))
            )
        quantization = (
            str(entry.get("quantization", "") or "")
            or _parse_quantization(model_id)
            or (
                getattr(getattr(spec, "quantization", None), "value", "")
                if spec is not None
                else ""
            )
        )
        min_vram = float(getattr(spec, "min_vram_gb", 0) or 0) if spec else 0.0
        required = _estimate_required_gb(parameters, size_gb, min_vram)
        available, device = _memory_budget(self.config)
        loaded_entry = next(
            (
                value
                for name, value in loaded_models.items()
                if _same_model(name, model_id)
            ),
            None,
        )
        is_loaded = loaded_entry is not None
        loaded_vram = float((loaded_entry or {}).get("size_vram", 0) or 0) / _GB

        fits = True
        reason = ""
        if available <= 0:
            reason = (
                "memory could not be detected; the RAM/VRAM guard could not "
                "verify this model"
            )
        elif required <= 0:
            reason = "model size is unknown; the RAM/VRAM guard could not verify it"
        elif is_loaded and loaded_vram > 0:
            fits = True
            reason = f"already loaded with {loaded_vram:.1f} GB on the {device} device"
        elif required > available:
            fits = False
            reason = (
                f"needs about {required:.1f} GB but only {available:.1f} GB is "
                f"available on the {device} device"
            )
        else:
            reason = (
                f"needs about {required:.1f} GB of {available:.1f} GB available "
                f"on the {device} device"
            )

        source = (
            "installed" if match else ("catalog" if spec is not None else "estimate")
        )
        return ModelStatus(
            model_id=model_id,
            engine=self.engine_name,
            installed=bool(match),
            active=_same_model(model_id, active_model),
            loaded=is_loaded,
            parameter_count_b=parameters,
            quantization=quantization,
            size_gb=size_gb,
            required_gb=required,
            available_gb=available,
            device=device,
            fits=fits,
            fit_reason=reason,
            source=source,
        )

    def active_model(self) -> str:
        nico = getattr(self.config, "nico", None)
        intelligence = getattr(self.config, "intelligence", None)
        return (
            getattr(nico, "default_model", "")
            or getattr(intelligence, "default_model", "")
            or ""
        )

    def statuses(self) -> List[ModelStatus]:
        """Return every installed model plus the active model, with fit data."""
        inventory = self._inventory()
        loaded = self._loaded()
        active = self.active_model()
        names = list(inventory)
        if active and not any(_same_model(name, active) for name in names):
            names.append(active)
        return [
            self._status_from(name, inventory=inventory, loaded=loaded, active=active)
            for name in names
        ]

    def status(self, model_id: Optional[str] = None) -> ModelStatus:
        target = model_id or self.active_model()
        if not target:
            raise NicoModelError(
                "No model selected. Set nico.default_model or run "
                "`nico model use <model>`."
            )
        return self._status_from(target)

    # -- fit guard ---------------------------------------------------------

    def check_ready(self, model_id: str) -> ModelStatus:
        """Verify that *model_id* is installed and fits in local memory."""
        status = self.status(model_id)
        if not status.installed:
            installed = (
                ", ".join(sorted({name for name in self._inventory()})) or "none"
            )
            raise NicoModelNotInstalled(
                f"Model {model_id!r} is not installed on the "
                f"{self.engine_name or 'configured'} engine "
                f"(installed: {installed}). Run "
                f"`nico model pull {model_id}`; NICO will not substitute a "
                "different model or fall back to the cloud."
            )
        if not status.fits and _memory_guard_enabled(self.config):
            raise NicoModelMemoryError(
                f"Model {model_id!r} does not fit: {status.fit_reason}. "
                "Choose a smaller model or set nico.model_memory_guard = false "
                "after verifying the estimate is wrong."
            )
        return status

    def _ensure_disk(self, status: ModelStatus) -> None:
        from openjarvis.nico.profile import nico_active

        if not nico_active(self.config):
            return
        reserve = float(
            getattr(getattr(self.config, "nico", None), "model_disk_reserve_gb", 2.0)
            or 0.0
        )
        try:
            from openjarvis.core.paths import get_config_dir

            free_gb = shutil.disk_usage(get_config_dir()).free / _GB
        except OSError as exc:
            raise NicoModelError(
                f"Could not check free disk space before downloading: {exc}"
            ) from exc
        if status.required_gb > 0 and free_gb < status.required_gb + reserve:
            raise NicoModelError(
                f"Not enough disk space to pull {status.model_id!r}: needs about "
                f"{status.required_gb:.1f} GB plus a {reserve:.1f} GB reserve, "
                f"but only {free_gb:.1f} GB is free."
            )

    # -- gateway -----------------------------------------------------------

    def authorize(self, action: str, params: Dict[str, Any]) -> Any:
        gateway = self.gateway
        if gateway is None:
            from openjarvis.nico.profile import nico_active

            if nico_active(self.config) and bool(
                getattr(getattr(self.config, "nico", None), "gateway_enabled", True)
            ):
                raise NicoModelError(
                    "The permission gateway is not installed, so NICO cannot "
                    "authorize model actions. Restart through `nico` or fix "
                    "nico.gateway_enabled."
                )
            return None
        decision = gateway.authorize_tool_call(action, params, agent_id="nico.model")
        if not decision.allowed:
            raise NicoModelPermissionError(decision.describe(), decision)
        return decision

    # -- pull --------------------------------------------------------------

    def preflight_pull(self, model_id: str) -> ModelStatus:
        status = self.status(model_id)
        if status.installed:
            return status
        if not status.fits and _memory_guard_enabled(self.config):
            raise NicoModelMemoryError(
                f"{model_id!r} does not fit on this machine: {status.fit_reason}. "
                "Pulling it would not make it usable."
            )
        self._ensure_disk(status)
        self._ensure_admission(model_id, status)
        self.authorize(
            "model_pull",
            {
                "model": model_id,
                "engine": self.engine_name,
                "estimated_gb": status.required_gb,
            },
        )
        return status

    def _ensure_admission(self, model_id: str, status: ModelStatus) -> None:
        """Refuse a download while the user or a critical resource needs the box.

        A pull is minutes of network and disk on a 16 GB host; it is never
        allowed to start while the user is talking to NICO or while the machine
        is out of memory. Nothing is downloaded when this refuses.
        """
        from openjarvis.nico.admission import (
            P_INTERACTIVE,
            Workload,
            get_admission_controller,
        )

        decision = get_admission_controller(self.config).decide(
            Workload.MODEL_LOAD,
            priority=P_INTERACTIVE,
            memory_gb=status.required_gb,
            reason=f"pull {model_id}",
        )
        if not decision.allowed:
            raise NicoModelError(
                f"NICO will not download {model_id!r} now: "
                f"{decision.deferred_reason}. Nothing was downloaded; retry "
                "when the machine is free."
            )

    def pull(
        self,
        model_id: str,
        *,
        progress: Optional[Callable[[str, int, int], None]] = None,
    ) -> PullResult:
        status = self.preflight_pull(model_id)
        if status.installed:
            return PullResult(model_id, True, False, "already installed")
        if self.engine_name != "ollama":
            raise NicoModelError(
                f"Automatic pull is only implemented for Ollama; use the "
                f"{self.engine_name or 'configured'} engine's own download tooling."
            )
        self._pull_ollama(model_id, progress=progress)
        final = self.status(model_id)
        if not final.installed:
            raise NicoModelError(
                f"Ollama reported success but {model_id!r} is still missing from "
                "the installed model list."
            )
        return PullResult(model_id, True, True, "downloaded")

    def _pull_ollama(
        self,
        model_id: str,
        *,
        progress: Optional[Callable[[str, int, int], None]] = None,
    ) -> None:
        import httpx

        engine = _raw_engine(self.engine)
        host = str(getattr(engine, "_host", "http://localhost:11434")).rstrip("/")
        try:
            with httpx.stream(
                "POST",
                f"{host}/api/pull",
                json={"name": model_id, "stream": True},
                timeout=1800.0,
            ) as response:
                response.raise_for_status()
                for line in response.iter_lines():
                    if not line.strip():
                        continue
                    try:
                        payload = json.loads(line)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if payload.get("error"):
                        raise NicoModelError(
                            f"Ollama refused the pull: {payload['error']}"
                        )
                    if progress is not None:
                        progress(
                            str(payload.get("status", "")),
                            int(payload.get("completed", 0) or 0),
                            int(payload.get("total", 0) or 0),
                        )
        except httpx.ConnectError as exc:
            raise NicoModelError(
                f"Ollama is not reachable at {host}; start it with `ollama serve`."
            ) from exc
        except httpx.HTTPStatusError as exc:
            raise NicoModelError(
                f"Ollama returned HTTP {exc.response.status_code} for the pull."
            ) from exc

    # -- switch / unload ---------------------------------------------------

    def switch(self, model_id: str) -> ModelStatus:
        status = self.check_ready(model_id)
        self.authorize(
            "model_switch",
            {
                "model": model_id,
                "from": self.active_model(),
                "engine": self.engine_name,
            },
        )
        _persist_model_choice(model_id)
        nico = getattr(self.config, "nico", None)
        intelligence = getattr(self.config, "intelligence", None)
        if nico is not None:
            nico.default_model = model_id
        if intelligence is not None:
            intelligence.default_model = model_id
        from openjarvis.nico.model_lifecycle import get_model_lifecycle

        # Diagnostics only: recording the selection lets `nico resources`
        # explain a loaded model that is no longer the selected one.
        get_model_lifecycle(self.config).set_selected(model_id)
        return status

    def unload(self, model_id: Optional[str] = None) -> str:
        target = model_id or self.active_model()
        if not target:
            raise NicoModelError("No model selected to unload.")
        from openjarvis.nico.model_lifecycle import get_model_lifecycle

        references = get_model_lifecycle(self.config).references(target)
        if references > 0:
            # Unloading a model mid-inference would fail the request that is
            # already in flight; the lifecycle manager owns this decision.
            raise NicoModelError(
                f"{target!r} is still serving {references} request(s); "
                "NICO will not unload a model that is in use."
            )
        self.authorize("model_unload", {"model": target, "engine": self.engine_name})
        if self.engine_name != "ollama":
            raise NicoModelError(
                "Explicit unload is only implemented for Ollama; stop the "
                f"{self.engine_name or 'configured'} engine to release its model."
            )
        import httpx

        engine = _raw_engine(self.engine)
        host = str(getattr(engine, "_host", "http://localhost:11434")).rstrip("/")
        try:
            response = httpx.post(
                f"{host}/api/generate",
                json={"model": target, "keep_alive": 0},
                timeout=30.0,
            )
            response.raise_for_status()
        except Exception as exc:
            raise NicoModelError(f"Could not unload {target!r}: {exc}") from exc
        return target


def _local_engine_names() -> Iterable[str]:
    from openjarvis.nico.profile import LOCAL_ENGINES

    return LOCAL_ENGINES


def ensure_model_ready(
    engine: Any,
    model_id: str,
    *,
    config: Any = None,
) -> Optional[ModelStatus]:
    """Guard an agent run against a missing or oversized local model.

    Returns ``None`` when NICO is not active, so the foundation behaves exactly
    as before. When NICO is active this never falls back to another model or to
    cloud inference.
    """
    if config is None:
        from openjarvis.core.config import load_config

        config = load_config()
    from openjarvis.nico.profile import nico_active

    if not nico_active(config):
        return None
    if not model_id:
        raise NicoModelNotInstalled(
            "No local model is selected. Run `nico model use <model>`."
        )
    manager = NicoModelManager(config, engine=engine)
    status = manager.check_ready(model_id)
    from openjarvis.nico.model_lifecycle import get_model_lifecycle

    # The lifecycle manager needs to know which model the process is using so
    # diagnostics can compare it with what is actually resident.
    get_model_lifecycle(config).set_selected(model_id)
    return status


__all__ = [
    "ModelStatus",
    "NicoModelError",
    "NicoModelManager",
    "NicoModelMemoryError",
    "NicoModelNotInstalled",
    "NicoModelPermissionError",
    "PullResult",
    "ensure_model_ready",
]
