"""Gateway-ready Google Workspace tools.

These tools are intentionally small: each one maps to a single validated
operation in :mod:`openjarvis.nico.google`. Reads return bounded JSON documents;
the only writes are archiving/trashing one Gmail message and accepting or
declining one Calendar invitation. No tool sends email or edits Drive files.
"""

from __future__ import annotations

import json
from typing import Any, List, Optional

from openjarvis.connectors._stubs import Document
from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.nico.google import (
    NicoGoogle,
    NicoGoogleError,
    document_to_dict,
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
                document_to_dict(document, content_limit=1500)
                for document in documents
            ],
        },
        ensure_ascii=False,
    )


def _document_payload(operation: str, document: Document) -> str:
    return json.dumps(
        {
            "operation": operation,
            "count": 1,
            "items": [document_to_dict(document, content_limit=12000)],
        },
        ensure_ascii=False,
    )


def _action_payload(operation: str, target: str, detail: str) -> str:
    return json.dumps(
        {
            "operation": operation,
            "status": "ok",
            "target": target,
            "detail": detail,
        },
        ensure_ascii=False,
    )


class _GoogleTool(BaseTool):
    """Shared service construction and error boundary."""

    is_local = False
    operation = ""

    def __init__(self, service: Optional[NicoGoogle] = None) -> None:
        self._service = service

    def _google(self) -> NicoGoogle:
        return self._service if self._service is not None else NicoGoogle()

    def _documents(self, call: Any, *, operation: str) -> ToolResult:
        try:
            documents = call()
        except (NicoGoogleError, RuntimeError, ValueError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=_documents_payload(operation, documents),
            success=True,
            metadata={"operation": operation, "count": len(documents)},
        )


@ToolRegistry.register("google_gmail_search")
class GoogleGmailSearchTool(_GoogleTool):
    """Search Gmail through the user's authenticated connector."""

    tool_id = "google_gmail_search"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Search Gmail using the normal Gmail query syntax, for example "
                "'from:alice subject:report is:unread'. Returns message ids, "
                "subjects, senders and bounded previews."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Gmail search query.",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum messages to return (1-50).",
                        "default": 10,
                    },
                },
                "required": ["query"],
            },
            category="productivity",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        query = str(params.get("query", ""))
        return self._documents(
            lambda: self._google().gmail_search(
                query,
                max_results=int(params.get("max_results", 10) or 10),
            ),
            operation="gmail.search",
        )


@ToolRegistry.register("google_gmail_archive")
class GoogleGmailArchiveTool(_GoogleTool):
    """Archive one Gmail message after explicit approval."""

    tool_id = "google_gmail_archive"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Archive one Gmail message by removing it from the Inbox. The "
                "message stays in All Mail and is not deleted."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "message_id": {
                        "type": "string",
                        "description": "Gmail message id (with or without gmail:).",
                    }
                },
                "required": ["message_id"],
            },
            category="productivity",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        target = str(params.get("message_id", ""))
        try:
            cleaned = self._google().gmail_archive(target)
        except (NicoGoogleError, RuntimeError, ValueError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=_action_payload("gmail.archive", cleaned, "archived"),
            success=True,
            metadata={"operation": "gmail.archive", "message_id": cleaned},
        )


@ToolRegistry.register("google_gmail_trash")
class GoogleGmailTrashTool(_GoogleTool):
    """Move one Gmail message to Trash after explicit approval."""

    tool_id = "google_gmail_trash"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Move one Gmail message to Trash. This is recoverable for about "
                "30 days, but it is a destructive mailbox action."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "message_id": {
                        "type": "string",
                        "description": "Gmail message id (with or without gmail:).",
                    }
                },
                "required": ["message_id"],
            },
            category="productivity",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        target = str(params.get("message_id", ""))
        try:
            cleaned = self._google().gmail_trash(target)
        except (NicoGoogleError, RuntimeError, ValueError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=_action_payload("gmail.trash", cleaned, "moved to Trash"),
            success=True,
            metadata={"operation": "gmail.trash", "message_id": cleaned},
        )


@ToolRegistry.register("google_calendar_upcoming")
class GoogleCalendarUpcomingTool(_GoogleTool):
    """List upcoming Calendar events."""

    tool_id = "google_calendar_upcoming"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "List upcoming Google Calendar events from now through the next "
                "number of days. Returns titles, times, locations and attendees."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "days": {
                        "type": "integer",
                        "description": "How many days ahead to look (1-30).",
                        "default": 1,
                    },
                    "calendar_id": {
                        "type": "string",
                        "description": "Calendar id. Defaults to primary.",
                        "default": "primary",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum events to return (1-100).",
                        "default": 20,
                    },
                },
                "required": [],
            },
            category="productivity",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._documents(
            lambda: self._google().calendar_upcoming(
                days=int(params.get("days", 1) or 1),
                calendar_id=str(params.get("calendar_id", "primary") or "primary"),
                max_results=int(params.get("max_results", 20) or 20),
            ),
            operation="calendar.upcoming",
        )


