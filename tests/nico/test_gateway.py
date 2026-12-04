"""Unit tests for the universal permission gateway."""

from __future__ import annotations

import time

import pytest

from openjarvis.security.permission_gateway import (
    ActionRequest,
    PermissionGateway,
    RiskLevel,
    classify_risk,
)

# ---------------------------------------------------------------------------
# Risk classification
# ---------------------------------------------------------------------------


def test_read_only_tool_is_read_only():
    assert classify_risk(ActionRequest("calculator", {})) is RiskLevel.READ_ONLY
    assert classify_risk(ActionRequest("file_read", {"path": "a.txt"})) is (
        RiskLevel.READ_ONLY
    )


def test_shell_execution_is_high_risk():
    assert classify_risk(ActionRequest("shell_exec", {"command": "echo hi"})) is (
        RiskLevel.HIGH
    )


def test_destructive_command_escalates_to_critical():
    for command in (
        "rm -rf /",
        "del /f /s C:\\data",
        "Remove-Item -Recurse C:\\stuff",
        "shutdown /s /t 0",
        "powershell -enc AAAA",
    ):
        risk = classify_risk(ActionRequest("shell_exec", {"command": command}))
        assert risk is RiskLevel.CRITICAL, command


def test_destructive_command_only_escalates_for_execution_tools():
    # A read-only tool merely quoting a command string is not execution.
    risk = classify_risk(ActionRequest("calculator", {"expression": "rm -rf / etc"}))
    assert risk is RiskLevel.READ_ONLY


def test_protected_path_write_escalates_to_critical():
    risk = classify_risk(
        ActionRequest("file_write", {"path": "C:\\Windows\\System32\\drivers\\etc"})
    )
    assert risk is RiskLevel.CRITICAL


def test_windows_desktop_risk_tiers():
    assert classify_risk(ActionRequest("desktop_system", {})) is RiskLevel.READ_ONLY
    assert classify_risk(ActionRequest("desktop_windows", {})) is RiskLevel.READ_ONLY
    assert classify_risk(ActionRequest("desktop_screen", {})) is RiskLevel.MEDIUM
    assert (
        classify_risk(ActionRequest("desktop_open", {"path": "C:\\notes.txt"}))
        is RiskLevel.MEDIUM
    )


def test_windows_system_destruction_escalates_to_critical():
    for command in (
        "Clear-Disk -Number 1",
        "Format-Volume -DriveLetter D",
        "Stop-Computer -Force",
        "wmic logicaldisk where name='C:' delete",
        "sc delete SomeService",
    ):
        risk = classify_risk(ActionRequest("shell_exec", {"command": command}))
        assert risk is RiskLevel.CRITICAL, command


def test_openjarvis_config_write_is_protected():
    risk = classify_risk(
        ActionRequest(
            "file_write",
            {"path": "C:\\Users\\yatin\\.openjarvis\\config.toml", "content": "x"},
        )
    )
    assert risk is RiskLevel.CRITICAL


def test_unknown_tool_defaults_to_medium():
    assert classify_risk(ActionRequest("totally_new_tool", {})) is RiskLevel.MEDIUM


def test_capability_floor_applies_without_tool_override():
    request = ActionRequest("custom_tool", {}, capabilities=("system:admin",))
    assert classify_risk(request) is RiskLevel.CRITICAL


# ---------------------------------------------------------------------------
# Authorization behaviour
# ---------------------------------------------------------------------------


def test_low_risk_is_allowed_without_approval(gateway):
    decision = gateway.authorize_tool_call("web_search", {"query": "weather"})
    assert decision.allowed is True
    assert decision.requires_approval is False


def test_high_risk_without_approval_is_denied_and_recorded(gateway):
    decision = gateway.authorize_tool_call(
        "shell_exec", {"command": "echo hello"}, agent_id="agent-a"
    )
    assert decision.allowed is False
    assert decision.requires_approval is True
    assert decision.approval_id
    assert "requires explicit approval" in decision.describe()

    pending = gateway.pending()
    assert [record.id for record in pending] == [decision.approval_id]
    assert pending[0].risk is RiskLevel.HIGH


