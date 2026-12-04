"""Security profiles and RBAC consistency (D6)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openjarvis.core.config import (
    JarvisConfig,
    apply_security_profile,
    known_security_profiles,
    load_config,
)
from openjarvis.nico.profile import NicoConfigurationError, apply_nico_profile
from openjarvis.nico.rbac import rbac_enforced, rbac_from_config
from openjarvis.security.audit import AuditLogger
from openjarvis.security.permission_gateway import (
    RiskLevel,
    gateway_from_config,
    reset_default_gateway,
)


def base_config() -> JarvisConfig:
    config = JarvisConfig()
    config.engine.default = "ollama"
    config.nico.default_model = "qwen2.5:3b"
    return config


def write_policy(path: Path, **overrides) -> Path:
    payload = {"version": 1, "default_role": "restricted_user"}
    payload.update(overrides)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_managed_profiles_are_available():
    assert {"development", "supervised", "restricted"} <= set(known_security_profiles())
    # Existing profiles keep working (backward compatibility).
    assert {"personal", "shared", "server"} <= set(known_security_profiles())


def test_supervised_profile_enables_rbac_and_capability_deny():
    config = base_config()
    config.security.profile = "supervised"
    apply_security_profile(config.security, config.server, nico_cfg=config.nico)
    assert config.security.capabilities.enabled is True
    assert config.security.capabilities.default_deny is True
    assert config.security.fail_closed is True
    # The profile is the single source of enforcement, not a copied flag.
    assert config.nico.rbac_enforce is False
    assert rbac_enforced(config) is True


def test_restricted_profile_is_stricter():
    config = base_config()
    config.security.profile = "restricted"
    apply_security_profile(config.security, config.server, nico_cfg=config.nico)
    assert config.security.mode == "block"
    assert config.nico.auto_approve_max_risk == "read-only"
    assert config.nico.desktop_input_enabled is False
    assert config.nico.desktop_file_delete_enabled is False
    assert rbac_enforced(config) is True


def test_development_profile_still_uses_the_gateway_but_not_rbac():
    config = base_config()
    config.security.profile = "development"
    apply_security_profile(config.security, config.server, nico_cfg=config.nico)
    assert rbac_enforced(config) is False
    assert config.security.local_tool_bypass is False
    assert config.security.local_engine_bypass is False


def test_explicit_user_values_win_over_the_profile():
    config = base_config()
    config.security.profile = "supervised"
    config.security.mode = "warn"
    config.security.capabilities.enabled = False
    config.nico.auto_approve_max_risk = "medium"
    apply_security_profile(
        config.security,
        config.server,
        nico_cfg=config.nico,
        overrides={"mode", "capabilities.enabled", "nico.auto_approve_max_risk"},
    )
    assert config.security.mode == "warn"
    assert config.security.capabilities.enabled is False
    assert config.nico.auto_approve_max_risk == "medium"


def test_unknown_profile_is_rejected():
    config = base_config()
    config.security.profile = "yolo"
    with pytest.raises(ValueError, match="Unknown security profile"):
        apply_security_profile(config.security, config.server)


def test_unknown_profile_fails_config_load(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(
        '[engine]\ndefault = "ollama"\n\n[security]\nprofile = "yolo"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(path))
    load_config.cache_clear()
    with pytest.raises(ValueError, match="Unknown security profile"):
        load_config()
    load_config.cache_clear()


def test_supervised_profile_refuses_a_disabled_gateway():
    config = base_config()
    config.security.profile = "supervised"
    config.nico.gateway_enabled = False
    with pytest.raises(NicoConfigurationError, match="requires the permission gateway"):
        apply_nico_profile(config)


def test_supervised_profile_refuses_an_empty_audit_path():
    config = base_config()
    config.security.profile = "supervised"
    config.security.audit_log_path = ""
    with pytest.raises(NicoConfigurationError, match="audit_log_path"):
        apply_nico_profile(config)


def test_development_profile_allows_a_disabled_gateway():
    config = base_config()
    config.security.profile = "development"
    config.nico.gateway_enabled = False
    assert apply_nico_profile(config) is None


def test_rbac_policy_is_loaded_only_when_enforced(tmp_path):
    config = base_config()
    config.nico.rbac_file = str(write_policy(tmp_path / "rbac.json"))
    assert rbac_from_config(config) is None
    config.security.profile = "supervised"
    assert rbac_from_config(config) is not None


def test_local_process_acts_as_the_owner(tmp_path):
    config = base_config()
    config.security.profile = "supervised"
    config.nico.rbac_file = str(
        write_policy(tmp_path / "rbac.json", assignments={"local-user": "owner"})
    )
    audit = AuditLogger(db_path=tmp_path / "audit.db")
    gateway = gateway_from_config(config, audit_logger=audit)
    try:
        decision = gateway.authorize_tool_call("shell_exec", {"command": "echo hi"})
        assert decision.requires_approval is True
        assert "RBAC" not in decision.reason
    finally:
        gateway.close()
        audit.close()


def test_remote_subject_is_bound_by_its_role(tmp_path):
    config = base_config()
    config.security.profile = "supervised"
    config.nico.rbac_file = str(
        write_policy(
            tmp_path / "rbac.json",
            assignments={"local-user": "owner", "phone-1": "read_only"},
        )
    )
    audit = AuditLogger(db_path=tmp_path / "audit.db")
    gateway = gateway_from_config(config, audit_logger=audit)
    try:
        decision = gateway.authorize_tool_call(
            "web_search", {"query": "x"}, subject="phone-1"
        )
        assert decision.allowed is False
        assert decision.requires_approval is False
        assert "RBAC" in decision.reason
        assert "ceiling" in decision.reason
        # A tool outside the role's allow-list is denied before its risk.
        blocked = gateway.authorize_tool_call(
            "shell_exec", {"command": "echo hi"}, subject="phone-1"
        )
        assert blocked.allowed is False
        assert "not allowed for this role" in blocked.reason
    finally:
        gateway.close()
        audit.close()


def test_unassigned_subject_gets_the_restricted_role(tmp_path):
    config = base_config()
    config.security.profile = "supervised"
    config.nico.rbac_file = str(
        write_policy(tmp_path / "rbac.json", assignments={"local-user": "owner"})
    )
    audit = AuditLogger(db_path=tmp_path / "audit.db")
    gateway = gateway_from_config(config, audit_logger=audit)
    try:
        decision = gateway.authorize_tool_call(
            "shell_exec", {"command": "echo hi"}, subject="stranger"
        )
        assert decision.allowed is False
        assert "RBAC" in decision.reason
    finally:
        gateway.close()
        audit.close()


def test_revoked_subject_is_denied(tmp_path):
    config = base_config()
    config.security.profile = "supervised"
    config.nico.rbac_file = str(
        write_policy(
            tmp_path / "rbac.json",
            assignments={"local-user": "owner", "phone-1": "owner"},
            revoked=["phone-1"],
        )
    )
    audit = AuditLogger(db_path=tmp_path / "audit.db")
    gateway = gateway_from_config(config, audit_logger=audit)
    try:
        decision = gateway.authorize_tool_call("calculator", {}, subject="phone-1")
        assert decision.allowed is False
        assert "revoked" in decision.reason
    finally:
        gateway.close()
        audit.close()


def test_supervised_profile_installs_a_working_gateway(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(
        '[engine]\ndefault = "ollama"\n\n[nico]\nenabled = true\n\n'
        '[security]\nprofile = "supervised"\naudit_log_path = "'
        + (tmp_path / "audit.db").as_posix()
        + '"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(path))
    load_config.cache_clear()
    reset_default_gateway()
    try:
        config = load_config()
        assert rbac_enforced(config) is True
        from openjarvis.security.permission_gateway import get_default_gateway

        gateway = get_default_gateway()
        assert gateway is not None
        assert gateway.auto_approve_max_risk <= RiskLevel.LOW
    finally:
        reset_default_gateway()
        load_config.cache_clear()