@ToolRegistry.register("google_calendar_search")
class GoogleCalendarSearchTool(_GoogleTool):
    """Search Calendar events by text."""

    tool_id = "google_calendar_search"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Search Google Calendar events by free text across titles, "
                "descriptions and locations."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Text to search for in events.",
                    },
                    "calendar_id": {
                        "type": "string",
                        "description": "Calendar id. Defaults to primary.",
                        "default": "primary",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum events to return (1-100).",
                        "default": 20,
                    },
                },
                "required": ["query"],
            },
            category="productivity",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        query = str(params.get("query", ""))
        return self._documents(
            lambda: self._google().calendar_search(
                query,
                calendar_id=str(params.get("calendar_id", "primary") or "primary"),
                max_results=int(params.get("max_results", 20) or 20),
            ),
            operation="calendar.search",
        )


@ToolRegistry.register("google_calendar_respond")
class GoogleCalendarRespondTool(_GoogleTool):
    """Accept or decline one Calendar invitation after approval."""

    tool_id = "google_calendar_respond"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Accept or decline one Google Calendar invitation for the signed-in "
                "user. This changes the event's attendee response status."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "event_id": {
                        "type": "string",
                        "description": "Event id (with or without gcalendar:).",
                    },
                    "response": {
                        "type": "string",
                        "enum": ["accept", "decline"],
                        "description": "Respond 'accept' or 'decline'.",
                    },
                    "calendar_id": {
                        "type": "string",
                        "description": "Calendar id. Defaults to primary.",
                        "default": "primary",
                    },
                },
                "required": ["event_id", "response"],
            },
            category="productivity",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        event_id = str(params.get("event_id", ""))
        response = str(params.get("response", ""))
        calendar_id = str(params.get("calendar_id", "primary") or "primary")
        try:
            cleaned = self._google().calendar_respond(
                event_id,
                response,
                calendar_id=calendar_id,
            )
        except (NicoGoogleError, RuntimeError, ValueError) as exc:
            return _error(self.tool_id, exc)
        detail = (
            "accepted"
            if response.strip().lower() == "accept"
            else "declined"
        )
        return ToolResult(
            tool_name=self.tool_id,
            content=_action_payload("calendar.respond", cleaned, detail),
            success=True,
            metadata={
                "operation": "calendar.respond",
                "event_id": cleaned,
                "response": response.strip().lower(),
            },
        )


@ToolRegistry.register("google_drive_search")
class GoogleDriveSearchTool(_GoogleTool):
    """Search Google Drive file metadata."""

    tool_id = "google_drive_search"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Search Google Drive. A plain phrase searches file contents; Drive "
                "operators such as \"name contains 'report'\" are passed through."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Plain text or a Drive search expression.",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum files to return (1-50).",
                        "default": 10,
                    },
                },
                "required": ["query"],
            },
            category="productivity",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        query = str(params.get("query", ""))
        return self._documents(
            lambda: self._google().drive_search(
                query,
                max_results=int(params.get("max_results", 10) or 10),
            ),
            operation="drive.search",
        )


@ToolRegistry.register("google_drive_read")
class GoogleDriveReadTool(_GoogleTool):
    """Read one text-like Google Drive file."""

    tool_id = "google_drive_read"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Read one Google Doc, Sheet, Slide or small text-like Drive file. "
                "Other binary types are refused."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "file_id": {
                        "type": "string",
                        "description": "Drive file id (with or without gdrive:).",
                    }
                },
                "required": ["file_id"],
            },
            category="productivity",
            timeout_seconds=60.0,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        file_id = str(params.get("file_id", ""))
        try:
            document = self._google().drive_read(file_id)
        except (NicoGoogleError, RuntimeError, ValueError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=_document_payload("drive.read", document),
            success=True,
            metadata={
                "operation": "drive.read",
                "count": 1,
                "file_id": document.doc_id.removeprefix("gdrive:"),
            },
        )


@ToolRegistry.register("google_tasks_list")
class GoogleTasksListTool(_GoogleTool):
    """List Google Tasks across every task list."""

    tool_id = "google_tasks_list"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "List Google Tasks with due dates, list names and completion state."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum tasks to return (1-50).",
                        "default": 20,
                    },
                    "include_completed": {
                        "type": "boolean",
                        "description": "Include completed tasks.",
                        "default": False,
                    },
                },
                "required": [],
            },
            category="productivity",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._documents(
            lambda: self._google().tasks_list(
                max_results=int(params.get("max_results", 20) or 20),
                include_completed=bool(params.get("include_completed", False)),
            ),
            operation="tasks.list",
        )


# Explicit list makes import-time registration obvious to tests and reviewers.
GOOGLE_TOOL_CLASSES = (
    GoogleGmailSearchTool,
    GoogleGmailArchiveTool,
    GoogleGmailTrashTool,
    GoogleCalendarUpcomingTool,
    GoogleCalendarSearchTool,
    GoogleCalendarRespondTool,
    GoogleDriveSearchTool,
    GoogleDriveReadTool,
    GoogleTasksListTool,
)


def google_tools(service: Optional[NicoGoogle] = None) -> List[BaseTool]:
    """Return one instance of every Google tool."""
    return [tool_class(service=service) for tool_class in GOOGLE_TOOL_CLASSES]


__all__ = [
    "GOOGLE_TOOL_CLASSES",
    "GoogleCalendarRespondTool",
    "GoogleCalendarSearchTool",
    "GoogleCalendarUpcomingTool",
    "GoogleDriveReadTool",
    "GoogleDriveSearchTool",
    "GoogleGmailArchiveTool",
    "GoogleGmailSearchTool",
    "GoogleGmailTrashTool",
    "GoogleTasksListTool",
    "google_tools",
]
