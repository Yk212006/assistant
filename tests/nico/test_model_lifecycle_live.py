"""Live model-lifecycle checks against a real Ollama runtime.

The lifecycle manager is covered with injected loaders in
``test_model_lifecycle.py``. That proves the bookkeeping, not that NICO's
central model manager actually loads, references and evicts a model through a
real engine. These tests do the latter and are marked ``live`` because they
need a running Ollama with one small model installed; the default CI lane
excludes them (``-m "not live and not cloud and not hub"``) and
``.github/workflows/linux-server.yml`` runs them in its own job.

They skip -- rather than fail -- when the engine or the model is missing, so a
developer without Ollama is not blocked. A skip is not evidence: the workflow
prints which model it used, and §32 records the run.

The model defaults to a 0.5B checkpoint so a CI runner downloads a few hundred
megabytes rather than several gigabytes:

    ollama pull qwen2.5:0.5b
    OLLAMA_LIVE_MODEL=qwen2.5:0.5b pytest tests/nico/test_model_lifecycle_live.py
"""

from __future__ import annotations

import os
import shutil
import threading
import time

import pytest

from openjarvis.core.config import JarvisConfig
from openjarvis.nico.model_lifecycle import (
    ModelLifecycleError,
    ModelLifecycleManager,
    reset_model_lifecycle,
)

pytestmark = pytest.mark.live

#: Small, CPU-friendly and public. Overridable for a host with another model.
MODEL = os.environ.get("OLLAMA_LIVE_MODEL", "qwen2.5:0.5b")
#: The engine is given a bounded time to accept a load; a cold CPU load of a
#: 0.5B model is a few seconds, so this is generous without hiding a hang.
LOAD_TIMEOUT_SECONDS = 180.0


def _ollama() -> str:
    binary = shutil.which("ollama")
    if not binary:
        pytest.skip("ollama is not installed on this host")
    return binary


def _ensure_local_engine_registered() -> None:
    """Re-register the Ollama engine after the suite's per-test registry reset.

    ``tests/conftest.py`` clears every registry before each test, which is the
    right isolation for tests that inject fakes. Engine registration, though,
    happens once in ``openjarvis.engine``'s import-time decorators, so after
    the first test in a session the registry is empty for good: the second
    live test then finds no engine and NICO reports "Local engine 'ollama' is
    not reachable" while the daemon is answering on the same host.
    """
    from openjarvis.core.registry import EngineRegistry

    # Importing the package registers every built-in engine; on the first call
    # that alone is enough, and on later calls the import is cached, so the
    # explicit registration below is what restores what the reset removed.
    from openjarvis.engine.ollama import OllamaEngine

    if not EngineRegistry.contains("ollama"):
        EngineRegistry.register("ollama")(OllamaEngine)


def _config() -> JarvisConfig:
    config = JarvisConfig()
    config.engine.default = "ollama"
    config.nico.quiet_hours_enabled = False
    config.nico.model_residency_limit = 1
    config.nico.model_idle_seconds = 0
    config.nico.model_keep_alive_seconds = 300
    return config


@pytest.fixture
def lifecycle():
    """A lifecycle manager over the real Ollama client, reset afterwards."""
    _ollama()
    _ensure_local_engine_registered()
    from openjarvis.nico.models import NicoModelManager

    manager = NicoModelManager(_config())
    if "ollama" not in str(getattr(manager, "engine_name", "")).lower():
        pytest.skip(f"the configured engine is {manager.engine_name!r}, not ollama")
    try:
        status = manager.status(MODEL)
    except Exception as exc:  # noqa: BLE001 - an unreachable engine is a skip
        pytest.skip(f"the Ollama engine is not reachable: {exc}")
    if not getattr(status, "installed", False):
        pytest.skip(f"{MODEL} is not installed; run: ollama pull {MODEL}")

    instance = ModelLifecycleManager(
        _config(),
        manager=manager,
        idle_seconds=0,
        keep_alive_seconds=300,
        residency_limit=1,
    )
    try:
        yield instance
    finally:
        instance.reset()
        reset_model_lifecycle()


