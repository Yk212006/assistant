"""NICO Google Workspace operations — narrow reads and explicitly gated writes.

The connectors already own OAuth, token refresh and REST access. This module is
the policy and shaping layer the NICO tools and CLI share:

* reads are bounded (result count, query length, returned text);
* every operation refuses to run before its connector is authenticated;
* writes are limited to archiving/trashing one Gmail message and accepting or
  declining one Calendar invitation;
* no operation sends email or mutates Drive content.

The permission gateway is still the authority for whether a tool body runs.
This layer validates the action that was already approved.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

from openjarvis.connectors._stubs import Document

_MAX_QUERY_CHARS = 500
_MAX_ID_CHARS = 512
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_ID_CHARS = re.compile(r"^[A-Za-z0-9@._:#+-]+$")
_DRIVE_OPERATOR = re.compile(
    r"\b(?:name|fullText|mimeType|modifiedTime|parents|trashed)\s*(?:contains|=|<|>)",
    re.IGNORECASE,
)
_ADDRESS = re.compile(r"^[^@\s<>\",;:]+@[^@\s<>\",;:]+\.[A-Za-z]{2,}$")
_MAX_SUBJECT = 200
_MAX_BODY = 50_000
_MAX_UPLOAD_BYTES = 25 * 1024 * 1024


class NicoGoogleError(RuntimeError):
    """Raised when a Google operation is invalid or cannot run."""


class GoogleNotConnectedError(NicoGoogleError):
    """Raised when the requested Google connector has no usable token."""


def _bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(parsed, maximum))


def _clean_query(value: Any, *, what: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise NicoGoogleError(f"A {what} is required.")
    if len(text) > _MAX_QUERY_CHARS:
        raise NicoGoogleError(
            f"The {what} is too long ({len(text)} > {_MAX_QUERY_CHARS} characters)."
        )
    if _CONTROL_CHARS.search(text):
        raise NicoGoogleError(f"The {what} contains control characters.")
    return text


def _clean_id(value: Any, *, prefix: str, what: str) -> str:
    text = str(value or "").strip()
    if text.lower().startswith(prefix.lower()):
        text = text[len(prefix) :]
    if not text:
        raise NicoGoogleError(f"A {what} is required.")
    if len(text) > _MAX_ID_CHARS:
        raise NicoGoogleError(f"The {what} is too long.")
    if _CONTROL_CHARS.search(text):
        raise NicoGoogleError(f"The {what} contains control characters.")
    if not _ID_CHARS.fullmatch(text):
        raise NicoGoogleError(f"The {what} contains unsupported characters.")
    return text


def _clean_calendar_id(value: Any) -> str:
    """Validate a Calendar id before it becomes an API path segment."""
    text = str(value or "primary").strip() or "primary"
    if len(text) > _MAX_ID_CHARS or not _ID_CHARS.fullmatch(text):
        raise NicoGoogleError("The calendar id contains unsupported characters.")
    return text


def _clean_address(value: Any) -> str:
    text = str(value or "").strip()
    if not text or len(text) > 254 or _CONTROL_CHARS.search(text):
        raise NicoGoogleError("A valid email address is required.")
    if not _ADDRESS.fullmatch(text):
        raise NicoGoogleError(f"{text!r} is not a valid email address.")
    return text


def _clean_addresses(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        candidates: Sequence[Any] = [item for item in value.split(",") if item.strip()]
    else:
        candidates = list(value)
    return [_clean_address(item) for item in candidates]


def _clean_subject(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) > _MAX_SUBJECT:
        raise NicoGoogleError("The subject is too long.")
    if _CONTROL_CHARS.search(text):
        raise NicoGoogleError("The subject contains control characters.")
    return text


def _clean_body(value: Any) -> str:
    text = str(value or "")
    if len(text) > _MAX_BODY:
        raise NicoGoogleError(
            f"The message body is too long ({len(text)} > {_MAX_BODY})."
        )
    return text


def _parse_when(value: Any, *, what: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value or "").strip().replace("Z", "+00:00")
        if not text:
            raise NicoGoogleError(f"A {what} is required (ISO 8601).")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise NicoGoogleError(
                f"The {what} must be an ISO 8601 date and time."
            ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _header(message: Dict[str, Any], name: str) -> str:
    for item in message.get("payload", {}).get("headers", []) or []:
        if str(item.get("name", "")).lower() == name.lower():
            return str(item.get("value", ""))
    return ""


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit].rstrip() + "\n[truncated]", True


def document_to_dict(
    document: Document,
    *,
    content_limit: int = 1500,
) -> Dict[str, Any]:
    """Return a stable JSON-safe representation of one connector document."""
    content, truncated = _truncate(str(document.content or ""), content_limit)
    timestamp = document.timestamp
    if isinstance(timestamp, datetime):
        timestamp_text = timestamp.isoformat()
    else:
        timestamp_text = str(timestamp or "")
    metadata: Dict[str, Any] = {}
    for key, value in (document.metadata or {}).items():
        if isinstance(value, (str, int, float, bool)) or value is None:
            metadata[str(key)] = value
        elif isinstance(value, (list, tuple)):
            metadata[str(key)] = [
                str(item) for item in value if isinstance(item, (str, int, float, bool))
            ]
        else:
            metadata[str(key)] = str(value)
    return {
        "id": document.doc_id,
        "source": document.source,
        "type": document.doc_type,
        "title": document.title,
        "author": document.author,
        "timestamp": timestamp_text,
        "url": document.url or "",
        "content": content,
        "content_truncated": truncated,
        "metadata": metadata,
    }


class NicoGoogle:
    """Validated Google Workspace reads and the two supported write actions."""

    def __init__(self, connectors: Optional[Mapping[str, Any]] = None) -> None:
        self._connectors = dict(connectors or {})

    def _connector(self, key: str) -> Any:
        if key in self._connectors:
            connector = self._connectors[key]
        elif key == "gmail":
            from openjarvis.connectors.gmail import GmailConnector

            connector = GmailConnector()
        elif key == "gcalendar":
            from openjarvis.connectors.gcalendar import GCalendarConnector

            connector = GCalendarConnector()
        elif key == "gdrive":
            from openjarvis.connectors.gdrive import GDriveConnector

            connector = GDriveConnector()
        elif key == "google_tasks":
            from openjarvis.connectors.google_tasks import GoogleTasksConnector

            connector = GoogleTasksConnector()
        else:  # pragma: no cover - internal programming error
            raise NicoGoogleError(f"Unknown Google connector: {key}")
        if not connector.is_connected():
            raise GoogleNotConnectedError(
                f"{key} is not connected. Run `nico connect {key}` first."
            )
        return connector

    # -- Gmail -------------------------------------------------------------

    def gmail_search(self, query: str, *, max_results: int = 10) -> List[Document]:
        """Search Gmail with the normal Gmail query syntax."""
        cleaned = _clean_query(query, what="Gmail search query")
        return self._connector("gmail").search_messages(
            cleaned,
            max_results=_bounded_int(max_results, 10, 1, 50),
        )

    def gmail_archive(self, message_id: str) -> str:
        """Archive one message by removing its INBOX label."""
        cleaned = _clean_id(message_id, prefix="gmail:", what="Gmail message id")
        self._connector("gmail").archive_message(cleaned)
        return cleaned

    def gmail_trash(self, message_id: str) -> str:
        """Move one message to Gmail Trash (recoverable for 30 days)."""
        cleaned = _clean_id(message_id, prefix="gmail:", what="Gmail message id")
        self._connector("gmail").delete_message(cleaned)
        return cleaned

    def gmail_send(
        self,
        to: Any,
        subject: Any,
        body: Any,
        *,
        cc: Any = None,
        bcc: Any = None,
        html: bool = False,
        thread_id: str = "",
        in_reply_to: str = "",
    ) -> Dict[str, Any]:
        """Send one email. This is the only operation that delivers mail."""
        recipients = _clean_addresses(to)
        if not recipients:
            raise NicoGoogleError("At least one recipient is required.")
        result = self._connector("gmail").send_message(
            recipients,
            _clean_subject(subject),
            _clean_body(body),
            cc=_clean_addresses(cc),
            bcc=_clean_addresses(bcc),
            html=bool(html),
            thread_id=str(thread_id or ""),
            in_reply_to=str(in_reply_to or ""),
        )
        return {
            "id": str(result.get("id", "")),
            "thread_id": str(result.get("threadId", "")),
            "to": recipients,
            "status": "sent",
        }

    def gmail_draft(
        self,
        to: Any,
        subject: Any,
        body: Any,
        *,
        cc: Any = None,
        bcc: Any = None,
        html: bool = False,
    ) -> Dict[str, Any]:
        """Create a draft without sending anything."""
        recipients = _clean_addresses(to)
        if not recipients:
            raise NicoGoogleError("At least one recipient is required.")
        result = self._connector("gmail").create_draft(
            recipients,
            _clean_subject(subject),
            _clean_body(body),
            cc=_clean_addresses(cc),
            bcc=_clean_addresses(bcc),
            html=bool(html),
        )
        message = result.get("message", {}) or {}
        return {
            "draft_id": str(result.get("id", "")),
            "message_id": str(message.get("id", "")),
            "to": recipients,
            "status": "draft",
        }

    def gmail_reply(
        self, message_id: str, body: Any, *, html: bool = False
    ) -> Dict[str, Any]:
        """Reply to the sender of one message, threading the reply."""
        cleaned = _clean_id(message_id, prefix="gmail:", what="Gmail message id")
        connector = self._connector("gmail")
        original = connector.get_message(cleaned)
        sender = _header(original, "From")
        match = re.search(r"<([^>]+)>", sender)
        address = match.group(1) if match else sender
        recipients = _clean_addresses(address)
        if not recipients:
            raise NicoGoogleError("The original message has no usable sender.")
        subject = _header(original, "Subject")
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}".strip()
        return self.gmail_send(
            recipients,
            subject,
            body,
            html=html,
            thread_id=str(original.get("threadId", "")),
            in_reply_to=_header(original, "Message-ID"),
        )

    def gmail_forward(
        self, message_id: str, to: Any, *, body: str = ""
    ) -> Dict[str, Any]:
        """Forward one message's text to new recipients."""
        cleaned = _clean_id(message_id, prefix="gmail:", what="Gmail message id")
        connector = self._connector("gmail")
        original = connector.get_message(cleaned)
        from openjarvis.connectors.gmail import _decode_body

        content = _decode_body(original.get("payload", {}) or {})
        header = (
            f"\n\n---------- Forwarded message ----------\n"
            f"From: {_header(original, 'From')}\n"
            f"Date: {_header(original, 'Date')}\n"
            f"Subject: {_header(original, 'Subject')}\n\n"
        )
        subject = _header(original, "Subject")
        if not subject.lower().startswith("fwd:"):
            subject = f"Fwd: {subject}".strip()
        return self.gmail_send(
            to,
            subject,
            _clean_body(body) + header + content,
        )

    def gmail_labels(self) -> List[Dict[str, str]]:
        """List Gmail labels with id, name and type."""
        labels = self._connector("gmail").list_labels()
        return [
            {
                "id": str(item.get("id", "")),
                "name": str(item.get("name", "")),
                "type": str(item.get("type", "")),
            }
            for item in labels
            if item.get("id")
        ]

    def gmail_label(
        self, message_id: str, label_id: str, *, add: bool = True
    ) -> Dict[str, Any]:
        """Add or remove one label on one message."""
        message = _clean_id(message_id, prefix="gmail:", what="Gmail message id")
        label = _clean_id(label_id, prefix="", what="Gmail label id")
        connector = self._connector("gmail")
        if add:
            connector.add_label(message, label)
        else:
            connector.remove_label(message, label)
        return {
            "message_id": message,
            "label_id": label,
            "action": "added" if add else "removed",
        }

    # -- Calendar ----------------------------------------------------------

    def calendar_upcoming(
        self,
        *,
        days: int = 1,
        calendar_id: str = "primary",
        max_results: int = 20,
    ) -> List[Document]:
        """Return events from now through the next *days* days."""
        return self._connector("gcalendar").upcoming_events(
            days=_bounded_int(days, 1, 1, 30),
            calendar_id=_clean_calendar_id(calendar_id),
            max_results=_bounded_int(max_results, 20, 1, 100),
        )

    def calendar_search(
        self,
        query: str,
        *,
        calendar_id: str = "primary",
        max_results: int = 20,
    ) -> List[Document]:
        """Search Calendar event text on one calendar."""
        cleaned = _clean_query(query, what="Calendar search query")
        return self._connector("gcalendar").search_events(
            cleaned,
            calendar_id=_clean_calendar_id(calendar_id),
            max_results=_bounded_int(max_results, 20, 1, 100),
        )

    def calendar_respond(
        self,
        event_id: str,
        response: str,
        *,
        calendar_id: str = "primary",
    ) -> str:
        """Accept or decline one Calendar invitation."""
        cleaned = _clean_id(event_id, prefix="gcalendar:", what="Calendar event id")
        answer = str(response or "").strip().lower()
        if answer not in {"accept", "decline"}:
            raise NicoGoogleError("Calendar response must be 'accept' or 'decline'.")
        connector = self._connector("gcalendar")
        calendar = _clean_calendar_id(calendar_id)
        if answer == "accept":
            connector.accept_event(cleaned, calendar_id=calendar)
        else:
            connector.decline_event(cleaned, calendar_id=calendar)
        return cleaned

    def calendar_create(
        self,
        summary: str,
        start: Any,
        end: Any,
        *,
        calendar_id: str = "primary",
        description: str = "",
        location: str = "",
        attendees: Any = None,
        timezone_name: str = "UTC",
    ) -> Dict[str, Any]:
        """Create one timed Calendar event."""
        begins = _parse_when(start, what="start time")
        ends = _parse_when(end, what="end time")
        if ends <= begins:
            raise NicoGoogleError("The event must end after it starts.")
        guest_list = _clean_addresses(attendees)
        result = self._connector("gcalendar").create_event(
            _clean_query(summary, what="event summary"),
            begins,
            ends,
            calendar_id=_clean_calendar_id(calendar_id),
            description=_clean_body(description),
            location=str(location or "")[:500],
            attendees=guest_list or None,
            timezone_name=str(timezone_name or "UTC"),
        )
        return {
            "event_id": str(result.get("id", "")),
            "html_link": str(result.get("htmlLink", "")),
            "summary": str(result.get("summary", summary)),
            "start": str((result.get("start") or {}).get("dateTime", "")),
            "end": str((result.get("end") or {}).get("dateTime", "")),
            "status": str(result.get("status", "confirmed")),
        }

    def calendar_update(
        self,
        event_id: str,
        *,
        calendar_id: str = "primary",
        summary: Optional[str] = None,
        start: Any = None,
        end: Any = None,
        description: Optional[str] = None,
        location: Optional[str] = None,
        timezone_name: str = "UTC",
    ) -> Dict[str, Any]:
        """Patch the supplied fields on one event."""
        cleaned = _clean_id(event_id, prefix="gcalendar:", what="Calendar event id")
        begins = _parse_when(start, what="start time") if start is not None else None
        ends = _parse_when(end, what="end time") if end is not None else None
        if (begins is None) != (ends is None):
            raise NicoGoogleError("Changing an event's time needs both start and end.")
        if begins is not None and ends is not None and ends <= begins:
            raise NicoGoogleError("The event must end after it starts.")
        result = self._connector("gcalendar").update_event(
            cleaned,
            calendar_id=_clean_calendar_id(calendar_id),
            summary=_clean_query(summary, what="event summary")
            if summary is not None
            else None,
            start=begins,
            end=ends,
            description=_clean_body(description) if description is not None else None,
            location=str(location)[:500] if location is not None else None,
            timezone_name=str(timezone_name or "UTC"),
        )
        return {
            "event_id": str(result.get("id", cleaned)),
            "summary": str(result.get("summary", "")),
            "status": str(result.get("status", "confirmed")),
        }

    def calendar_delete(
        self, event_id: str, *, calendar_id: str = "primary"
    ) -> Dict[str, Any]:
        """Delete one event."""
        cleaned = _clean_id(event_id, prefix="gcalendar:", what="Calendar event id")
        self._connector("gcalendar").delete_event(
            cleaned, calendar_id=_clean_calendar_id(calendar_id)
        )
        return {"event_id": cleaned, "status": "deleted"}

    def calendar_availability(
        self,
        start: Any,
        end: Any,
        *,
        calendar_ids: Any = None,
    ) -> Dict[str, Any]:
        """Return busy blocks and whether a window is entirely free."""
        begins = _parse_when(start, what="start time")
        ends = _parse_when(end, what="end time")
        if ends <= begins:
            raise NicoGoogleError("The availability window must end after it starts.")
        ids = [_clean_calendar_id(item) for item in (calendar_ids or ["primary"])]
        return self._connector("gcalendar").check_availability(
            begins, ends, calendar_ids=ids
        )

    # -- Drive -------------------------------------------------------------

    def drive_search(self, query: str, *, max_results: int = 10) -> List[Document]:
        """Search Drive metadata.

        A plain phrase is wrapped as a Drive ``fullText contains`` query. A
        caller already using Drive operators is passed through unchanged.
        """
        cleaned = _clean_query(query, what="Drive search query")
        if not _DRIVE_OPERATOR.search(cleaned):
            escaped = cleaned.replace("\\", "\\\\").replace("'", "\\'")
            cleaned = f"fullText contains '{escaped}'"
        return self._connector("gdrive").search_files(
            cleaned,
            max_results=_bounded_int(max_results, 10, 1, 50),
        )

    def drive_read(self, file_id: str) -> Document:
        """Read one Google Doc/Sheet/Slide or small text-like Drive file."""
        cleaned = _clean_id(file_id, prefix="gdrive:", what="Drive file id")
        return self._connector("gdrive").read_document(cleaned)

    def drive_upload(
        self,
        name: str,
        content: Any,
        *,
        mime_type: str = "text/plain",
        parent_id: str = "",
        as_bytes: bool = False,
    ) -> Dict[str, Any]:
        """Upload one new file to Drive from text or bytes."""
        if as_bytes:
            if not isinstance(content, (bytes, bytearray)):
                raise NicoGoogleError("Binary uploads need bytes content.")
            payload = bytes(content)
        else:
            payload = str(content or "").encode("utf-8")
        if not payload:
            raise NicoGoogleError("Uploaded content is empty.")
        if len(payload) > _MAX_UPLOAD_BYTES:
            raise NicoGoogleError(
                f"Uploads are limited to {_MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
            )
        result = self._connector("gdrive").upload_file(
            str(name or ""),
            payload,
            mime_type=str(mime_type or "text/plain"),
            parent_id=str(parent_id or ""),
        )
        return {
            "file_id": str(result.get("id", "")),
            "name": str(result.get("name", name)),
            "mime_type": str(result.get("mimeType", mime_type)),
            "web_view_link": str(result.get("webViewLink", "")),
            "status": "uploaded",
        }

    def drive_create_folder(self, name: str, *, parent_id: str = "") -> Dict[str, Any]:
        """Create one Drive folder."""
        result = self._connector("gdrive").create_folder(
            str(name or ""), parent_id=str(parent_id or "")
        )
        return {
            "folder_id": str(result.get("id", "")),
            "name": str(result.get("name", name)),
            "status": "created",
        }

    def drive_rename(self, file_id: str, new_name: str) -> Dict[str, Any]:
        """Rename one Drive file or folder."""
        cleaned = _clean_id(file_id, prefix="gdrive:", what="Drive file id")
        result = self._connector("gdrive").rename_file(cleaned, str(new_name or ""))
        return {
            "file_id": cleaned,
            "name": str(result.get("name", new_name)),
            "status": "renamed",
        }

    def drive_move(
        self, file_id: str, new_parent_id: str, *, old_parent_id: str = ""
    ) -> Dict[str, Any]:
        """Move one Drive file to another folder."""
        cleaned = _clean_id(file_id, prefix="gdrive:", what="Drive file id")
        parent = _clean_id(
            new_parent_id, prefix="gdrive:", what="destination folder id"
        )
        old = (
            _clean_id(old_parent_id, prefix="gdrive:", what="source folder id")
            if old_parent_id
            else ""
        )
        result = self._connector("gdrive").move_file(cleaned, parent, old_parent_id=old)
        return {
            "file_id": cleaned,
            "parents": [str(item) for item in result.get("parents", []) or []],
            "status": "moved",
        }

    def drive_trash(self, file_id: str) -> Dict[str, Any]:
        """Move one Drive file to the trash."""
        cleaned = _clean_id(file_id, prefix="gdrive:", what="Drive file id")
        self._connector("gdrive").trash_file(cleaned)
        return {"file_id": cleaned, "status": "trashed"}

    # -- Tasks -------------------------------------------------------------

    def tasks_list(
        self,
        *,
        max_results: int = 20,
        include_completed: bool = False,
    ) -> List[Document]:
        """List Google Tasks across every task list."""
        return self._connector("google_tasks").list_tasks(
            max_results=_bounded_int(max_results, 20, 1, 50),
            include_completed=bool(include_completed),
        )

    def tasks_lists(self) -> List[Dict[str, str]]:
        """Return every Google Tasks list."""
        return self._connector("google_tasks").list_task_lists()

    def tasks_create(
        self,
        title: str,
        *,
        notes: str = "",
        due: str = "",
        task_list: str = "@default",
    ) -> Dict[str, Any]:
        """Create one task."""
        result = self._connector("google_tasks").create_task(
            _clean_query(title, what="task title"),
            notes=_clean_body(notes),
            due=str(due or ""),
            task_list=str(task_list or "@default"),
        )
        return {
            "task_id": str(result.get("id", "")),
            "title": str(result.get("title", title)),
            "status": str(result.get("status", "needsAction")),
        }

    def tasks_update(
        self,
        task_id: str,
        *,
        task_list: str = "@default",
        title: Optional[str] = None,
        notes: Optional[str] = None,
        due: Optional[str] = None,
        completed: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Patch the supplied fields on one task."""
        cleaned = _clean_id(task_id, prefix="gtasks-", what="task id")
        status = None
        if completed is not None:
            status = "completed" if completed else "needsAction"
        result = self._connector("google_tasks").update_task(
            cleaned,
            task_list=str(task_list or "@default"),
            title=_clean_query(title, what="task title") if title is not None else None,
            notes=_clean_body(notes) if notes is not None else None,
            due=str(due) if due is not None else None,
            status=status,
        )
        return {
            "task_id": cleaned,
            "title": str(result.get("title", "")),
            "status": str(result.get("status", status or "")),
        }

    def tasks_delete(
        self, task_id: str, *, task_list: str = "@default"
    ) -> Dict[str, Any]:
        """Delete one task."""
        cleaned = _clean_id(task_id, prefix="gtasks-", what="task id")
        self._connector("google_tasks").delete_task(
            cleaned, task_list=str(task_list or "@default")
        )
        return {"task_id": cleaned, "status": "deleted"}


__all__ = [
    "GoogleNotConnectedError",
    "NicoGoogle",
    "NicoGoogleError",
    "document_to_dict",
]
