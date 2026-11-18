"""Tests for the NICO local model lifecycle and its agent binding."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from openjarvis.core.config import GpuInfo, HardwareInfo, JarvisConfig, load_config
from openjarvis.nico.models import (
    NicoModelManager,
    NicoModelMemoryError,
    NicoModelNotInstalled,
    NicoModelPermissionError,
)
from openjarvis.security.permission_gateway import (
    TOOL_RISK,
    PermissionGateway,
    RiskLevel,
)


class FakeEngine:
    engine_id = "ollama"
    is_cloud = False

    def __init__(self, models: list[str]) -> None:
        self.models = list(models)

    def list_models(self) -> list[str]:
        return list(self.models)

    def health(self) -> bool:
        return True

    def generate(self, messages, *, model, temperature=0.7, max_tokens=1024, **kwargs):
        return {"content": "done", "usage": {}}

    async def stream(
        self, messages, *, model, temperature=0.7, max_tokens=1024, **kwargs
    ):
        yield "done"

    def close(self) -> None:
        pass


class WrappedEngine:
    """Telemetry-style decorator that hides the inner engine's metadata."""

    engine_id = "instrumented"
    is_cloud = False

    def __init__(self, inner: FakeEngine) -> None:
        self._engine = inner

    def list_models(self) -> list[str]:
        return self._inner.list_models()

    def health(self) -> bool:
        return True


def _config(
    *,
    ram_gb: float = 32.0,
    vram_gb: float = 24.0,
    models: list[str] | None = None,
    active: str = "qwen3.5:4b",
) -> tuple[JarvisConfig, FakeEngine]:
    config = JarvisConfig()
    config.engine.default = "ollama"
    config.hardware = HardwareInfo(
        platform="test",
        cpu_brand="test cpu",
        cpu_count=4,
        ram_gb=ram_gb,
        gpu=GpuInfo(vendor="nvidia", name="test gpu", vram_gb=vram_gb, count=1)
        if vram_gb
        else None,
    )
    config.nico.enabled = True
    config.nico.default_model = active
    config.intelligence.default_model = active
    engine = FakeEngine(models if models is not None else [active])
    return config, engine


def _gateway(tmp_path, *, auto: RiskLevel = RiskLevel.LOW) -> PermissionGateway:
    return PermissionGateway(
        db_path=str(tmp_path / "approvals.db"),
        auto_approve_max_risk=auto,
        approval_ttl_seconds=60,
    )


def test_model_risk_tiers_are_ordered():
    assert TOOL_RISK["model_pull"] is RiskLevel.HIGH
    assert TOOL_RISK["model_switch"] is RiskLevel.MEDIUM
    assert TOOL_RISK["model_unload"] is RiskLevel.LOW


def test_status_reports_installed_active_and_fit(tmp_path):
    config, engine = _config(models=["qwen3.5:2b", "qwen3.5:4b"])
    manager = NicoModelManager(config, engine=engine, gateway=_gateway(tmp_path))
    statuses = manager.statuses()
    by_id = {item.model_id: item for item in statuses}
    assert by_id["qwen3.5:4b"].installed is True
    assert by_id["qwen3.5:4b"].active is True
    assert by_id["qwen3.5:4b"].fits is True
    assert by_id["qwen3.5:4b"].required_gb > 0
    assert by_id["qwen3.5:4b"].available_gb > 0
    assert "gpu" == by_id["qwen3.5:4b"].device


def test_metadata_is_read_through_a_telemetry_wrapper(tmp_path, monkeypatch):
    import httpx as httpx_module

    from openjarvis.core.config import HardwareInfo

    config, _ = _config(ram_gb=15.0, vram_gb=0.0, models=[], active="gemma4:12b")
    config.hardware = HardwareInfo(
        platform="test", cpu_brand="test cpu", cpu_count=4, ram_gb=15.0
    )
    inner = FakeEngine(["gemma4:12b"])
    inner._host = "http://fake-ollama:11434"
    wrapped = WrappedEngine(inner)

    class _Response:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    def _fake_get(url, timeout=3.0):
        if url.endswith("/api/tags"):
            return _Response(
                {
                    "models": [
                        {
                            "name": "gemma4:12b",
                            "size": 7_556_508_396,
                            "details": {
                                "parameter_size": "11.9B",
                                "quantization_level": "Q4_K_M",
                            },
                        }
                    ]
                }
            )
        return _Response({"models": []})

    monkeypatch.setattr(httpx_module, "get", _fake_get)
    manager = NicoModelManager(
        config, engine=wrapped, gateway=_gateway(tmp_path)
    )
    status = manager.status("gemma4:12b")
    assert status.size_gb == pytest.approx(7.04, rel=0.01)
    assert status.fits is False


def test_missing_model_is_refused_without_substitution(tmp_path):
    config, engine = _config(models=["qwen3.5:2b"], active="qwen3.5:2b")
    manager = NicoModelManager(config, engine=engine, gateway=_gateway(tmp_path))
    with pytest.raises(NicoModelNotInstalled) as exc:
        manager.check_ready("qwen3.5:4b")
    message = str(exc.value)
    assert "qwen3.5:4b" in message
    assert "qwen3.5:2b" in message
    assert "cloud" in message


def test_memory_guard_refuses_an_oversized_model(tmp_path):
    config, engine = _config(
        ram_gb=8.0, vram_gb=0.0, models=["qwen3.5:32b"], active="qwen3.5:32b"
    )
    manager = NicoModelManager(config, engine=engine, gateway=_gateway(tmp_path))
    status = manager.status("qwen3.5:32b")
    assert status.fits is False
    assert "only" in status.fit_reason
    with pytest.raises(NicoModelMemoryError):
        manager.check_ready("qwen3.5:32b")


