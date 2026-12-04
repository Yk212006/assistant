"""Tests for NICO's Google write operations (Gmail, Calendar, Drive, Tasks)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List

import pytest

from openjarvis.nico.google import NicoGoogle, NicoGoogleError
from openjarvis.security.permission_gateway import (
    ActionRequest,
    RiskLevel,
    classify_risk,
)


class FakeGmail:
    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []
        self.drafts: List[Dict[str, Any]] = []
        self.labels_added: List[tuple[str, str]] = []
        self.labels_removed: List[tuple[str, str]] = []
        self.messages = {
            "msg1": {
                "id": "msg1",
                "threadId": "thread9",
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Alice <alice@example.com>"},
                        {"name": "Subject", "value": "Quarterly report"},
                        {"name": "Message-ID", "value": "<abc@mail.example.com>"},
                        {"name": "Date", "value": "Mon, 1 Jun 2026 10:00:00 +0000"},
                    ],
                    "body": {"data": ""},
                    "mimeType": "text/plain",
                    "parts": [],
                },
            }
        }

    def is_connected(self) -> bool:
        return True

    def send_message(self, to, subject, body, **kwargs):
        self.sent.append({"to": to, "subject": subject, "body": body, **kwargs})
        return {"id": "sent1", "threadId": kwargs.get("thread_id", "")}

    def create_draft(self, to, subject, body, **kwargs):
        self.drafts.append({"to": to, "subject": subject, "body": body, **kwargs})
        return {"id": "draft1", "message": {"id": "draftmsg1"}}

    def get_message(self, msg_id):
        return self.messages[msg_id]

    def list_labels(self):
        return [
            {"id": "INBOX", "name": "INBOX", "type": "system"},
            {"id": "Label_1", "name": "Work", "type": "user"},
        ]

    def add_label(self, msg_id, label_id):
        self.labels_added.append((msg_id, label_id))

    def remove_label(self, msg_id, label_id):
        self.labels_removed.append((msg_id, label_id))


class FakeCalendar:
    def __init__(self) -> None:
        self.created: List[Dict[str, Any]] = []
        self.updated: List[Dict[str, Any]] = []
        self.deleted: List[tuple[str, str]] = []
        self.availability: List[Dict[str, Any]] = []

    def is_connected(self) -> bool:
        return True

    def create_event(self, summary, start, end, **kwargs):
        self.created.append({"summary": summary, "start": start, "end": end, **kwargs})
        return {
            "id": "evt1",
            "summary": summary,
            "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": end.isoformat()},
            "status": "confirmed",
        }

    def update_event(self, event_id, **kwargs):
        self.updated.append({"event_id": event_id, **kwargs})
        return {"id": event_id, "summary": kwargs.get("summary") or "updated"}

    def delete_event(self, event_id, *, calendar_id="primary"):
        self.deleted.append((event_id, calendar_id))
        return event_id

    def check_availability(self, start, end, *, calendar_ids=None):
        self.availability.append(
            {"start": start, "end": end, "calendars": calendar_ids}
        )
        return {"busy": [], "free": True}


class FakeDrive:
    def __init__(self) -> None:
        self.uploads: List[Dict[str, Any]] = []
        self.folders: List[Dict[str, Any]] = []
        self.renamed: List[tuple[str, str]] = []
        self.moved: List[Dict[str, Any]] = []
        self.trashed: List[str] = []

    def is_connected(self) -> bool:
        return True

    def upload_file(self, name, content, *, mime_type="", parent_id=""):
        self.uploads.append(
            {"name": name, "content": content, "mime": mime_type, "parent": parent_id}
        )
        return {"id": "file1", "name": name, "mimeType": mime_type}

    def create_folder(self, name, *, parent_id=""):
        self.folders.append({"name": name, "parent": parent_id})
        return {"id": "folder1", "name": name}

    def rename_file(self, file_id, new_name):
        self.renamed.append((file_id, new_name))
        return {"id": file_id, "name": new_name}

    def move_file(self, file_id, new_parent_id, *, old_parent_id=""):
        self.moved.append(
            {"file": file_id, "parent": new_parent_id, "old": old_parent_id}
        )
        return {"id": file_id, "parents": [new_parent_id]}

    def trash_file(self, file_id):
        self.trashed.append(file_id)
        return file_id


class FakeTasks:
    def __init__(self) -> None:
        self.created: List[Dict[str, Any]] = []
        self.updated: List[Dict[str, Any]] = []
        self.deleted: List[str] = []

    def is_connected(self) -> bool:
        return True

    def list_task_lists(self):
        return [{"id": "@default", "title": "My Tasks"}]

    def create_task(self, title, **kwargs):
        self.created.append({"title": title, **kwargs})
        return {"id": "task1", "title": title, "status": "needsAction"}

    def update_task(self, task_id, **kwargs):
        self.updated.append({"task_id": task_id, **kwargs})
        return {"id": task_id, "title": "updated", "status": kwargs.get("status")}

    def delete_task(self, task_id, *, task_list="@default"):
        self.deleted.append(task_id)
        return task_id


def _service() -> tuple[NicoGoogle, dict[str, Any]]:
    fakes = {
        "gmail": FakeGmail(),
        "gcalendar": FakeCalendar(),
        "gdrive": FakeDrive(),
        "google_tasks": FakeTasks(),
    }
    return NicoGoogle(fakes), fakes


def test_gmail_send_validates_and_sends():
    service, fakes = _service()
    result = service.gmail_send(["bob@example.com"], "Hi", "Body text")
    assert result["status"] == "sent"
    call = fakes["gmail"].sent[0]
    assert call["to"] == ["bob@example.com"]
    assert call["subject"] == "Hi"


def test_gmail_send_refuses_header_injection_and_bad_addresses():
    service, _ = _service()
    with pytest.raises(NicoGoogleError, match="control characters|valid email"):
        service.gmail_send(["bob@example.com"], "Hi\r\nBcc: evil@example.com", "x")
    with pytest.raises(NicoGoogleError, match="valid email"):
        service.gmail_send(["not-an-address"], "Hi", "x")
    with pytest.raises(NicoGoogleError, match="recipient"):
        service.gmail_send([], "Hi", "x")


def test_gmail_draft_does_not_send():
    service, fakes = _service()
    result = service.gmail_draft("bob@example.com", "Draft", "Body")
    assert result["status"] == "draft"
    assert fakes["gmail"].drafts and not fakes["gmail"].sent


def test_gmail_reply_threads_and_prefixes_subject():
    service, fakes = _service()
    service.gmail_reply("msg1", "Thanks")
    call = fakes["gmail"].sent[0]
    assert call["to"] == ["alice@example.com"]
    assert call["subject"] == "Re: Quarterly report"
    assert call["thread_id"] == "thread9"
    assert call["in_reply_to"] == "<abc@mail.example.com>"


def test_gmail_labels_add_and_remove():
    service, fakes = _service()
    assert service.gmail_labels()[0]["id"] == "INBOX"
    service.gmail_label("msg1", "Label_1", add=True)
    service.gmail_label("msg1", "Label_1", add=False)
    assert fakes["gmail"].labels_added == [("msg1", "Label_1")]
    assert fakes["gmail"].labels_removed == [("msg1", "Label_1")]


def test_calendar_create_requires_a_forward_window():
    service, fakes = _service()
    start = datetime(2026, 7, 1, 9, tzinfo=timezone.utc)
    end = datetime(2026, 7, 1, 10, tzinfo=timezone.utc)
    result = service.calendar_create("Standup", start, end, attendees="a@example.com")
    assert result["event_id"] == "evt1"
    assert fakes["gcalendar"].created[0]["attendees"] == ["a@example.com"]

    with pytest.raises(NicoGoogleError, match="end after it starts"):
        service.calendar_create("Bad", end, start)


def test_calendar_update_requires_both_times_and_deletes():
    service, fakes = _service()
    with pytest.raises(NicoGoogleError, match="both start and end"):
        service.calendar_update("evt1", start=datetime.now(timezone.utc))
    service.calendar_delete("evt1")
    assert fakes["gcalendar"].deleted == [("evt1", "primary")]


def test_calendar_availability_returns_free_window():
    service, _ = _service()
    start = datetime(2026, 7, 1, 9, tzinfo=timezone.utc)
    end = datetime(2026, 7, 1, 10, tzinfo=timezone.utc)
    assert service.calendar_availability(start, end)["free"] is True


def test_drive_upload_folder_rename_move_trash():
    service, fakes = _service()
    uploaded = service.drive_upload("notes.txt", "hello")
    assert uploaded["status"] == "uploaded"
    assert fakes["gdrive"].uploads[0]["content"] == b"hello"

    assert service.drive_create_folder("Reports")["folder_id"] == "folder1"
    assert service.drive_rename("file1", "renamed.txt")["name"] == "renamed.txt"
    assert service.drive_move("file1", "folder1")["status"] == "moved"
    assert service.drive_trash("file1")["status"] == "trashed"


def test_drive_upload_refuses_empty_content(monkeypatch):
    service, _ = _service()
    with pytest.raises(NicoGoogleError, match="empty"):
        service.drive_upload("empty.txt", "")


def test_tasks_create_update_and_delete():
    service, fakes = _service()
    created = service.tasks_create("Buy milk", due="2026-07-01T00:00:00Z")
    assert created["task_id"] == "task1"
    updated = service.tasks_update("task1", completed=True)
    assert updated["status"] == "completed"
    service.tasks_delete("task1")
    assert fakes["google_tasks"].deleted == ["task1"]
    assert fakes["google_tasks"].created[0]["due"] == "2026-07-01T00:00:00Z"


def test_write_tools_are_high_risk_and_require_confirmation():
    for tool in (
        "google_gmail_send",
        "google_gmail_reply",
        "google_gmail_forward",
        "google_calendar_create",
        "google_calendar_delete",
        "google_drive_upload",
        "google_drive_trash",
        "google_tasks_delete",
    ):
        request = ActionRequest(tool_name=tool, params={}, agent_id="test")
        assert classify_risk(request) == RiskLevel.HIGH

    from openjarvis.tools.google import google_tools

    tools = {tool.tool_id: tool for tool in google_tools(service=NicoGoogle({}))}
    assert tools["google_gmail_send"].spec.requires_confirmation is True
    assert tools["google_gmail_search"].spec.requires_confirmation is False


def test_google_write_tool_reports_connector_errors():
    from openjarvis.tools.google import google_tools

    class Broken(FakeGmail):
        def send_message(self, *args, **kwargs):
            raise RuntimeError("Gmail not authenticated")

    tool = {
        t.tool_id: t for t in google_tools(service=NicoGoogle({"gmail": Broken()}))
    }["google_gmail_send"]
    result = tool.execute(to=["a@example.com"], subject="s", body="b")
    assert result.success is False
    assert "not authenticated" in result.content
