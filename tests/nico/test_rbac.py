"""Tests for NICO role-based access control and gateway enforcement."""

from __future__ import annotations

from pathlib import Path

import pytest

from openjarvis.nico.rbac import (
    BUILTIN_ROLES,
    RbacError,
    RbacPolicy,
)
from openjarvis.security.permission_gateway import (
    PermissionGateway,
    RiskLevel,
)


def _policy(tmp_path: Path) -> RbacPolicy:
    return RbacPolicy.load(tmp_path / "rbac.json", default_subject="owner-user")


def test_default_policy_gives_the_owner_everything_and_denies_unknown_subjects(
    tmp_path,
):
    policy = _policy(tmp_path)
    decision = policy.authorize("owner-user", "shell_exec", RiskLevel.CRITICAL)
    assert decision.allowed and decision.role == "owner"

    unknown = policy.authorize("stranger", "shell_exec", RiskLevel.CRITICAL)
    assert not unknown.allowed
    assert unknown.role == "restricted_user"


def test_role_risk_ceilings_are_enforced(tmp_path):
    policy = _policy(tmp_path)
    policy.assign("reader", "read_only")
    assert policy.authorize(
        "reader", "google_gmail_search", RiskLevel.READ_ONLY
    ).allowed
    denied = policy.authorize("reader", "google_gmail_send", RiskLevel.HIGH)
    assert not denied.allowed
    assert "ceiling" in denied.reason or "not allowed" in denied.reason


def test_restricted_role_denies_desktop_tools_even_at_low_risk(tmp_path):
    policy = _policy(tmp_path)
    policy.assign("guest", "restricted_user")
    decision = policy.authorize("guest", "desktop_windows", RiskLevel.READ_ONLY)
    assert not decision.allowed
    assert "denied" in decision.reason


def test_automation_role_is_limited_to_scheduled_tools(tmp_path):
    policy = _policy(tmp_path)
    policy.assign("scheduler", "automation")
    assert policy.authorize("scheduler", "memory_store", RiskLevel.LOW).allowed
    assert not policy.authorize("scheduler", "desktop_launch", RiskLevel.HIGH).allowed


def test_role_inheritance_widens_permissions(tmp_path):
    policy = _policy(tmp_path)
    policy.define_role(
        "ops",
        max_risk="high",
        extends="trusted_device",
        allow_tools=("*",),
    )
    policy.assign("ops-user", "ops")
    decision = policy.authorize("ops-user", "shell_exec", RiskLevel.HIGH)
    assert decision.allowed
    assert decision.role == "ops"


def test_integration_allow_list_is_enforced(tmp_path):
    policy = _policy(tmp_path)
    policy.assign("restricted", "restricted_user")
    decision = policy.authorize(
        "restricted",
        "memory_store",
        RiskLevel.LOW,
        integration="github",
    )
    assert not decision.allowed
    assert "integration" in decision.reason


def test_revocation_and_restore(tmp_path):
    policy = _policy(tmp_path)
    policy.assign("phone", "trusted_device")
    assert policy.authorize("phone", "memory_store", RiskLevel.LOW).allowed
    policy.revoke("phone")
    assert not policy.authorize("phone", "memory_store", RiskLevel.LOW).allowed
    assert not policy.authorize("phone", "think", RiskLevel.READ_ONLY).allowed
    policy.restore("phone")
    assert policy.authorize("phone", "memory_store", RiskLevel.LOW).allowed


def test_lockdown_suspends_every_non_owner(tmp_path):
    policy = _policy(tmp_path)
    policy.assign("phone", "trusted_device")
    policy.set_lockdown(True)
    assert not policy.authorize("phone", "memory_store", RiskLevel.LOW).allowed
    assert policy.authorize("owner-user", "memory_store", RiskLevel.LOW).allowed
    policy.set_lockdown(False)
    assert policy.authorize("phone", "memory_store", RiskLevel.LOW).allowed


def test_policy_round_trips_through_the_file(tmp_path):
    policy = _policy(tmp_path)
    policy.assign("phone", "trusted_device")
    policy.define_role("custom", max_risk="medium", allow_tools=("*",))
    policy.revoke("bad-device")
    path = policy.save()
    assert path.exists()

    reloaded = RbacPolicy.load(path, default_subject="owner-user")
    assert reloaded.assignments["phone"] == "trusted_device"
    assert "custom" in reloaded.roles
    assert "bad-device" in reloaded.revoked


def test_invalid_role_definitions_and_assignments_are_refused(tmp_path):
    policy = _policy(tmp_path)
    with pytest.raises(RbacError, match="Unknown role"):
        policy.assign("x", "wizard")
    with pytest.raises(RbacError, match="max_risk"):
        policy.define_role("bad", max_risk="nuclear")
    with pytest.raises(RbacError, match="role name"):
        policy.define_role("Bad Name!", max_risk="low")


def test_audit_history_records_allow_and_deny(tmp_path):
    policy = _policy(tmp_path)
    policy.authorize("owner-user", "think", RiskLevel.READ_ONLY)
    policy.authorize("stranger", "shell_exec", RiskLevel.CRITICAL)
    history = policy.history()
    assert [entry["allowed"] for entry in history] == [True, False]
    assert history[-1]["subject"] == "stranger"


def test_gateway_enforces_rbac_before_approval(tmp_path):
    policy = _policy(tmp_path)
    policy.assign("guest", "restricted_user")
    gateway = PermissionGateway(
        db_path=str(tmp_path / "gateway.db"),
        auto_approve_max_risk=RiskLevel.CRITICAL,
        rbac=policy,
    )
    denied = gateway.authorize_tool_call(
        "desktop_keys", {"combo": "ctrl+s"}, subject="guest"
    )
    assert not denied.allowed
    assert "RBAC" in denied.reason

    allowed = gateway.authorize_tool_call(
        "desktop_keys", {"combo": "ctrl+s"}, subject="owner-user"
    )
    assert allowed.allowed


def test_gateway_without_rbac_is_unchanged(tmp_path):
    gateway = PermissionGateway(
        db_path=str(tmp_path / "gateway.db"),
        auto_approve_max_risk=RiskLevel.MEDIUM,
    )
    decision = gateway.authorize_tool_call("think", {"question": "hi"})
    assert decision.allowed


def test_every_builtin_role_has_a_valid_ceiling():
    for role in BUILTIN_ROLES.values():
        assert role.max_risk in {"read_only", "low", "medium", "high", "critical"}
