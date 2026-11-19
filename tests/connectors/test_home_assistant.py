"""Offline tests for the Home Assistant connector."""

from __future__ import annotations

import pytest

from openjarvis.connectors import home_assistant as module
from openjarvis.connectors.home_assistant import (
    HomeAssistantConnector,
    clean_base_url,
)


@pytest.mark.parametrize(
    "url,expected",
    [
        ("http://homeassistant.local:8123/", "http://homeassistant.local:8123"),
        ("https://ha.example.com", "https://ha.example.com"),
        ("https://ha.example.com/sub/", "https://ha.example.com/sub"),
    ],
)
def test_base_url_normalization(url: str, expected: str) -> None:
    assert clean_base_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "",
        "ftp://ha.local",
        "http://",
        "http://user:pass@ha.local",
        "http://ha.local/?token=abc",
        "http://ha.local/#fragment",
        "http://ha.local/../etc",
    ],
)
def test_base_url_rejects_unsafe_values(url: str) -> None:
    with pytest.raises(ValueError):
        clean_base_url(url)


def test_states_and_services_are_normalized(monkeypatch) -> None:
    payload = [
        {
            "entity_id": "light.kitchen",
            "state": "on",
            "attributes": {
                "friendly_name": "Kitchen Light",
                "brightness": 120,
                "unsupported": {"nested": True},
            },
            "last_changed": "2026-05-01T09:30:00Z",
        }
    ]
    calls = []

    def fake_request(base_url, token, method, path, *, body=None):
        calls.append((base_url, token, method, path, body))
        if path == "/api/states":
            return payload
        if path == "/api/services":
            return [{"domain": "light", "services": [{"service": "turn_on"}]}]
        if path == "/api/states/light.kitchen":
            return payload[0]
        if path == "/api/services/light/turn_on":
            return payload
        raise AssertionError(path)

    monkeypatch.setattr(module, "_ha_request", fake_request)
    connector = HomeAssistantConnector(
        base_url="http://ha.local:8123",
        token="secret",
    )
    documents = connector.states()
    assert documents[0].metadata["entity_id"] == "light.kitchen"
    assert documents[0].metadata["attributes"]["brightness"] == 120
    assert "unsupported" not in documents[0].metadata["attributes"]
    assert documents[0].title == "Kitchen Light"

    assert connector.state("light.kitchen").metadata["state"] == "on"
    assert connector.services() == [
        {"domain": "light", "services": ["turn_on"]}
    ]
    changed = connector.call_service(
        "light", "turn_on", {"entity_id": "light.kitchen"}
    )
    assert changed[0].doc_id == "home_assistant:light.kitchen"
    assert calls[-1][2:5] == (
        "POST",
        "/api/services/light/turn_on",
        {"entity_id": "light.kitchen"},
    )


def test_is_connected_requires_url_and_token() -> None:
    assert (
        HomeAssistantConnector(
            base_url="http://ha.local", token="secret"
        ).is_connected()
        is True
    )
    assert (
        HomeAssistantConnector(
            base_url="http://ha.local", token=""
        ).is_connected()
        is False
    )
