"""Google Tasks connector — tasks due today, overdue, and recently completed.

Uses OAuth2 tokens via the shared Google OAuth helper module.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import httpx

from openjarvis.connectors._stubs import BaseConnector, Document, SyncStatus
from openjarvis.connectors.google_auth import call_with_refresh
from openjarvis.connectors.oauth import load_tokens, resolve_google_credentials
from openjarvis.core.config import DEFAULT_CONFIG_DIR
from openjarvis.core.registry import ConnectorRegistry

_TASKS_API_BASE = "https://tasks.googleapis.com/tasks/v1"
_DEFAULT_CREDENTIALS_PATH = str(DEFAULT_CONFIG_DIR / "connectors" / "google_tasks.json")


def _tasks_api_get(
    token: str, endpoint: str, params: Optional[Dict[str, str]] = None
) -> Dict[str, Any]:
    """Call a Google Tasks API v1 endpoint."""
    resp = httpx.get(
        f"{_TASKS_API_BASE}/{endpoint}",
        headers={"Authorization": f"Bearer {token}"},
        params=params or {},
        timeout=30.0,
    )
    resp.raise_for_status()
    return resp.json()


def _tasks_api_request(
    token: str,
    method: str,
    endpoint: str,
    *,
    body: Optional[Dict[str, Any]] = None,
    params: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Call a Google Tasks API v1 endpoint with a write method."""
    resp = httpx.request(
        method,
        f"{_TASKS_API_BASE}/{endpoint}",
        headers={"Authorization": f"Bearer {token}"},
        params=params or {},
        json=body,
        timeout=30.0,
    )
    resp.raise_for_status()
    if not resp.content:
        return {}
    return resp.json()


