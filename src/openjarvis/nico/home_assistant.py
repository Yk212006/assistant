"""NICO Home Assistant operations — validated reads and tiered control.

The connector owns HTTP access. This module decides which entities and
services may be controlled and validates every service payload before it can
reach Home Assistant:

* reads are bounded and may be filtered by domain or text;
* routine control (lights, switches, fans, media players, climate, covers,
  scenes and scripts) is **medium** risk;
* locks and alarm panels are **high** risk and are only reachable through the
  separate secure tool, so a medium-risk approval can never unlock a door;
* payloads accept only a small known set of fields with bounded values, and
  lock/alarm calls accept no payload at all.

The permission gateway is still the authority for whether a tool body runs.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Optional

from openjarvis.connectors._stubs import Document

_ENTITY_CHARS = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
_MAX_ENTITY_CHARS = 128
_MAX_QUERY_CHARS = 200
_MAX_RESULTS = 200

# Routine controls. A medium-risk approval covers these only.
CONTROL_SERVICES: Dict[str, frozenset[str]] = {
    "light": frozenset({"turn_on", "turn_off", "toggle"}),
    "switch": frozenset({"turn_on", "turn_off", "toggle"}),
    "input_boolean": frozenset({"turn_on", "turn_off", "toggle"}),
    "fan": frozenset({"turn_on", "turn_off", "toggle", "set_percentage"}),
    "media_player": frozenset(
        {
            "turn_on",
            "turn_off",
            "media_play",
            "media_pause",
            "media_stop",
            "volume_set",
            "volume_mute",
            "select_source",
        }
    ),
    "cover": frozenset(
        {"open_cover", "close_cover", "stop_cover", "set_cover_position"}
    ),
    "climate": frozenset(
        {"turn_on", "turn_off", "set_temperature", "set_hvac_mode", "set_fan_mode"}
    ),
    "scene": frozenset({"turn_on"}),
    "script": frozenset({"turn_on", "turn_off"}),
}

# Physical access. Only the high-risk tool may call these.
SECURE_SERVICES: Dict[str, frozenset[str]] = {
    "lock": frozenset({"lock", "unlock", "open"}),
    "alarm_control_panel": frozenset(
        {"alarm_arm_home", "alarm_arm_away", "alarm_arm_night", "alarm_disarm"}
    ),
}

_ALLOWED_DATA: Dict[str, frozenset[str]] = {
    "light": frozenset(
        {
            "brightness",
            "brightness_pct",
            "color_temp_kelvin",
            "transition",
            "effect",
            "rgb_color",
        }
    ),
    "fan": frozenset({"percentage"}),
    "cover": frozenset({"position"}),
    "climate": frozenset({"temperature", "hvac_mode", "fan_mode"}),
    "media_player": frozenset({"volume_level", "source", "is_volume_muted"}),
    "scene": frozenset(),
    "script": frozenset(),
    "switch": frozenset(),
    "input_boolean": frozenset(),
    "lock": frozenset(),
    "alarm_control_panel": frozenset(),
}

_HVAC_MODES = frozenset({"off", "heat", "cool", "heat_cool", "auto", "dry", "fan_only"})


class NicoHomeAssistantError(RuntimeError):
    """Raised when a Home Assistant action is invalid or cannot run."""


class HomeAssistantNotConnectedError(NicoHomeAssistantError):
    """Raised when no Home Assistant URL and token are configured."""


def _bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(parsed, maximum))


def _entity_id(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        raise NicoHomeAssistantError("An entity id is required.")
    if len(text) > _MAX_ENTITY_CHARS or not _ENTITY_CHARS.fullmatch(text):
        raise NicoHomeAssistantError(
            "The entity id must look like 'domain.object_id' using lowercase "
            "letters, digits and underscores."
        )
    return text


def _service(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text or not re.fullmatch(r"[a-z0-9_]+", text):
        raise NicoHomeAssistantError("A valid service name is required.")
    return text


def _number(value: Any, *, what: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise NicoHomeAssistantError(f"{what} must be a number.")
    parsed = float(value)
    if parsed < minimum or parsed > maximum:
        raise NicoHomeAssistantError(f"{what} must be between {minimum} and {maximum}.")
    return parsed


def _clean_data(domain: str, data: Any) -> Dict[str, Any]:
    if data in (None, ""):
        return {}
    if not isinstance(data, dict):
        raise NicoHomeAssistantError("Service data must be an object.")
    allowed = _ALLOWED_DATA.get(domain, frozenset())
    cleaned: Dict[str, Any] = {}
    for key, value in data.items():
        name = str(key)
        if name not in allowed:
            raise NicoHomeAssistantError(
                f"Service data field '{name}' is not allowed for {domain}."
            )
        if name == "brightness":
            cleaned[name] = int(
                _number(value, what="brightness", minimum=0, maximum=255)
            )
        elif name == "brightness_pct":
            cleaned[name] = int(
                _number(value, what="brightness_pct", minimum=0, maximum=100)
            )
        elif name == "color_temp_kelvin":
            cleaned[name] = int(
                _number(value, what="color_temp_kelvin", minimum=2000, maximum=10000)
            )
        elif name == "transition":
            cleaned[name] = _number(value, what="transition", minimum=0, maximum=300)
        elif name == "percentage":
            cleaned[name] = int(
                _number(value, what="percentage", minimum=0, maximum=100)
            )
        elif name == "position":
            cleaned[name] = int(_number(value, what="position", minimum=0, maximum=100))
        elif name == "temperature":
            cleaned[name] = _number(value, what="temperature", minimum=5, maximum=35)
        elif name == "volume_level":
            cleaned[name] = _number(value, what="volume_level", minimum=0, maximum=1)
        elif name == "hvac_mode":
            mode = str(value or "").strip().lower()
            if mode not in _HVAC_MODES:
                raise NicoHomeAssistantError("Unsupported HVAC mode.")
            cleaned[name] = mode
        elif name in {"fan_mode", "effect", "source"}:
            text = str(value or "").strip()
            if not text or len(text) > 100:
                raise NicoHomeAssistantError(f"{name} must be a short string.")
            cleaned[name] = text
        elif name == "is_volume_muted":
            if not isinstance(value, bool):
                raise NicoHomeAssistantError("is_volume_muted must be true or false.")
            cleaned[name] = value
        elif name == "rgb_color":
            if (
                not isinstance(value, (list, tuple))
                or len(value) != 3
                or any(
                    isinstance(channel, bool)
                    or not isinstance(channel, int)
                    or channel < 0
                    or channel > 255
                    for channel in value
                )
            ):
                raise NicoHomeAssistantError(
                    "rgb_color must be three integers between 0 and 255."
                )
            cleaned[name] = [int(channel) for channel in value]
    return cleaned


class NicoHomeAssistant:
    """Validated Home Assistant reads and tiered device control."""

    def __init__(self, connectors: Optional[Mapping[str, Any]] = None) -> None:
        self._connectors = dict(connectors or {})

    def _connector(self) -> Any:
        if "home_assistant" in self._connectors:
            connector = self._connectors["home_assistant"]
        else:
            from openjarvis.connectors.home_assistant import HomeAssistantConnector

            connector = HomeAssistantConnector()
        if not connector.is_connected():
            raise HomeAssistantNotConnectedError(
                "home_assistant is not connected. Run `nico home setup` first."
            )
        return connector

    @staticmethod
    def _guard(call: Any) -> Any:
        try:
            return call()
        except (NicoHomeAssistantError, ValueError):
            raise
        except Exception as exc:  # httpx errors and connector failures
            raise NicoHomeAssistantError(
                f"Home Assistant request failed: {type(exc).__name__}: {exc}"
            ) from exc

    # -- reads -------------------------------------------------------------

    def states(
        self,
        *,
        domain: str = "",
        query: str = "",
        max_results: int = 100,
    ) -> List[Document]:
        """Return bounded entity states, optionally filtered."""
        clean_domain = str(domain or "").strip().lower()
        if clean_domain and not re.fullmatch(r"[a-z0-9_]+", clean_domain):
            raise NicoHomeAssistantError("The domain filter is invalid.")
        text = str(query or "").strip().lower()
        if len(text) > _MAX_QUERY_CHARS:
            raise NicoHomeAssistantError("The search text is too long.")
        limit = _bounded_int(max_results, 100, 1, _MAX_RESULTS)
        documents = self._guard(lambda: self._connector().states())
        result: List[Document] = []
        for document in documents:
            metadata = document.metadata or {}
            if clean_domain and metadata.get("domain") != clean_domain:
                continue
            if text and not (
                text in str(metadata.get("entity_id") or "").lower()
                or text in str(document.title or "").lower()
                or text in str(metadata.get("state") or "").lower()
            ):
                continue
            result.append(document)
            if len(result) >= limit:
                break
        return result

    def state(self, entity_id: str) -> Document:
        """Read one entity state."""
        return self._guard(lambda: self._connector().state(_entity_id(entity_id)))

    # -- control -----------------------------------------------------------

    def control(
        self,
        entity_id: str,
        service: str,
        data: Any = None,
        *,
        secure: bool = False,
    ) -> List[Document]:
        """Call a routine (or, with ``secure``, a lock/alarm) service."""
        target = _entity_id(entity_id)
        domain = target.split(".", 1)[0]
        name = _service(service)
        services = SECURE_SERVICES if secure else CONTROL_SERVICES
        allowed = services.get(domain)
        if allowed is None:
            kind = "the secure lock/alarm tool" if secure else "routine control"
            fix = "routine control" if secure else "the secure lock/alarm tool"
            raise NicoHomeAssistantError(
                f"Domain '{domain}' is not available through {kind}; use {fix}."
            )
        if name not in allowed:
            raise NicoHomeAssistantError(
                f"Service '{domain}.{name}' is not allowed through this tool."
            )
        payload = _clean_data(domain, data)
        call = {"entity_id": target}
        call.update(payload)
        return self._guard(lambda: self._connector().call_service(domain, name, call))

    # -- automations -------------------------------------------------------

    def automations(self) -> List[Dict[str, Any]]:
        """List the automations this instance exposes."""
        return self._guard(lambda: self._connector().automations())

    def save_automation(self, automation_id: str, config: Any) -> Dict[str, Any]:
        """Create or replace one automation after validating its shape."""
        target = _automation_id(automation_id)
        payload = _clean_automation(config)
        self._guard(lambda: self._connector().save_automation(target, payload))
        return {"id": target, "alias": payload["alias"], "saved": True}

    def delete_automation(self, automation_id: str) -> Dict[str, Any]:
        """Delete one automation configuration (destructive)."""
        target = _automation_id(automation_id)
        self._guard(lambda: self._connector().delete_automation(target))
        return {"id": target, "deleted": True}


_AUTOMATION_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_FORBIDDEN_AUTOMATION_SERVICES = (
    "shell_command.",
    "python_script.",
    "hassio.",
    "homeassistant.restart",
    "homeassistant.stop",
)


def _automation_id(value: Any) -> str:
    text = str(value or "").strip()
    if not _AUTOMATION_ID.fullmatch(text):
        raise NicoHomeAssistantError(
            "Automation ids use letters, numbers, underscores and hyphens only."
        )
    return text


def _reject_unsafe_actions(node: Any, depth: int = 0) -> None:
    if depth > 12:
        raise NicoHomeAssistantError("The automation is nested too deeply.")
    if isinstance(node, dict):
        service = node.get("service") or node.get("action")
        if isinstance(service, str):
            lowered = service.strip().lower()
            if any(lowered.startswith(item) for item in _FORBIDDEN_AUTOMATION_SERVICES):
                raise NicoHomeAssistantError(
                    f"Automation action '{service}' is not allowed."
                )
        for value in node.values():
            _reject_unsafe_actions(value, depth + 1)
    elif isinstance(node, list):
        for item in node:
            _reject_unsafe_actions(item, depth + 1)


def _clean_automation(config: Any) -> Dict[str, Any]:
    if not isinstance(config, Mapping):
        raise NicoHomeAssistantError("An automation configuration is required.")
    payload = dict(config)
    alias = str(payload.get("alias") or "").strip()
    if not alias or len(alias) > 100:
        raise NicoHomeAssistantError(
            "An automation needs an alias of 1-100 characters."
        )
    payload["alias"] = alias
    description = payload.get("description")
    if description is not None:
        text = str(description).strip()
        if len(text) > 500:
            raise NicoHomeAssistantError("The automation description is too long.")
        payload["description"] = text
    triggers = payload.get("trigger") or payload.get("triggers")
    actions = payload.get("action") or payload.get("actions")
    if not isinstance(triggers, (list, dict)) or not triggers:
        raise NicoHomeAssistantError("An automation needs at least one trigger.")
    if not isinstance(actions, (list, dict)) or not actions:
        raise NicoHomeAssistantError("An automation needs at least one action.")
    if payload.get("mode") not in {None, "single", "restart", "queued", "parallel"}:
        raise NicoHomeAssistantError("Unsupported automation mode.")
    _reject_unsafe_actions(payload)
    return payload


__all__ = [
    "CONTROL_SERVICES",
    "HomeAssistantNotConnectedError",
    "NicoHomeAssistant",
    "NicoHomeAssistantError",
    "SECURE_SERVICES",
]
