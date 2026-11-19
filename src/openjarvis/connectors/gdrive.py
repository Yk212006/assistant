"""Google Drive connector — bulk file sync via the Drive REST API v3.

Uses OAuth 2.0 tokens stored locally (see :mod:`openjarvis.connectors.oauth`).
All network calls are isolated in module-level functions (``_gdrive_api_*``)
to make them trivially mockable in tests.
"""

from __future__ import annotations

import json
from datetime import datetime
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

_GDRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
_GDRIVE_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"
_GDRIVE_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
_DEFAULT_CREDENTIALS_PATH = str(DEFAULT_CONFIG_DIR / "connectors" / "gdrive.json")

# Map from Google Workspace MIME types to export MIME types
_EXPORT_MIME_MAP: Dict[str, str] = {
    "application/vnd.google-apps.document": "text/plain",
    "application/vnd.google-apps.spreadsheet": "text/csv",
    "application/vnd.google-apps.presentation": "text/plain",
}


def _is_text_like(mime_type: str) -> bool:
    """Return whether a native Drive file can be read as UTF-8 text."""
    if mime_type.startswith("text/"):
        return True
    return mime_type in {
        "application/csv",
        "application/json",
        "application/ld+json",
        "application/xml",
        "application/x-yaml",
        "application/yaml",
    }


def _parse_drive_time(value: str) -> datetime:
    """Parse a Drive RFC3339 modifiedTime, falling back to now."""
    if value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            pass
    return datetime.now()

# ---------------------------------------------------------------------------
# Module-level API functions (easy to patch in tests)
# ---------------------------------------------------------------------------


def _gdrive_api_list_files(
    token: str,
    *,
    page_token: Optional[str] = None,
    query: str = "",
    max_results: int = 100,
) -> Dict[str, Any]:
    """Call the Drive ``files.list`` endpoint.

    Parameters
    ----------
    token:
        OAuth access token.
    page_token:
        Pagination token from a previous response's ``nextPageToken``.

    Returns
    -------
    dict
        Raw API response containing ``files`` list and optional
        ``nextPageToken``.
    """
    _fields = "nextPageToken,files(id,name,mimeType,modifiedTime,owners,webViewLink)"
    params: Dict[str, Any] = {
        "fields": _fields,
        "pageSize": max(1, min(int(max_results), 1000)),
        "orderBy": "modifiedTime desc",
    }
    if page_token:
        params["pageToken"] = page_token
    if query:
        params["q"] = query

    resp = httpx.get(
        f"{_GDRIVE_API_BASE}/files",
        headers={"Authorization": f"Bearer {token}"},
        params=params,
        timeout=30.0,
    )
    resp.raise_for_status()
    return resp.json()


def _gdrive_api_export(token: str, file_id: str, mime_type: str) -> str:
    """Export a Google Workspace file as plain text or CSV.

    Parameters
    ----------
    token:
        OAuth access token.
    file_id:
        The Drive file ID to export.
    mime_type:
        The target MIME type for the export (e.g. ``"text/plain"``).

    Returns
    -------
    str
        Exported file content as a string.
    """
    resp = httpx.get(
        f"{_GDRIVE_API_BASE}/files/{file_id}/export",
        headers={"Authorization": f"Bearer {token}"},
        params={"mimeType": mime_type},
        timeout=60.0,
    )
    resp.raise_for_status()
    return resp.text


def _gdrive_api_upload(
    token: str,
    name: str,
    mime_type: str,
    content: bytes,
    *,
    parent_id: str = "",
) -> Dict[str, Any]:
    """Create one Drive file with a multipart upload."""
    metadata: Dict[str, Any] = {"name": name, "mimeType": mime_type}
    if parent_id:
        metadata["parents"] = [parent_id]
    boundary = "nico-drive-upload-boundary"
    body = b"".join(
        [
            f"--{boundary}\r\n".encode("ascii"),
            b"Content-Type: application/json; charset=UTF-8\r\n\r\n",
            json.dumps(metadata).encode("utf-8"),
            b"\r\n",
            f"--{boundary}\r\n".encode("ascii"),
            f"Content-Type: {mime_type}\r\n\r\n".encode("ascii"),
            content,
            b"\r\n",
            f"--{boundary}--".encode("ascii"),
        ]
    )
    resp = httpx.post(
        f"{_GDRIVE_UPLOAD_BASE}/files",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/related; boundary={boundary}",
        },
        params={
            "uploadType": "multipart",
            "fields": "id,name,mimeType,parents,webViewLink",
        },
        content=body,
        timeout=60.0,
    )
    resp.raise_for_status()
    return resp.json()