def test_a_real_model_loads_is_tracked_and_unloads(lifecycle):
    """Load through Ollama, see it in both views, then release it."""
    assert lifecycle.is_local(MODEL) is True, (
        "a local engine must not be treated as remote"
    )
    started = time.monotonic()
    with lifecycle.lease(MODEL, purpose="linux verification") as lease:
        assert lease.local is True
        assert lifecycle.is_loaded(MODEL) is True
        assert lifecycle.references(MODEL) == 1

        # The engine's own view is the authoritative cross-check: Ollama keeps
        # the model resident after the keepalive load, so /api/ps must list it.
        engine_models = lifecycle.engine_loaded_models()
        assert any(MODEL in name for name in engine_models), (
            f"Ollama does not report {MODEL} as loaded: {engine_models}"
        )
        diagnostics = lifecycle.diagnostics()
        assert diagnostics["resident_count"] == 1, diagnostics
        assert diagnostics["references"] == 1, diagnostics
        assert diagnostics["engine"] == "ollama"
    assert time.monotonic() - started < LOAD_TIMEOUT_SECONDS

    # Releasing the lease makes the model evictable but does not unload it:
    # eviction is the idle sweep's decision, not the caller's.
    assert lifecycle.references(MODEL) == 0
    assert lifecycle.is_loaded(MODEL) is True


def test_concurrent_callers_load_the_model_once(lifecycle):
    """Two threads leasing the same model must not issue two loads."""
    loads = []
    original = lifecycle._load_model  # noqa: SLF001 - counting the real loads

    def counting(model_id: str) -> str:
        loads.append(model_id)
        return original(model_id)

    lifecycle._load_model = counting  # noqa: SLF001 - the seam being measured
    reached = threading.Barrier(2)
    errors = []

    def worker() -> None:
        try:
            reached.wait(timeout=LOAD_TIMEOUT_SECONDS)
            with lifecycle.lease(MODEL):
                assert lifecycle.references(MODEL) >= 1
        except Exception as exc:  # noqa: BLE001 - reported by the main thread
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=LOAD_TIMEOUT_SECONDS)

    assert not errors, errors
    assert not any(thread.is_alive() for thread in threads), "a lease thread hung"
    assert loads == [MODEL], f"the model was loaded {len(loads)} times: {loads}"
    assert lifecycle.references(MODEL) == 0


def test_an_idle_model_is_evicted_but_never_while_serving(lifecycle):
    """The eviction guarantee, against the real engine."""
    with lifecycle.lease(MODEL):
        pass

    with lifecycle.reference(MODEL):
        assert lifecycle.references(MODEL) == 1
        # idle_seconds is 0, so only the reference stops the eviction.
        assert lifecycle.evict_idle(now=time.monotonic() + 10_000) == []
        assert lifecycle.is_loaded(MODEL) is True

    evicted = lifecycle.evict_idle(now=time.monotonic() + 10_000)
    assert evicted == [MODEL], evicted
    assert lifecycle.is_loaded(MODEL) is False
    assert lifecycle.diagnostics()["evictions"], "the eviction was not recorded"

    # Ollama's own view must agree that the model is gone, otherwise NICO's
    # bookkeeping would be reporting a residency the engine does not have.
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if not any(MODEL in name for name in lifecycle.engine_loaded_models()):
            break
        time.sleep(0.25)
    assert not any(MODEL in name for name in lifecycle.engine_loaded_models()), (
        "the engine still holds the model after the unload"
    )


def test_an_unload_is_refused_while_a_request_is_in_flight(lifecycle):
    """A model serving a request cannot be unloaded through the manager."""
    with lifecycle.lease(MODEL):
        pass
    with lifecycle.reference(MODEL):
        with pytest.raises(ModelLifecycleError, match="still serving"):
            lifecycle.unload(MODEL)
    assert lifecycle.is_loaded(MODEL) is True


def test_the_engine_reports_the_configured_model_as_installed(lifecycle):
    """Discovery and memory estimation read the real engine, not a constant."""
    estimate = lifecycle.estimate(MODEL)
    assert estimate["installed"] is True, estimate
    assert estimate["device"] in {"cpu", "gpu", "unknown", "mps"} or estimate["device"]
    assert estimate["required_gb"] >= 0.0
    # Iris Xe / CPU-only hosts must report available *system* memory, never a
    # fabricated VRAM figure; a positive number here is measured, not assumed.
    assert estimate["available_gb"] >= 0.0
    assert lifecycle.is_loaded(MODEL) is False, "estimating must not load the model"
