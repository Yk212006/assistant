"""Home Assistant connector — bounded state reads and service calls.

Home Assistant exposes a local REST API authenticated with a long-lived access
token. This connector owns the HTTP access and normalizes entity states into
the shared :class:`~openjarvis.connectors._stubs.Document` shape. Policy (which
entities and services may be controlled, and at what risk) lives in
:mod:`openjarvis.nico.home_assistant`.

Credentials are read from ``credentials.toml`` (``[home_assistant]``) or the
``HOME_ASSISTANT_URL`` / ``HOME_ASSISTANT_TOKEN`` environment variables.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Iterator, List, Optional
from urllib.parse import urlsplit, urlunsplit

import httpx

from openjarvis.connectors._stubs import BaseConnector, Document, SyncStatus
from openjarvis.core.credentials import (
    delete_credential,
    get_tool_credential,
    save_credential,
)
from openjarvis.core.registry import ConnectorRegistry

_URL_KEY = "HOME_ASSISTANT_URL"
_TOKEN_KEY = "HOME_ASSISTANT_TOKEN"
_MAX_ATTRIBUTES = 40
_TIMEOUT = 15.0


def clean_base_url(value: Any) -> str:
    """Validate and normalize a Home Assistant base URL."""
    text = str(value or "").strip().rstrip("/")
    if not text:
        raise ValueError("A Home Assistant URL is required")
    parsed = urlsplit(text)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("The Home Assistant URL must use http or https")
    if not parsed.hostname:
        raise ValueError("The Home Assistant URL must include a host")
    if parsed.username or parsed.password:
        raise ValueError("The Home Assistant URL must not embed credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("The Home Assistant URL must not include a query or fragment")
    path = parsed.path.rstrip("/")
    if ".." in path.split("/"):
        raise ValueError("The Home Assistant URL contains an invalid path")
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _ha_request(
    base_url: str,
    token: str,
    method: str,
    path: str,
    *,
    body: Optional[Dict[str, Any]] = None,
) -> Any:
    """Perform one Home Assistant REST request (module-level for tests)."""
    response = httpx.request(
        method,
        f"{base_url}{path}",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        json=body,
        timeout=_TIMEOUT,
    )
    response.raise_for_status()
    if response.status_code == 204 or not response.content:
        return None
    return response.json()


def _parse_time(value: Any) -> datetime:
    if value:
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            pass
    return datetime.now()


def _scalar_attributes(attributes: Any) -> Dict[str, Any]:
    """Keep JSON-safe scalar attributes, bounded in count and text length."""
    if not isinstance(attributes, dict):
        return {}
    result: Dict[str, Any] = {}
    for key in sorted(attributes):
        if len(result) >= _MAX_ATTRIBUTES:
            break
        value = attributes[key]
        if isinstance(value, bool) or isinstance(value, (int, float)):
            result[str(key)] = value
        elif isinstance(value, str):
            result[str(key)] = value[:500]
    return result


def _state_document(item: Dict[str, Any]) -> Document:
    entity_id = str(item.get("entity_id") or "")
    domain = entity_id.split(".", 1)[0] if "." in entity_id else ""
    state = str(item.get("state") or "")
    attributes = _scalar_attributes(item.get("attributes"))
    friendly_name = str(attributes.get("friendly_name") or entity_id)
    lines = [f"state: {state}"]
    if attributes.get("unit_of_measurement"):
        lines[0] += f" {attributes['unit_of_measurement']}"
    for key in (
        "friendly_name",
        "device_class",
        "battery_level",
        "current_temperature",
        "temperature",
        "brightness",
    ):
        if key in attributes:
            lines.append(f"{key}: {attributes[key]}")
    return Document(
        doc_id=f"home_assistant:{entity_id}",
        source="home_assistant",
        doc_type="entity_state",
        content="\n".join(lines),
        title=friendly_name,
        timestamp=_parse_time(item.get("last_changed") or item.get("last_updated")),
        metadata={
            "entity_id": entity_id,
            "domain": domain,
            "state": state,
            "attributes": attributes,
        },
    )


@ConnectorRegistry.register("home_assistant")
class HomeAssistantConnector(BaseConnector):
    """Bounded access to a local Home Assistant instance."""

    connector_id = "home_assistant"
    display_name = "Home Assistant"
    auth_type = "token"

    def __init__(
        self,
        *,
        base_url: str = "",
        token: str = "",
        credentials: Optional[Dict[str, str]] = None,
    ) -> None:
        self._base_url_override = base_url
        self._token_override = token
        self._credentials = dict(credentials or {})
        self._status = SyncStatus()

    def _credential(self, key: str) -> str:
        if key in self._credentials:
            return str(self._credentials[key] or "")
        return str(get_tool_credential("home_assistant", key) or "")

    def credentials(self) -> tuple[str, str]:
        """Return the configured base URL and token."""
        url = self._base_url_override or self._credential(_URL_KEY)
        token = self._token_override or self._credential(_TOKEN_KEY)
        if not url or not token:
            raise ValueError(
                "home_assistant is not connected. Run `nico home setup` first."
            )
        return clean_base_url(url), token

    def verify_credentials(self, base_url: str, token: str) -> None:
        """Check a URL and token against ``GET /api/`` before saving them."""
        clean_url = clean_base_url(base_url)
        if not str(token or "").strip():
            raise ValueError("A Home Assistant access token is required")
        _ha_request(clean_url, str(token).strip(), "GET", "/api/")

    def set_credentials(self, base_url: str, token: str) -> None:
        """Persist a URL and long-lived token in ``credentials.toml``."""
        clean_url = clean_base_url(base_url)
        clean_token = str(token or "").strip()
        if not clean_token:
            raise ValueError("A Home Assistant access token is required")
        save_credential("home_assistant", _URL_KEY, clean_url)
        save_credential("home_assistant", _TOKEN_KEY, clean_token)
        self._base_url_override = clean_url
        self._token_override = clean_token

    def is_connected(self) -> bool:
        try:
            self.credentials()
            return True
        except (OSError, ValueError):
            return False

    def disconnect(self) -> None:
        for key in (_URL_KEY, _TOKEN_KEY):
            try:
                delete_credential("home_assistant", key)
            except (OSError, ValueError):
                pass
        self._base_url_override = ""
        self._token_override = ""
        self._credentials.clear()

    # -- reads -------------------------------------------------------------

    def states(self) -> List[Document]:
        """Return every entity state."""
        url, token = self.credentials()
        payload = _ha_request(url, token, "GET", "/api/states")
        if not isinstance(payload, list):
            raise ValueError("Unexpected Home Assistant response: expected a list")
        return [
            _state_document(item) for item in payload if isinstance(item, dict)
        ]

    def state(self, entity_id: str) -> Document:
        """Return one entity state."""
        url, token = self.credentials()
        payload = _ha_request(url, token, "GET", f"/api/states/{entity_id}")
        if not isinstance(payload, dict):
            raise ValueError("Unexpected Home Assistant response: expected an object")
        return _state_document(payload)

    def services(self) -> List[Dict[str, Any]]:
        """Return the service domains and names this instance exposes."""
        url, token = self.credentials()
        payload = _ha_request(url, token, "GET", "/api/services")
        if not isinstance(payload, list):
            raise ValueError("Unexpected Home Assistant response: expected a list")
        result: List[Dict[str, Any]] = []
        for domain in payload:
            if not isinstance(domain, dict):
                continue
            name = str(domain.get("domain") or "")
            services = sorted(
                str(service.get("service"))
                for service in (domain.get("services") or [])
                if isinstance(service, dict) and service.get("service")
            )
            if name:
                result.append({"domain": name, "services": services})
        return result

    # -- writes ------------------------------------------------------------

    def call_service(
        self,
        domain: str,
        service: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> List[Document]:
        """Call one Home Assistant service and return the changed states."""
        url, token = self.credentials()
        payload = _ha_request(
            url,
            token,
            "POST",
            f"/api/services/{domain}/{service}",
            body=dict(data or {}),
        )
        if payload is None:
            return []
        if not isinstance(payload, list):
            raise ValueError("Unexpected Home Assistant response: expected a list")
        return [
            _state_document(item) for item in payload if isinstance(item, dict)
        ]

    # -- connector protocol ------------------------------------------------

    # -- automations -------------------------------------------------------

    def automations(self) -> List[Dict[str, Any]]:
        """Return every configured automation (id plus configuration)."""
        url, token = self.credentials()
        states = _ha_request(url, token, "GET", "/api/states") or []
        result: List[Dict[str, Any]] = []
        for item in states:
            if not isinstance(item, dict):
                continue
            entity_id = str(item.get("entity_id") or "")
            if not entity_id.startswith("automation."):
                continue
            attributes = item.get("attributes") or {}
            automation_id = str(attributes.get("id") or "")
            if not automation_id:
                continue
            result.append(
                {
                    "id": automation_id,
                    "entity_id": entity_id,
                    "alias": str(attributes.get("friendly_name") or automation_id),
                    "state": str(item.get("state") or ""),
                    "last_triggered": attributes.get("last_triggered"),
                }
            )
        return result

    def save_automation(self, automation_id: str, config: Dict[str, Any]) -> Any:
        """Create or replace one automation configuration."""
        url, token = self.credentials()
        return _ha_request(
            url,
            token,
            "POST",
            f"/api/config/automation/config/{automation_id}",
            body=dict(config),
        )

    def delete_automation(self, automation_id: str) -> Any:
        """Delete one automation configuration."""
        url, token = self.credentials()
        return _ha_request(
            url,
            token,
            "DELETE",
            f"/api/config/automation/config/{automation_id}",
        )

    def sync(
        self, *, since: Optional[datetime] = None, cursor: Optional[str] = None
    ) -> Iterator[Document]:
        """Yield entity states, optionally only those changed after *since*."""
        self._status = SyncStatus(state="running")
        try:
            documents = self.states()
            if since is not None:
                documents = [
                    document for document in documents if document.timestamp > since
                ]
            self._status.items_total = len(documents)
            for document in documents:
                self._status.items_synced += 1
                yield document
            self._status.state = "complete"
            self._status.last_sync = datetime.now()
        except Exception as exc:
            self._status.state = "error"
            self._status.error = str(exc)
            raise

    def sync_status(self) -> SyncStatus:
        return self._status


__all__ = [
    "HomeAssistantConnector",
    "clean_base_url",
]
