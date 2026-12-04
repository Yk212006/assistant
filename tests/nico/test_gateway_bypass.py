"""Adversarial tests: no agent may bypass the permission gateway.

These tests attack the *dispatch paths*, not the gateway's own methods:

* a plain ``ToolExecutor`` created without an explicit gateway,
* an executor created later inside an agent's ``run()`` (the default gateway
  is resolved at construction time),
* direct operations through ``execute_secured_tool``,
* an interactive confirmation callback that always says yes,
* replaying a consumed approval,
* presenting one agent's approval as another agent's,
* a gateway that raises.
"""

from __future__ import annotations

import json

import pytest

from openjarvis.core.types import ToolCall, ToolResult
from openjarvis.security.permission_gateway import install_default_gateway
from openjarvis.security.runtime import execute_secured_tool
from openjarvis.tools._stubs import BaseTool, ToolExecutor, ToolSpec


class _SpyTool(BaseTool):
    """Tool that records whether its body actually ran."""

    def __init__(
        self,
        name: str = "file_write",
        capabilities=("file:write",),
        requires_confirmation: bool = False,
    ):
        self._name = name
        self._capabilities = list(capabilities)
        self._requires_confirmation = requires_confirmation
        self.calls: list[dict] = []

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self._name,
            description="Test double",
            parameters={},
            required_capabilities=list(self._capabilities),
            requires_confirmation=self._requires_confirmation,
            timeout_seconds=5,
        )

    def execute(self, **params) -> ToolResult:  # noqa: ANN003
        self.calls.append(dict(params))
        return ToolResult(tool_name=self._name, content="executed")


def _call(name: str, params: dict | None = None) -> ToolCall:
    return ToolCall(id="call-1", name=name, arguments=json.dumps(params or {}))


def test_baseline_executor_runs_without_gateway():
    tool = _SpyTool()
    result = ToolExecutor([tool]).execute(_call("file_write", {"path": "a"}))
    assert result.success is True
    assert len(tool.calls) == 1


def test_executor_inherits_process_wide_gateway(gateway):
    install_default_gateway(gateway)
    tool = _SpyTool()
    # No gateway passed explicitly — this is how every agent builds its
    # executor, so inheriting the default is what makes the gate universal.
    result = ToolExecutor([tool]).execute(_call("file_write", {"path": "a"}))
    assert result.success is False
    assert "approval" in result.content.lower()
    assert tool.calls == [], "denied action must never reach the tool body"
    assert result.metadata["risk"] == "medium"
    assert result.metadata["approval_required"] is True


def test_lazily_created_executor_is_gated(gateway):
    install_default_gateway(gateway)

    class _LazyAgent:
        def run(self):
            return ToolExecutor([_SpyTool()]).execute(
                _call("file_write", {"path": "later"})
            )

    result = _LazyAgent().run()
    assert result.success is False


def test_direct_operation_helper_is_gated(gateway):
    install_default_gateway(gateway)
    tool = _SpyTool("shell_exec", ("code:execute",))
    result = execute_secured_tool(tool, {"command": "echo hi"}, agent_id="agent-x")
    assert result.success is False
    assert tool.calls == []


def test_explicit_gateway_is_used_over_default(tmp_path):
    from openjarvis.security.permission_gateway import PermissionGateway, RiskLevel

    strict = PermissionGateway(
        db_path=str(tmp_path / "strict.db"), auto_approve_max_risk=RiskLevel.READ_ONLY
    )
    relaxed = PermissionGateway(
        db_path=str(tmp_path / "relaxed.db"), auto_approve_max_risk=RiskLevel.HIGH
    )
    install_default_gateway(relaxed)
    try:
        tool = _SpyTool("web_search", ("network:fetch",))
        blocked = ToolExecutor([tool], action_gateway=strict).execute(
            _call("web_search", {"query": "x"})
        )
        assert blocked.success is False
        assert tool.calls == []
    finally:
        strict.close()
        relaxed.close()


