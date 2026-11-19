"""Unit tests for the connector operations NICO's Google tools call."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from openjarvis.connectors._stubs import Document


def _creds(tmp_path: Path, name: str) -> str:
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps({"access_token": "token"}), encoding="utf-8")
    return str(path)


def test_gmail_search_bounds_sync_results(tmp_path: Path) -> None:
    from openjarvis.connectors.gmail import GmailConnector

    connector = GmailConnector(credentials_path=_creds(tmp_path, "gmail"))

    def sync(**kwargs):
        assert kwargs["query_extra"] == "is:unread"
        yield Document(doc_id="gmail:1", source="gmail", doc_type="email", content="")
        yield Document(doc_id="gmail:2", source="gmail", doc_type="email", content="")
        yield Document(doc_id="gmail:3", source="gmail", doc_type="email", content="")

    connector.sync = sync  # type: ignore[method-assign]
    docs = connector.search_messages("is:unread", max_results=2)

    assert [doc.doc_id for doc in docs] == ["gmail:1", "gmail:2"]


def test_gmail_search_requires_authentication(tmp_path: Path) -> None:
    from openjarvis.connectors.gmail import GmailConnector

    connector = GmailConnector(credentials_path=str(tmp_path / "missing.json"))
    with pytest.raises(RuntimeError, match="nico connect gmail"):
        connector.search_messages("is:unread")


def test_calendar_list_events_passes_bounds_and_query(tmp_path: Path) -> None:
    from openjarvis.connectors.gcalendar import GCalendarConnector

    connector = GCalendarConnector(credentials_path=_creds(tmp_path, "gcalendar"))
    response = {
        "items": [
            {
                "id": "evt1",
                "summary": "Planning",
                "start": {"dateTime": "2026-05-01T09:30:00Z"},
                "end": {"dateTime": "2026-05-01T10:00:00Z"},
                "attendees": [{"email": "alice@example.com", "self": True}],
            }
        ]
    }
    with patch(
        "openjarvis.connectors.gcalendar._gcal_api_events_list",
        return_value=response,
    ) as events:
        docs = connector.list_events(
            calendar_id="work",
            time_min=datetime(2026, 5, 1, tzinfo=timezone.utc),
            time_max=datetime(2026, 5, 2, tzinfo=timezone.utc),
            query="planning",
            max_results=5,
        )

    assert docs[0].doc_id == "gcalendar:evt1"
    assert docs[0].metadata["calendar_id"] == "work"
    kwargs = events.call_args.kwargs
    assert kwargs["time_min"] == "2026-05-01T00:00:00Z"
    assert kwargs["time_max"] == "2026-05-02T00:00:00Z"
    assert kwargs["query"] == "planning"
    assert kwargs["max_results"] == 5


def test_drive_search_passes_query_and_builds_documents(tmp_path: Path) -> None:
    from openjarvis.connectors.gdrive import GDriveConnector

    connector = GDriveConnector(credentials_path=_creds(tmp_path, "gdrive"))
    response = {
        "files": [
            {
                "id": "file1",
                "name": "Roadmap",
                "mimeType": "application/vnd.google-apps.document",
                "modifiedTime": "2026-04-30T10:00:00Z",
                "owners": [{"displayName": "Alice"}],
                "webViewLink": "https://docs.example/file1",
            }
        ]
    }
    with patch(
        "openjarvis.connectors.gdrive._gdrive_api_list_files",
        return_value=response,
    ) as files:
        docs = connector.search_files("name contains 'Roadmap'", max_results=7)

    assert docs[0].title == "Roadmap"
    assert docs[0].author == "Alice"
    assert docs[0].metadata["file_id"] == "file1"
    assert files.call_args.kwargs == {
        "query": "name contains 'Roadmap'",
        "max_results": 7,
    }


def test_drive_read_exports_a_google_document(tmp_path: Path) -> None:
    from openjarvis.connectors.gdrive import GDriveConnector

    connector = GDriveConnector(credentials_path=_creds(tmp_path, "gdrive"))
    metadata = {
        "id": "doc1",
        "name": "Design",
        "mimeType": "application/vnd.google-apps.document",
        "modifiedTime": "2026-04-30T10:00:00Z",
        "owners": [{"displayName": "Alice"}],
        "webViewLink": "https://docs.example/doc1",
    }
    with (
        patch(
            "openjarvis.connectors.gdrive._gdrive_api_get_file",
            return_value=metadata,
        ),
        patch(
            "openjarvis.connectors.gdrive._gdrive_api_export",
            return_value="Exported design text",
        ) as export,
    ):
        doc = connector.read_document("doc1")

    assert doc.content == "Exported design text"
    assert doc.title == "Design"
    assert export.call_args.args[-1] == "text/plain"


def test_drive_read_refuses_binary_types(tmp_path: Path) -> None:
    from openjarvis.connectors.gdrive import GDriveConnector

    connector = GDriveConnector(credentials_path=_creds(tmp_path, "gdrive"))
    metadata = {"id": "pdf1", "name": "Scan", "mimeType": "application/pdf"}
    with (
        patch(
            "openjarvis.connectors.gdrive._gdrive_api_get_file",
            return_value=metadata,
        ),
        patch("openjarvis.connectors.gdrive._gdrive_api_download") as download,
    ):
        with pytest.raises(RuntimeError, match="not readable as text"):
            connector.read_document("pdf1")
    download.assert_not_called()


def test_tasks_list_excludes_completed_by_default(tmp_path: Path) -> None:
    from openjarvis.connectors.google_tasks import GoogleTasksConnector

    connector = GoogleTasksConnector(
        credentials_path=_creds(tmp_path, "google_tasks")
    )
    lists = {"items": [{"id": "list1", "title": "My Tasks"}]}
    tasks = {
        "items": [
            {
                "id": "task1",
                "title": "Open task",
                "status": "needsAction",
                "updated": "2026-05-01T10:00:00Z",
            },
            {
                "id": "task2",
                "title": "Done task",
                "status": "completed",
                "updated": "2026-05-01T11:00:00Z",
            },
        ]
    }
    with patch(
        "openjarvis.connectors.google_tasks._tasks_api_get",
        side_effect=[lists, tasks],
    ) as get:
        docs = connector.list_tasks(max_results=10)

    assert [doc.title for doc in docs] == ["Open task"]
    request = get.call_args_list[1]
    assert request.kwargs["params"]["showCompleted"] == "false"
    assert request.kwargs["params"]["maxResults"] == "10"
