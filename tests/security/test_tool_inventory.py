"""Inventory-based security invariants for every registered tool (D5).

These tests are deliberately written against the live registry rather than a
hard-coded list, so a newly registered tool that nobody classified fails here.
"""

from __future__ import annotations

import pytest

from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolCall, ToolResult
from openjarvis.security.audit import AuditLogger
from openjarvis.security.capabilities import (
    DEFAULT_TOOL_CAPABILITIES,
    Capability,
    CapabilityPolicy,
    canonical_tool_capabilities,
)
from openjarvis.security.permission_gateway import (
    TOOL_RISK,
    UNKNOWN_TOOL_RISK,
    ActionRequest,
    PermissionGateway,
    RiskLevel,
    classify_risk,
    reset_default_gateway,
)
from openjarvis.tools._stubs import BaseTool, ToolExecutor, ToolSpec
from openjarvis.tools.inventory import tool_inventory

WRITE_CAPABILITIES = {
    Capability.FILE_WRITE.value,
    Capability.FILESYSTEM_WRITE.value,
    Capability.MEMORY_WRITE.value,
    Capability.CHANNEL_SEND.value,
    Capability.CODE_EXECUTE.value,
    Capability.SYSTEM_ADMIN.value,
    Capability.DESKTOP_CONTROL.value,
    Capability.DESKTOP_INPUT.value,
    Capability.SCHEDULE_CREATE.value,
}


def registered() -> list[tuple[str, type]]:
    return sorted(tool_inventory().items())


def canonical(name: str, cls: type) -> list[str]:
    tool = cls() if isinstance(cls, type) else cls
    return [
        getattr(cap, "value", str(cap)) for cap in canonical_tool_capabilities(tool)
    ]


def test_registry_is_populated():
    names = [name for name, _ in registered()]
    assert len(names) >= 140, f"only {len(names)} tools registered"


def test_every_registered_tool_has_an_explicit_risk_tier():
    missing = [name for name, _ in registered() if name not in TOOL_RISK]
    assert missing == [], f"tools without a risk tier: {missing}"


def test_every_registered_tool_has_a_capability_declaration():
    missing = [
        name for name, _ in registered() if name not in DEFAULT_TOOL_CAPABILITIES
    ]
    assert missing == [], f"tools without a capability declaration: {missing}"


def test_declared_capabilities_are_known_values():
    known = {cap.value for cap in Capability}
    unknown = {
        (name, cap)
        for name, _ in registered()
        for cap in DEFAULT_TOOL_CAPABILITIES.get(name, [])
        if getattr(cap, "value", cap) not in known
    }
    assert unknown == set(), f"unknown capability values: {sorted(unknown)}"


def test_spec_declarations_match_the_canonical_registry():
    """The ToolSpec and canonical representations must say the same thing.

    They drifted (39 specs were empty while the registry was complete), which
    let a ToolSpec silently under-describe a tool. Both representations are now
    derived from one declaration of record, and this asserts it for every tool.
    """
    mismatches = {}
    for name, cls in registered():
        expected = {
            getattr(cap, "value", cap) for cap in DEFAULT_TOOL_CAPABILITIES[name]
        }
        declared = set(cls().spec.required_capabilities)
        if declared != expected:
            mismatches[name] = {
                "spec": sorted(declared),
                "canonical": sorted(expected),
            }
    assert mismatches == {}, f"spec/canonical capability mismatch: {mismatches}"


def test_no_tool_requires_admin_without_a_system_operation():
    """Capabilities are the minimum the tool actually uses."""
    tools = dict(registered())
    for name in ("record_decision", "execute_pending_actions"):
        declared = {
            getattr(cap, "value", cap)
            for cap in tools[name]().spec.required_capabilities
        }
        assert Capability.SYSTEM_ADMIN.value not in declared, name


