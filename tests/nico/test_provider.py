"""Tests for provider diagnostics and safe configuration repair."""

from __future__ import annotations

from pathlib import Path

import pytest

from openjarvis.core.config import JarvisConfig
from openjarvis.nico import provider


def _config(engine: str = "ollama", model: str = "qwen2.5:3b") -> JarvisConfig:
    config = JarvisConfig()
    config.nico.enabled = True
    config.engine.default = engine
    config.nico.default_model = model
    return config


def test_healthy_ollama_report(monkeypatch):
    monkeypatch.setattr(
        provider,
        "probe_ollama",
        lambda host, timeout=3.0: {
            "reachable": True,
            "models": ["qwen2.5:3b", "gemma3:12b"],
            "error": "",
        },
    )
    report = provider.report(_config())
    assert report["healthy"] is True
    assert report["model_installed"] is True
    assert report["engine_kind"] == "local"


def test_unreachable_engine_is_reported_with_a_suggestion(monkeypatch):
    monkeypatch.setattr(
        provider,
        "probe_ollama",
        lambda host, timeout=3.0: {
            "reachable": False,
            "models": [],
            "error": "ConnectError",
        },
    )
    report = provider.report(_config())
    assert report["healthy"] is False
    assert any("not reachable" in issue for issue in report["issues"])
    assert any("ollama serve" in hint for hint in report["suggestions"])


def test_missing_model_is_reported(monkeypatch):
    monkeypatch.setattr(
        provider,
        "probe_ollama",
        lambda host, timeout=3.0: {
            "reachable": True,
            "models": ["gemma3:12b"],
            "error": "",
        },
    )
    report = provider.report(_config(model="qwen3.5:4b"))
    assert report["healthy"] is False
    assert any("not installed" in issue for issue in report["issues"])


def test_cloud_engine_violates_local_only():
    report = provider.report(_config(engine="openai"))
    assert report["engine_kind"] == "cloud"
    assert any("local_only" in issue for issue in report["issues"])


def test_repair_dry_run_writes_nothing(tmp_path):
    target = tmp_path / "config.toml"
    target.write_text("[nico]\nenabled = true\n", encoding="utf-8")
    result = provider.repair(model="qwen2.5:3b", path=target)
    assert result["applied"] is False
    assert target.read_text(encoding="utf-8") == "[nico]\nenabled = true\n"


def test_repair_apply_writes_config_and_keeps_a_backup(tmp_path):
    target = tmp_path / "config.toml"
    target.write_text(
        "[server]\nport = 9999\n\n[nico]\nenabled = true\n",
        encoding="utf-8",
    )
    result = provider.repair(model="qwen2.5:3b", path=target, apply=True)
    assert result["applied"] is True
    assert Path(result["backup"]).exists()

    text = target.read_text(encoding="utf-8")
    assert "[server]" in text and "9999" in text
    assert 'default = "ollama"' in text
    assert 'default_model = "qwen2.5:3b"' in text
    assert "local_only = true" in text


def test_repair_rejects_an_invalid_host(tmp_path):
    with pytest.raises(provider.NicoProviderError, match="http"):
        provider.repair(path=tmp_path / "config.toml", host="localhost:11434")
