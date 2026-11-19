"""Tests for the shared dashboard snapshot used by the PWA."""

from __future__ import annotations

from openjarvis.core.config import JarvisConfig
from openjarvis.nico import dashboard


def _config() -> JarvisConfig:
    config = JarvisConfig()
    config.nico.enabled = True
    config.nico.assistant_name = "NICO"
    return config


def test_snapshot_contains_every_section(monkeypatch):
    monkeypatch.setattr(
        dashboard, "_model_section", lambda config: {"model": "qwen2.5:3b"}
    )
    monkeypatch.setattr(
        dashboard, "_system_metrics", lambda: {"cpu_percent": 12.5, "disk_free_gb": 40}
    )
    monkeypatch.setattr(
        dashboard,
        "_health_section",
        lambda config: {"ok": True, "summary": {}, "checks": []},
    )
    monkeypatch.setattr(dashboard, "_approvals_section", lambda config: {"pending": 2})
    monkeypatch.setattr(
        dashboard, "_scheduler_section", lambda config: {"tasks": {"active": 1}}
    )
    monkeypatch.setattr(dashboard, "_backup_section", lambda config: {"count": 3})
    monkeypatch.setattr(
        dashboard, "_integration_section", lambda: [{"id": "gmail", "connected": False}]
    )
    monkeypatch.setattr(
        dashboard, "_security_section", lambda config: {"rbac_enforced": True}
    )
    monkeypatch.setattr(
        dashboard, "_whatsapp_section", lambda config: {"enabled": False}
    )

    snapshot = dashboard.snapshot(_config())
    assert snapshot["assistant"]["name"] == "NICO"
    assert snapshot["model"]["model"] == "qwen2.5:3b"
    assert snapshot["system"]["cpu_percent"] == 12.5
    assert snapshot["approvals"]["pending"] == 2
    assert snapshot["backups"]["count"] == 3
    assert snapshot["integrations"][0]["id"] == "gmail"
    assert snapshot["generated_at"]


def test_health_section_returns_real_checks():
    section = dashboard._health_section(_config())
    assert isinstance(section["ok"], bool)
    assert section["checks"], "the PWA needs at least one health check"
    assert "summary" in section
    for check in section["checks"]:
        assert {"name", "status", "detail"} <= set(check)


def test_a_failing_section_reports_an_error_without_breaking_the_snapshot(monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("ollama is down")

    monkeypatch.setattr(dashboard, "_model_section", boom)
    monkeypatch.setattr(dashboard, "_system_metrics", lambda: {})
    monkeypatch.setattr(
        dashboard,
        "_health_section",
        lambda config: {"ok": False, "summary": {}, "checks": []},
    )
    monkeypatch.setattr(dashboard, "_approvals_section", lambda config: {"pending": 0})
    monkeypatch.setattr(dashboard, "_scheduler_section", lambda config: {})
    monkeypatch.setattr(dashboard, "_backup_section", lambda config: {})
    monkeypatch.setattr(dashboard, "_integration_section", lambda: [])
    monkeypatch.setattr(dashboard, "_security_section", lambda config: {})
    monkeypatch.setattr(dashboard, "_whatsapp_section", lambda config: {})

    snapshot = dashboard.snapshot(_config())
    assert "error" in snapshot["model"]
    assert "ollama is down" in snapshot["model"]["error"]
    assert snapshot["assistant"]["enabled"] is True
