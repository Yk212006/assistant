"""Health-check and CLI tests for NICO."""

from __future__ import annotations

import json

from click.testing import CliRunner

from openjarvis.core.config import JarvisConfig, load_config
from openjarvis.nico.health import FAIL, OK, SKIPPED, WARN, run_health_checks
from openjarvis.nico.profile import apply_nico_profile
from openjarvis.security.permission_gateway import (
    get_default_gateway,
    reset_default_gateway,
)


def _local_config() -> JarvisConfig:
    config = JarvisConfig()
    config.engine.default = "ollama"
    config.nico.default_model = "qwen3.5:4b"
    return config


def _gateway_check(report):
    return next(c for c in report.checks if c.name == "permission_gateway")


def _file_config(tmp_path, monkeypatch, body: str) -> JarvisConfig:
    path = tmp_path / "config.toml"
    path.write_text(body, encoding="utf-8")
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(path))
    load_config.cache_clear()
    reset_default_gateway()
    config = load_config()
    config.security.audit_log_path = str(tmp_path / "audit.db")
    return config


# ---------------------------------------------------------------------------
# Defect A: the gateway is required only when NICO is actually active
# ---------------------------------------------------------------------------


def test_health_does_not_fail_the_gateway_when_nico_is_disabled(tmp_path, monkeypatch):
    """A disabled NICO never needed a gateway, so it must not fail health."""
    try:
        config = _file_config(
            tmp_path,
            monkeypatch,
            '[engine]\ndefault = "ollama"\n\n[nico]\nenabled = false\n',
        )
        assert config.nico.enabled is False

        report = run_health_checks(config, probe_network=False)
        check = _gateway_check(report)

        assert report.state == "disabled"
        assert check.status == WARN
        assert check.required is False
        assert report.ok is True, [c.to_dict() for c in report.checks]
        # Diagnostics report the boundary; they never install it.
        assert get_default_gateway() is None
    finally:
        reset_default_gateway()
        load_config.cache_clear()


def test_health_skips_the_gateway_when_nico_is_not_configured(tmp_path, monkeypatch):
    try:
        config = _file_config(tmp_path, monkeypatch, '[engine]\ndefault = "ollama"\n')
        assert config.nico.enabled is False

        report = run_health_checks(config, probe_network=False)
        check = _gateway_check(report)

        assert report.state == "not-configured"
        assert check.status == SKIPPED
        assert check.required is False
        assert check.name not in {c.name for c in report.failed}
        assert get_default_gateway() is None
    finally:
        reset_default_gateway()
        load_config.cache_clear()


def test_health_fails_when_an_enabled_nico_has_no_gateway(tmp_path):
    """NICO active without its approval boundary is still a genuine failure."""
    reset_default_gateway()
    config = _local_config()
    config.nico.enabled = True
    config.security.audit_log_path = str(tmp_path / "audit.db")

    report = run_health_checks(config, probe_network=False)
    check = _gateway_check(report)

    assert check.status == FAIL
    assert check.required is True
    assert [c.name for c in report.failed] == ["permission_gateway"]


def test_health_reports_an_installed_gateway_for_an_enabled_nico(tmp_path):
    reset_default_gateway()
    config = _local_config()
    config.security.audit_log_path = str(tmp_path / "audit.db")
    apply_nico_profile(config)
    try:
        assert config.nico.enabled is True

        report = run_health_checks(config, probe_network=False)
        check = _gateway_check(report)

        assert check.status == OK
        assert check.required is True
        assert "auto-approve" in check.detail
        assert report.ok is True, [c.to_dict() for c in report.checks]
        # `doctor` reads the same process-wide gateway and agrees.
        from openjarvis.cli.doctor_cmd import _check_nico_approvals

        assert _check_nico_approvals().status == "ok"
    finally:
        reset_default_gateway()