def _gdrive_api_patch_metadata(
    token: str,
    file_id: str,
    body: Dict[str, Any],
    *,
    add_parents: str = "",
    remove_parents: str = "",
) -> Dict[str, Any]:
    """Patch a Drive file's metadata or parents."""
    params: Dict[str, str] = {"fields": "id,name,mimeType,parents,trashed"}
    if add_parents:
        params["addParents"] = add_parents
    if remove_parents:
        params["removeParents"] = remove_parents
    resp = httpx.patch(
        f"{_GDRIVE_API_BASE}/files/{file_id}",
        headers={"Authorization": f"Bearer {token}"},
        params=params,
        json=body,
        timeout=30.0,
    )
    resp.raise_for_status()
    return resp.json()


def _gdrive_api_get_file(token: str, file_id: str) -> Dict[str, Any]:
    """Fetch metadata for one Drive file."""
    fields = (
        "id,name,mimeType,modifiedTime,owners,webViewLink,size,description"
    )
    resp = httpx.get(
        f"{_GDRIVE_API_BASE}/files/{file_id}",
        headers={"Authorization": f"Bearer {token}"},
        params={"fields": fields},
        timeout=30.0,
    )
    resp.raise_for_status()
    return resp.json()


def _gdrive_api_download(token: str, file_id: str) -> str:
    """Download a small text-like Drive file through ``alt=media``."""
    max_bytes = 2 * 1024 * 1024
    resp = httpx.get(
        f"{_GDRIVE_API_BASE}/files/{file_id}",
        headers={"Authorization": f"Bearer {token}"},
        params={"alt": "media"},
        timeout=60.0,
    )
    resp.raise_for_status()
    content = resp.content
    if len(content) > max_bytes:
        raise RuntimeError(
            "Drive file is larger than the 2 MiB read limit for NICO tools."
        )
    return content.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# GDriveConnector
# ---------------------------------------------------------------------------