@ConnectorRegistry.register("google_tasks")
class GoogleTasksConnector(BaseConnector):
    """Sync tasks from Google Tasks."""

    connector_id = "google_tasks"
    display_name = "Google Tasks"
    auth_type = "oauth"

    def __init__(self, *, credentials_path: str = "") -> None:
        self._credentials_path = Path(
            resolve_google_credentials(credentials_path or _DEFAULT_CREDENTIALS_PATH)
        )
        self._status = SyncStatus()

    def _get_access_token(self) -> str:
        tokens = load_tokens(str(self._credentials_path))
        return tokens.get("access_token") or tokens.get("token", "")

    def is_connected(self) -> bool:
        """Return ``True`` if the credentials file has a real access token.

        File existence alone is not enough — the shared ``google.json``
        may contain only client_id/client_secret without OAuth tokens.
        """
        tokens = load_tokens(str(self._credentials_path))
        if tokens is None:
            return False
        return bool(tokens.get("access_token") or tokens.get("token"))

    def disconnect(self) -> None:
        if self._credentials_path.exists():
            self._credentials_path.unlink()

    def sync(
        self, *, since: Optional[datetime] = None, cursor: Optional[str] = None
    ) -> Iterator[Document]:
        # call_with_refresh handles the access-token read + one-shot 401 retry.
        task_lists = call_with_refresh(
            _tasks_api_get, str(self._credentials_path), "users/@me/lists"
        )

        for tl in task_lists.get("items", []):
            tl_id = tl["id"]
            tl_title = tl.get("title", "My Tasks")

            # Get tasks from this list, updated since cutoff
            params: Dict[str, str] = {
                "showCompleted": "true",
                "showHidden": "false",
            }
            if since:
                cutoff = since
                if cutoff.tzinfo is not None:
                    cutoff = cutoff.astimezone(timezone.utc).replace(tzinfo=None)
                params["updatedMin"] = cutoff.isoformat() + "Z"

            tasks = call_with_refresh(
                _tasks_api_get,
                str(self._credentials_path),
                f"lists/{tl_id}/tasks",
                params=params,
            )

            for task in tasks.get("items", []):
                due = task.get("due", "")
                status = task.get("status", "needsAction")

                ts = (
                    datetime.fromisoformat(
                        task.get("updated", "").replace("Z", "+00:00")
                    )
                    if task.get("updated")
                    else datetime.now()
                )

                yield Document(
                    doc_id=f"gtasks-{task['id']}",
                    source="google_tasks",
                    doc_type="task",
                    content=task.get("notes", ""),
                    title=task.get("title", "Untitled Task"),
                    timestamp=ts,
                    url=task.get("selfLink", ""),
                    metadata={
                        "task_list": tl_title,
                        "status": status,
                        "due": due,
                        "completed": task.get("completed", ""),
                    },
                )

        self._status.state = "idle"
        self._status.last_sync = datetime.now()

    def sync_status(self) -> SyncStatus:
        return self._status

    def list_task_lists(self) -> List[Dict[str, str]]:
        """Return every task list with its id and title."""
        response = call_with_refresh(
            _tasks_api_get, str(self._credentials_path), "users/@me/lists"
        )
        return [
            {"id": str(item.get("id", "")), "title": str(item.get("title", ""))}
            for item in response.get("items", [])
            if item.get("id")
        ]

    def create_task(
        self,
        title: str,
        *,
        notes: str = "",
        due: str = "",
        task_list: str = "@default",
    ) -> Dict[str, Any]:
        """Create one task in a list (``@default`` is the primary list)."""
        cleaned = str(title or "").strip()
        if not cleaned:
            raise ValueError("A task title is required")
        body: Dict[str, Any] = {"title": cleaned}
        if notes:
            body["notes"] = str(notes)
        if due:
            body["due"] = str(due)
        return call_with_refresh(
            _tasks_api_request,
            str(self._credentials_path),
            "POST",
            f"lists/{task_list or '@default'}/tasks",
            body=body,
        )

    def update_task(
        self,
        task_id: str,
        *,
        task_list: str = "@default",
        title: Optional[str] = None,
        notes: Optional[str] = None,
        due: Optional[str] = None,
        status: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Patch the supplied fields on one task."""
        body: Dict[str, Any] = {}
        if title is not None:
            body["title"] = str(title).strip()
        if notes is not None:
            body["notes"] = str(notes)
        if due is not None:
            body["due"] = str(due)
        if status is not None:
            if status not in {"needsAction", "completed"}:
                raise ValueError("Task status must be needsAction or completed")
            body["status"] = status
        if not body:
            raise ValueError("No task fields to update")
        return call_with_refresh(
            _tasks_api_request,
            str(self._credentials_path),
            "PATCH",
            f"lists/{task_list or '@default'}/tasks/{task_id}",
            body=body,
        )

    def complete_task(
        self, task_id: str, *, task_list: str = "@default", completed: bool = True
    ) -> Dict[str, Any]:
        """Mark one task complete or reopen it."""
        return self.update_task(
            task_id,
            task_list=task_list,
            status="completed" if completed else "needsAction",
        )

    def delete_task(self, task_id: str, *, task_list: str = "@default") -> str:
        """Delete one task permanently."""
        call_with_refresh(
            _tasks_api_request,
            str(self._credentials_path),
            "DELETE",
            f"lists/{task_list or '@default'}/tasks/{task_id}",
        )
        return str(task_id)

    def list_tasks(
        self,
        *,
        max_results: int = 20,
        include_completed: bool = False,
    ) -> List[Document]:
        """Return a bounded task list across every Google Tasks list."""
        if not self.is_connected():
            raise RuntimeError(
                "Google Tasks is not authenticated. "
                "Run `nico connect google_tasks` first."
            )
        limit = max(1, min(int(max_results), 100))
        task_lists = call_with_refresh(
            _tasks_api_get, str(self._credentials_path), "users/@me/lists"
        )
        documents: List[Document] = []
        for task_list in task_lists.get("items", []):
            list_id = task_list.get("id", "")
            if not list_id:
                continue
            response = call_with_refresh(
                _tasks_api_get,
                str(self._credentials_path),
                f"lists/{list_id}/tasks",
                params={
                    "showCompleted": "true" if include_completed else "false",
                    "showHidden": "false",
                    "maxResults": str(limit),
                },
            )
            for task in response.get("items", []):
                if not include_completed and task.get("status") == "completed":
                    continue
                updated = task.get("updated", "")
                try:
                    timestamp = (
                        datetime.fromisoformat(updated.replace("Z", "+00:00"))
                        if updated
                        else datetime.now()
                    )
                except ValueError:
                    timestamp = datetime.now()
                documents.append(
                    Document(
                        doc_id=f"gtasks-{task.get('id', '')}",
                        source="google_tasks",
                        doc_type="task",
                        content=task.get("notes", ""),
                        title=task.get("title", "Untitled Task"),
                        timestamp=timestamp,
                        url=task.get("selfLink", ""),
                        metadata={
                            "task_id": task.get("id", ""),
                            "task_list": task_list.get("title", "My Tasks"),
                            "task_list_id": list_id,
                            "status": task.get("status", "needsAction"),
                            "due": task.get("due", ""),
                            "completed": task.get("completed", ""),
                        },
                    )
                )
                if len(documents) >= limit:
                    return documents
        return documents
