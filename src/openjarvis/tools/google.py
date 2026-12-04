"""Gateway-ready Google Workspace tools.

Each tool maps to one validated operation in :mod:`openjarvis.nico.google`.
Reads return bounded JSON documents. Writes (send, draft, reply, forward,
labels, Calendar create/update/delete, Drive upload/folder/rename/move/trash
and Tasks create/update/delete) are separate tools with their own risk tier and
confirmation requirement, so the permission gateway can approve or refuse each
one individually.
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
                document_to_dict(document, content_limit=1500) for document in documents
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
        detail = "accepted" if response.strip().lower() == "accept" else "declined"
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


class _GoogleActionTool(_GoogleTool):
    """Shared single-action execution and JSON result."""

    operation = ""

    def _run(self, call: Any) -> ToolResult:
        try:
            result = call()
        except (NicoGoogleError, RuntimeError, ValueError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=json.dumps(
                {"operation": self.operation, "status": "ok", "result": result},
                ensure_ascii=False,
            ),
            success=True,
            metadata={"operation": self.operation, **(result or {})},
        )


@ToolRegistry.register("google_gmail_send")
class GoogleGmailSendTool(_GoogleActionTool):
    """Send one email. Requires explicit approval."""

    tool_id = "google_gmail_send"
    operation = "gmail.send"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Send an email from the signed-in Gmail account. This delivers "
                "the message immediately and cannot be undone."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "to": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Recipient addresses.",
                    },
                    "subject": {"type": "string"},
                    "body": {"type": "string"},
                    "cc": {"type": "array", "items": {"type": "string"}},
                    "bcc": {"type": "array", "items": {"type": "string"}},
                    "html": {"type": "boolean", "default": False},
                },
                "required": ["to", "subject", "body"],
            },
            category="productivity",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._run(
            lambda: self._google().gmail_send(
                params.get("to"),
                params.get("subject", ""),
                params.get("body", ""),
                cc=params.get("cc"),
                bcc=params.get("bcc"),
                html=bool(params.get("html", False)),
            )
        )


@ToolRegistry.register("google_gmail_draft")
class GoogleGmailDraftTool(_GoogleActionTool):
    """Create a Gmail draft without sending it."""

    tool_id = "google_gmail_draft"
    operation = "gmail.draft"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description="Create a Gmail draft. Nothing is sent.",
            parameters={
                "type": "object",
                "properties": {
                    "to": {"type": "array", "items": {"type": "string"}},
                    "subject": {"type": "string"},
                    "body": {"type": "string"},
                    "cc": {"type": "array", "items": {"type": "string"}},
                    "bcc": {"type": "array", "items": {"type": "string"}},
                    "html": {"type": "boolean", "default": False},
                },
                "required": ["to", "subject", "body"],
            },
            category="productivity",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._run(
            lambda: self._google().gmail_draft(
                params.get("to"),
                params.get("subject", ""),
                params.get("body", ""),
                cc=params.get("cc"),
                bcc=params.get("bcc"),
                html=bool(params.get("html", False)),
            )
        )


@ToolRegistry.register("google_gmail_reply")
class GoogleGmailReplyTool(_GoogleActionTool):
    """Reply to one message in its thread."""

    tool_id = "google_gmail_reply"
    operation = "gmail.reply"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description="Reply to the sender of one Gmail message, keeping the thread.",
            parameters={
                "type": "object",
                "properties": {
                    "message_id": {"type": "string"},
                    "body": {"type": "string"},
                    "html": {"type": "boolean", "default": False},
                },
                "required": ["message_id", "body"],
            },
            category="productivity",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._run(
            lambda: self._google().gmail_reply(
                str(params.get("message_id", "")),
                params.get("body", ""),
                html=bool(params.get("html", False)),
            )
        )


@ToolRegistry.register("google_gmail_forward")
class GoogleGmailForwardTool(_GoogleActionTool):
    """Forward one message."""

    tool_id = "google_gmail_forward"
    operation = "gmail.forward"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description="Forward one Gmail message's text to new recipients.",
            parameters={
                "type": "object",
                "properties": {
                    "message_id": {"type": "string"},
                    "to": {"type": "array", "items": {"type": "string"}},
                    "body": {"type": "string"},
                },
                "required": ["message_id", "to"],
            },
            category="productivity",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._run(
            lambda: self._google().gmail_forward(
                str(params.get("message_id", "")),
                params.get("to"),
                body=str(params.get("body", "")),
            )
        )


@ToolRegistry.register("google_gmail_labels")
class GoogleGmailLabelsTool(_GoogleTool):
    """List Gmail labels."""

    tool_id = "google_gmail_labels"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description="List Gmail labels with their ids and types.",
            parameters={"type": "object", "properties": {}},
            category="productivity",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        try:
            labels = self._google().gmail_labels()
        except (NicoGoogleError, RuntimeError, ValueError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content="\n".join(f"{item['id']}\t{item['name']}" for item in labels),
            success=True,
            metadata={"count": len(labels), "labels": labels},
        )


@ToolRegistry.register("google_gmail_label")
class GoogleGmailLabelTool(_GoogleActionTool):
    """Add or remove one label on one message."""

    tool_id = "google_gmail_label"
    operation = "gmail.label"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description="Add or remove one Gmail label on one message.",
            parameters={
                "type": "object",
                "properties": {
                    "message_id": {"type": "string"},
                    "label_id": {"type": "string"},
                    "add": {"type": "boolean", "default": True},
                },
                "required": ["message_id", "label_id"],
            },
            category="productivity",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._run(
            lambda: self._google().gmail_label(
                str(params.get("message_id", "")),
                str(params.get("label_id", "")),
                add=bool(params.get("add", True)),
            )
        )


@ToolRegistry.register("google_calendar_create")
class GoogleCalendarCreateTool(_GoogleActionTool):
    """Create one Calendar event."""

    tool_id = "google_calendar_create"
    operation = "calendar.create"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Create a Google Calendar event from ISO 8601 start and end "
                "times, optionally inviting attendees."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "summary": {"type": "string"},
                    "start": {"type": "string", "description": "ISO 8601 start."},
                    "end": {"type": "string", "description": "ISO 8601 end."},
                    "description": {"type": "string"},
                    "location": {"type": "string"},
                    "attendees": {"type": "array", "items": {"type": "string"}},
                    "calendar_id": {"type": "string", "default": "primary"},
                    "timezone": {"type": "string", "default": "UTC"},
                },
                "required": ["summary", "start", "end"],
            },
            category="productivity",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._run(
            lambda: self._google().calendar_create(
                str(params.get("summary", "")),
                params.get("start"),
                params.get("end"),
                calendar_id=str(params.get("calendar_id", "primary") or "primary"),
                description=str(params.get("description", "")),
                location=str(params.get("location", "")),
                attendees=params.get("attendees"),
                timezone_name=str(params.get("timezone", "UTC") or "UTC"),
            )
        )


@ToolRegistry.register("google_calendar_update")
class GoogleCalendarUpdateTool(_GoogleActionTool):
    """Edit one Calendar event."""

    tool_id = "google_calendar_update"
    operation = "calendar.update"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Edit one Google Calendar event's title, time, description or location."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "event_id": {"type": "string"},
                    "summary": {"type": "string"},
                    "start": {"type": "string"},
                    "end": {"type": "string"},
                    "description": {"type": "string"},
                    "location": {"type": "string"},
                    "calendar_id": {"type": "string", "default": "primary"},
                    "timezone": {"type": "string", "default": "UTC"},
                },
                "required": ["event_id"],
            },
            category="productivity",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._run(
            lambda: self._google().calendar_update(
                str(params.get("event_id", "")),
                calendar_id=str(params.get("calendar_id", "primary") or "primary"),
                summary=params.get("summary"),
                start=params.get("start"),
                end=params.get("end"),
                description=params.get("description"),
                location=params.get("location"),
                timezone_name=str(params.get("timezone", "UTC") or "UTC"),
            )
        )


@ToolRegistry.register("google_calendar_delete")
class GoogleCalendarDeleteTool(_GoogleActionTool):
    """Cancel one Calendar event."""

    tool_id = "google_calendar_delete"
    operation = "calendar.delete"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description="Delete (cancel) one Google Calendar event.",
            parameters={
                "type": "object",
                "properties": {
                    "event_id": {"type": "string"},
                    "calendar_id": {"type": "string", "default": "primary"},
                },
                "required": ["event_id"],
            },
            category="productivity",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._run(
            lambda: self._google().calendar_delete(
                str(params.get("event_id", "")),
                calendar_id=str(params.get("calendar_id", "primary") or "primary"),
            )
        )


@ToolRegistry.register("google_calendar_availability")
class GoogleCalendarAvailabilityTool(_GoogleActionTool):
    """Check Calendar availability for a window."""

    tool_id = "google_calendar_availability"
    operation = "calendar.availability"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Check whether a time window is free across one or more calendars."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "start": {"type": "string"},
                    "end": {"type": "string"},
                    "calendar_ids": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["start", "end"],
            },
            category="productivity",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._run(
            lambda: self._google().calendar_availability(
                params.get("start"),
                params.get("end"),
                calendar_ids=params.get("calendar_ids"),
            )
        )


@ToolRegistry.register("google_drive_upload")
class GoogleDriveUploadTool(_GoogleActionTool):
    """Upload one text or file to Drive."""

    tool_id = "google_drive_upload"
    operation = "drive.upload"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Upload a new Drive file from text (content) or from a local "
                "file (path inside security.allowed_dirs). Max 25 MB."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Drive file name."},
                    "content": {"type": "string", "description": "Text content."},
                    "path": {"type": "string", "description": "Local file to upload."},
                    "mime_type": {"type": "string", "default": "text/plain"},
                    "parent_id": {"type": "string"},
                },
                "required": ["name"],
            },
            category="productivity",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        def call() -> Any:
            path = str(params.get("path", "") or "")
            if path:
                from pathlib import Path

                from openjarvis.security.file_policy import is_sensitive_file

                target = Path(path).expanduser().resolve()
                if is_sensitive_file(target):
                    raise NicoGoogleError("Refusing to upload a sensitive file.")
                if not target.is_file():
                    raise NicoGoogleError(f"Upload path is not a file: {target}")
                if target.stat().st_size > 25 * 1024 * 1024:
                    raise NicoGoogleError("Uploads are limited to 25 MB.")
                return self._google().drive_upload(
                    str(params.get("name", target.name)),
                    target.read_bytes(),
                    mime_type=str(params.get("mime_type", "application/octet-stream")),
                    parent_id=str(params.get("parent_id", "") or ""),
                    as_bytes=True,
                )
            return self._google().drive_upload(
                str(params.get("name", "")),
                params.get("content", ""),
                mime_type=str(params.get("mime_type", "text/plain")),
                parent_id=str(params.get("parent_id", "") or ""),
            )

        return self._run(call)


@ToolRegistry.register("google_drive_folder")
class GoogleDriveFolderTool(_GoogleActionTool):
    """Create a Drive folder."""

    tool_id = "google_drive_folder"
    operation = "drive.folder"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description="Create a folder in Google Drive.",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "parent_id": {"type": "string"},
                },
                "required": ["name"],
            },
            category="productivity",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._run(
            lambda: self._google().drive_create_folder(
                str(params.get("name", "")),
                parent_id=str(params.get("parent_id", "") or ""),
            )
        )


@ToolRegistry.register("google_drive_rename")
class GoogleDriveRenameTool(_GoogleActionTool):
    """Rename a Drive file."""

    tool_id = "google_drive_rename"
    operation = "drive.rename"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description="Rename one Google Drive file or folder.",
            parameters={
                "type": "object",
                "properties": {
                    "file_id": {"type": "string"},
                    "new_name": {"type": "string"},
                },
                "required": ["file_id", "new_name"],
            },
            category="productivity",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._run(
            lambda: self._google().drive_rename(
                str(params.get("file_id", "")), str(params.get("new_name", ""))
            )
        )


@ToolRegistry.register("google_drive_move")
class GoogleDriveMoveTool(_GoogleActionTool):
    """Move a Drive file."""

    tool_id = "google_drive_move"
    operation = "drive.move"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description="Move one Google Drive file into another folder.",
            parameters={
                "type": "object",
                "properties": {
                    "file_id": {"type": "string"},
                    "new_parent_id": {"type": "string"},
                    "old_parent_id": {"type": "string"},
                },
                "required": ["file_id", "new_parent_id"],
            },
            category="productivity",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._run(
            lambda: self._google().drive_move(
                str(params.get("file_id", "")),
                str(params.get("new_parent_id", "")),
                old_parent_id=str(params.get("old_parent_id", "") or ""),
            )
        )


@ToolRegistry.register("google_drive_trash")
class GoogleDriveTrashTool(_GoogleActionTool):
    """Move a Drive file to the trash."""

    tool_id = "google_drive_trash"
    operation = "drive.trash"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description="Move one Google Drive file to the trash (recoverable).",
            parameters={
                "type": "object",
                "properties": {"file_id": {"type": "string"}},
                "required": ["file_id"],
            },
            category="productivity",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._run(
            lambda: self._google().drive_trash(str(params.get("file_id", "")))
        )


@ToolRegistry.register("google_tasks_lists")
class GoogleTasksListsTool(_GoogleTool):
    """List Google Tasks lists."""

    tool_id = "google_tasks_lists"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description="List Google Tasks lists with their ids.",
            parameters={"type": "object", "properties": {}},
            category="productivity",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        try:
            lists = self._google().tasks_lists()
        except (NicoGoogleError, RuntimeError, ValueError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content="\n".join(f"{item['id']}\t{item['title']}" for item in lists),
            success=True,
            metadata={"count": len(lists), "lists": lists},
        )


@ToolRegistry.register("google_tasks_create")
class GoogleTasksCreateTool(_GoogleActionTool):
    """Create a Google Task."""

    tool_id = "google_tasks_create"
    operation = "tasks.create"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Create one Google Task with optional notes, a due date and a list."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "notes": {"type": "string"},
                    "due": {"type": "string", "description": "RFC 3339 date."},
                    "task_list": {"type": "string", "default": "@default"},
                },
                "required": ["title"],
            },
            category="productivity",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._run(
            lambda: self._google().tasks_create(
                str(params.get("title", "")),
                notes=str(params.get("notes", "")),
                due=str(params.get("due", "")),
                task_list=str(params.get("task_list", "@default") or "@default"),
            )
        )


@ToolRegistry.register("google_tasks_update")
class GoogleTasksUpdateTool(_GoogleActionTool):
    """Edit or complete a Google Task."""

    tool_id = "google_tasks_update"
    operation = "tasks.update"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Edit a Google Task's title, notes, due date or completion state."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "task_list": {"type": "string", "default": "@default"},
                    "title": {"type": "string"},
                    "notes": {"type": "string"},
                    "due": {"type": "string"},
                    "completed": {"type": "boolean"},
                },
                "required": ["task_id"],
            },
            category="productivity",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        completed = params.get("completed")
        return self._run(
            lambda: self._google().tasks_update(
                str(params.get("task_id", "")),
                task_list=str(params.get("task_list", "@default") or "@default"),
                title=params.get("title"),
                notes=params.get("notes"),
                due=params.get("due"),
                completed=bool(completed) if completed is not None else None,
            )
        )


@ToolRegistry.register("google_tasks_delete")
class GoogleTasksDeleteTool(_GoogleActionTool):
    """Delete a Google Task."""

    tool_id = "google_tasks_delete"
    operation = "tasks.delete"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description="Delete one Google Task permanently.",
            parameters={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "task_list": {"type": "string", "default": "@default"},
                },
                "required": ["task_id"],
            },
            category="productivity",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._run(
            lambda: self._google().tasks_delete(
                str(params.get("task_id", "")),
                task_list=str(params.get("task_list", "@default") or "@default"),
            )
        )


# Explicit list makes import-time registration obvious to tests and reviewers.
GOOGLE_TOOL_CLASSES = (
    GoogleGmailSearchTool,
    GoogleGmailArchiveTool,
    GoogleGmailTrashTool,
    GoogleGmailSendTool,
    GoogleGmailDraftTool,
    GoogleGmailReplyTool,
    GoogleGmailForwardTool,
    GoogleGmailLabelsTool,
    GoogleGmailLabelTool,
    GoogleCalendarUpcomingTool,
    GoogleCalendarSearchTool,
    GoogleCalendarRespondTool,
    GoogleCalendarCreateTool,
    GoogleCalendarUpdateTool,
    GoogleCalendarDeleteTool,
    GoogleCalendarAvailabilityTool,
    GoogleDriveSearchTool,
    GoogleDriveReadTool,
    GoogleDriveUploadTool,
    GoogleDriveFolderTool,
    GoogleDriveRenameTool,
    GoogleDriveMoveTool,
    GoogleDriveTrashTool,
    GoogleTasksListTool,
    GoogleTasksListsTool,
    GoogleTasksCreateTool,
    GoogleTasksUpdateTool,
    GoogleTasksDeleteTool,
)


def google_tools(service: Optional[NicoGoogle] = None) -> List[BaseTool]:
    """Return one instance of every Google tool."""
    return [tool_class(service=service) for tool_class in GOOGLE_TOOL_CLASSES]


__all__ = [
    "GOOGLE_TOOL_CLASSES",
    "GoogleCalendarAvailabilityTool",
    "GoogleCalendarCreateTool",
    "GoogleCalendarDeleteTool",
    "GoogleCalendarRespondTool",
    "GoogleCalendarSearchTool",
    "GoogleCalendarUpdateTool",
    "GoogleCalendarUpcomingTool",
    "GoogleDriveFolderTool",
    "GoogleDriveMoveTool",
    "GoogleDriveReadTool",
    "GoogleDriveRenameTool",
    "GoogleDriveSearchTool",
    "GoogleDriveTrashTool",
    "GoogleDriveUploadTool",
    "GoogleGmailArchiveTool",
    "GoogleGmailDraftTool",
    "GoogleGmailForwardTool",
    "GoogleGmailLabelTool",
    "GoogleGmailLabelsTool",
    "GoogleGmailReplyTool",
    "GoogleGmailSearchTool",
    "GoogleGmailSendTool",
    "GoogleGmailTrashTool",
    "GoogleTasksCreateTool",
    "GoogleTasksDeleteTool",
    "GoogleTasksListTool",
    "GoogleTasksListsTool",
    "GoogleTasksUpdateTool",
    "google_tools",
]