@ConnectorRegistry.register("gdrive")
class GDriveConnector(BaseConnector):
    """Connector that syncs files from Google Drive via the REST API v3.

    Authentication is handled through Google OAuth 2.0.  Tokens are stored
    locally in a JSON credentials file.

    Parameters
    ----------
    credentials_path:
        Path to the JSON file where OAuth tokens are stored.  Defaults to
        ``~/.openjarvis/connectors/gdrive.json``.
    """

    connector_id = "gdrive"
    display_name = "Google Drive"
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
        """Return a Google OAuth consent URL requesting ``drive.readonly`` scope."""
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
        The actual browser consent + code→token exchange is owned by the
        in-process server flow (``/v1/connectors/{id}/oauth/start`` →
        ``/oauth/callback``), which writes the real ``access_token`` to every
        Google credential file.

        Previously this spawned a daemon thread that popped a browser and ran
        its own ``localhost:8789`` callback server; that thread failed silently
        in the bundled desktop context, so the connector never gained an access
        token and never appeared in Data Sources (issue #512). The background
        flow is intentionally removed here.

        Any other *code* is treated as a raw token / auth code.
        """
        code = code.strip()
        # A pasted client_id:client_secret pair is the app registration, not a
        # completed credential — persist it and let the server flow finish auth.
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
        since: Optional[datetime] = None,  # noqa: ARG002 — reserved for future use
        cursor: Optional[str] = None,
    ) -> Iterator[Document]:
        """Yield :class:`Document` objects for Google Drive files.

        Paginates through the files.list API.  Google Workspace files
        (Docs, Sheets, Slides) are exported as plain text or CSV.
        Non-exportable files are stored as metadata-only documents.

        Parameters
        ----------
        since:
            Not yet used (Drive API filtering is done server-side).
        cursor:
            ``nextPageToken`` from a previous sync to resume pagination.
        """
        tokens = load_tokens(self._credentials_path)
        if not tokens:
            return
        if not tokens.get("access_token") and not tokens.get("token"):
            return

        page_token: Optional[str] = cursor
        synced = 0

        while True:
            list_resp = call_with_refresh(
                _gdrive_api_list_files, self._credentials_path, page_token=page_token
            )
            files: List[Dict[str, Any]] = list_resp.get("files", [])

            for file_meta in files:
                file_id: str = file_meta.get("id", "")
                if not file_id:
                    continue

                name: str = file_meta.get("name", "")
                mime_type: str = file_meta.get("mimeType", "")
                web_view_link: Optional[str] = file_meta.get("webViewLink")

                # Determine author from first owner
                owners: List[Dict[str, str]] = file_meta.get("owners", [])
                author: str = owners[0].get("displayName", "") if owners else ""

                # Export Google Workspace types; store metadata for others
                export_mime = _EXPORT_MIME_MAP.get(mime_type)
                if export_mime is not None:
                    try:
                        content = call_with_refresh(
                            _gdrive_api_export,
                            self._credentials_path,
                            file_id,
                            export_mime,
                        )
                    except Exception:  # noqa: BLE001
                        content = f"[File: {name}] ({mime_type})"
                else:
                    content = f"[File: {name}] ({mime_type})"

                doc = Document(
                    doc_id=f"gdrive:{file_id}",
                    source="gdrive",
                    doc_type="document",
                    content=content,
                    title=name,
                    author=author,
                    url=web_view_link,
                    metadata={
                        "file_id": file_id,
                        "mime_type": mime_type,
                    },
                )
                synced += 1
                yield doc

            next_page: Optional[str] = list_resp.get("nextPageToken")
            if not next_page:
                self._last_cursor = None
                break
            page_token = next_page
            self._last_cursor = next_page

        self._items_synced = synced
        self._last_sync = datetime.now()

    def sync_status(self) -> SyncStatus:
        """Return sync progress from the most recent :meth:`sync` call."""
        return SyncStatus(
            state="idle",
            items_synced=self._items_synced,
            last_sync=self._last_sync,
            cursor=self._last_cursor,
        )

    def search_files(self, query: str, *, max_results: int = 20) -> List[Document]:
        """Search Drive metadata and return bounded file documents."""
        cleaned = str(query or "").strip()
        if not cleaned:
            raise ValueError("A Drive search query is required.")
        if not self.is_connected():
            raise RuntimeError(
                "Google Drive is not authenticated. Run `nico connect gdrive` first."
            )
        limit = max(1, min(int(max_results), 100))
        response = call_with_refresh(
            _gdrive_api_list_files,
            self._credentials_path,
            query=cleaned,
            max_results=limit,
        )
        documents: List[Document] = []
        for file_meta in response.get("files", []):
            file_id = file_meta.get("id", "")
            if not file_id:
                continue
            owners = file_meta.get("owners", [])
            documents.append(
                Document(
                    doc_id=f"gdrive:{file_id}",
                    source="gdrive",
                    doc_type="document",
                    content="",
                    title=file_meta.get("name", ""),
                    author=(owners[0].get("displayName", "") if owners else ""),
                    timestamp=_parse_drive_time(file_meta.get("modifiedTime", "")),
                    url=file_meta.get("webViewLink"),
                    metadata={
                        "file_id": file_id,
                        "mime_type": file_meta.get("mimeType", ""),
                    },
                )
            )
            if len(documents) >= limit:
                break
        return documents

    def read_document(self, file_id: str) -> Document:
        """Read a Google Doc/Sheet/Slide or a small text-like Drive file."""
        cleaned = str(file_id or "").strip()
        if not cleaned:
            raise ValueError("A Drive file_id is required.")
        if not self.is_connected():
            raise RuntimeError(
                "Google Drive is not authenticated. Run `nico connect gdrive` first."
            )
        file_meta = call_with_refresh(
            _gdrive_api_get_file, self._credentials_path, cleaned
        )
        mime_type = file_meta.get("mimeType", "")
        export_mime = _EXPORT_MIME_MAP.get(mime_type)
        if export_mime is not None:
            content = call_with_refresh(
                _gdrive_api_export,
                self._credentials_path,
                cleaned,
                export_mime,
            )
        elif _is_text_like(mime_type):
            content = call_with_refresh(
                _gdrive_api_download, self._credentials_path, cleaned
            )
        else:
            raise RuntimeError(
                "NICO reads Google Docs, Sheets, Slides and text-like files. "
                f"{mime_type or 'This file type'} is not readable as text."
            )
        owners = file_meta.get("owners", [])
        return Document(
            doc_id=f"gdrive:{cleaned}",
            source="gdrive",
            doc_type="document",
            content=content,
            title=file_meta.get("name", ""),
            author=(owners[0].get("displayName", "") if owners else ""),
            timestamp=_parse_drive_time(file_meta.get("modifiedTime", "")),
            url=file_meta.get("webViewLink"),
            metadata={
                "file_id": cleaned,
                "mime_type": mime_type,
                "description": file_meta.get("description", ""),
            },
        )

    def upload_file(
        self,
        name: str,
        content: bytes,
        *,
        mime_type: str = "application/octet-stream",
        parent_id: str = "",
    ) -> Dict[str, Any]:
        """Upload one new file to Drive (optionally into a folder)."""
        cleaned = str(name or "").strip()
        if not cleaned or any(char in cleaned for char in "\r\n\x00/"):
            raise ValueError("A plain file name is required")
        if not content:
            raise ValueError("Uploaded content is empty")
        return call_with_refresh(
            _gdrive_api_upload,
            self._credentials_path,
            cleaned,
            mime_type,
            content,
            parent_id=parent_id or "",
        )

    def create_folder(self, name: str, *, parent_id: str = "") -> Dict[str, Any]:
        """Create one Drive folder."""
        cleaned = str(name or "").strip()
        if not cleaned or any(char in cleaned for char in "\r\n\x00/"):
            raise ValueError("A plain folder name is required")
        return call_with_refresh(
            _gdrive_api_upload,
            self._credentials_path,
            cleaned,
            "application/vnd.google-apps.folder",
            b"",
            parent_id=parent_id or "",
        )

    def rename_file(self, file_id: str, new_name: str) -> Dict[str, Any]:
        """Rename one Drive file or folder."""
        cleaned = str(new_name or "").strip()
        if not cleaned or any(char in cleaned for char in "\r\n\x00/"):
            raise ValueError("A plain file name is required")
        return call_with_refresh(
            _gdrive_api_patch_metadata,
            self._credentials_path,
            str(file_id),
            {"name": cleaned},
        )

    def move_file(
        self,
        file_id: str,
        new_parent_id: str,
        *,
        old_parent_id: str = "",
    ) -> Dict[str, Any]:
        """Move a file to another folder."""
        if not str(new_parent_id or "").strip():
            raise ValueError("A destination folder id is required")
        return call_with_refresh(
            _gdrive_api_patch_metadata,
            self._credentials_path,
            str(file_id),
            {},
            add_parents=str(new_parent_id),
            remove_parents=str(old_parent_id or ""),
        )

    def trash_file(self, file_id: str) -> str:
        """Move one Drive file to the trash (recoverable)."""
        call_with_refresh(
            _gdrive_api_patch_metadata,
            self._credentials_path,
            str(file_id),
            {"trashed": True},
        )
        return str(file_id)

    # ------------------------------------------------------------------
    # MCP tools
    # ------------------------------------------------------------------

    def mcp_tools(self) -> List[ToolSpec]:
        """Expose three MCP tool specs for real-time Google Drive queries."""
        return [
            ToolSpec(
                name="gdrive_search_files",
                description=(
                    "Search Google Drive files using a query string. "
                    "Supports Drive search operators "
                    "(e.g. 'name contains \"report\" type:document')."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Drive search query",
                        },
                        "max_results": {
                            "type": "integer",
                            "description": "Maximum number of files to return",
                            "default": 20,
                        },
                    },
                    "required": ["query"],
                },
                category="productivity",
            ),
            ToolSpec(
                name="gdrive_get_document",
                description=(
                    "Retrieve the full text content of a Google Drive"
                    " document by file ID."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "file_id": {
                            "type": "string",
                            "description": "Google Drive file ID",
                        },
                    },
                    "required": ["file_id"],
                },
                category="productivity",
            ),
            ToolSpec(
                name="gdrive_list_recent",
                description=(
                    "List recently modified Google Drive files, "
                    "optionally filtered by file type."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "file_type": {
                            "type": "string",
                            "description": (
                                "Filter by Google Workspace type: "
                                "'document', 'spreadsheet', or 'presentation'"
                            ),
                            "default": "",
                        },
                        "max_results": {
                            "type": "integer",
                            "description": "Maximum number of files to return",
                            "default": 20,
                        },
                    },
                    "required": [],
                },
                category="productivity",
            ),
        ]
