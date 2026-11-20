"""Approval binding, redaction and execution-outcome audit records."""

from __future__ import annotations

from pathlib import Path

from openjarvis.core.types import ToolCall, ToolResult
from openjarvis.nico.status import NOT_CONFIGURED, evaluate_status, read_config_facts
from openjarvis.security.audit import AuditLogger
from openjarvis.security.permission_gateway import (
    PermissionGateway,
    RiskLevel,
    install_default_gateway,
    reset_default_gateway,
)
from openjarvis.tools._stubs import BaseTool, ToolExecutor, ToolSpec


def make_gateway(tmp_path: Path) -> tuple[PermissionGateway, AuditLogger]:
    audit = AuditLogger(db_path=tmp_path / "audit.db")
    gateway = PermissionGateway(
        db_path=str(tmp_path / "approvals.db"),
        auto_approve_max_risk=RiskLevel.LOW,
        audit_logger=audit,
    )
    return gateway, audit


def actions(audit: AuditLogger) -> list[str]:
    events = audit.query(event_type="tool_executed", limit=50)
    return [event.action_taken for event in events]


class EchoTool(BaseTool):
    tool_id = "calculator"

    def __init__(self, *, fail: bool = False) -> None:
        self._fail = fail

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="calculator",
            description="deterministic test tool",
            parameters={},
            required_capabilities=[],
        )

    def execute(self, **params):
        if self._fail:
            raise RuntimeError("tool exploded")
        return ToolResult(tool_name="calculator", content="4", success=True)


def test_successful_execution_is_audited(tmp_path):
    gateway, audit = make_gateway(tmp_path)
    install_default_gateway(gateway)
    try:
        ToolExecutor([EchoTool()]).execute(
            ToolCall(id="1", name="calculator", arguments="{}")
        )
        assert any(
            action.startswith("tool-result-success") for action in actions(audit)
        )
    finally:
        reset_default_gateway()
        gateway.close()
        audit.close()


def test_failed_execution_is_audited(tmp_path):
    gateway, audit = make_gateway(tmp_path)
    install_default_gateway(gateway)
    try:
        result = ToolExecutor([EchoTool(fail=True)]).execute(
            ToolCall(id="1", name="calculator", arguments="{}")
        )
        assert result.success is False
        assert any(
            action.startswith("tool-result-failure") for action in actions(audit)
        )
    finally:
        reset_default_gateway()
        gateway.close()
        audit.close()


def test_sensitive_arguments_never_reach_the_approval_record(tmp_path):
    gateway, audit = make_gateway(tmp_path)
    try:
        decision = gateway.authorize_tool_call(
            "shell_exec",
            {
                "command": "echo hi",
                "password": "hunter2",
                "api_key": "sk-abcdefghijklmnopqrstuvwx",
            },
            agent_id="agent",
        )
        assert decision.requires_approval is True
        record = gateway.store.get(decision.approval_id)
        assert record is not None
        assert "hunter2" not in record.params_preview
        assert "sk-abcdefghijklmnopqrstuvwx" not in record.params_preview
        assert "[REDACTED]" in record.params_preview
    finally:
        gateway.close()
        audit.close()


def test_sensitive_arguments_never_reach_the_audit_log(tmp_path):
    gateway, audit = make_gateway(tmp_path)
    try:
        gateway.authorize_tool_call(
            "shell_exec",
            {"command": "echo hi", "token": "super-secret-token"},
            agent_id="agent",
        )
        events = audit.query(limit=20)
        joined = " ".join(event.content_preview for event in events)
        assert "super-secret-token" not in joined
        assert "[REDACTED]" in joined
    finally:
        gateway.close()
        audit.close()


def test_pre_nico_configuration_still_loads_and_is_not_configured(
    tmp_path, monkeypatch
):
    from openjarvis.core.config import load_config

    path = tmp_path / "config.toml"
    path.write_text(
        '[engine]\ndefault = "ollama"\n\n[security]\nprofile = "personal"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(path))
    load_config.cache_clear()
    # Backward compatibility: an existing OpenJarvis config is untouched.
    config = load_config()
    assert config.security.profile == "personal"
    facts = read_config_facts(path)
    assert facts.section_present is False
    assert evaluate_status(facts).state == NOT_CONFIGURED
    load_config.cache_clear()
