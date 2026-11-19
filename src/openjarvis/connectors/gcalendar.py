"""Google Calendar connector — event sync via the Calendar REST API v3.

Uses OAuth 2.0 tokens stored locally (see :mod:`openjarvis.connectors.oauth`).
All network calls are isolated in module-level functions (``_gcal_api_*``)
to make them trivially mockable in tests.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional

import httpx

from openjarvis.connectors._stubs import BaseConnector, Document, SyncStatus
from openjarvis.connectors.google_auth import call_with_refresh
from openjarvis.connectors.oauth import (
    GOOGLE_ALL_SCOPES,
    build_google_auth_url,
    delete_tokens,
    load_tokens,
    resolve_google_credentials,
    save_tokens,
)
from openjarvis.core.config import DEFAULT_CONFIG_DIR
from openjarvis.core.registry import ConnectorRegistry
from openjarvis.tools._stubs import ToolSpec

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_GCAL_API_BASE = "https://www.googleapis.com/calendar/v3"
_GCAL_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
_DEFAULT_CREDENTIALS_PATH = str(DEFAULT_CONFIG_DIR / "connectors" / "gcalendar.json")

# ---------------------------------------------------------------------------
# Module-level API functions (easy to patch in tests)
# ---------------------------------------------------------------------------


def _gcal_api_user_email(token: str) -> str:
    """Return the authenticated user's email via the Google userinfo endpoint."""
    try:
        resp = httpx.get(
            "https://www.googleapis.com/oauth2/v2/userinfo",
            headers={"Authorization": f"Bearer {token}"},
            timeout=10.0,
        )
        resp.raise_for_status()
        return resp.json().get("email", "")
    except Exception:
        return ""


def _gcal_api_event_get(token: str, calendar_id: str, event_id: str) -> Dict[str, Any]:
    """Fetch a single calendar event resource."""
    resp = httpx.get(
        f"{_GCAL_API_BASE}/calendars/{calendar_id}/events/{event_id}",
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )
    resp.raise_for_status()
    return resp.json()


def _gcal_api_event_patch(
    token: str,
    calendar_id: str,
    event_id: str,
    body: Dict[str, Any],
) -> Dict[str, Any]:
    """Patch a calendar event with a partial update body."""
    resp = httpx.patch(
        f"{_GCAL_API_BASE}/calendars/{calendar_id}/events/{event_id}",
        headers={"Authorization": f"Bearer {token}"},
        json=body,
        timeout=30.0,
    )
    resp.raise_for_status()
    return resp.json()


def _gcal_api_event_insert(
    token: str, calendar_id: str, body: Dict[str, Any]
) -> Dict[str, Any]:
    """Create one calendar event."""
    resp = httpx.post(
        f"{_GCAL_API_BASE}/calendars/{calendar_id}/events",
        headers={"Authorization": f"Bearer {token}"},
        json=body,
        timeout=30.0,
    )
    resp.raise_for_status()
    return resp.json()


def _gcal_api_event_delete(token: str, calendar_id: str, event_id: str) -> None:
    """Delete one calendar event."""
    resp = httpx.delete(
        f"{_GCAL_API_BASE}/calendars/{calendar_id}/events/{event_id}",
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )
    resp.raise_for_status()


def _gcal_api_freebusy(
    token: str,
    time_min: str,
    time_max: str,
    calendar_ids: List[str],
) -> Dict[str, Any]:
    """Ask Calendar for busy blocks in a window."""
    resp = httpx.post(
        f"{_GCAL_API_BASE}/freeBusy",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "timeMin": time_min,
            "timeMax": time_max,
            "items": [{"id": item} for item in calendar_ids],
        },
        timeout=30.0,
    )
    resp.raise_for_status()
    return resp.json()


def _gcal_api_calendars_list(token: str) -> Dict[str, Any]:
    """Call the Calendar ``calendarList.list`` endpoint.

    Parameters
    ----------
    token:
        OAuth access token.

    Returns
    -------
    dict
        Raw API response containing an ``items`` list of calendar resources.
    """
    resp = httpx.get(
        f"{_GCAL_API_BASE}/users/me/calendarList",
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )
    resp.raise_for_status()
    return resp.json()


