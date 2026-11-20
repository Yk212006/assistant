"""One consistent NICO status model for health and install status (D1)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from openjarvis.core.config import JarvisConfig, load_config
from openjarvis.nico import status as status_module
from openjarvis.nico.health import OK, WARN, run_health_checks
from openjarvis.nico.installer import CommandResult, Installer, InstallPaths
from openjarvis.nico.status import (
    DEGRADED,
    DISABLED,
    FAILED,
    INSTALLED,
    NOT_CONFIGURED,
    READY,
    RUNNING,
    ConfigFacts,
    Requirement,
    evaluate_status,
    facts_for_config,
    read_config_facts,
)
from openjarvis.security.permission_gateway import reset_default_gateway


def write_config(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def enabled_facts(**overrides) -> ConfigFacts:
    values = {
        "path": Path("config.toml"),
        "exists": True,
        "parses": True,
        "section_present": True,
        "profile_enabled": True,
        "identity_active": False,
        "engine": "ollama",
        "model": "qwen2.5:3b",
    }
    values.update(overrides)
    return ConfigFacts(**values)


def make_installer(tmp_path: Path, *, config_body: str = "") -> Installer:
    # data_home is the install's config directory, so it matches
    # OPENJARVIS_CONFIG in the CLI consistency tests.
    paths = InstallPaths(
        root=tmp_path / "install",
        data_home=tmp_path,
        bin_dir=tmp_path / "install" / "bin",
        startup=tmp_path / "startup",
    )
    if config_body:
        write_config(paths.config_path, config_body)
    return Installer(
        paths=paths,
        config=SimpleNamespace(
            nico=SimpleNamespace(enabled=True, default_model="qwen2.5:3b"),
            intelligence=SimpleNamespace(default_model="qwen2.5:3b"),
        ),
        runner=lambda argv, timeout=30.0: CommandResult(argv=list(argv), returncode=0),
        which=lambda name: f"/usr/bin/{name}",
        ollama_probe=lambda: (True, ["qwen2.5:3b"], ""),
        env={"PATH": ""},
        executable="/opt/nico/bin/nico",
        platform="posix",
    )


# ---------------------------------------------------------------------------
# Configuration facts
# ---------------------------------------------------------------------------


def test_missing_configuration_is_not_configured(tmp_path):
    facts = read_config_facts(tmp_path / "absent.toml")
    assert facts.exists is False
    assert facts.configured is False
    result = evaluate_status(facts)
    assert result.state == NOT_CONFIGURED
    assert result.ready is False


def test_missing_nico_section_is_not_configured(tmp_path):
    path = write_config(tmp_path / "config.toml", '[engine]\ndefault = "ollama"\n')
    facts = read_config_facts(path)
    assert facts.exists and facts.parses and not facts.section_present
    assert evaluate_status(facts).state == NOT_CONFIGURED


def test_valid_disabled_configuration_is_disabled_not_missing(tmp_path):
    path = write_config(
        tmp_path / "config.toml",
        '[engine]\ndefault = "ollama"\n\n[nico]\ndefault_model = "qwen2.5:3b"\n',
    )
    facts = read_config_facts(path)
    assert facts.configured is True
    assert facts.profile_enabled is False
    result = evaluate_status(facts)
    assert result.state == DISABLED
    assert result.ready is False
    assert "disabled" in result.explain()


def test_valid_enabled_configuration_is_ready(tmp_path):
    path = write_config(
        tmp_path / "config.toml",
        '[engine]\ndefault = "ollama"\n\n[nico]\nenabled = true\n',
    )
    facts = read_config_facts(path)
    assert facts.profile_enabled is True
    result = evaluate_status(facts)
    assert result.state == READY
    assert result.ready is True


def test_invalid_toml_fails(tmp_path):
    path = write_config(tmp_path / "config.toml", "[engine\nbroken")
    facts = read_config_facts(path)
    assert facts.parses is False
    assert facts.error
    result = evaluate_status(facts)
    assert result.state == FAILED
    assert result.ready is False


def test_unreadable_configuration_reports_an_error(tmp_path, monkeypatch):
    path = write_config(tmp_path / "config.toml", "[nico]\nenabled = true\n")

    def boom(self, *args, **kwargs):
        raise PermissionError("access denied")

    monkeypatch.setattr(Path, "read_text", boom)
    facts = read_config_facts(path)
    assert facts.parses is False
    assert "unreadable" in facts.error
    assert evaluate_status(facts).state == FAILED


def test_env_var_config_path_is_used(tmp_path, monkeypatch):
    path = write_config(tmp_path / "elsewhere.toml", "[nico]\nenabled = true\n")
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(path))
    facts = read_config_facts()
    assert facts.path == path
    assert facts.profile_enabled is True


def test_cloud_engine_with_local_only_is_invalid(tmp_path):
    path = write_config(
        tmp_path / "config.toml",
        '[engine]\ndefault = "openai"\n\n[nico]\nenabled = true\nlocal_only = true\n',
    )
    facts = read_config_facts(path)
    assert facts.problems
    assert "cloud provider" in facts.problems[0]
    assert evaluate_status(facts).state == FAILED


def test_invalid_nico_values_are_named(tmp_path):
    path = write_config(
        tmp_path / "config.toml",
        "[nico]\n"
        "enabled = true\n"
        'embedding_backend = "cloud"\n'
        'auto_approve_max_risk = "extreme"\n'
        "mobile_max_history = 500\n"
        'quiet_hours_start = "25:99"\n',
    )
    facts = read_config_facts(path)
    joined = " ".join(facts.problems)
    assert "embedding_backend" in joined
    assert "auto_approve_max_risk" in joined
    assert "mobile_max_history" in joined
    assert "quiet_hours_start" in joined


def test_supervised_profile_without_gateway_is_invalid(tmp_path):
    path = write_config(
        tmp_path / "config.toml",
        "[nico]\nenabled = true\ngateway_enabled = false\n\n"
        '[security]\nprofile = "supervised"\n',
    )
    facts = read_config_facts(path)
    assert facts.security_profile == "supervised"
    assert any("gateway" in problem for problem in facts.problems)
    assert evaluate_status(facts).state == FAILED


def test_unknown_security_profile_is_invalid(tmp_path):
    path = write_config(
        tmp_path / "config.toml",
        '[nico]\nenabled = true\n\n[security]\nprofile = "yolo"\n',
    )
    facts = read_config_facts(path)
    assert any("security.profile" in problem for problem in facts.problems)


def test_identity_only_process_is_reported_but_still_disabled(tmp_path, monkeypatch):
    path = write_config(tmp_path / "config.toml", '[nico]\ndefault_model = "x"\n')
    monkeypatch.setenv("OPENJARVIS_IDENTITY", "nico")
    facts = read_config_facts(path)
    assert facts.identity_active is True
    assert facts.profile_state == "identity-only"
    result = evaluate_status(facts)
    assert result.state == DISABLED
    assert "nico` command identity" in result.explain()


# ---------------------------------------------------------------------------
# Prerequisites, installation and runtime
# ---------------------------------------------------------------------------


def test_missing_mandatory_prerequisite_fails():
    result = evaluate_status(
        enabled_facts(),
        [Requirement("model", "Local model", ok=False, required=True)],
    )
    assert result.state == FAILED
    assert result.ready is False


def test_missing_optional_prerequisite_is_degraded_while_running():
    result = evaluate_status(
        enabled_facts(),
        [Requirement("speech", "Speech", ok=False, required=False)],
        runtime={"running": True},
    )
    assert result.state == DEGRADED
    assert result.ready is True


def test_optional_prerequisite_does_not_block_ready_when_stopped():
    result = evaluate_status(
        enabled_facts(),
        [Requirement("speech", "Speech", ok=False, required=False)],
    )
    assert result.state == READY


def test_enabled_but_not_installed_is_ready_not_installed():
    result = evaluate_status(enabled_facts(), installation={"installed": False})
    assert result.state == READY
    assert result.installed is False


def test_installed_but_not_running():
    result = evaluate_status(
        enabled_facts(), installation={"installed": True}, runtime={"running": False}
    )
    assert result.state == INSTALLED
    assert result.running is False


def test_running_and_healthy():
    result = evaluate_status(
        enabled_facts(), installation={"installed": True}, runtime={"running": True}
    )
    assert result.state == RUNNING
    assert result.to_dict()["running"] is True


# ---------------------------------------------------------------------------
# The two commands must agree
# ---------------------------------------------------------------------------


def test_health_and_install_status_agree_when_disabled(tmp_path, monkeypatch):
    config_path = write_config(
        tmp_path / "config.toml",
        '[engine]\ndefault = "ollama"\n\n[nico]\ndefault_model = "qwen2.5:3b"\n',
    )
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(config_path))
    # The real-world contradiction: the `nico` command selects the identity,
    # while config.toml does not enable the profile.
    monkeypatch.setenv("OPENJARVIS_IDENTITY", "nico")
    load_config.cache_clear()
    reset_default_gateway()

    installer = make_installer(tmp_path, config_body=config_path.read_text())
    installer_payload = installer.status()
    report = run_health_checks(load_config(), probe_network=False)

    assert installer_payload["config"]["exists"] is True
    assert installer_payload["config"]["profile_enabled"] is False
    assert installer_payload["state"] == DISABLED
    assert installer_payload["ready"] is False

    assert report.config["exists"] is True
    assert report.config["profile_enabled"] is False
    assert report.config["identity_active"] is True
    assert report.state == DISABLED
    identity = next(c for c in report.checks if c.name == "identity")
    assert identity.status == WARN
    assert "enabled is not set" in identity.detail


def test_health_and_install_status_agree_when_enabled(tmp_path, monkeypatch):
    config_path = write_config(
        tmp_path / "config.toml",
        '[engine]\ndefault = "ollama"\n\n[nico]\nenabled = true\n'
        'default_model = "qwen2.5:3b"\n',
    )
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(config_path))
    load_config.cache_clear()
    reset_default_gateway()
    try:
        installer = make_installer(tmp_path, config_body=config_path.read_text())
        installer_payload = installer.status()
        report = run_health_checks(load_config(), probe_network=False)

        assert installer_payload["config"]["profile_enabled"] is True
        assert report.config["profile_enabled"] is True
        assert installer_payload["state"] in {READY, INSTALLED, RUNNING}
        identity = next(c for c in report.checks if c.name == "identity")
        assert identity.status == OK
    finally:
        reset_default_gateway()
        load_config.cache_clear()


def test_cli_health_and_install_status_report_the_same_facts(tmp_path, monkeypatch):
    """Both commands must report the same file facts for the same config."""
    from openjarvis.cli import cli

    config_path = write_config(
        tmp_path / "config.toml",
        '[engine]\ndefault = "ollama"\n\n[nico]\ndefault_model = "qwen2.5:3b"\n',
    )
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(config_path))
    load_config.cache_clear()
    reset_default_gateway()

    runner = CliRunner()
    install = runner.invoke(cli, ["--quiet", "install", "status", "--json"])
    health = runner.invoke(cli, ["--quiet", "health", "--json", "--no-network"])
    install_payload = json.loads(install.output)
    health_payload = json.loads(health.output)

    assert install_payload["config"]["profile_enabled"] is False
    assert health_payload["config"]["profile_enabled"] is False
    assert install_payload["config"]["path"] == health_payload["config"]["path"]
    assert install_payload["state"] == health_payload["state"] == DISABLED


def test_in_memory_config_keeps_its_own_enablement():
    config = JarvisConfig()
    config.nico.enabled = True
    facts = facts_for_config(config)
    # The default path is reported, but no file exists to overrule the object.
    assert facts.exists is False
    assert facts.profile_enabled is True
    assert evaluate_status(facts).state == NOT_CONFIGURED
    report = run_health_checks(config, probe_network=False)
    identity = next(c for c in report.checks if c.name == "identity")
    assert identity.status == OK
    assert "loaded configuration" in identity.detail


def test_loaded_config_keeps_file_enablement(tmp_path, monkeypatch):
    config_path = write_config(
        tmp_path / "config.toml",
        '[engine]\ndefault = "ollama"\n\n[nico]\nenabled = true\n',
    )
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(config_path))
    load_config.cache_clear()
    reset_default_gateway()
    try:
        facts = facts_for_config(load_config())
        assert facts.path == config_path
        assert facts.profile_enabled is True
    finally:
        reset_default_gateway()
        load_config.cache_clear()


def test_status_module_exposes_states():
    assert {
        "NOT_CONFIGURED",
        "DISABLED",
        "READY",
        "INSTALLED",
        "RUNNING",
        "DEGRADED",
        "FAILED",
    } <= set(status_module.__all__)


@pytest.mark.parametrize("missing", ["[nico]\n", ""])
def test_truncated_config_is_still_readable(tmp_path, missing):
    path = write_config(tmp_path / "config.toml", missing)
    facts = read_config_facts(path)
    assert facts.exists is True
    assert facts.parses is True
