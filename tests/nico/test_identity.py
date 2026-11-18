"""Tests for NICO identity, persona and profile application."""

from __future__ import annotations

import os

import pytest

from openjarvis.core.config import JarvisConfig
from openjarvis.nico import identity
from openjarvis.nico.profile import (
    NicoConfigurationError,
    apply_nico_profile,
    describe_identity,
)
from openjarvis.security.permission_gateway import (
    get_default_gateway,
    reset_default_gateway,
)


def test_default_identity_is_openjarvis():
    assert identity.display_name() == "OpenJarvis"
    assert identity.is_nico_identity() is False


def test_identity_activation_is_per_process(monkeypatch):
    monkeypatch.setenv(identity.IDENTITY_ENV_VAR, "nico")
    assert identity.is_nico_identity() is True
    assert identity.display_name() == "NICO"


def test_persona_prompt_contains_core_rules():
    prompt = identity.build_system_prompt()
    assert "You are NICO" in prompt
    assert "permission gateway" in prompt
    assert "untrusted" in prompt
    assert "ChatGPT" in prompt  # explicit denial of other identities


def test_persona_preserves_caller_instructions():
    prompt = identity.build_system_prompt("Always answer in Marathi.")
    assert "Always answer in Marathi." in prompt
    assert prompt.index("You are NICO") < prompt.index("Always answer in Marathi.")


def test_nico_config_is_off_by_default():
    config = JarvisConfig()
    assert config.nico.enabled is False
    assert config.nico.assistant_name == "NICO"
    assert config.nico.local_only is True
    assert config.nico.screen_awareness is False


def test_openjarvis_default_prompt_is_untouched_without_nico():
    config = JarvisConfig()
    assert config.agent.default_system_prompt.startswith("You are OpenJarvis")


def test_apply_profile_replaces_only_the_default_prompt():
    config = JarvisConfig()
    apply_nico_profile(config, install_gateway=False)
    assert config.nico.enabled is True
    assert config.agent.default_system_prompt.startswith("You are NICO")


def test_apply_profile_never_overrides_user_prompt():
    config = JarvisConfig()
    config.agent.system_prompt = "You are a terse deployment bot."
    apply_nico_profile(config, install_gateway=False)
    assert config.agent.system_prompt == "You are a terse deployment bot."
    assert config.agent.default_system_prompt.startswith("You are OpenJarvis")


def test_local_only_refuses_cloud_engine():
    config = JarvisConfig()
    config.engine.default = "openai"
    with pytest.raises(NicoConfigurationError, match="cloud"):
        apply_nico_profile(config, install_gateway=False)


def test_local_only_can_be_disabled_explicitly():
    config = JarvisConfig()
    config.engine.default = "openai"
    config.nico.local_only = False
    apply_nico_profile(config, install_gateway=False)
    assert config.nico.enabled is True


def test_apply_profile_installs_gateway():
    reset_default_gateway()
    config = JarvisConfig()
    config.engine.default = "ollama"
    gateway = apply_nico_profile(config)
    try:
        assert gateway is not None
        assert get_default_gateway() is gateway
        assert gateway.auto_approve_max_risk.label == "low"
    finally:
        reset_default_gateway()


def test_describe_identity_reports_local_first_defaults():
    config = JarvisConfig()
    config.engine.default = "ollama"
    config.intelligence.default_model = "qwen3.5:4b"
    info = describe_identity(config)
    assert info["assistant"] == "NICO"
    assert info["foundation"] == "OpenJarvis"
    assert info["engine"] == "ollama"
    assert info["model"] == "qwen3.5:4b"
    assert info["local_only"] is True


def test_identity_env_does_not_leak_between_tests():
    assert os.environ.get(identity.IDENTITY_ENV_VAR) is None
