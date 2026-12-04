"""Installer contract: honest checks, opt-in changes, safe removal."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from openjarvis.nico import installer as installer_module
from openjarvis.nico.installer import (
    CommandResult,
    Installer,
    InstallPaths,
    NicoInstallError,
    _model_present,
    install_root,
    unsafe_data_reason,
)


class FakeRunner:
    """Records commands and returns scripted exit codes."""

    def __init__(self, results: dict[str, CommandResult] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.results = results or {}

    def __call__(self, argv, *, timeout=30.0):  # noqa: ANN001 - test double
        argv = list(argv)
        self.calls.append(argv)
        for key, result in self.results.items():
            if key in argv:
                return result
        return CommandResult(argv=argv, returncode=0, stdout="")

    def joined(self) -> str:
        return " | ".join(" ".join(call) for call in self.calls)


@pytest.fixture
def paths(tmp_path: Path) -> InstallPaths:
    root = tmp_path / "install"
    return InstallPaths(
        root=root,
        data_home=tmp_path / "data",
        bin_dir=root / "bin",
        startup=tmp_path / "startup",
    )


def make_installer(paths: InstallPaths, **overrides) -> Installer:
    options = {
        "paths": paths,
        "runner": FakeRunner(),
        "which": lambda name: f"/usr/bin/{name}",
        "ollama_probe": lambda: (True, ["qwen2.5:3b"], ""),
        "env": {"PATH": ""},
        "executable": "/opt/nico/bin/nico",
        "platform": "posix",
    }
    options.update(overrides)
    return Installer(**options)


def enabled_config(model: str = "qwen2.5:3b"):
    return SimpleNamespace(
        nico=SimpleNamespace(enabled=True, default_model=model),
        intelligence=SimpleNamespace(default_model=model),
    )


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def test_status_reports_missing_uv_and_model(paths: InstallPaths) -> None:
    installer = make_installer(
        paths,
        which=lambda name: None if name == "uv" else f"/usr/bin/{name}",
        ollama_probe=lambda: (True, [], ""),
    )

    payload = installer.status()

    by_key = {item["key"]: item for item in payload["checks"]}
    assert by_key["uv"]["status"] == "missing"
    assert "astral.sh" in by_key["uv"]["remedy"]
    assert by_key["model"]["status"] == "missing"
    assert "ollama pull" in by_key["model"]["remedy"]
    assert payload["ready"] is False
    assert payload["paths"]["shim"] == str(paths.shim)


def test_status_ready_when_everything_is_present(paths: InstallPaths) -> None:
    paths.config_path.parent.mkdir(parents=True)
    paths.config_path.write_text("[nico]\nenabled = true\n", encoding="utf-8")
    paths.shim.parent.mkdir(parents=True)
    paths.shim.write_text("shim", encoding="utf-8")
    installer = make_installer(paths, config=enabled_config())

    payload = installer.status()

    assert payload["ready"] is True
    assert payload["checks"], "checks must be reported"
    assert all(item["status"] in {"ok", "skipped"} for item in payload["checks"])


def test_status_blocks_model_when_ollama_is_down(paths: InstallPaths) -> None:
    installer = make_installer(
        paths, ollama_probe=lambda: (False, [], "connection refused")
    )

    payload = installer.status()

    by_key = {item["key"]: item for item in payload["checks"]}
    assert by_key["ollama-service"]["status"] == "missing"
    assert by_key["model"]["status"] == "blocked"
    assert payload["ready"] is False


def test_disabled_profile_is_not_reported_as_ready(paths: InstallPaths) -> None:
    paths.config_path.parent.mkdir(parents=True)
    paths.config_path.write_text("[nico]\nenabled = false\n", encoding="utf-8")
    config = SimpleNamespace(nico=SimpleNamespace(enabled=False), intelligence=None)

    payload = make_installer(paths, config=config).status()

    by_key = {item["key"]: item for item in payload["checks"]}
    assert by_key["config"]["status"] == "missing"
    assert "[nico] enabled is not set" in by_key["config"]["detail"]
    assert payload["state"] == "disabled"
    assert payload["ready"] is False


def test_status_reports_a_running_watchdog_and_its_spent_budget(
    paths: InstallPaths, monkeypatch
) -> None:
    import openjarvis.nico.recovery as recovery

    journal = paths.data_home / "watchdog.log"
    monkeypatch.setattr(
        recovery,
        "watchdog_state",
        lambda: {
            "pid": 4242,
            "url": "http://127.0.0.1:8787",
            "interval": 15.0,
            "max_restarts": 3,
            "budget_window": 3600.0,
            "journal": str(journal),
        },
    )
    monkeypatch.setattr(recovery, "recent_restarts", lambda path, **kw: 3)

    payload = make_installer(paths).status()

    assert payload["supervision"]["running"] is True
    assert payload["supervision"]["pid"] == 4242
    assert payload["supervision"]["restarts_in_window"] == 3
    by_key = {item["key"]: item for item in payload["checks"]}
    assert by_key["supervision"]["status"] == "ok"
    assert "budget exhausted (3/3)" in by_key["supervision"]["detail"]


def test_status_reports_no_watchdog_without_failing_readiness(
    paths: InstallPaths, monkeypatch
) -> None:
    import openjarvis.nico.recovery as recovery

    monkeypatch.setattr(recovery, "watchdog_state", lambda: None)
    paths.config_path.parent.mkdir(parents=True)
    paths.config_path.write_text("[nico]\nenabled = true\n", encoding="utf-8")
    paths.shim.parent.mkdir(parents=True)
    paths.shim.write_text("shim", encoding="utf-8")

    payload = make_installer(paths, config=enabled_config()).status()

    assert payload["supervision"] == {"running": False}
    by_key = {item["key"]: item for item in payload["checks"]}
    assert by_key["supervision"]["status"] == "skipped"
    assert "watchdog start" in by_key["supervision"]["remedy"]
    # Supervision is opt-in, so its absence must not flip readiness.
    assert payload["ready"] is True


def test_status_never_runs_a_mutating_command(paths: InstallPaths) -> None:
    runner = FakeRunner()
    make_installer(paths, runner=runner, platform="nt").status()

    assert "/Create" not in runner.joined()
    assert "/Delete" not in runner.joined()


@pytest.mark.parametrize(
    "models,wanted,present",
    [
        (["qwen2.5:3b"], "qwen2.5:3b", True),
        (["qwen2.5:3b"], "QWEN2.5:3B", True),
        (["llama3:latest"], "llama3", True),
        (["qwen2.5:3b"], "gemma3:4b", False),
        ([], "qwen2.5:3b", False),
        (["qwen2.5:7b"], "qwen2.5:3b", False),
    ],
)
def test_model_matching(models, wanted, present) -> None:
    assert _model_present(models, wanted) is present


# ---------------------------------------------------------------------------
# Provisioning
# ---------------------------------------------------------------------------


def test_write_config_is_idempotent_and_force_replaces(paths: InstallPaths) -> None:
    installer = make_installer(paths, config=enabled_config())

    first = installer.write_config()
    second = installer.write_config()
    forced = installer.write_config(model="gemma3:4b", force=True)

    assert first.status == "ok"
    assert second.status == "skipped"
    assert "already exists" in second.detail
    assert forced.status == "ok"
    text = paths.config_path.read_text(encoding="utf-8")
    assert 'default_model = "gemma3:4b"' in text
    assert "local_only = true" in text


def test_existing_config_is_never_clobbered_without_force(paths: InstallPaths) -> None:
    paths.config_path.parent.mkdir(parents=True)
    paths.config_path.write_text("# mine\n", encoding="utf-8")

    result = make_installer(paths).write_config()

    assert result.status == "skipped"
    assert paths.config_path.read_text(encoding="utf-8") == "# mine\n"


def test_shim_body_targets_the_console_script(paths: InstallPaths) -> None:
    result = make_installer(paths).install_shim()

    assert result.status == "ok"
    body = paths.shim.read_text(encoding="utf-8")
    assert body.startswith("#!/bin/sh")
    assert "/opt/nico/bin/nico" in body
    assert os.access(paths.shim, os.X_OK)


def test_windows_shim_uses_cmd_wrapper(tmp_path: Path) -> None:
    paths = InstallPaths(
        root=tmp_path / "install",
        data_home=tmp_path / "data",
        bin_dir=tmp_path / "install" / "bin",
        startup=tmp_path / "startup",
    )
    installer = make_installer(paths, platform="nt", executable="C:/NICO/nico.exe")

    result = installer.install_shim()

    assert result.status == "ok"
    assert installer.paths.shim.exists()
    body = installer.paths.shim.read_text(encoding="utf-8")
    assert body.startswith("@echo off")
    assert "C:/NICO/nico.exe" in body
    assert "%*" in body


def test_shim_without_entry_point_is_an_error(paths: InstallPaths) -> None:
    installer = make_installer(paths, executable="")

    with pytest.raises(NicoInstallError):
        installer.install_shim()


def test_apply_dry_run_runs_no_commands(paths: InstallPaths) -> None:
    runner = FakeRunner()
    installer = make_installer(paths, runner=runner)

    results = installer.apply(
        service=True, startup=False, pull=True, dry_run=True, add_path=True
    )

    assert runner.calls == []
    # Service management is POSIX-skipped here; everything else is planned.
    assert {result.status for result in results} <= {"planned", "skipped"}
    assert [r.key for r in results if r.status == "planned"] == [
        "config",
        "shim",
        "model",
        "path",
    ]
    assert not paths.config_path.exists()
    assert not paths.shim.exists()


def test_apply_writes_config_and_shim(paths: InstallPaths) -> None:
    results = make_installer(paths, config=enabled_config()).apply()

    assert [result.key for result in results] == ["config", "shim"]
    assert paths.config_path.is_file()
    assert paths.shim.is_file()


def test_service_registers_a_per_user_task(paths: InstallPaths) -> None:
    runner = FakeRunner()
    installer = make_installer(paths, runner=runner, platform="nt")

    result = installer.install_service()

    assert result.status == "ok"
    argv = runner.calls[-1]
    assert argv[:2] == ["schtasks", "/Create"]
    assert "/SC" in argv and argv[argv.index("/SC") + 1] == "ONLOGON"
    assert "NICO" in argv
    assert argv[argv.index("/RL") + 1] == "LIMITED"
    wrapper = paths.service_wrapper
    assert wrapper.is_file()
    body = wrapper.read_text(encoding="utf-8")
    # The logon task must supervise, not serve: a bare `serve` has nothing to
    # restart it, so a crash would end recovery until someone noticed.
    assert '"watchdog"' in body and "--url" in body
    assert "http://127.0.0.1:8787" in body
    assert '"serve"' not in body


def test_service_failure_is_reported_not_raised(paths: InstallPaths) -> None:
    runner = FakeRunner(
        {
            "/Create": CommandResult(
                argv=[], returncode=1, stderr="ERROR: Access is denied."
            )
        }
    )
    installer = make_installer(paths, runner=runner, platform="nt")

    result = installer.install_service()

    assert result.status == "failed"
    assert "Access is denied" in result.detail


def test_service_dry_run_registers_nothing(paths: InstallPaths) -> None:
    runner = FakeRunner()
    installer = make_installer(paths, runner=runner, platform="nt")

    result = installer.install_service(dry_run=True)

    assert result.status == "planned"
    assert runner.calls == []
    assert result.command[0] == "schtasks"


def test_posix_service_is_explicitly_unsupported(paths: InstallPaths) -> None:
    installer = make_installer(paths, platform="posix")

    with pytest.raises(NicoInstallError):
        installer.install_service()


def test_startup_entry_is_written_and_removed(paths: InstallPaths) -> None:
    installer = make_installer(paths, platform="nt", executable="C:/NICO/nico.exe")

    written = installer.install_startup()
    assert written.status == "ok"
    body = paths.startup_entry.read_text(encoding="utf-8")
    # The Startup-folder path supervises exactly like the logon task does.
    assert "start" in body
    assert "watchdog" in body
    assert "--url" in body
    assert "http://127.0.0.1:8787" in body
    assert "serve" not in body

    removed = installer.remove_startup()
    assert removed.status == "ok"
    assert not paths.startup_entry.exists()


def test_startup_entry_on_posix_runs_the_watchdog(
    paths: InstallPaths, monkeypatch
) -> None:
    # A graphical Linux session is what an XDG autostart entry exists for; a
    # headless host skips it and points at systemd instead.
    monkeypatch.setenv("DISPLAY", ":0")
    installer = make_installer(paths, platform="posix", executable="/opt/nico/nico")

    installer.install_startup()

    body = paths.startup_entry.read_text(encoding="utf-8")
    assert 'Exec="/opt/nico/nico" "watchdog" "--url"' in body
    assert "http://127.0.0.1:8787" in body
    assert "serve" not in body


def test_add_to_path_is_idempotent(paths: InstallPaths, monkeypatch) -> None:
    state = {"value": ""}
    monkeypatch.setattr(installer_module, "_read_user_path", lambda: state["value"])
    monkeypatch.setattr(
        installer_module, "_write_user_path", lambda value: state.update(value=value)
    )
    installer = make_installer(paths, platform="nt")

    first = installer.add_to_path()
    second = installer.add_to_path()

    assert first.status == "ok"
    assert second.status == "skipped"
    assert str(paths.bin_dir) in state["value"]
    assert state["value"].count(str(paths.bin_dir)) == 1


# ---------------------------------------------------------------------------
# Removal
# ---------------------------------------------------------------------------


def _populate(paths: InstallPaths) -> None:
    paths.config_path.parent.mkdir(parents=True, exist_ok=True)
    paths.config_path.write_text("[nico]\n", encoding="utf-8")
    (paths.data_home / "MEMORY.md").write_text("keep", encoding="utf-8")
    paths.shim.parent.mkdir(parents=True, exist_ok=True)
    paths.shim.write_text("shim", encoding="utf-8")
    paths.startup.mkdir(parents=True, exist_ok=True)
    paths.startup_entry.write_text("start", encoding="utf-8")


def test_uninstall_keeps_state_by_default(paths: InstallPaths) -> None:
    _populate(paths)
    runner = FakeRunner()

    report = make_installer(paths, runner=runner, platform="nt").uninstall()

    assert report["purged"] is False
    assert paths.config_path.exists()
    assert (paths.data_home / "MEMORY.md").exists()
    assert not paths.shim.exists()
    assert not paths.startup_entry.exists()
    assert "/Delete" in runner.joined()


def test_uninstall_purge_deletes_owned_state(paths: InstallPaths) -> None:
    _populate(paths)

    report = make_installer(paths, platform="nt").uninstall(purge=True)

    assert report["purged"] is True
    assert not paths.data_home.exists()


def test_uninstall_purge_refuses_an_unowned_directory(paths: InstallPaths) -> None:
    (paths.data_home).mkdir(parents=True)
    (paths.data_home / "someone-elses.txt").write_text("keep", encoding="utf-8")

    report = make_installer(paths, platform="nt").uninstall(purge=True)

    assert report["purged"] is False
    assert "refusing" in report["data"]
    assert "NICO state" in report["data"]
    assert (paths.data_home / "someone-elses.txt").exists()


def test_uninstall_dry_run_changes_nothing(paths: InstallPaths) -> None:
    _populate(paths)

    report = make_installer(paths, platform="nt").uninstall(purge=True, dry_run=True)

    assert report["purged"] is False
    assert paths.shim.exists()
    assert paths.config_path.exists()


def test_unsafe_data_reason_rejects_home_and_roots() -> None:
    assert "home directory" in unsafe_data_reason(Path.home())
    root = Path(Path.home().anchor or "/")
    assert unsafe_data_reason(root)
    assert unsafe_data_reason(Path.home().parent)


def test_purge_reports_a_blocked_delete(paths: InstallPaths, monkeypatch) -> None:
    _populate(paths)

    def refuse(path):  # noqa: ANN001 - test double
        raise PermissionError(32, "in use")

    monkeypatch.setattr(installer_module.shutil, "rmtree", refuse)

    report = make_installer(paths, platform="nt").uninstall(purge=True)

    assert report["purged"] is False
    assert "could not delete" in report["data"]
    assert paths.config_path.exists()


def test_release_state_handles_closes_the_gateway(monkeypatch) -> None:
    from openjarvis.security import permission_gateway as gateway_module

    closed: list[str] = []

    class FakeAudit:
        def close(self) -> None:
            closed.append("audit")

    class FakeGateway:
        _audit = FakeAudit()

        def close(self) -> None:
            closed.append("gateway")

    gateway_module.install_default_gateway(FakeGateway())
    try:
        installer_module.release_state_handles()
        assert gateway_module.get_default_gateway() is None
        assert "audit" in closed
    finally:
        gateway_module.install_default_gateway(None)


def test_installer_defaults_do_not_open_a_gateway(tmp_path: Path, monkeypatch) -> None:
    from openjarvis.cli.install_cmd import _safe_config
    from openjarvis.security import permission_gateway as gateway_module

    config = tmp_path / "config.toml"
    config.write_text(
        '[intelligence]\ndefault_model = "gemma3:4b"\n\n'
        '[nico]\nenabled = true\ndefault_model = "qwen2.5:3b"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(config))
    gateway_module.install_default_gateway(None)

    settings = _safe_config()

    assert settings.nico.enabled is True
    assert settings.intelligence.default_model == "gemma3:4b"
    assert gateway_module.get_default_gateway() is None


def test_unsafe_data_reason_accepts_a_real_data_home(tmp_path: Path) -> None:
    home = tmp_path / "state"
    home.mkdir()
    (home / "config.toml").write_text("[nico]\n", encoding="utf-8")

    assert unsafe_data_reason(home) == ""


# ---------------------------------------------------------------------------
# Update and root resolution
# ---------------------------------------------------------------------------


def test_update_check_lists_steps_without_running_them() -> None:
    runner = FakeRunner(
        {
            "rev-parse": CommandResult(argv=[], returncode=0, stdout="abc1234\n"),
            "status": CommandResult(argv=[], returncode=0, stdout=""),
        }
    )
    installer = make_installer(
        InstallPaths(
            Path("/tmp/x"), Path("/tmp/y"), Path("/tmp/x/bin"), Path("/tmp/z")
        ),
        runner=runner,
    )

    report = installer.update()

    assert report["installed"] == "abc1234"
    assert report["applied"] is False
    assert all(step["status"] == "planned" for step in report["steps"])
    assert not any("pull" in call for call in runner.calls)


def test_update_apply_runs_both_steps_against_the_repo() -> None:
    repo = Path(installer_module.__file__).resolve().parents[3]
    runner = FakeRunner(
        {
            "rev-parse": CommandResult(argv=[], returncode=0, stdout="abc1234\n"),
            "status": CommandResult(argv=[], returncode=0, stdout=""),
        }
    )
    installer = make_installer(
        InstallPaths(
            Path("/tmp/x"), Path("/tmp/y"), Path("/tmp/x/bin"), Path("/tmp/z")
        ),
        runner=runner,
    )

    report = installer.update(apply=True)

    assert report["applied"] is True
    expected = [
        ["git", "-C", str(repo), "pull", "--ff-only"],
        ["uv", "sync", "--project", str(repo)],
    ]
    assert [step["command"] for step in report["steps"]] == expected
    # Executed, in order, against the reported checkout - not the caller's cwd.
    assert runner.calls[-2:] == expected
    assert all(step["status"] == "ok" for step in report["steps"])


def test_update_apply_stops_when_the_pull_fails() -> None:
    runner = FakeRunner(
        {
            "rev-parse": CommandResult(argv=[], returncode=0, stdout="abc1234\n"),
            "status": CommandResult(argv=[], returncode=0, stdout=""),
            "pull": CommandResult(argv=[], returncode=1, stderr="diverged"),
        }
    )
    installer = make_installer(
        InstallPaths(
            Path("/tmp/x"), Path("/tmp/y"), Path("/tmp/x/bin"), Path("/tmp/z")
        ),
        runner=runner,
    )

    report = installer.update(apply=True)

    assert report["applied"] is False
    assert [step["status"] for step in report["steps"]] == ["failed"]
    assert not any("sync" in call for call in runner.calls)


def test_update_apply_refuses_a_dirty_checkout() -> None:
    runner = FakeRunner(
        {
            "rev-parse": CommandResult(argv=[], returncode=0, stdout="abc1234\n"),
            "status": CommandResult(argv=[], returncode=0, stdout=" M foo.py\n"),
        }
    )
    installer = make_installer(
        InstallPaths(
            Path("/tmp/x"), Path("/tmp/y"), Path("/tmp/x/bin"), Path("/tmp/z")
        ),
        runner=runner,
    )

    with pytest.raises(NicoInstallError):
        installer.update(apply=True)


def test_install_root_honours_the_environment(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("NICO_INSTALL_ROOT", str(tmp_path / "custom"))

    assert install_root() == tmp_path / "custom"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _run_cli(args, installer) -> object:
    import openjarvis.cli.install_cmd as module

    original = module._installer
    try:
        module._installer = lambda config=None: installer
        return CliRunner().invoke(module.install, args)
    finally:
        module._installer = original


def test_cli_status_json(paths: InstallPaths) -> None:
    installer = make_installer(paths)
    result = _run_cli(["status", "--json"], installer)

    assert result.exit_code == 1, result.output  # not ready in this fixture
    payload = json.loads(result.output)
    assert "checks" in payload and "paths" in payload


def test_cli_apply_requires_yes(paths: InstallPaths) -> None:
    installer = make_installer(paths)

    result = _run_cli(["apply"], installer)

    assert result.exit_code == 1
    assert "--yes" in result.output
    assert not paths.config_path.exists()


def test_cli_apply_dry_run_prints_plan(paths: InstallPaths) -> None:
    installer = make_installer(paths)

    result = _run_cli(["apply", "--dry-run", "--service"], installer)

    assert result.exit_code == 0, result.output
    assert "planned" in result.output
    assert not paths.config_path.exists()


def test_cli_uninstall_requires_yes(paths: InstallPaths) -> None:
    _populate(paths)

    result = _run_cli(["uninstall", "--purge"], make_installer(paths))

    assert result.exit_code == 1
    assert paths.config_path.exists()


def test_cli_uninstall_purge_with_yes(paths: InstallPaths) -> None:
    _populate(paths)

    result = _run_cli(["uninstall", "--purge", "--yes"], make_installer(paths))

    assert result.exit_code == 0, result.output
    assert not paths.data_home.exists()