def test_health_fails_closed_when_the_gateway_cannot_be_evaluated(
    tmp_path, monkeypatch
):
    import openjarvis.security.permission_gateway as gateway_module

    reset_default_gateway()
    config = _local_config()
    config.nico.enabled = True
    config.security.audit_log_path = str(tmp_path / "audit.db")

    def _unreadable():
        raise RuntimeError("approvals database is locked")

    monkeypatch.setattr(gateway_module, "get_default_gateway", _unreadable)

    report = run_health_checks(config, probe_network=False)
    check = _gateway_check(report)

    assert check.status == FAIL
    assert check.required is True
    assert "failing closed" in check.detail
    assert report.ok is False


def test_health_and_doctor_agree_that_a_disabled_nico_needs_no_gateway(
    tmp_path, monkeypatch
):
    """The audit's contradiction: health FAIL while doctor warns."""
    from openjarvis.cli.doctor_cmd import _check_nico_approvals

    try:
        config = _file_config(
            tmp_path,
            monkeypatch,
            '[engine]\ndefault = "ollama"\n\n[nico]\nenabled = false\n',
        )
        health = _gateway_check(run_health_checks(config, probe_network=False))
        doctor = _check_nico_approvals()

        assert health.status == WARN
        assert health.required is False
        assert doctor.status == "warn", doctor
        assert "not installed" in doctor.message.lower()
    finally:
        reset_default_gateway()
        load_config.cache_clear()


def test_disabling_nico_does_not_weaken_gateway_enforcement_later(tmp_path):
    """Health output must not change what happens once NICO is enabled."""
    reset_default_gateway()
    config = _local_config()
    config.nico.enabled = False
    config.security.audit_log_path = str(tmp_path / "audit.db")
    assert _gateway_check(run_health_checks(config, probe_network=False)).status in {
        SKIPPED,
        WARN,
    }
    assert get_default_gateway() is None

    config.nico.enabled = True
    apply_nico_profile(config)
    try:
        gateway = get_default_gateway()
        assert gateway is not None
        decision = gateway.authorize_tool_call(
            "shell_exec", {"command": "echo hi"}, agent_id="health-test"
        )
        assert decision.allowed is False
        assert decision.requires_approval is True
        assert decision.approval_id
        after = _gateway_check(run_health_checks(config, probe_network=False))
        assert after.status == OK
    finally:
        reset_default_gateway()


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
    # No file backs this object, so nothing requires a gateway and the report
    # has no failures (the audit's false FAIL is gone).
    assert payload["ok"] is True, payload["checks"]
    assert payload["state"] == "not-configured"
    assert isinstance(payload["checks"], list)
    # Configuration facts are shared with `nico install status` (D1); `queue`
    # carries the counts-only notification summary added with approval and
    # uncertain delivery states.
    assert {"ok", "state", "config", "summary", "queue", "checks"} == set(payload)
    assert payload["queue"] == {}
    # `_local_config` never applied the profile, so the object says disabled.
    assert payload["config"]["profile_enabled"] is False
    assert {c["name"]: c["status"] for c in payload["checks"]}[
        "permission_gateway"
    ] == SKIPPED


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

    # A disabled NICO is not a failure by itself, so this uses a genuinely
    # invalid NICO setting to prove the exit code still follows real failures.
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[engine]\ndefault = "ollama"\n\n[nico]\nenabled = false\n'
        "mobile_max_history = 9999\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(config_path))
    load_config.cache_clear()
    reset_default_gateway()
    try:
        result = CliRunner().invoke(
            cli, ["--quiet", "health", "--json", "--no-network"]
        )
        assert result.exit_code == 1, result.output
        payload = json.loads(result.output)
        assert payload["ok"] is False
        failed = {c["name"] for c in payload["checks"] if c["status"] == FAIL}
        assert "config" in failed
        assert "permission_gateway" not in failed
    finally:
        reset_default_gateway()
        load_config.cache_clear()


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
