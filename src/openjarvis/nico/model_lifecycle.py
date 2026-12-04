"""NICO's single central local-model lifecycle manager.

There is exactly **one** of these per process. Individual clients, agents and
the CLI do not keep their own idea of what is loaded: they ask this manager for
a lease. That is what makes the following guarantees possible on a 16 GB
machine with no dedicated VRAM:

* a model is loaded at most once, even when two callers ask at the same moment
  (a per-model load lock serialises them and the second caller joins the load);
* a model is never unloaded while an inference still references it
  (reference counting);
* an idle model is evicted after ``model_idle_seconds`` so a browser session or
  the next day's work is not competing with a model nobody is using;
* a load that would exceed the memory budget is rejected with the estimate, and
  a load that only has to wait is deferred with the reason;
* remote API models never consume a local residency slot and never take part in
  local memory accounting;
* residency is capped (``model_residency_limit``, one by default) so two large
  models cannot be paged against each other.

The manager is *not* a second model registry. It reads the existing engine
(:class:`openjarvis.nico.models.NicoModelManager`) for inventory, fit checks and
the engine's own loaded-model view, and it preserves ``nico model use``
(``NicoModelManager.switch``) exactly as before.

Deliberate choices:

* Eviction is a memory operation, not a model *selection* change, so it does
  not ask the permission gateway: no tool runs, no data is written, and the
  configured model stays selected.
* An integrated GPU (Iris Xe) has no VRAM of its own, so nothing here invents
  one; the budget comes from :meth:`NicoModelManager._memory_budget` (system RAM
  for a CPU device).
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, Iterator, List, Optional

from openjarvis.nico.admission import (
    P_CONVERSATION,
    AdmissionController,
    AdmissionDecision,
    Workload,
    get_admission_controller,
    normalise_priority,
)

logger = logging.getLogger("openjarvis.nico.model_lifecycle")

DEFAULT_RESIDENCY_LIMIT = 1
DEFAULT_IDLE_SECONDS = 300.0
DEFAULT_KEEP_ALIVE_SECONDS = 300
LOAD_TIMEOUT_SECONDS = 600.0


class ModelLifecycleError(RuntimeError):
    """Base error for lifecycle operations."""


class ModelLoadDeferred(ModelLifecycleError):
    """The load is safe but the machine is busy right now."""

    def __init__(
        self, message: str, decision: Optional[AdmissionDecision] = None
    ) -> None:
        super().__init__(message)
        self.decision = decision


class ModelLoadFailed(ModelLifecycleError):
    """The engine refused or failed to load the model."""


@dataclass(slots=True)
class Residency:
    """Bookkeeping for one local model this process has loaded."""

    model_id: str
    engine: str = ""
    loaded: bool = False
    loading: bool = False
    references: int = 0
    estimated_gb: float = 0.0
    available_gb: float = 0.0
    device: str = "unknown"
    load_mode: str = ""
    loaded_at: float = 0.0
    last_used: float = 0.0
    failures: int = 0
    last_error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model": self.model_id,
            "engine": self.engine,
            "loaded": self.loaded,
            "loading": self.loading,
            "references": self.references,
            "estimated_gb": round(self.estimated_gb, 2),
            "available_gb": round(self.available_gb, 2),
            "device": self.device,
            "load_mode": self.load_mode,
            "loaded_at": self.loaded_at,
            "last_used": self.last_used,
            "failures": self.failures,
            "last_error": self.last_error,
        }


@dataclass(slots=True)
class ModelLease:
    """A held reference to a model; releasing it is what allows eviction."""

    model_id: str
    local: bool = True
    remote: bool = False
    residency: Optional[Residency] = None
    purpose: str = ""
    _manager: Optional["ModelLifecycleManager"] = field(default=None, repr=False)
    _released: bool = False

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        if self._manager is not None and self.residency is not None:
            self._manager.release(self.residency.model_id)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model": self.model_id,
            "local": self.local,
            "remote": self.remote,
            "purpose": self.purpose,
            "released": self._released,
        }

    def __enter__(self) -> "ModelLease":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.release()


class ModelLifecycleManager:
    """Track, load, reference-count and evict local models."""

    def __init__(
        self,
        config: Any = None,
        *,
        manager: Any = None,
        admission: Optional[AdmissionController] = None,
        clock: Callable[[], float] = time.monotonic,
        loader: Optional[Callable[[str], Any]] = None,
        unloader: Optional[Callable[[str], Any]] = None,
        residency_limit: Optional[int] = None,
        idle_seconds: Optional[float] = None,
        keep_alive_seconds: Optional[int] = None,
        eviction_enabled: Optional[bool] = None,
        failure_history: int = 20,
    ) -> None:
        self.config = config
        self._manager = manager
        self._admission = admission
        self._clock = clock
        self._loader = loader
        self._unloader = unloader
        nico = getattr(config, "nico", None)

        def number(name: str, default: float) -> float:
            try:
                return float(getattr(nico, name, default))
            except (TypeError, ValueError):
                return default

        self.residency_limit = max(
            1,
            int(
                residency_limit
                if residency_limit is not None
                else number("model_residency_limit", DEFAULT_RESIDENCY_LIMIT)
            ),
        )
        self.idle_seconds = max(
            0.0,
            float(
                idle_seconds
                if idle_seconds is not None
                else number("model_idle_seconds", DEFAULT_IDLE_SECONDS)
            ),
        )
        self.keep_alive_seconds = max(
            0,
            int(
                keep_alive_seconds
                if keep_alive_seconds is not None
                else number("model_keep_alive_seconds", DEFAULT_KEEP_ALIVE_SECONDS)
            ),
        )
        self.eviction_enabled = (
            bool(getattr(nico, "model_idle_eviction_enabled", True))
            if eviction_enabled is None
            else bool(eviction_enabled)
        )

        self._lock = threading.RLock()
        self._resident: Dict[str, Residency] = {}
        self._load_locks: Dict[str, threading.Lock] = {}
        self._remote_uses = 0
        self._remote_models: set[str] = set()
        self._evictions: Deque[Dict[str, Any]] = deque(maxlen=20)
        self._failures: Deque[Dict[str, Any]] = deque(maxlen=max(1, failure_history))
        self._selected: str = ""

    # -- collaborators -----------------------------------------------------

    @property
    def manager(self) -> Any:
        if self._manager is None:
            from openjarvis.nico.models import NicoModelManager

            self._manager = NicoModelManager(self.config)
        return self._manager

    @property
    def admission(self) -> AdmissionController:
        if self._admission is None:
            self._admission = get_admission_controller(self.config)
        return self._admission

    @property
    def engine_name(self) -> str:
        try:
            return str(getattr(self.manager, "engine_name", "") or "")
        except Exception:  # noqa: BLE001 - an unreachable engine is not a crash
            return ""

    def is_local(self, model_id: str = "") -> bool:
        """True when *model_id* would occupy a local residency slot.

        An unrecognised or cloud engine is treated as remote, so residency
        limits and memory checks are never charged for a provider that runs
        somewhere else.
        """
        name = self.engine_name.lower()
        if not name:
            return False
        try:
            from openjarvis.nico.profile import LOCAL_ENGINES

            local = {str(item).lower() for item in LOCAL_ENGINES}
        except Exception:  # pragma: no cover - profile is a static list
            local = {"ollama", "llamacpp", "mlx", "vllm", "lmstudio", "gemma_cpp"}
        return name in local

    # -- bookkeeping -------------------------------------------------------

    def references(self, model_id: str) -> int:
        with self._lock:
            entry = self._resident.get(str(model_id))
            return entry.references if entry is not None else 0

    def is_loaded(self, model_id: str) -> bool:
        with self._lock:
            entry = self._resident.get(str(model_id))
            return bool(entry and entry.loaded)

    def resident_models(self) -> List[str]:
        """Return models this process holds loaded, from its own bookkeeping."""
        with self._lock:
            return sorted(
                entry.model_id for entry in self._resident.values() if entry.loaded
            )

    def engine_loaded_models(self) -> List[str]:
        """Return what the engine itself reports as loaded (authoritative)."""
        loaded = getattr(self.manager, "_loaded", None)
        if not callable(loaded):  # pragma: no cover - engine without the view
            return []
        try:
            return sorted(str(name) for name in (loaded() or {}))
        except Exception:  # noqa: BLE001 - engine metadata is best effort
            logger.debug("Could not read the engine's loaded models", exc_info=True)
            return []

    def set_selected(self, model_id: str) -> None:
        """Record the configured model, for diagnostics only."""
        with self._lock:
            self._selected = str(model_id or "")

    # -- status ------------------------------------------------------------

    def _status(self, model_id: str) -> Any:
        try:
            return self.manager.status(model_id)
        except ModelLifecycleError:
            raise
        except Exception as exc:  # noqa: BLE001 - surface a clear error
            raise ModelLifecycleError(
                f"Could not inspect local model {model_id!r}: {exc}"
            ) from exc

    def estimate(self, model_id: str) -> Dict[str, Any]:
        """Return the memory estimate for *model_id* without loading it."""
        status = self._status(model_id)
        return {
            "model": model_id,
            "required_gb": float(getattr(status, "required_gb", 0.0) or 0.0),
            "available_gb": float(getattr(status, "available_gb", 0.0) or 0.0),
            "fits": bool(getattr(status, "fits", True)),
            "device": str(getattr(status, "device", "unknown")),
            "reason": str(getattr(status, "fit_reason", "")),
            "installed": bool(getattr(status, "installed", False)),
        }

    # -- load / release ----------------------------------------------------

    def _model_lock(self, model_id: str) -> threading.Lock:
        with self._lock:
            lock = self._load_locks.get(model_id)
            if lock is None:
                lock = threading.Lock()
                self._load_locks[model_id] = lock
            return lock

    @contextmanager
    def lease(
        self,
        model_id: str,
        *,
        purpose: str = "inference",
        priority: int = P_CONVERSATION,
        wait_for_load: bool = True,
    ) -> Iterator[ModelLease]:
        """Reference *model_id* for the duration of the block.

        The load happens at most once even under concurrent callers: the first
        caller takes the per-model load lock and loads, and any other caller
        waits on that lock and then simply increments the reference count.
        """
        model = str(model_id or "").strip()
        if not model:
            raise ModelLifecycleError("A model id is required.")
        if not self.is_local(model):
            with self._lock:
                self._remote_uses += 1
                self._remote_models.add(model)
            lease = ModelLease(
                model,
                local=False,
                remote=True,
                purpose=purpose,
                _manager=self,
            )
            try:
                yield lease
            finally:
                with self._lock:
                    self._remote_uses = max(0, self._remote_uses - 1)
            return

        load_lock = self._model_lock(model)
        if wait_for_load:
            load_lock.acquire()
        elif not load_lock.acquire(blocking=False):
            raise ModelLoadDeferred(
                f"{model!r} is already loading; another request owns the load slot"
            )
        try:
            with self._lock:
                entry = self._resident.get(model)
                if entry is None:
                    entry = Residency(model_id=model, engine=self.engine_name)
                    self._resident[model] = entry
                already_loaded = entry.loaded
                if already_loaded:
                    entry.references += 1
                    entry.last_used = self._clock()
            if not already_loaded:
                # Inspecting the model costs engine calls (/api/tags, /api/ps),
                # so it happens only when a load is actually needed. A lease of
                # an already-resident model is a lock and a counter.
                status = self._status(model)
                self._prepare_load(entry, status, normalise_priority(priority), purpose)
                self._load(entry)
        finally:
            load_lock.release()

        with self._lock:
            entry.references = max(1, entry.references)
            entry.last_used = self._clock()
        lease = ModelLease(model, purpose=purpose, residency=entry, _manager=self)
        try:
            yield lease
        finally:
            lease.release()

    @contextmanager
    def reference(
        self, model_id: str = "", *, purpose: str = "inference"
    ) -> Iterator[ModelLease]:
        """Count an in-flight request against an already-resident model.

        This is the cheap half of :meth:`lease`: it never loads, never defers
        and makes no engine call, so it is safe on a hot chat path. Its only
        job is the eviction guarantee, *do not unload what is serving a
        request*. When nothing is resident it yields a lease that releases
        nothing, which lets callers use one shape everywhere.
        """
        model = str(model_id or "").strip() or self._selected
        if not model:
            yield ModelLease(model, local=False, purpose=purpose, _manager=self)
            return
        if not self.is_local(model):
            with self._lock:
                self._remote_uses += 1
                self._remote_models.add(model)
            lease = ModelLease(
                model, local=False, remote=True, purpose=purpose, _manager=self
            )
            try:
                yield lease
            finally:
                with self._lock:
                    self._remote_uses = max(0, self._remote_uses - 1)
            return
        with self._lock:
            entry = self._resident.get(model)
            if entry is None or not entry.loaded:
                yield ModelLease(model, purpose=purpose, _manager=self)
                return
            entry.references += 1
            entry.last_used = self._clock()
        lease = ModelLease(model, purpose=purpose, residency=entry, _manager=self)
        try:
            yield lease
        finally:
            lease.release()

    def release(self, model_id: str) -> None:
        """Drop one reference; the model becomes evictable at zero."""
        with self._lock:
            entry = self._resident.get(str(model_id))
            if entry is None:
                return
            entry.references = max(0, entry.references - 1)
            entry.last_used = self._clock()

    def _prepare_load(
        self,
        entry: Residency,
        status: Any,
        priority: int,
        purpose: str,
    ) -> None:
        required = float(getattr(status, "required_gb", 0.0) or 0.0)
        available = float(getattr(status, "available_gb", 0.0) or 0.0)
        entry.estimated_gb = required
        entry.available_gb = available
        entry.device = str(getattr(status, "device", "unknown"))

        if not bool(getattr(status, "installed", True)):
            raise ModelLoadFailed(
                f"Model {entry.model_id!r} is not installed; NICO will not "
                "substitute another model. Run `nico model pull` first."
            )
        # A model bigger than the whole budget will never fit: rejecting is
        # honest. Waiting for pressure to clear is only for a load that fits.
        if not bool(getattr(status, "fits", True)) or (
            available > 0 and required > available
        ):
            reason = str(getattr(status, "fit_reason", "") or "")
            raise ModelLoadFailed(
                f"Model {entry.model_id!r} does not fit in the available memory"
                + (f": {reason}" if reason else "")
                + f" (needs about {required:.1f} GB, budget {available:.1f} GB)."
            )

        with self._lock:
            resident = [
                item
                for item in self._resident.values()
                if (item.loaded or item.loading) and item.model_id != entry.model_id
            ]
        if len(resident) >= self.residency_limit and self.eviction_enabled:
            self.evict_idle()
            with self._lock:
                resident = [
                    item
                    for item in self._resident.values()
                    if (item.loaded or item.loading) and item.model_id != entry.model_id
                ]
        if len(resident) >= self.residency_limit:
            busy = ", ".join(
                f"{item.model_id} ({item.references} reference(s))" for item in resident
            )
            raise ModelLoadDeferred(
                f"{self.residency_limit} model(s) are already resident ({busy}); "
                f"{entry.model_id!r} would exceed the residency limit"
            )

        decision = self.admission.decide(
            Workload.MODEL_LOAD,
            priority=priority,
            memory_gb=required,
            reason=f"load {entry.model_id} for {purpose}",
        )
        if not decision.allowed:
            raise ModelLoadDeferred(
                decision.deferred_reason
                or f"{entry.model_id!r} cannot be loaded right now",
                decision,
            )

    def _load(self, entry: Residency) -> None:
        with self._lock:
            entry.loading = True
        started = self._clock()
        try:
            mode = self._load_model(entry.model_id)
        except Exception as exc:  # noqa: BLE001 - recorded, then reported
            message = str(exc) or type(exc).__name__
            with self._lock:
                entry.loading = False
                entry.loaded = False
                entry.references = 0
                entry.failures += 1
                entry.last_error = message
                self._failures.append(
                    {
                        "at": self._clock(),
                        "model": entry.model_id,
                        "failure": message,
                    }
                )
            self.admission.note_failure(Workload.MODEL_LOAD, message)
            raise ModelLoadFailed(
                f"Could not load {entry.model_id!r}: {message}"
            ) from exc
        with self._lock:
            entry.loading = False
            entry.loaded = True
            entry.load_mode = mode
            entry.loaded_at = self._clock()
            entry.last_used = entry.loaded_at
            entry.last_error = ""
        logger.info(
            "Loaded local model %s via %s in %.1fs",
            entry.model_id,
            mode,
            self._clock() - started,
        )

    def _load_model(self, model_id: str) -> str:
        """Load one model; return how it was loaded (for diagnostics)."""
        if self._loader is not None:
            self._loader(model_id)
            return "injected"
        host = self._ollama_host()
        if host is None:
            # Engines without a load API (llama.cpp, MLX, vLLM serve) load on
            # the first request. Bookkeeping still applies; claiming otherwise
            # would be a lie, so the mode says so.
            return "lazy"
        import httpx

        try:
            response = httpx.post(
                f"{host}/api/generate",
                json={
                    "model": model_id,
                    "prompt": "",
                    "keep_alive": f"{self.keep_alive_seconds}s",
                },
                timeout=LOAD_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
        except Exception as exc:  # noqa: BLE001 - reported by the caller
            raise ModelLoadFailed(f"the engine did not load the model: {exc}") from exc
        return "keepalive"

    def _ollama_host(self) -> Optional[str]:
        name = self.engine_name.lower()
        if name != "ollama":
            return None
        from openjarvis.nico.models import _raw_engine

        try:
            raw = _raw_engine(self.manager.engine)
        except Exception:  # noqa: BLE001 - unreachable engine
            return None
        host = str(getattr(raw, "_host", "") or "").rstrip("/")
        return host or None

    # -- eviction ----------------------------------------------------------

    def evict_idle(self, now: Optional[float] = None) -> List[str]:
        """Unload idle, unreferenced models. Never touches a serving model."""
        if not self.eviction_enabled:
            return []
        moment = self._clock() if now is None else float(now)
        with self._lock:
            candidates = [
                entry
                for entry in self._resident.values()
                if entry.loaded
                and not entry.loading
                and entry.references == 0
                and (moment - entry.last_used) >= self.idle_seconds
            ]
        evicted: List[str] = []
        for entry in sorted(candidates, key=lambda item: item.last_used):
            try:
                released = self._unload_model(entry.model_id)
            except Exception as exc:  # noqa: BLE001 - retried on the next sweep
                message = str(exc) or type(exc).__name__
                with self._lock:
                    entry.last_error = message
                    self._failures.append(
                        {
                            "at": self._clock(),
                            "model": entry.model_id,
                            "failure": f"eviction failed: {message}",
                        }
                    )
                logger.warning(
                    "Could not evict idle model %s: %s", entry.model_id, message
                )
                continue
            if not released:
                continue
            with self._lock:
                entry.loaded = False
                entry.references = 0
                entry.load_mode = ""
                self._evictions.append(
                    {
                        "at": self._clock(),
                        "model": entry.model_id,
                        "idle_seconds": self.idle_seconds,
                    }
                )
            evicted.append(entry.model_id)
            logger.info(
                "Evicted idle local model %s (idle limit %ss)",
                entry.model_id,
                self.idle_seconds,
            )
        return evicted

    def unload(self, model_id: str) -> bool:
        """Unload one model, refusing while it still serves a request."""
        model = str(model_id or "").strip()
        with self._lock:
            entry = self._resident.get(model)
            references = entry.references if entry is not None else 0
        if references > 0:
            raise ModelLifecycleError(
                f"{model!r} is still serving {references} request(s); "
                "NICO will not unload a model that is in use."
            )
        if not self._unload_model(model):
            with self._lock:
                if entry is not None:
                    entry.loaded = False
            return False
        with self._lock:
            if entry is not None:
                entry.loaded = False
                entry.load_mode = ""
        return True

    def _unload_model(self, model_id: str) -> bool:
        if self._unloader is not None:
            self._unloader(model_id)
            return True
        host = self._ollama_host()
        if host is None:
            # No unload API on this engine: the process is the residency. The
            # bookkeeping is dropped by the caller and reported honestly.
            return False
        import httpx

        response = httpx.post(
            f"{host}/api/generate",
            json={"model": model_id, "keep_alive": 0},
            timeout=30.0,
        )
        response.raise_for_status()
        return True

    # -- diagnostics -------------------------------------------------------

    def diagnostics(self) -> Dict[str, Any]:
        """Return a JSON-ready lifecycle report (never credentials or text)."""
        with self._lock:
            resident = [entry.to_dict() for entry in self._resident.values()]
            references = sum(entry.references for entry in self._resident.values())
            estimated = round(
                sum(
                    entry.estimated_gb
                    for entry in self._resident.values()
                    if entry.loaded
                ),
                2,
            )
            remote_uses = self._remote_uses
            remote_models = sorted(self._remote_models)
            evictions = list(self._evictions)
            failures = list(self._failures)
            selected = self._selected
        engine_loaded = self.engine_loaded_models()
        return {
            "engine": self.engine_name,
            "local": self.is_local(),
            "selected": selected,
            "residency_limit": self.residency_limit,
            "idle_seconds": self.idle_seconds,
            "keep_alive_seconds": self.keep_alive_seconds,
            "eviction_enabled": self.eviction_enabled,
            "resident": resident,
            "resident_count": len([item for item in resident if item["loaded"]]),
            "engine_loaded": engine_loaded,
            "references": references,
            "estimated_gb": estimated,
            "remote_uses": remote_uses,
            "remote_models": remote_models,
            "evictions": evictions,
            "failures": failures,
            "drift": sorted(
                set(entry["model"] for entry in resident if entry["loaded"])
                ^ set(engine_loaded)
            ),
        }

    def reset(self) -> None:
        """Forget all bookkeeping (tests, configuration change)."""
        with self._lock:
            self._resident.clear()
            self._load_locks.clear()
            self._remote_uses = 0
            self._remote_models.clear()
            self._evictions.clear()
            self._failures.clear()
            self._selected = ""


# ---------------------------------------------------------------------------
# Process-wide manager
# ---------------------------------------------------------------------------

_MANAGER: Optional[ModelLifecycleManager] = None
_MANAGER_LOCK = threading.Lock()


def get_model_lifecycle(config: Any = None) -> ModelLifecycleManager:
    """Return the one lifecycle manager for this process."""
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = ModelLifecycleManager(config)
        elif config is not None and _MANAGER.config is None:
            _MANAGER = ModelLifecycleManager(config)
        return _MANAGER


def reset_model_lifecycle() -> None:
    """Drop the process-wide manager (tests, shutdown)."""
    global _MANAGER
    with _MANAGER_LOCK:
        _MANAGER = None


__all__ = [
    "DEFAULT_IDLE_SECONDS",
    "DEFAULT_KEEP_ALIVE_SECONDS",
    "DEFAULT_RESIDENCY_LIMIT",
    "ModelLease",
    "ModelLifecycleError",
    "ModelLifecycleManager",
    "ModelLoadDeferred",
    "ModelLoadFailed",
    "Residency",
    "get_model_lifecycle",
    "reset_model_lifecycle",
]
