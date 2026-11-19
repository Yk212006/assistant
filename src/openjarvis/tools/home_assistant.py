"""Gateway-ready Home Assistant tools.

``home_assistant_status`` is read-only. ``home_assistant_control`` covers
routine devices at medium risk; ``home_assistant_lock`` is the only path to
locks and alarm panels and is high risk. Both write tools require explicit
confirmation.
"""

from __future__ import annotations

import json
from typing import Any, List, Optional

from openjarvis.connectors._stubs import Document
from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.nico.google import document_to_dict
from openjarvis.nico.home_assistant import (
    NicoHomeAssistant,
    NicoHomeAssistantError,
)
from openjarvis.tools._stubs import BaseTool, ToolSpec


def _error(tool_name: str, exc: Exception) -> ToolResult:
    return ToolResult(tool_name=tool_name, content=str(exc), success=False)


def _documents_payload(operation: str, documents: List[Document]) -> str:
    return json.dumps(
        {
            "operation": operation,
            "count": len(documents),
            "items": [
                document_to_dict(document, content_limit=1200)
                for document in documents
            ],
        },
        ensure_ascii=False,
    )


class _HomeAssistantTool(BaseTool):
    """Shared service construction and error boundary."""

    is_local = False
    operation = ""

    def __init__(self, service: Optional[NicoHomeAssistant] = None) -> None:
        self._service = service

    def _home(self) -> NicoHomeAssistant:
        return (
            self._service
            if self._service is not None
            else NicoHomeAssistant()
        )

    def _documents(self, call: Any, *, operation: str) -> ToolResult:
        try:
            documents = call()
        except (NicoHomeAssistantError, RuntimeError, ValueError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=_documents_payload(operation, documents),
            success=True,
            metadata={"operation": operation, "count": len(documents)},
        )


@ToolRegistry.register("home_assistant_status")
class HomeAssistantStatusTool(_HomeAssistantTool):
    """List or filter Home Assistant entity states."""

    tool_id = "home_assistant_status"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "List Home Assistant entity states, optionally filtered by "
                "domain (for example 'light') or by text matching the entity "
                "id, friendly name or state. Never changes anything."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "domain": {
                        "type": "string",
                        "description": "Optional domain such as light or sensor.",
                        "default": "",
                    },
                    "query": {
                        "type": "string",
                        "description": "Optional text to match.",
                        "default": "",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum entities to return (1-200).",
                        "default": 100,
                    },
                },
                "required": [],
            },
            category="home",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._documents(
            lambda: self._home().states(
                domain=str(params.get("domain", "") or ""),
                query=str(params.get("query", "") or ""),
                max_results=params.get("max_results", 100),
            ),
            operation="home.states",
        )


@ToolRegistry.register("home_assistant_control")
class HomeAssistantControlTool(_HomeAssistantTool):
    """Control routine Home Assistant devices after approval."""

    tool_id = "home_assistant_control"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Call a routine Home Assistant service on one entity: lights, "
                "switches, input booleans, fans, media players, covers, climate, "
                "scenes and scripts. Locks and alarm panels are refused here; "
                "use home_assistant_lock."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "entity_id": {
                        "type": "string",
                        "description": "Entity id such as light.kitchen.",
                    },
                    "service": {
                        "type": "string",
                        "description": "Service name such as turn_on.",
                    },
                    "data": {
                        "type": "object",
                        "description": (
                            "Optional bounded service data, for example "
                            "{\"brightness\": 120} or {\"temperature\": 21}."
                        ),
                        "additionalProperties": True,
                        "default": {},
                    },
                },
                "required": ["entity_id", "service"],
            },
            category="home",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._documents(
            lambda: self._home().control(
                str(params.get("entity_id", "")),
                str(params.get("service", "")),
                params.get("data"),
            ),
            operation="home.control",
        )


@ToolRegistry.register("home_assistant_lock")
class HomeAssistantLockTool(_HomeAssistantTool):
    """Lock, unlock or arm/disarm after high-risk approval."""

    tool_id = "home_assistant_lock"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Lock or unlock a door lock, or arm/disarm an alarm panel. This "
                "is a high-risk physical action. Lock codes are never accepted "
                "or stored."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "entity_id": {
                        "type": "string",
                        "description": "Entity id such as lock.front_door.",
                    },
                    "service": {
                        "type": "string",
                        "description": (
                            "Service name such as lock, unlock, alarm_arm_away "
                            "or alarm_disarm."
                        ),
                    },
                },
                "required": ["entity_id", "service"],
            },
            category="home",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._documents(
            lambda: self._home().control(
                str(params.get("entity_id", "")),
                str(params.get("service", "")),
                None,
                secure=True,
            ),
            operation="home.secure",
        )


HOME_ASSISTANT_TOOL_CLASSES = (
    HomeAssistantStatusTool,
    HomeAssistantControlTool,
    HomeAssistantLockTool,
)


def home_assistant_tools(
    service: Optional[NicoHomeAssistant] = None,
) -> List[BaseTool]:
    """Return one instance of every Home Assistant tool."""
    return [tool_class(service=service) for tool_class in HOME_ASSISTANT_TOOL_CLASSES]


__all__ = [
    "HOME_ASSISTANT_TOOL_CLASSES",
    "HomeAssistantControlTool",
    "HomeAssistantLockTool",
    "HomeAssistantStatusTool",
    "home_assistant_tools",
]
