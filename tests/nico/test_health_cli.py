"""Health-check and CLI tests for NICO."""

from __future__ import annotations

import json

from click.testing import CliRunner

from openjarvis.core.config import JarvisConfig, load_config
from openjarvis.nico.health import FAIL, OK, SKIPPED, run_health_checks
from openjarvis.nico.profile import apply_nico_profile
from openjarvis.security.permission_gateway import reset_default_gateway


def _local_config() -> JarvisConfig:
    config = JarvisConfig()
    config.engine.default = "ollama"
    config.nico.default_model = "qwen3.5:4b"
    return config


def test_health_fails_when_gateway_is_missing(tmp_path):
    config = _local_config()
    config.security.audit_log_path = str(tmp_path / "audit.db")
    report = run_health_checks(config, probe_network=False)
    gateway_check = next(c for c in report.checks if c.name == "permission_gateway")
    assert gateway_check.status == FAIL
    assert report.ok is False


def test_health_passes_with_profile_installed(tmp_path):
    reset_default_gateway()
    config = _local_config()
    config.security.audit_log_path = str(tmp_path / "audit.db")
    apply_nico_profile(config)
    try:
        report = run_health_checks(config, probe_network=False)
        assert report.ok is True, [c.to_dict() for c in report.checks]
        names = {c.name: c.status for c in report.checks}
        assert names["permission_gateway"] == OK
        assert names["ollama"] == SKIPPED
    finally:
        reset_default_gateway()


def test_health_reports_cloud_engine_as_failure():
    reset_default_gateway()
    config = JarvisConfig()
    config.engine.default = "openai"
    config.nico.local_only = True
    report = run_health_checks(config, probe_network=False)
    engine_check = next(c for c in report.checks if c.name == "engine")
    assert engine_check.status == FAIL
    assert "cloud" in engine_check.detail


def test_health_json_is_stable(tmp_path):
    config = _local_config()
    config.security.audit_log_path = str(tmp_path / "audit.db")
    payload = json.loads(run_health_checks(config, probe_network=False).to_json())
    assert payload["ok"] is False
    assert isinstance(payload["checks"], list)
    # Configuration facts are shared with `nico install status` (D1).
    assert {"ok", "state", "config", "summary", "checks"} == set(payload)
    # `_local_config` never applied the profile, so the object says disabled.
    assert payload["config"]["profile_enabled"] is False


def test_cli_about_reports_identity():
    from openjarvis.cli import cli

    result = CliRunner().invoke(cli, ["--quiet", "about", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["assistant"] == "NICO"
    assert payload["foundation"] == "OpenJarvis"


def test_cli_permissions_pending_is_empty():
    from openjarvis.cli import cli

    result = CliRunner().invoke(cli, ["--quiet", "permissions", "pending"])
    assert result.exit_code == 0, result.output
    assert "No pending approval requests" in result.output


def test_cli_health_exit_code_reflects_failures(tmp_path, monkeypatch):
    from openjarvis.cli import cli

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[engine]\ndefault = "ollama"\n\n[nico]\nenabled = false\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(config_path))
    load_config.cache_clear()
    reset_default_gateway()
    result = CliRunner().invoke(cli, ["--quiet", "health", "--json", "--no-network"])
    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["ok"] is False


def test_cli_health_passes_with_nico_profile(tmp_path, monkeypatch):
    from openjarvis.cli import cli

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[engine]\ndefault = "ollama"\n\n[nico]\nenabled = true\n'
        'default_model = "qwen3.5:4b"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(config_path))
    load_config.cache_clear()
    reset_default_gateway()
    try:
        result = CliRunner().invoke(
            cli, ["--quiet", "health", "--json", "--no-network"]
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["ok"] is True
        assert payload["summary"]["fail"] == 0
    finally:
        reset_default_gateway()
        load_config.cache_clear()


def test_cli_approve_flow(tmp_path, monkeypatch):
    from openjarvis.cli import cli
    from openjarvis.security.permission_gateway import get_default_gateway

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[engine]\ndefault = "ollama"\n\n[nico]\nenabled = true\n', encoding="utf-8"
    )
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(config_path))
    load_config.cache_clear()
    reset_default_gateway()
    try:
        # Loading the config applies the NICO profile, which installs the gateway.
        load_config()
        gateway = get_default_gateway()
        assert gateway is not None
        decision = gateway.authorize_tool_call(
            "shell_exec", {"command": "echo hi"}, agent_id="cli-test"
        )
        runner = CliRunner()
        pending = runner.invoke(cli, ["--quiet", "permissions", "pending"])
        assert decision.approval_id in pending.output
        approved = runner.invoke(
            cli, ["--quiet", "permissions", "approve", decision.approval_id]
        )
        assert approved.exit_code == 0, approved.output
        assert "Approved" in approved.output
        assert gateway.authorize_tool_call(
            "shell_exec", {"command": "echo hi"}, agent_id="cli-test"
        ).allowed
    finally:
        reset_default_gateway()
        load_config.cache_clear()