def test_interactive_confirmation_cannot_approve_critical(gateway):
    install_default_gateway(gateway)
    tool = _SpyTool("shell_exec", ("code:execute",))
    executor = ToolExecutor(
        [tool],
        interactive=True,
        confirm_callback=lambda _prompt: True,
    )
    result = executor.execute(_call("shell_exec", {"command": "rm -rf /"}))
    assert result.success is False
    assert result.metadata["risk"] == "critical"
    assert tool.calls == []


def test_replayed_approval_does_not_execute_twice(gateway):
    install_default_gateway(gateway)
    tool = _SpyTool()
    executor = ToolExecutor([tool])

    first = executor.execute(_call("file_write", {"path": "a", "content": "x"}))
    assert first.success is False
    gateway.approve(first.metadata["approval_id"])

    second = executor.execute(_call("file_write", {"path": "a", "content": "x"}))
    third = executor.execute(_call("file_write", {"path": "a", "content": "x"}))
    assert second.success is True
    assert third.success is False
    assert len(tool.calls) == 1


def test_approval_is_bound_to_the_requesting_agent(gateway):
    install_default_gateway(gateway)
    tool = _SpyTool()
    agent_a = ToolExecutor([tool], agent_id="agent-a")
    agent_b = ToolExecutor([tool], agent_id="agent-b")

    request = agent_a.execute(_call("file_write", {"path": "a"}))
    gateway.approve(request.metadata["approval_id"])

    stolen = agent_b.execute(_call("file_write", {"path": "a"}))
    assert stolen.success is False
    assert tool.calls == []


def test_gateway_exception_denies_execution(gateway, monkeypatch):
    install_default_gateway(gateway)

    def boom(*_args, **_kwargs):
        raise RuntimeError("gateway exploded")

    monkeypatch.setattr(gateway, "authorize_tool_call", boom)
    tool = _SpyTool()
    result = ToolExecutor([tool]).execute(_call("file_write", {"path": "a"}))
    assert result.success is False
    assert "fail closed" in result.content
    assert tool.calls == []


def test_unknown_tool_is_not_silently_allowed(gateway):
    install_default_gateway(gateway)

    class _Unlisted(BaseTool):
        @property
        def spec(self) -> ToolSpec:
            return ToolSpec(name="brand_new_tool", description="")

        def execute(self, **params) -> ToolResult:  # noqa: ANN003
            return ToolResult(tool_name="brand_new_tool", content="ran")

    result = ToolExecutor([_Unlisted()]).execute(_call("brand_new_tool", {}))
    assert result.success is False
    assert result.metadata["risk"] == "medium"


def test_gateway_approval_satisfies_legacy_confirmation_flag(gateway):
    """An audited, single-use approval must not be blocked by the old boolean."""
    install_default_gateway(gateway)
    tool = _SpyTool("shell_exec", ("code:execute",), requires_confirmation=True)
    executor = ToolExecutor([tool])  # non-interactive, no confirm callback

    refused = executor.execute(_call("shell_exec", {"command": "echo hi"}))
    assert refused.success is False
    gateway.approve(refused.metadata["approval_id"])

    approved = executor.execute(_call("shell_exec", {"command": "echo hi"}))
    assert approved.success is True, approved.content
    assert len(tool.calls) == 1

    # The approval is spent, so the next call is refused again.
    replay = executor.execute(_call("shell_exec", {"command": "echo hi"}))
    assert replay.success is False


def test_confirmation_flag_still_blocks_without_gateway():
    tool = _SpyTool("shell_exec", ("code:execute",), requires_confirmation=True)
    result = ToolExecutor([tool]).execute(_call("shell_exec", {"command": "echo hi"}))
    assert result.success is False
    assert "requires confirmation" in result.content
    assert tool.calls == []


@pytest.mark.parametrize("tool_name", ["file_write", "apply_patch", "git_commit"])
def test_write_tools_require_approval(gateway, tool_name):
    decision = gateway.authorize_tool_call(tool_name, {"path": "a"})
    assert decision.allowed is False
    assert decision.requires_approval is True