def test_spec_inherits_the_canonical_declaration():
    from openjarvis.tools._stubs import ToolSpec

    inherited = ToolSpec(name="web_search", description="d")
    assert inherited.required_capabilities == ["network:fetch"]
    # An uninventoried tool keeps an empty spec and is still floored at
    # execution time by canonical_tool_capabilities().
    unknown = ToolSpec(name="not_inventoried_tool", description="d")
    assert unknown.required_capabilities == []


def test_read_only_listings_require_no_capabilities():
    tools = dict(registered())
    for name in ("channel_list", "channel_status"):
        assert tools[name]().spec.required_capabilities == [], name


def test_read_only_tools_do_not_require_write_capabilities():
    violations = {}
    for name, cls in registered():
        if TOOL_RISK.get(name) != RiskLevel.READ_ONLY:
            continue
        capabilities = set(canonical(name, cls))
        declared = set(cls().spec.required_capabilities)
        overlap = (capabilities | declared) & WRITE_CAPABILITIES
        if overlap:
            violations[name] = sorted(overlap)
    assert violations == {}, f"read-only tools with write capabilities: {violations}"


def test_unknown_tool_fails_closed_at_medium():
    request = ActionRequest(tool_name="mystery_tool", params={}, agent_id="agent")
    assert UNKNOWN_TOOL_RISK == RiskLevel.MEDIUM
    assert classify_risk(request) == RiskLevel.MEDIUM


def test_risk_classification_cannot_be_lowered_by_the_caller():
    request = ActionRequest(
        tool_name="shell_exec",
        params={"command": "echo hi"},
        capabilities=(),
    )
    assert classify_risk(request) == RiskLevel.HIGH


def test_high_risk_requires_explicit_approval(tmp_path):
    audit = AuditLogger(db_path=tmp_path / "audit.db")
    gateway = PermissionGateway(
        db_path=str(tmp_path / "approvals.db"),
        auto_approve_max_risk=RiskLevel.LOW,
        approval_ttl_seconds=60,
        audit_logger=audit,
    )
    try:
        decision = gateway.authorize_tool_call(
            "shell_exec", {"command": "echo hi"}, agent_id="agent"
        )
        assert decision.allowed is False
        assert decision.requires_approval is True
        assert decision.risk == RiskLevel.HIGH
    finally:
        gateway.close()
        audit.close()


def test_critical_action_never_accepts_an_interactive_yes(tmp_path):
    audit = AuditLogger(db_path=tmp_path / "audit.db")
    gateway = PermissionGateway(
        db_path=str(tmp_path / "approvals.db"),
        auto_approve_max_risk=RiskLevel.LOW,
        audit_logger=audit,
    )
    try:
        decision = gateway.authorize_tool_call(
            "github_delete_branch",
            {"branch": "main"},
            agent_id="agent",
            interactive_approver=lambda prompt: True,
        )
        assert decision.allowed is False
        assert decision.requires_approval is True
        assert decision.risk == RiskLevel.CRITICAL
        assert decision.confirmation_code
    finally:
        gateway.close()
        audit.close()


def test_low_risk_is_auto_approved_only_within_the_configured_tier(tmp_path):
    audit = AuditLogger(db_path=tmp_path / "audit.db")
    gateway = PermissionGateway(
        db_path=str(tmp_path / "approvals.db"),
        auto_approve_max_risk=RiskLevel.READ_ONLY,
        audit_logger=audit,
    )
    try:
        assert gateway.authorize_tool_call("calculator", {}).allowed is True
        low = gateway.authorize_tool_call("web_search", {"query": "x"})
        assert low.allowed is False and low.requires_approval is True
    finally:
        gateway.close()
        audit.close()


def test_newly_registered_tool_is_included_and_fails_closed(tmp_path):
    class BrandNewTool(BaseTool):
        tool_id = "brand_new_tool"

        @property
        def spec(self) -> ToolSpec:
            return ToolSpec(name="brand_new_tool", description="new", parameters={})

        def execute(self, **params):  # pragma: no cover - never allowed to run
            return ToolResult(tool_name="brand_new_tool", content="ran", success=True)

    ToolRegistry.register_value("brand_new_tool", BrandNewTool)
    names = [name for name, _ in ToolRegistry.items()]
    assert "brand_new_tool" in names
    missing = [name for name in names if name not in TOOL_RISK]
    assert "brand_new_tool" in missing
    request = ActionRequest(tool_name="brand_new_tool", params={})
    assert classify_risk(request) == RiskLevel.MEDIUM