def test_approval_authorizes_exactly_one_matching_call(gateway):
    decision = gateway.authorize_tool_call(
        "shell_exec", {"command": "echo hello"}, agent_id="agent-a"
    )
    gateway.approve(decision.approval_id)

    allowed = gateway.authorize_tool_call(
        "shell_exec", {"command": "echo hello"}, agent_id="agent-a"
    )
    assert allowed.allowed is True
    assert allowed.reason.startswith("approval")

    replayed = gateway.authorize_tool_call(
        "shell_exec", {"command": "echo hello"}, agent_id="agent-a"
    )
    assert replayed.allowed is False, "a consumed approval must not be reusable"
    assert replayed.requires_approval is True


def test_approval_does_not_cover_different_arguments(gateway):
    decision = gateway.authorize_tool_call(
        "shell_exec", {"command": "echo hello"}, agent_id="agent-a"
    )
    gateway.approve(decision.approval_id)
    other = gateway.authorize_tool_call(
        "shell_exec", {"command": "echo goodbye"}, agent_id="agent-a"
    )
    assert other.allowed is False
    assert other.approval_id != decision.approval_id


def test_approval_does_not_cover_another_agent(gateway):
    decision = gateway.authorize_tool_call(
        "shell_exec", {"command": "echo hello"}, agent_id="agent-a"
    )
    gateway.approve(decision.approval_id)
    other_agent = gateway.authorize_tool_call(
        "shell_exec", {"command": "echo hello"}, agent_id="agent-b"
    )
    assert other_agent.allowed is False


def test_denied_approval_never_authorizes(gateway):
    decision = gateway.authorize_tool_call("shell_exec", {"command": "echo hello"})
    gateway.deny(decision.approval_id)
    retry = gateway.authorize_tool_call("shell_exec", {"command": "echo hello"})
    assert retry.allowed is False
    assert retry.approval_id != decision.approval_id


def test_silence_is_not_approval(gateway):
    decision = gateway.authorize_tool_call("shell_exec", {"command": "echo hello"})
    for _ in range(3):
        again = gateway.authorize_tool_call("shell_exec", {"command": "echo hello"})
        assert again.allowed is False
    # The retry replaced the original pending request rather than granting it.
    assert decision.approval_id not in [r.id for r in gateway.pending()]


def test_expired_approval_cannot_be_approved(gateway):
    decision = gateway.authorize_tool_call("shell_exec", {"command": "echo hello"})
    gateway.store._conn.execute(
        "UPDATE approval_requests SET expires_at = ? WHERE id = ?",
        (time.time() - 5, decision.approval_id),
    )
    gateway.store._conn.commit()
    with pytest.raises(ValueError, match="expired"):
        gateway.approve(decision.approval_id)
    assert (
        gateway.authorize_tool_call("shell_exec", {"command": "echo hello"}).allowed
        is False
    )


def test_critical_risk_requires_confirmation_code(gateway):
    decision = gateway.authorize_tool_call("shell_exec", {"command": "rm -rf /"})
    assert decision.risk is RiskLevel.CRITICAL
    assert decision.confirmation_code

    with pytest.raises(ValueError, match="confirmation code"):
        gateway.approve(decision.approval_id)
    with pytest.raises(ValueError, match="confirmation code"):
        gateway.approve(decision.approval_id, confirmation="wrong-code")

    gateway.approve(decision.approval_id, confirmation=decision.confirmation_code)
    assert gateway.authorize_tool_call("shell_exec", {"command": "rm -rf /"}).allowed


def test_interactive_approval_cannot_authorize_critical(gateway):
    decision = gateway.authorize_tool_call(
        "shell_exec",
        {"command": "mkfs.ext4 /dev/sda1"},
        interactive_approver=lambda _prompt: True,
    )
    assert decision.allowed is False
    assert decision.requires_approval is True


def test_interactive_approval_can_authorize_high_risk(gateway):
    decision = gateway.authorize_tool_call(
        "shell_exec",
        {"command": "echo hello"},
        interactive_approver=lambda _prompt: True,
    )
    assert decision.allowed is True


def test_interactive_decline_denies(gateway):
    decision = gateway.authorize_tool_call(
        "shell_exec",
        {"command": "echo hello"},
        interactive_approver=lambda _prompt: False,
    )
    assert decision.allowed is False