def _gcal_api_events_list(
    token: str,
    calendar_id: str,
    *,
    page_token: Optional[str] = None,
    time_min: Optional[str] = None,
    time_max: Optional[str] = None,
    query: Optional[str] = None,
    max_results: int = 250,
) -> Dict[str, Any]:
    """Call the Calendar ``events.list`` endpoint for a single calendar.

    Parameters
    ----------
    token:
        OAuth access token.
    calendar_id:
        Calendar identifier (e.g. ``"primary"``).
    page_token:
        Pagination token from a previous response's ``nextPageToken``.
    time_min:
        Lower bound (exclusive) for an event's end time (RFC3339 timestamp).
        When omitted the API returns all events.

    Returns
    -------
    dict
        Raw API response containing an ``items`` list and optional
        ``nextPageToken``.
    """
    params: Dict[str, Any] = {
        "singleEvents": "true",
        "orderBy": "startTime",
        "maxResults": max(1, min(int(max_results), 2500)),
    }
    if page_token:
        params["pageToken"] = page_token
    if time_min:
        params["timeMin"] = time_min
    if time_max:
        params["timeMax"] = time_max
    if query:
        params["q"] = query

    resp = httpx.get(
        f"{_GCAL_API_BASE}/calendars/{calendar_id}/events",
        headers={"Authorization": f"Bearer {token}"},
        params=params,
        timeout=30.0,
    )
    resp.raise_for_status()
    return resp.json()


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------


def _format_event(event: Dict[str, Any]) -> str:
    """Return a human-readable text representation of a calendar event.

    Parameters
    ----------
    event:
        Raw event resource dict from the Calendar API.

    Returns
    -------
    str
        Multi-line formatted text suitable for indexing.
    """
    lines: List[str] = []

    summary = event.get("summary", "(No title)")
    lines.append(f"Title: {summary}")

    # When
    start = event.get("start", {})
    end = event.get("end", {})
    start_str = start.get("dateTime") or start.get("date", "")
    end_str = end.get("dateTime") or end.get("date", "")
    if start_str or end_str:
        lines.append(f"When: {start_str} – {end_str}")

    # Location
    location = event.get("location", "")
    if location:
        lines.append(f"Location: {location}")

    # Organizer
    organizer = event.get("organizer", {})
    organizer_name = organizer.get("displayName") or organizer.get("email", "")
    if organizer_name:
        lines.append(f"Organizer: {organizer_name}")

    # Attendees
    attendees: List[Dict[str, Any]] = event.get("attendees", [])
    if attendees:
        attendee_names = [a.get("displayName") or a.get("email", "") for a in attendees]
        lines.append(f"Attendees: {', '.join(attendee_names)}")

    # Description
    description = event.get("description", "")
    if description:
        lines.append(f"Description: {description}")

    return "\n".join(lines)


def _parse_event_timestamp(event: Dict[str, Any]) -> datetime:
    """Extract the start datetime from an event resource.

    Falls back to :func:`datetime.now` if the field is missing or unparseable.
    """
    start = event.get("start", {})
    date_time_str: str = start.get("dateTime", "")
    date_str: str = start.get("date", "")
    if not date_time_str and not date_str:
        return datetime.now()
    try:
        # RFC3339 — Python 3.11+ fromisoformat handles the trailing 'Z'.
        # For older versions we replace 'Z' with '+00:00'.
        normalized = (date_time_str or date_str).replace("Z", "+00:00")
        return datetime.fromisoformat(normalized)
    except (ValueError, TypeError):
        return datetime.now()


def _event_document(event: Dict[str, Any], calendar_id: str) -> Document:
    """Build the canonical document for one Calendar event resource."""
    evt_id: str = event.get("id", "")
    summary: str = event.get("summary", "")
    organizer: Dict[str, Any] = event.get("organizer", {})
    organizer_email: str = organizer.get("email", "")
    attendees: List[Dict[str, Any]] = event.get("attendees", [])
    participant_emails: List[str] = [
        item.get("email", "") for item in attendees if item.get("email")
    ]
    self_status = ""
    for attendee in attendees:
        if attendee.get("self"):
            self_status = attendee.get("responseStatus", "")
            break
    return Document(
        doc_id=f"gcalendar:{evt_id}",
        source="gcalendar",
        doc_type="event",
        content=_format_event(event),
        title=summary,
        author=organizer_email,
        participants=participant_emails,
        timestamp=_parse_event_timestamp(event),
        url=event.get("htmlLink"),
        metadata={
            "calendar_id": calendar_id,
            "event_id": evt_id,
            "response_status": self_status,
        },
    )


