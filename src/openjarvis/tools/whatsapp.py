"""Gateway-ready WhatsApp tools.

Sending is high risk and requires explicit confirmation; the tool body runs
only after the permission gateway authorizes it. The status tool is read-only
and reports configuration without opening the bridge.
"""

from __future__ import annotations

import json
from typing import Any, Optional

from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.nico.whatsapp import NicoWhatsApp, NicoWhatsAppError
from openjarvis.tools._stubs import BaseTool, ToolSpec


def _error(tool_name: str, exc: Exception) -> ToolResult:
    return ToolResult(tool_name=tool_name, content=str(exc), success=False)


@ToolRegistry.register("whatsapp_status")
class WhatsAppStatusTool(BaseTool):
    """Report WhatsApp accounts and the contact allow-list."""

    tool_id = "whatsapp_status"
    is_local = True

    def __init__(self, service: Optional[NicoWhatsApp] = None) -> None:
        self._service = service

    def _whatsapp(self) -> NicoWhatsApp:
        return self._service if self._service is not None else NicoWhatsApp()

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Report whether WhatsApp is enabled, which accounts exist, "
                "whether each is connected, and which contacts are allow-listed."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
            category="channel",
        )

    def execute(self, **params: Any) -> ToolResult:
        try:
            payload = self._whatsapp().status()
        except (NicoWhatsAppError, RuntimeError, ValueError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=json.dumps(
                {"operation": "whatsapp.status", **payload},
                ensure_ascii=False,
            ),
            success=True,
            metadata={
                "operation": "whatsapp.status",
                "enabled": payload.get("enabled", False),
                "accounts": len(payload.get("accounts", [])),
            },
        )


@ToolRegistry.register("whatsapp_send")
class WhatsAppSendTool(BaseTool):
    """Send one WhatsApp message to an allow-listed contact after approval."""

    tool_id = "whatsapp_send"
    is_local = False

    def __init__(self, service: Optional[NicoWhatsApp] = None) -> None:
        self._service = service

    def _whatsapp(self) -> NicoWhatsApp:
        return self._service if self._service is not None else NicoWhatsApp()

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Send one WhatsApp text message from a configured account to an "
                "allow-listed contact. Sending is a public outbound action and "
                "requires explicit approval."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "account": {
                        "type": "string",
                        "description": "Configured WhatsApp account id.",
                        "default": "default",
                    },
                    "contact": {
                        "type": "string",
                        "description": "Phone number or individual WhatsApp JID.",
                    },
                    "message": {
                        "type": "string",
                        "description": "Message text (up to 4,096 characters).",
                    },
                },
                "required": ["contact", "message"],
            },
            category="channel",
            requires_confirmation=True,
            required_capabilities=["channel:send"],
        )

    def execute(self, **params: Any) -> ToolResult:
        try:
            result = self._whatsapp().send(
                str(params.get("account", "default") or "default"),
                str(params.get("contact", "")),
                str(params.get("message", "")),
            )
        except (NicoWhatsAppError, RuntimeError, ValueError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=json.dumps(
                {"operation": "whatsapp.send", "status": "ok", **result},
                ensure_ascii=False,
            ),
            success=True,
            metadata={
                "operation": "whatsapp.send",
                "account": result["account"],
                "contact": result["contact"],
            },
        )


WHATSAPP_TOOL_CLASSES = (WhatsAppStatusTool, WhatsAppSendTool)


__all__ = [
    "WHATSAPP_TOOL_CLASSES",
    "WhatsAppSendTool",
    "WhatsAppStatusTool",
]