def test_failing_interactive_approver_denies(gateway):
    def boom(_prompt):
        raise RuntimeError("prompt channel down")

    decision = gateway.authorize_tool_call(
        "shell_exec", {"command": "echo hello"}, interactive_approver=boom
    )
    assert decision.allowed is False


def test_revocation_blocks_even_low_risk_tools(gateway):
    gateway.revoke("tool:calculator", "user revoked calculator")
    decision = gateway.authorize_tool_call("calculator", {"expression": "1+1"})
    assert decision.allowed is False
    assert "revoked" in decision.reason
    gateway.unrevoke("tool:calculator")
    assert gateway.authorize_tool_call("calculator", {"expression": "1+1"}).allowed


def test_agent_revocation_blocks_all_its_tools(gateway):
    gateway.revoke("agent:rogue")
    decision = gateway.authorize_tool_call(
        "calculator", {"expression": "1+1"}, agent_id="rogue"
    )
    assert decision.allowed is False


def test_standing_allow_covers_medium_but_not_high(gateway):
    gateway.store.set_rule("tool:file_write", "allow")
    assert gateway.authorize_tool_call(
        "file_write", {"path": "/tmp/x", "content": "hi"}
    ).allowed
    assert (
        gateway.authorize_tool_call("shell_exec", {"command": "echo hi"}).allowed
        is False
    )


def test_standing_deny_blocks(gateway):
    gateway.store.set_rule("tool:file_write", "deny")
    decision = gateway.authorize_tool_call(
        "file_write", {"path": "/tmp/x", "content": "hi"}
    )
    assert decision.allowed is False
    assert "standing denial" in decision.reason


def test_remembered_approval_creates_standing_rule(gateway):
    decision = gateway.authorize_tool_call(
        "file_write", {"path": "/tmp/x", "content": "hi"}, agent_id="a"
    )
    gateway.approve(decision.approval_id, remember=True)
    # First call consumes the approval; the remembered rule then covers retries.
    assert gateway.authorize_tool_call(
        "file_write", {"path": "/tmp/x", "content": "hi"}, agent_id="a"
    ).allowed
    assert gateway.authorize_tool_call(
        "file_write", {"path": "/tmp/x", "content": "hi"}, agent_id="a"
    ).allowed


def test_gateway_fails_closed_on_internal_error(gateway, monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(gateway.store, "is_revoked", boom)
    decision = gateway.authorize_tool_call("calculator", {"expression": "1+1"})
    assert decision.allowed is False
    assert "fail closed" in decision.reason


def test_decisions_are_audited_and_chain_is_valid(gateway, audit_logger):
    gateway.authorize_tool_call("calculator", {"expression": "1+1"})
    decision = gateway.authorize_tool_call("shell_exec", {"command": "echo hi"})
    gateway.approve(decision.approval_id)
    gateway.authorize_tool_call("shell_exec", {"command": "echo hi"})

    assert audit_logger.count() >= 3
    valid, broken_row = audit_logger.verify_chain()
    assert valid is True, f"audit chain broken at row {broken_row}"
    previews = [event.content_preview for event in audit_logger.query(limit=20)]
    assert any("shell_exec" in preview for preview in previews)


def test_audit_failure_prevents_allow(tmp_path):
    class _BrokenAudit:
        def log(self, _event):  # noqa: D401 - test double
            raise RuntimeError("audit disk full")

    instance = PermissionGateway(
        db_path=str(tmp_path / "gw.db"),
        auto_approve_max_risk=RiskLevel.LOW,
        audit_logger=_BrokenAudit(),
    )
    try:
        decision = instance.authorize_tool_call("calculator", {"expression": "1"})
        assert decision.allowed is False
        assert "fail closed" in decision.reason
    finally:
        instance.close()


def test_pending_requests_expire(gateway):
    gateway.authorize_tool_call("shell_exec", {"command": "echo hi"})
    assert gateway.pending()
    gateway.store._conn.execute(
        "UPDATE approval_requests SET expires_at = ? WHERE status = 'pending'",
        (time.time() - 1,),
    )
    gateway.store._conn.commit()
    assert gateway.pending() == []
