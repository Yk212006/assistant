"""NICO configuration integration tests (same config.toml as OpenJarvis)."""

from __future__ import annotations

import pytest

from openjarvis.core.config import JarvisConfig, load_config
from openjarvis.nico.profile import NicoConfigurationError
from openjarvis.security.permission_gateway import (
    get_default_gateway,
    reset_default_gateway,
)


def _write_config(tmp_path, body: str):
    path = tmp_path / "config.toml"
    path.write_text(body, encoding="utf-8")
    load_config.cache_clear()
    return path


def test_nico_section_is_parsed_from_toml(tmp_path):
    path = _write_config(
        tmp_path,
        """
[engine]
default = "ollama"

[nico]
enabled = true
assistant_name = "NICO"
auto_approve_max_risk = "read-only"
approval_ttl_seconds = 120
voice = "af_bella"
wake_word = "jarvis"
""",
    )
    config = load_config(path)
    assert config.nico.enabled is True
    assert config.nico.auto_approve_max_risk == "read-only"
    assert config.nico.approval_ttl_seconds == 120
    assert config.nico.voice == "af_bella"
    assert config.nico.wake_word == "jarvis"
    gateway = get_default_gateway()
    assert gateway is not None
    assert gateway.auto_approve_max_risk.label == "read-only"
    reset_default_gateway()


def test_config_without_nico_keeps_openjarvis_behaviour(tmp_path):
    path = _write_config(
        tmp_path,
        """
[engine]
default = "ollama"
""",
    )
    config = load_config(path)
    assert config.nico.enabled is False
    assert config.agent.default_system_prompt.startswith("You are OpenJarvis")
    assert get_default_gateway() is None


def test_nico_enabled_applies_persona(tmp_path):
    path = _write_config(
        tmp_path,
        """
[engine]
default = "ollama"

[nico]
enabled = true
""",
    )
    config = load_config(path)
    assert config.agent.default_system_prompt.startswith("You are NICO")
    reset_default_gateway()


def test_nico_with_cloud_engine_fails_loudly(tmp_path):
    path = _write_config(
        tmp_path,
        """
[engine]
default = "openai"

[nico]
enabled = true
""",
    )
    with pytest.raises(NicoConfigurationError):
        load_config(path)


def test_nico_cloud_engine_allowed_when_local_only_disabled(tmp_path):
    path = _write_config(
        tmp_path,
        """
[engine]
default = "openai"

[nico]
enabled = true
local_only = false
""",
    )
    config = load_config(path)
    assert config.nico.local_only is False
    assert config.nico.enabled is True
    reset_default_gateway()


def test_nico_identity_env_applies_profile_without_toml(tmp_path):
    import os

    monkeypatch_path = tmp_path / "config.toml"
    monkeypatch_path.write_text('[engine]\ndefault = "ollama"\n', encoding="utf-8")
    os.environ["OPENJARVIS_CONFIG"] = str(monkeypatch_path)
    os.environ["OPENJARVIS_IDENTITY"] = "nico"
    load_config.cache_clear()
    try:
        config = load_config()
        config_path = str(config._config_path)
        assert config_path.endswith("config.toml")
        assert config.nico.enabled is True
        assert config.agent.default_system_prompt.startswith("You are NICO")
        assert get_default_gateway() is not None
    finally:
        os.environ.pop("OPENJARVIS_CONFIG", None)
        os.environ.pop("OPENJARVIS_IDENTITY", None)
        load_config.cache_clear()
        reset_default_gateway()


def test_nico_section_is_settable_via_config_key():
    from openjarvis.core.config import validate_config_key

    assert validate_config_key("nico.enabled") is bool
    assert validate_config_key("nico.auto_approve_max_risk") is str


def test_defaults_do_not_open_an_approvals_database():
    # Constructing a plain config must not create NICO state.
    config = JarvisConfig()
    assert config.nico.approvals_db_path.endswith("approvals_gateway.db")
    assert get_default_gateway() is None


def test_llamacpp_registry_key_counts_as_local(tmp_path):
    # The engine registry registers "llamacpp", not "llama_cpp"; a local
    # llama.cpp install must not be refused as if it were a cloud provider.
    path = _write_config(
        tmp_path,
        """
[engine]
default = "llamacpp"

[nico]
enabled = true
""",
    )
    config = load_config(path)
    assert config.nico.enabled is True
    reset_default_gateway()


def test_cli_reports_a_refused_config_as_a_message(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from openjarvis.cli import cli

    path = _write_config(
        tmp_path,
        """
[engine]
default = "openai"

[nico]
enabled = true
""",
    )
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(path))
    load_config.cache_clear()
    result = CliRunner().invoke(cli, ["--quiet", "about"])
    assert result.exit_code != 0
    assert "local-first" in result.output
    assert "Traceback" not in result.output
