"""The sanctioned way for in-process code to run a tool outside an agent.

NICO has exactly one tool execution path so that risk classification,
capability checks, RBAC, approvals and audit cannot be skipped. Two helpers
used to call a tool body directly (``briefing.collect`` and the hybrid
search context), which meant a real tool ran with none of those gates. They
now dispatch through :class:`~openjarvis.tools._stubs.ToolExecutor` like every
other caller; this module keeps that path explicit, testable and greppable
instead of leaving an ad-hoc ``tool.execute()`` in feature code.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Dict, Optional

from openjarvis.core.types import ToolCall, ToolResult


def execute_tool(
    tool: Any,
    params: Optional[Dict[str, Any]] = None,
    *,
    agent_id: str = "internal",
    bus: Any = None,
) -> ToolResult:
    """Run one tool through the executor, with the request's gates applied."""
    from openjarvis.tools._stubs import ToolExecutor

    executor = ToolExecutor([tool], bus=bus, agent_id=agent_id)
    call = ToolCall(
        id=f"internal-{uuid.uuid4().hex[:8]}",
        name=tool.spec.name,
        arguments=json.dumps(params or {}, default=str),
    )
    return executor.execute(call)


__all__ = ["execute_tool"]
