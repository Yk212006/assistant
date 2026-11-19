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
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional

from openjarvis.connectors._stubs import Document

_MAX_QUERY_CHARS = 500
_MAX_ID_CHARS = 512
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_ID_CHARS = re.compile(r"^[A-Za-z0-9@._:#+-]+$")
_DRIVE_OPERATOR = re.compile(
    r"\b(?:name|fullText|mimeType|modifiedTime|parents|trashed)\s*(?:contains|=|<|>)",
    re.IGNORECASE,
)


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
                str(item)
                for item in value
                if isinstance(item, (str, int, float, bool))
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
        cleaned = _clean_id(
            event_id, prefix="gcalendar:", what="Calendar event id"
        )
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


__all__ = [
    "GoogleNotConnectedError",
    "NicoGoogle",
    "NicoGoogleError",
    "document_to_dict",
]
