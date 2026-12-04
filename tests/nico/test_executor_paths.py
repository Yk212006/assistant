"""No feature code may reach a tool body around the permission gateway."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "openjarvis"

#: Receivers that indicate a tool body is being called directly rather than
#: dispatched through ToolExecutor.
TOOL_RECEIVERS = frozenset({"tool", "_tool", "tool_impl", "_wrapped", "wrapped"})

#: The one reviewed exception: a tool adapter delegating to the tool it wraps.
#: It is itself invoked *by* ToolExecutor, so the call is inside the gate.
ALLOWED = {
    ("agents/tool_resolver.py", "_wrapped"),
}


def direct_tool_calls() -> list[tuple[str, int, str]]:
    calls: list[tuple[str, int, str]] = []
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        relative = path.relative_to(SRC).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not isinstance(func, ast.Attribute) or func.attr != "execute":
                continue
            receiver = func.value
            name = ""
            if isinstance(receiver, ast.Name):
                name = receiver.id
            elif isinstance(receiver, ast.Attribute):
                name = receiver.attr
            if name in TOOL_RECEIVERS:
                calls.append((relative, node.lineno, name))
    return calls


def test_no_ungated_direct_tool_execution():
    unexpected = [
        call for call in direct_tool_calls() if (call[0], call[2]) not in ALLOWED
    ]
    assert unexpected == [], (
        "these call a tool body without ToolExecutor and therefore skip the"
        f" permission gateway: {unexpected}"
    )


def test_tool_adapter_delegation_is_the_only_exception():
    allowed = {call for call in direct_tool_calls() if (call[0], call[2]) in ALLOWED}
    assert allowed, "the reviewed adapter delegation disappeared; update this test"


def test_internal_dispatch_uses_the_executor():
    source = (SRC / "security" / "internal_dispatch.py").read_text(encoding="utf-8")
    assert "ToolExecutor" in source
    assert "execute(" in source


def test_briefing_dispatches_through_the_executor():
    source = (SRC / "nico" / "briefing.py").read_text(encoding="utf-8")
    assert "execute_tool(" in source
    assert "tool.execute(" not in source


def test_hybrid_search_context_dispatches_through_the_executor():
    source = (SRC / "agents" / "hybrid" / "_base.py").read_text(encoding="utf-8")
    assert "execute_tool(" in source


def _install_denying_gateway(tmp_path):
    from openjarvis.security.audit import AuditLogger
    from openjarvis.security.permission_gateway import (
        PermissionGateway,
        RiskLevel,
        install_default_gateway,
    )

    audit = AuditLogger(db_path=tmp_path / "audit.db")
    gateway = PermissionGateway(
        db_path=str(tmp_path / "approvals.db"),
        auto_approve_max_risk=RiskLevel.READ_ONLY,
        audit_logger=audit,
    )
    install_default_gateway(gateway)
    return gateway, audit


def test_briefing_collection_is_gated(tmp_path):
    from openjarvis.nico.briefing import collect
    from openjarvis.security.permission_gateway import reset_default_gateway

    gateway, audit = _install_denying_gateway(tmp_path)
    try:
        result = collect()
        assert result["ok"] is False
        assert "requires explicit approval" in result["content"]
    finally:
        reset_default_gateway()
        gateway.close()
        audit.close()


def test_hybrid_search_is_gated(tmp_path):
    from openjarvis.agents.hybrid._base import tavily_search_context
    from openjarvis.security.permission_gateway import reset_default_gateway

    gateway, audit = _install_denying_gateway(tmp_path)
    try:
        result = tavily_search_context("test query", max_results=1)
        assert result["success"] is False
        assert "requires explicit approval" in result["text"]
    finally:
        reset_default_gateway()
        gateway.close()
        audit.close()


@pytest.mark.parametrize(
    "executor_call",
    [
        "src/openjarvis/agents/native_react.py",
        "src/openjarvis/agents/orchestrator.py",
        "src/openjarvis/skills/executor.py",
        "src/openjarvis/mcp/server.py",
    ],
)
def test_agent_paths_use_the_executor(executor_call):
    root = Path(__file__).resolve().parents[2]
    source = (root / executor_call).read_text(encoding="utf-8")
    assert "executor.execute(" in source
