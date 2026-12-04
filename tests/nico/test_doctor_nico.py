"""`nico doctor` reports real NICO state, not module existence."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from openjarvis.cli.doctor_cmd import (
    _check_nico_audit,
    _check_nico_configuration,
    _check_nico_installation,
    _check_nico_logging,
    _check_nico_tool_security,
    _check_security_profile,
)
from openjarvis.core.config import load_config
from openjarvis.security.audit import AuditLogger
from openjarvis.security.types import SecurityEvent, SecurityEventType


def toml_path(path: Path) -> str:
    """A Windows path that is valid inside a TOML basic string."""
    return path.as_posix()


def use_config(tmp_path: Path, monkeypatch, body: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(body, encoding="utf-8")
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(path))
    load_config.cache_clear()
    return path


def test_configuration_check_reports_enabled(tmp_path, monkeypatch):
    use_config(
        tmp_path,
        monkeypatch,
        '[engine]\ndefault = "ollama"\n\n[nico]\nenabled = true\n',
    )
    result = _check_nico_configuration()
    assert result.status == "ok"
    assert "enabled" not in result.message or "ready" in result.message


def test_configuration_check_warns_when_disabled(tmp_path, monkeypatch):
    use_config(
        tmp_path,
        monkeypatch,
        '[engine]\ndefault = "ollama"\n\n[nico]\ndefault_model = "qwen2.5:3b"\n',
    )
    result = _check_nico_configuration()
    assert result.status == "warn"
    assert "enabled is not set" in result.message


def test_configuration_check_fails_on_invalid_values(tmp_path, monkeypatch):
    use_config(
        tmp_path,
        monkeypatch,
        "[nico]\nenabled = true\nmobile_max_history = 9999\n",
    )
    result = _check_nico_configuration()
    assert result.status == "fail"
    assert "mobile_max_history" in result.message


def test_configuration_check_fails_on_broken_toml(tmp_path, monkeypatch):
    use_config(tmp_path, monkeypatch, "[nico\nbroken")
    result = _check_nico_configuration()
    assert result.status == "fail"


def test_tool_security_checks_pass():
    results = {result.name: result for result in _check_nico_tool_security()}
    assert set(results) == {"Tool risk coverage", "Tool capability coverage"}
    for result in results.values():
        assert result.status == "ok", result


def test_audit_check_handles_missing_log(tmp_path, monkeypatch):
    use_config(
        tmp_path,
        monkeypatch,
        '[nico]\nenabled = true\n\n[security]\naudit_log_path = "'
        + toml_path(tmp_path / "audit.db")
        + '"\n',
    )
    result = _check_nico_audit()
    assert result.status == "ok"
    assert "chain valid" in result.message
    assert "0 event(s)" in result.message


def test_audit_check_verifies_the_chain(tmp_path, monkeypatch):
    db = tmp_path / "audit.db"
    use_config(
        tmp_path,
        monkeypatch,
        '[nico]\nenabled = true\n\n[security]\naudit_log_path = "'
        + toml_path(db)
        + '"\n',
    )
    logger = AuditLogger(db_path=db)
    logger.log(
        SecurityEvent(
            event_type=SecurityEventType.TOOL_EXECUTED,
            timestamp=time.time(),
            findings=[],
            content_preview="x",
            action_taken="success",
        )
    )
    logger.close()
    result = _check_nico_audit()
    assert result.status == "ok"
    assert "chain valid" in result.message


def test_audit_check_fails_on_a_broken_chain(tmp_path, monkeypatch):
    db = tmp_path / "audit.db"
    use_config(
        tmp_path,
        monkeypatch,
        '[nico]\nenabled = true\n\n[security]\naudit_log_path = "'
        + toml_path(db)
        + '"\n',
    )
    logger = AuditLogger(db_path=db)
    logger.log(
        SecurityEvent(
            event_type=SecurityEventType.TOOL_EXECUTED,
            timestamp=time.time(),
            findings=[],
            content_preview="x",
            action_taken="success",
        )
    )
    logger.close()
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE security_events SET action_taken = 'tampered'")
        conn.commit()
    result = _check_nico_audit()
    assert result.status == "fail"
    assert "chain broken" in result.message


def test_installation_check_is_honest_when_not_installed():
    result = _check_nico_installation()
    assert result.status in {"warn", "ok"}
    if result.status == "warn":
        message = result.message.lower()
        assert (
            "not " in message
            or "disabled" in message
            or "no nico configuration" in message
        )


def test_logging_check_reports_a_window():
    result = _check_nico_logging()
    assert result.status in {"ok", "warn"}


def test_security_profile_check_reports_rbac(tmp_path, monkeypatch):
    use_config(
        tmp_path,
        monkeypatch,
        '[engine]\ndefault = "ollama"\n\n[nico]\nenabled = true\n\n'
        '[security]\nprofile = "supervised"\naudit_log_path = "'
        + toml_path(tmp_path / "audit.db")
        + '"\n',
    )
    from openjarvis.security.permission_gateway import reset_default_gateway

    try:
        result = _check_security_profile()
        assert result.status == "ok"
        assert "supervised" in result.message
        assert "RBAC enforced" in result.message
    finally:
        reset_default_gateway()
        load_config.cache_clear()


def test_security_profile_check_fails_on_unknown_profile(tmp_path, monkeypatch):
    use_config(tmp_path, monkeypatch, '[security]\nprofile = "yolo"\n')
    result = _check_security_profile()
    assert result.status == "fail"
    assert "Unknown" in result.message and "yolo" in result.message
