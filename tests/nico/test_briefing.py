"""Tests for hourly briefings, operating windows and quiet hours."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from openjarvis.nico import briefing


def _config(**overrides):
    values = {
        "briefing_enabled": True,
        "briefing_start": "08:00",
        "briefing_end": "00:00",
        "briefing_sources": "",
    }
    values.update(overrides)
    return SimpleNamespace(nico=SimpleNamespace(**values))


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 6, 1, hour, minute, tzinfo=timezone.utc)


def test_default_window_is_0800_to_midnight():
    assert briefing.operating_window(_config()) == (8 * 60, 24 * 60)
    assert briefing.in_operating_window(_config(), _at(8)) is True
    assert briefing.in_operating_window(_config(), _at(7, 59)) is False
    assert briefing.in_operating_window(_config(), _at(23, 59)) is True


def test_wrapped_window_supports_quiet_hours():
    config = _config(briefing_start="22:00", briefing_end="07:00")
    assert briefing.in_operating_window(config, _at(23)) is True
    assert briefing.in_operating_window(config, _at(6)) is True
    assert briefing.in_operating_window(config, _at(12)) is False


def test_invalid_window_is_rejected():
    with pytest.raises(briefing.BriefingError):
        briefing.operating_window(_config(briefing_start="25:99"))


def test_should_send_hourly_only_inside_the_window_and_respects_critical():
    config = _config()
    assert briefing.should_send(config, now=_at(9)) is True
    assert briefing.should_send(config, now=_at(3)) is False
    assert briefing.should_send(config, now=_at(3), critical=True) is True
    assert (
        briefing.should_send(
            config, now=_at(9), last_sent_at=_at(9) - timedelta(minutes=20)
        )
        is False
    )
    assert (
        briefing.should_send(
            config, now=_at(9), last_sent_at=_at(9) - timedelta(minutes=60)
        )
        is True
    )
    assert briefing.should_send(_config(briefing_enabled=False), now=_at(9)) is False


def test_build_reports_empty_hours_without_padding(monkeypatch):
    monkeypatch.setattr(
        briefing,
        "collect",
        lambda config, **kwargs: {
            "sources": ["gmail"],
            "ok": True,
            "content": "",
            "errors": [],
            "item_count": 0,
            "collected_at": "",
        },
    )
    result = briefing.build(_config(), now=_at(10))
    assert "Nothing new needs your attention" in result["text"]
    assert "Briefing — Monday 01 June, 10:00" in result["text"]
    assert result["delivered"] is False


def test_render_includes_real_content_and_source_errors():
    text = briefing.render(
        {
            "sources": ["gmail", "calendar"],
            "ok": False,
            "content": "MESSAGES\n- Invoice from ACME due today",
            "errors": ["Connector 'calendar' not connected (no credentials)"],
        },
        now=_at(11),
        critical=True,
    )
    assert text.startswith("Critical alert")
    assert "Invoice from ACME" in text
    assert "calendar" in text


def test_collect_uses_digest_tool_and_reports_metadata(monkeypatch):
    captured = {}

    class FakeDigest:
        # Dispatched through ToolExecutor, which reads the spec before calling
        # execute; the fake must expose the same interface as the real tool.
        @property
        def spec(self):
            from openjarvis.tools._stubs import ToolSpec

            return ToolSpec(
                name="digest_collect",
                description="fake digest",
                parameters={},
                required_capabilities=["memory:read", "network:fetch"],
            )

        def execute(self, **params):
            captured.update(params)
            return SimpleNamespace(
                success=True,
                content="CALENDAR\n- 14:00 Standup",
                metadata={"count": 1, "errors": []},
            )

    monkeypatch.setattr("openjarvis.tools.digest_collect.DigestCollectTool", FakeDigest)
    result = briefing.collect(_config(briefing_sources="gmail,gcalendar"), hours_back=1)
    assert captured["sources"] == ["gmail", "gcalendar"]
    assert captured["unacted_only"] is True
    assert result["item_count"] == 1
    assert "Standup" in result["content"]


def test_schedule_registers_hourly_cron_task():
    calls = {}

    class FakeScheduler:
        def create_task(self, prompt, schedule_type, schedule_value, **kwargs):
            calls.update(
                prompt=prompt,
                type=schedule_type,
                value=schedule_value,
                tools=kwargs.get("tools"),
            )
            return SimpleNamespace(id="task-1", schedule_value=schedule_value)

    task = briefing.schedule(_config(), scheduler=FakeScheduler())
    assert task.id == "task-1"
    assert calls["type"] == "cron"
    assert calls["value"] == "0 8-23 * * *"
    assert calls["tools"] == "digest_collect"


def test_deliver_refuses_without_an_allowlisted_contact(monkeypatch):
    class FakeWhatsApp:
        allowlist = []

    monkeypatch.setattr("openjarvis.nico.whatsapp.NicoWhatsApp", FakeWhatsApp)
    with pytest.raises(briefing.BriefingError, match="allow-list"):
        briefing.deliver_whatsapp({"text": "hello"}, _config())


def test_deliver_sends_to_the_first_allowlisted_contact(monkeypatch):
    sent = {}

    class FakeWhatsApp:
        allowlist = ["919876543210"]

        def send(self, account_id, contact, text):
            sent.update(account=account_id, contact=contact, text=text)
            return {"contact": contact, "account_id": account_id}

    monkeypatch.setattr("openjarvis.nico.whatsapp.NicoWhatsApp", FakeWhatsApp)
    result = briefing.deliver_whatsapp({"text": "briefing"}, _config())
    assert sent["contact"] == "919876543210"
    assert result["delivered"] is True