def test_memory_guard_can_be_disabled_explicitly(tmp_path):
    config, engine = _config(
        ram_gb=8.0, vram_gb=0.0, models=["qwen3.5:32b"], active="qwen3.5:32b"
    )
    config.nico.model_memory_guard = False
    manager = NicoModelManager(config, engine=engine, gateway=_gateway(tmp_path))
    assert manager.check_ready("qwen3.5:32b").installed is True


def test_pull_requires_gateway_approval(tmp_path):
    config, engine = _config(models=[], active="qwen3.5:2b")
    gateway = _gateway(tmp_path)
    manager = NicoModelManager(config, engine=engine, gateway=gateway)
    try:
        with pytest.raises(NicoModelPermissionError) as exc:
            manager.preflight_pull("qwen3.5:4b")
        assert "model_pull" in str(exc.value)
        assert "permissions approve" in str(exc.value)
        assert len(gateway.pending()) == 1
    finally:
        gateway.close()


def test_approved_pull_downloads_and_verifies(tmp_path, monkeypatch):
    config, engine = _config(models=[], active="qwen3.5:2b")
    gateway = _gateway(tmp_path)
    manager = NicoModelManager(config, engine=engine, gateway=gateway)

    def _fake_pull(model_id, *, progress=None):
        engine.models.append(model_id)
        if progress:
            progress("success", 10, 10)

    monkeypatch.setattr(manager, "_pull_ollama", _fake_pull)
    try:
        with pytest.raises(NicoModelPermissionError):
            manager.pull("qwen3.5:4b")
        pending = gateway.pending()
        assert len(pending) == 1
        gateway.approve(pending[0].id)
        result = manager.pull("qwen3.5:4b")
        assert result.downloaded is True
        assert "qwen3.5:4b" in engine.models
        assert manager.check_ready("qwen3.5:4b").installed is True
    finally:
        gateway.close()


def test_switch_requires_approval_and_persists_both_defaults(
    tmp_path, monkeypatch
):
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[engine]\ndefault = "ollama"\n\n[nico]\nenabled = true\n\n'
        '[intelligence]\ndefault_model = "qwen3.5:2b"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(config_path))
    config, engine = _config(
        models=["qwen3.5:2b", "qwen3.5:4b"], active="qwen3.5:2b"
    )
    gateway = _gateway(tmp_path)
    manager = NicoModelManager(config, engine=engine, gateway=gateway)
    try:
        with pytest.raises(NicoModelPermissionError):
            manager.switch("qwen3.5:4b")
        pending = gateway.pending()
        assert len(pending) == 1
        gateway.approve(pending[0].id)
        status = manager.switch("qwen3.5:4b")
        assert status.model_id == "qwen3.5:4b"
        assert config.nico.default_model == "qwen3.5:4b"
        assert config.intelligence.default_model == "qwen3.5:4b"
        text = config_path.read_text(encoding="utf-8")
        assert 'default_model = "qwen3.5:4b"' in text
        parsed = load_config(config_path)
        assert parsed.nico.default_model == "qwen3.5:4b"
        assert parsed.intelligence.default_model == "qwen3.5:4b"
    finally:
        gateway.close()
        load_config.cache_clear()


def test_cloud_engine_is_refused_for_active_nico():
    config, engine = _config(models=["qwen3.5:4b"])
    config.engine.default = "openai"
    engine.engine_id = "openai"
    engine.is_cloud = True
    manager = NicoModelManager(config, engine=engine)
    from openjarvis.nico.models import NicoModelError

    with pytest.raises(NicoModelError, match="local-only"):
        manager.status("qwen3.5:4b")


def test_agents_refuse_a_missing_model_when_nico_is_active(monkeypatch):
    from openjarvis.agents.native_react import NativeReActAgent
    from openjarvis.agents.orchestrator import OrchestratorAgent

    config, engine = _config(models=["qwen3.5:2b"], active="qwen3.5:2b")
    monkeypatch.setattr(
        "openjarvis.agents._stubs.load_config", lambda: config
    )
    with pytest.raises(NicoModelNotInstalled):
        OrchestratorAgent(engine, "qwen3.5:4b").run("hello")
    with pytest.raises(NicoModelNotInstalled):
        NativeReActAgent(engine, "qwen3.5:4b").run("hello")


def test_agents_run_when_the_local_model_is_ready(monkeypatch):
    from openjarvis.agents.native_react import NativeReActAgent
    from openjarvis.agents.orchestrator import OrchestratorAgent

    config, engine = _config(models=["qwen3.5:4b"], active="qwen3.5:4b")
    monkeypatch.setattr(
        "openjarvis.agents._stubs.load_config", lambda: config
    )
    assert OrchestratorAgent(engine, "qwen3.5:4b").run("hello").content == "done"
    assert NativeReActAgent(engine, "qwen3.5:4b").run("hello").content == "done"


def test_model_status_cli_emits_json(tmp_path, monkeypatch):
    import importlib

    model_module = importlib.import_module("openjarvis.cli.model")
    config, engine = _config(models=["qwen3.5:4b"], active="qwen3.5:4b")
    manager = NicoModelManager(config, engine=engine, gateway=_gateway(tmp_path))
    monkeypatch.setattr(model_module, "load_config", lambda: config)
    monkeypatch.setattr(model_module, "_nico_manager", lambda *a, **k: manager)
    try:
        result = CliRunner().invoke(model_module.model, ["status", "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload[0]["model"] == "qwen3.5:4b"
        assert payload[0]["installed"] is True
        assert payload[0]["fits"] is True
    finally:
        manager.gateway.close()
