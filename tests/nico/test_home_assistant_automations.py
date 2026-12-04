"""Tests for Home Assistant automation management through NICO."""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from openjarvis.nico.home_assistant import NicoHomeAssistant, NicoHomeAssistantError
from openjarvis.security.permission_gateway import ActionRequest, classify_risk
from openjarvis.tools.home_assistant import home_assistant_tools


class FakeHA:
    def __init__(self) -> None:
        self.saved: Dict[str, Dict[str, Any]] = {}
        self.deleted: List[str] = []
        self.fail = False

    def is_connected(self) -> bool:
        return True

    def _check(self) -> None:
        if self.fail:
            raise RuntimeError("Home Assistant is unreachable")

    def automations(self) -> List[Dict[str, Any]]:
        self._check()
        return [
            {
                "id": "evening_lights",
                "entity_id": "automation.evening_lights",
                "alias": "Evening lights",
                "state": "on",
                "last_triggered": None,
            }
        ]

    def save_automation(self, automation_id: str, config: Dict[str, Any]) -> Any:
        self._check()
        self.saved[automation_id] = config
        return {"result": "ok"}

    def delete_automation(self, automation_id: str) -> Any:
        self._check()
        self.deleted.append(automation_id)
        return None


def _service() -> tuple[NicoHomeAssistant, FakeHA]:
    fake = FakeHA()
    return NicoHomeAssistant({"home_assistant": fake}), fake


def _automation(**overrides: Any) -> Dict[str, Any]:
    config: Dict[str, Any] = {
        "alias": "Evening lights",
        "trigger": [{"platform": "time", "at": "19:00:00"}],
        "action": [
            {
                "service": "light.turn_on",
                "target": {"entity_id": "light.living_room"},
            }
        ],
        "mode": "single",
    }
    config.update(overrides)
    return config


def test_list_automations():
    service, _ = _service()
    items = service.automations()
    assert items[0]["id"] == "evening_lights"
    assert items[0]["state"] == "on"


def test_save_automation_validates_and_forwards():
    service, fake = _service()
    result = service.save_automation("evening_lights", _automation())
    assert result == {"id": "evening_lights", "alias": "Evening lights", "saved": True}
    assert fake.saved["evening_lights"]["trigger"][0]["at"] == "19:00:00"


def test_delete_automation_requires_a_safe_id():
    service, fake = _service()
    assert service.delete_automation("evening_lights")["deleted"] is True
    assert fake.deleted == ["evening_lights"]
    with pytest.raises(NicoHomeAssistantError, match="Automation ids"):
        service.delete_automation("../config")


def test_automation_shape_is_enforced():
    service, _ = _service()
    with pytest.raises(NicoHomeAssistantError, match="alias"):
        service.save_automation("x", _automation(alias=""))
    with pytest.raises(NicoHomeAssistantError, match="trigger"):
        service.save_automation("x", _automation(trigger=[]))
    with pytest.raises(NicoHomeAssistantError, match="action"):
        service.save_automation("x", _automation(action=[]))
    with pytest.raises(NicoHomeAssistantError, match="mode"):
        service.save_automation("x", _automation(mode="sometimes"))


def test_shell_and_restart_actions_are_refused():
    service, fake = _service()
    shell = _automation(action=[{"service": "shell_command.run_backup"}])
    with pytest.raises(NicoHomeAssistantError, match="not allowed"):
        service.save_automation("x", shell)
    nested = _automation(
        action=[
            {
                "if": [{"condition": "state", "entity_id": "light.a", "state": "on"}],
                "then": [{"service": "homeassistant.restart"}],
            }
        ]
    )
    with pytest.raises(NicoHomeAssistantError, match="not allowed"):
        service.save_automation("x", nested)
    assert fake.saved == {}


def test_connector_errors_surface_through_the_module():
    service, fake = _service()
    fake.fail = True
    with pytest.raises((NicoHomeAssistantError, RuntimeError), match="unreachable"):
        service.automations()


def test_automation_tools_report_json_and_risk_tiers():
    service, _ = _service()
    tools = {tool.tool_id: tool for tool in home_assistant_tools(service=service)}

    listing = tools["home_assistant_automations"].execute()
    assert listing.success is True
    assert json.loads(listing.content)["count"] == 1

    saved = tools["home_assistant_save_automation"].execute(
        automation_id="evening_lights", config=_automation()
    )
    assert saved.success is True

    deleted = tools["home_assistant_delete_automation"].execute(
        automation_id="evening_lights"
    )
    assert deleted.success is True

    assert (
        classify_risk(
            ActionRequest("home_assistant_automations", {}, capabilities=())
        ).name
        == "READ_ONLY"
    )
    assert (
        classify_risk(
            ActionRequest("home_assistant_save_automation", {}, capabilities=())
        ).name
        == "HIGH"
    )
    assert (
        classify_risk(
            ActionRequest("home_assistant_delete_automation", {}, capabilities=())
        ).name
        == "CRITICAL"
    )
    assert tools["home_assistant_save_automation"].spec.requires_confirmation is True