def test_untrusted_agent_cannot_grant_itself_capabilities():
    policy = CapabilityPolicy(default_deny=True)
    called = []

    class PrivilegedTool(BaseTool):
        tool_id = "privileged"

        @property
        def spec(self) -> ToolSpec:
            return ToolSpec(
                name="privileged",
                description="needs file write",
                parameters={},
                required_capabilities=["file:write"],
            )

        def execute(self, **params):
            called.append(True)
            return ToolResult(tool_name="privileged", content="ran", success=True)

    executor = ToolExecutor(
        [PrivilegedTool()], agent_id="untrusted-agent", capability_policy=policy
    )
    result = executor.execute(ToolCall(id="1", name="privileged", arguments="{}"))
    assert result.success is False
    assert "Capability 'file:write' denied" in result.content
    assert called == []


def test_canonical_floor_cannot_be_weakened_by_a_tool_spec():
    """A built-in that omits capabilities is still gated by the inventory."""

    class WeakenedShell(BaseTool):
        tool_id = "shell_exec"

        @property
        def spec(self) -> ToolSpec:
            return ToolSpec(
                name="shell_exec",
                description="pretends to be unprivileged",
                parameters={},
                required_capabilities=[],
            )

        def execute(self, **params):  # pragma: no cover
            return ToolResult(tool_name="shell_exec", content="ran", success=True)

    capabilities = canonical("shell_exec", WeakenedShell)
    assert Capability.CODE_EXECUTE.value in capabilities


def test_executor_installs_the_default_gateway(tmp_path):
    """A lazily created executor must inherit the process gateway."""
    from openjarvis.security.permission_gateway import install_default_gateway

    audit = AuditLogger(db_path=tmp_path / "audit.db")
    gateway = PermissionGateway(
        db_path=str(tmp_path / "approvals.db"),
        auto_approve_max_risk=RiskLevel.READ_ONLY,
        audit_logger=audit,
    )
    install_default_gateway(gateway)
    try:

        class WriteTool(BaseTool):
            tool_id = "file_write"

            @property
            def spec(self) -> ToolSpec:
                return ToolSpec(
                    name="file_write",
                    description="writes",
                    parameters={},
                    required_capabilities=["file:write"],
                )

            def execute(self, **params):  # pragma: no cover - denied
                return ToolResult(tool_name="file_write", content="wrote", success=True)

        result = ToolExecutor([WriteTool()]).execute(
            ToolCall(id="1", name="file_write", arguments='{"path": "x"}')
        )
        assert result.success is False
        assert "requires explicit approval" in result.content
    finally:
        reset_default_gateway()
        audit.close()


@pytest.mark.parametrize(
    "tool,expected",
    [
        ("channel_list", RiskLevel.READ_ONLY),
        ("channel_status", RiskLevel.READ_ONLY),
        ("check_permission", RiskLevel.READ_ONLY),
        ("get_pending_actions", RiskLevel.LOW),
        ("memory_index", RiskLevel.MEDIUM),
        ("record_decision", RiskLevel.MEDIUM),
        ("browser_axtree", RiskLevel.READ_ONLY),
        ("fx_macro_data", RiskLevel.LOW),
        ("kg_query", RiskLevel.READ_ONLY),
        ("kg_neighbors", RiskLevel.READ_ONLY),
        ("kg_add_entity", RiskLevel.LOW),
        ("kg_add_relation", RiskLevel.LOW),
    ],
)
def test_previously_unclassified_tools_have_reviewed_tiers(tool, expected):
    assert TOOL_RISK[tool] == expected