def _rfc3339(value: datetime) -> str:
    """Format a datetime as an RFC3339 UTC timestamp accepted by Calendar."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# GCalendarConnector
# ---------------------------------------------------------------------------


@ConnectorRegistry.register("gcalendar")
class GCalendarConnector(BaseConnector):
    """Connector that syncs events from Google Calendar via the REST API v3.

    Authentication is handled through Google OAuth 2.0.  Tokens are stored
    locally in a JSON credentials file.

    Parameters
    ----------
    credentials_path:
        Path to the JSON file where OAuth tokens are stored.  Defaults to
        ``~/.openjarvis/connectors/gcalendar.json``.
    """

    connector_id = "gcalendar"
    display_name = "Google Calendar"
    auth_type = "oauth"

    def __init__(self, credentials_path: str = "") -> None:
        self._credentials_path = resolve_google_credentials(
            credentials_path or _DEFAULT_CREDENTIALS_PATH
        )
        self._items_synced: int = 0
        self._items_total: int = 0
        self._last_sync: Optional[datetime] = None
        self._last_cursor: Optional[str] = None

    # ------------------------------------------------------------------
    # BaseConnector interface
    # ------------------------------------------------------------------

    def is_connected(self) -> bool:
        """Return ``True`` if a credentials file with a valid access token exists."""
        tokens = load_tokens(self._credentials_path)
        if tokens is None:
            return False
        # Must have an actual access_token, not just a client_id
        return bool(tokens.get("access_token") or tokens.get("token"))

    def disconnect(self) -> None:
        """Delete the stored credentials file."""
        delete_tokens(self._credentials_path)

    def auth_url(self) -> str:
        """Return a Google OAuth consent URL requesting ``calendar.readonly`` scope."""
        tokens = load_tokens(self._credentials_path)
        client_id = ""
        if tokens:
            client_id = tokens.get("client_id", "")
        if not client_id:
            return "https://console.cloud.google.com/apis/credentials"
        return build_google_auth_url(
            client_id=client_id,
            scopes=GOOGLE_ALL_SCOPES,
        )

    def handle_callback(self, code: str) -> None:
        """Handle the OAuth callback.

        If *code* looks like a ``client_id:client_secret`` pair (containing
        ``.apps.googleusercontent.com``), persist the client credentials only.
        The browser consent + code→token exchange is owned by the in-process
        server flow (``/v1/connectors/{id}/oauth/start`` → ``/oauth/callback``),
        which writes the real ``access_token`` to every Google credential file.

        The previous daemon-thread browser flow (its own ``localhost:8789``
        callback server) failed silently in the bundled desktop context and is
        intentionally removed here (issue #512).

        Any other *code* is treated as a raw token / auth code.
        """
        code = code.strip()
        if ":" in code and ".apps.googleusercontent.com" in code:
            client_id, client_secret = code.split(":", 1)
            save_tokens(
                self._credentials_path,
                {
                    "client_id": client_id.strip(),
                    "client_secret": client_secret.strip(),
                },
            )
        else:
            # Raw token or auth code
            save_tokens(self._credentials_path, {"token": code})

    def sync(
        self,
        *,
        since: Optional[datetime] = None,
        cursor: Optional[str] = None,
    ) -> Iterator[Document]:
        """Yield :class:`Document` objects for Google Calendar events.

        Fetches all calendars from the calendarList endpoint, then paginates
        through each calendar's events.

        Parameters
        ----------
        since:
            Only return events starting after this datetime.  Defaults to
            24 hours ago when ``None``.
        cursor:
            ``nextPageToken`` from a previous sync to resume pagination.
        """
        tokens = load_tokens(self._credentials_path)
        if not tokens:
            return
        if not tokens.get("access_token") and not tokens.get("token"):
            return

        # Fetch list of calendars. call_with_refresh wraps the token read so
        # an expired access_token triggers a one-shot refresh + retry instead
        # of bubbling up a 401.
        calendars_resp = call_with_refresh(
            _gcal_api_calendars_list, self._credentials_path
        )
        calendars: List[Dict[str, Any]] = calendars_resp.get("items", [])

        # Default to 24 hours ago so we don't dump the entire calendar history
        if since is None:
            since = datetime.now() - timedelta(days=1)
        time_min = since.strftime("%Y-%m-%dT%H:%M:%SZ")

        synced = 0

        for calendar in calendars:
            calendar_id: str = calendar.get("id", "")
            if not calendar_id:
                continue

            page_token: Optional[str] = cursor

            while True:
                try:
                    events_resp = call_with_refresh(
                        _gcal_api_events_list,
                        self._credentials_path,
                        calendar_id,
                        page_token=page_token,
                        time_min=time_min,
                    )
                except httpx.HTTPStatusError:
                    break
                events: List[Dict[str, Any]] = events_resp.get("items", [])

                for event in events:
                    if not event.get("id"):
                        continue
                    doc = _event_document(event, calendar_id)
                    synced += 1
                    yield doc

                next_page: Optional[str] = events_resp.get("nextPageToken")
                if not next_page:
                    self._last_cursor = None
                    break
                page_token = next_page
                self._last_cursor = next_page

        self._items_synced = synced
        self._last_sync = datetime.now()

    def _get_token(self) -> str:
        tokens = load_tokens(self._credentials_path)
        if not tokens:
            raise RuntimeError("Google Calendar not authenticated")
        token = tokens.get("access_token", tokens.get("token", ""))
        if not token:
            raise RuntimeError("Google Calendar token missing")
        return token

    def list_events(
        self,
        *,
        calendar_id: str = "primary",
        time_min: Optional[datetime] = None,
        time_max: Optional[datetime] = None,
        query: str = "",
        max_results: int = 20,
    ) -> List[Document]:
        """Return a bounded, optionally time-bounded event list.

        This is the read operation behind NICO's Calendar tools. It uses the
        same API helper and document schema as bulk sync.
        """
        if not self.is_connected():
            raise RuntimeError(
                "Google Calendar is not authenticated. "
                "Run `nico connect gcalendar` first."
            )
        limit = max(1, min(int(max_results), 250))
        response = call_with_refresh(
            _gcal_api_events_list,
            self._credentials_path,
            calendar_id,
            time_min=_rfc3339(time_min) if time_min else None,
            time_max=_rfc3339(time_max) if time_max else None,
            query=str(query or "").strip() or None,
            max_results=limit,
        )
        documents: List[Document] = []
        for event in response.get("items", []):
            if not event.get("id"):
                continue
            documents.append(_event_document(event, calendar_id))
            if len(documents) >= limit:
                break
        return documents

    def upcoming_events(
        self,
        *,
        days: int = 1,
        calendar_id: str = "primary",
        max_results: int = 20,
    ) -> List[Document]:
        """Return events from now through the next *days* days."""
        span = max(1, min(int(days), 30))
        now = datetime.now(timezone.utc)
        return self.list_events(
            calendar_id=calendar_id,
            time_min=now,
            time_max=now + timedelta(days=span),
            max_results=max_results,
        )

    def search_events(
        self,
        query: str,
        *,
        calendar_id: str = "primary",
        max_results: int = 20,
    ) -> List[Document]:
        """Search one calendar's events by free-text query."""
        cleaned = str(query or "").strip()
        if not cleaned:
            raise ValueError("A Calendar search query is required.")
        return self.list_events(
            calendar_id=calendar_id,
            query=cleaned,
            max_results=max_results,
        )

    def create_event(
        self,
        summary: str,
        start: datetime,
        end: datetime,
        *,
        calendar_id: str = "primary",
        description: str = "",
        location: str = "",
        attendees: Optional[List[str]] = None,
        timezone_name: str = "UTC",
    ) -> Dict[str, Any]:
        """Create one timed event and return the API resource.

        The NICO layer validates the summary, times and attendee addresses
        before this method is reached.
        """
        if end <= start:
            raise ValueError("An event must end after it starts")
        if not str(summary or "").strip():
            raise ValueError("An event summary is required")
        body: Dict[str, Any] = {
            "summary": str(summary).strip(),
            "start": {"dateTime": _rfc3339(start), "timeZone": timezone_name},
            "end": {"dateTime": _rfc3339(end), "timeZone": timezone_name},
        }
        if description:
            body["description"] = str(description)
        if location:
            body["location"] = str(location)
        if attendees:
            body["attendees"] = [{"email": email} for email in attendees]
        return call_with_refresh(
            _gcal_api_event_insert,
            self._credentials_path,
            calendar_id,
            body,
        )

    def update_event(
        self,
        event_id: str,
        *,
        calendar_id: str = "primary",
        summary: Optional[str] = None,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
        description: Optional[str] = None,
        location: Optional[str] = None,
        timezone_name: str = "UTC",
    ) -> Dict[str, Any]:
        """Patch the fields that were supplied on one event."""
        body: Dict[str, Any] = {}
        if summary is not None:
            body["summary"] = str(summary).strip()
        if description is not None:
            body["description"] = str(description)
        if location is not None:
            body["location"] = str(location)
        if start is not None:
            body["start"] = {"dateTime": _rfc3339(start), "timeZone": timezone_name}
        if end is not None:
            body["end"] = {"dateTime": _rfc3339(end), "timeZone": timezone_name}
        if not body:
            raise ValueError("No event fields to update")
        if ("start" in body) != ("end" in body):
            raise ValueError("Changing an event's time needs both start and end")
        return call_with_refresh(
            _gcal_api_event_patch,
            self._credentials_path,
            calendar_id,
            event_id,
            body,
        )

    def delete_event(
        self, event_id: str, *, calendar_id: str = "primary"
    ) -> str:
        """Delete one event and return its id."""
        call_with_refresh(
            _gcal_api_event_delete, self._credentials_path, calendar_id, event_id
        )
        return event_id

    def check_availability(
        self,
        start: datetime,
        end: datetime,
        *,
        calendar_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Return busy blocks for the supplied window."""
        if end <= start:
            raise ValueError("The availability window must end after it starts")
        ids = list(calendar_ids or ["primary"])
        response = call_with_refresh(
            _gcal_api_freebusy,
            self._credentials_path,
            _rfc3339(start),
            _rfc3339(end),
            ids,
        )
        calendars = response.get("calendars", {}) or {}
        busy: List[Dict[str, str]] = []
        for key, value in calendars.items():
            for block in (value or {}).get("busy", []) or []:
                busy.append(
                    {
                        "calendar": key,
                        "start": str(block.get("start", "")),
                        "end": str(block.get("end", "")),
                    }
                )
        return {
            "window": {"start": _rfc3339(start), "end": _rfc3339(end)},
            "busy": busy,
            "free": not busy,
        }

    def accept_event(self, event_id: str, calendar_id: str = "primary") -> None:
        """Accept a calendar invite by setting responseStatus to 'accepted'."""
        token = self._get_token()
        user_email = _gcal_api_user_email(token)
        event = _gcal_api_event_get(token, calendar_id, event_id)
        attendees = event.get("attendees", [])
        updated = []
        found = False
        for att in attendees:
            if att.get("self") or (user_email and att.get("email") == user_email):
                att = {**att, "responseStatus": "accepted"}
                found = True
            updated.append(att)
        if not found and user_email:
            updated.append({"email": user_email, "responseStatus": "accepted"})
        _gcal_api_event_patch(token, calendar_id, event_id, {"attendees": updated})

    def decline_event(self, event_id: str, calendar_id: str = "primary") -> None:
        """Decline a calendar invite by setting responseStatus to 'declined'."""
        token = self._get_token()
        user_email = _gcal_api_user_email(token)
        event = _gcal_api_event_get(token, calendar_id, event_id)
        attendees = event.get("attendees", [])
        updated = []
        found = False
        for att in attendees:
            if att.get("self") or (user_email and att.get("email") == user_email):
                att = {**att, "responseStatus": "declined"}
                found = True
            updated.append(att)
        if not found and user_email:
            updated.append({"email": user_email, "responseStatus": "declined"})
        _gcal_api_event_patch(token, calendar_id, event_id, {"attendees": updated})

    def sync_status(self) -> SyncStatus:
        """Return sync progress from the most recent :meth:`sync` call."""
        return SyncStatus(
            state="idle",
            items_synced=self._items_synced,
            last_sync=self._last_sync,
            cursor=self._last_cursor,
        )

    # ------------------------------------------------------------------
    # MCP tools
    # ------------------------------------------------------------------

    def mcp_tools(self) -> List[ToolSpec]:
        """Expose three MCP tool specs for real-time Google Calendar queries."""
        return [
            ToolSpec(
                name="calendar_get_events_today",
                description=(
                    "Retrieve all Google Calendar events scheduled for today. "
                    "Returns a list of events with title, time, location, "
                    "and attendees."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "calendar_id": {
                            "type": "string",
                            "description": (
                                "Calendar ID to query. Defaults to 'primary'."
                            ),
                            "default": "primary",
                        },
                    },
                    "required": [],
                },
                category="productivity",
            ),
            ToolSpec(
                name="calendar_search_events",
                description=(
                    "Search Google Calendar events by keyword. "
                    "Matches against event titles, descriptions, and locations."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Search term to match against event fields",
                        },
                        "max_results": {
                            "type": "integer",
                            "description": "Maximum number of events to return",
                            "default": 20,
                        },
                        "calendar_id": {
                            "type": "string",
                            "description": (
                                "Calendar ID to search. Defaults to 'primary'."
                            ),
                            "default": "primary",
                        },
                    },
                    "required": ["query"],
                },
                category="productivity",
            ),
            ToolSpec(
                name="calendar_next_meeting",
                description=(
                    "Find the next upcoming meeting on the user's Google Calendar. "
                    "Returns title, start time, location, and attendees."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "calendar_id": {
                            "type": "string",
                            "description": (
                                "Calendar ID to query. Defaults to 'primary'."
                            ),
                            "default": "primary",
                        },
                    },
                    "required": [],
                },
                category="productivity",
            ),
        ]
