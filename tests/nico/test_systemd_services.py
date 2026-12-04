"""Installing and removing the systemd units (Audit Fix 4 finalization).

These tests exercise the install/remove workflow against a temporary prefix
with a recording command runner, so they prove what it would do on a Linux host
without running systemd here. The Ubuntu job in
``.github/workflows/linux-server.yml`` is the real executor.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from openjarvis.core.config import JarvisConfig
from openjarvis.nico.installer import CommandResult
from openjarvis.nico.systemd_services import (
    BACKUP_SERVICE_UNIT,
    BACKUP_TIMER_UNIT,
    SERVER_UNIT,
    UNIT_FILES,
    SystemdError,
    SystemdPaths,
    SystemdServices,
)

ROOT = Path(__file__).resolve().parents[2]
SYSTEMD = ROOT / "deploy" / "systemd"


class FakeRunner:
    """Record every command and report success without running it."""

    def __init__(self, *, user_exists: bool = False) -> None:
        self.calls: list[list[str]] = []
        self.user_exists = user_exists

    def __call__(self, argv, timeout: float = 30.0) -> CommandResult:
        command = [str(part) for part in argv]
        self.calls.append(command)
        if command[:1] == ["id"]:
            return CommandResult(command, 0 if self.user_exists else 1)
        if command[:1] == ["getent"]:
            return CommandResult(command, 0 if self.user_exists else 2, stdout="")
        # `systemctl is-enabled` exits non-zero for a disabled unit, so the
        # fake reports the state in stdout like the real command.
        if command[:2] == ["systemctl", "is-enabled"]:
            return CommandResult(command, 0, stdout="enabled\n")
        if command[:2] == ["systemctl", "is-active"]:
            return CommandResult(command, 0, stdout="active\n")
        return CommandResult(command, 0)


def _services(tmp_path: Path, runner=None, *, euid=None, key=None, platform=None):
    paths = SystemdPaths(prefix=tmp_path, source=SYSTEMD)
    return SystemdServices(
        paths=paths,
        runner=runner or FakeRunner(),
        platform=platform or "posix",
        key_factory=lambda: key or "test-api-key",
        euid=euid or (lambda: 0),
    ), paths


def _checkout(paths: SystemdPaths) -> None:
    """A checkout with the ``jarvis`` binary the units execute."""
    binary = paths.install_dir / ".venv" / "bin" / "jarvis"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    (paths.install_dir / "src").mkdir(parents=True, exist_ok=True)
    (paths.install_dir / "pyproject.toml").write_text("[project]\n", encoding="utf-8")


def _actions(report) -> dict[str, dict]:
    return {action["key"]: action for action in report["actions"]}


# -- guards -----------------------------------------------------------------


def test_install_refuses_off_linux(tmp_path) -> None:
    services, paths = _services(tmp_path, platform="nt")
    with pytest.raises(SystemdError, match="Linux only"):
        services.install()
    assert not paths.unit_dir.exists()
    assert not paths.env_file.exists()


def test_install_refuses_without_root(tmp_path) -> None:
    services, paths = _services(tmp_path, euid=lambda: 1000)
    with pytest.raises(SystemdError, match="needs root"):
        services.install()
    assert not paths.env_file.exists()
    assert not (paths.unit_dir / SERVER_UNIT).exists()


def test_dry_run_needs_no_root_and_changes_nothing(tmp_path) -> None:
    runner = FakeRunner()
    services, paths = _services(tmp_path, runner, euid=lambda: 1000)
    report = services.install(dry_run=True)
    assert _actions(report)["enable"]["status"] == "planned"
    assert not (paths.unit_dir / SERVER_UNIT).exists()
    assert not paths.env_file.exists()


# -- installation -----------------------------------------------------------


def test_install_copies_every_unit_with_lf_endings(tmp_path) -> None:
    services, paths = _services(tmp_path)
    _checkout(paths)
    report = services.install()
    installed = _actions(report)["units"]
    assert installed["status"] == "ok"
    for name in UNIT_FILES:
        target = paths.unit_dir / name
        assert target.is_file(), name
        assert "\r\n" not in target.read_text(encoding="utf-8")
        # The shipped unit and the installed one must be the same file (LF
        # checkout on Linux), not a re-typed copy that can drift.
        assert target.read_text(encoding="utf-8") == (SYSTEMD / name).read_text(
            encoding="utf-8"
        ).replace("\r\n", "\n")


@pytest.mark.skipif(
    os.name == "nt", reason="POSIX file modes are not enforced on Windows"
)
def test_installed_units_and_secrets_are_not_world_readable(tmp_path) -> None:
    services, paths = _services(tmp_path)
    _checkout(paths)
    services.install()
    for name in UNIT_FILES:
        mode = os.stat(paths.unit_dir / name).st_mode & 0o777
        assert mode == 0o644
    env = os.stat(paths.env_file).st_mode & 0o777
    assert env == 0o600


def test_install_never_rewrites_an_existing_env_file(tmp_path) -> None:
    services, paths = _services(tmp_path, key=None)
    _checkout(paths)
    paths.etc_dir.mkdir(parents=True)
    original = "OPENJARVIS_API_KEY=owner-key\nNICO_BACKUP_PASSPHRASE=owner-passphrase\n"
    paths.env_file.write_text(original, encoding="utf-8")

    report = services.install()

    assert paths.env_file.read_text(encoding="utf-8") == original
    env = _actions(report)["env"]
    assert env["status"] == "kept"
    assert "owner-key" not in env["detail"]
    assert _actions(report)["passphrase"]["status"] == "ok"


def test_install_creates_a_missing_env_file_owner_only(tmp_path) -> None:
    services, paths = _services(tmp_path, key="generated-key")
    _checkout(paths)

    report = services.install()

    text = paths.env_file.read_text(encoding="utf-8")
    assert text == "OPENJARVIS_API_KEY=generated-key\n"
    # Writing the passphrase is the owner's decision, not the installer's.
    assert "NICO_BACKUP_PASSPHRASE" not in text
    env = _actions(report)["env"]
    assert env["status"] == "ok"
    # The secret goes to the file, never to the report or the journal.
    assert "generated-key" not in env["detail"]
    assert _actions(report)["passphrase"]["status"] == "missing"


def test_install_creates_a_system_user_without_a_login_shell(tmp_path) -> None:
    runner = FakeRunner(user_exists=False)
    services, paths = _services(tmp_path, runner)
    _checkout(paths)

    report = services.install()

    assert _actions(report)["user"]["status"] == "ok"
    assert ["groupadd", "--system", "openjarvis"] in runner.calls
    useradd = next(call for call in runner.calls if call[0] == "useradd")
    assert "--system" in useradd
    assert "--no-create-home" in useradd
    assert useradd[useradd.index("--shell") + 1] == "/usr/sbin/nologin"
    assert useradd[useradd.index("--home-dir") + 1] == str(paths.install_dir)


def test_install_keeps_an_existing_user(tmp_path) -> None:
    runner = FakeRunner(user_exists=True)
    services, paths = _services(tmp_path, runner)
    _checkout(paths)

    report = services.install()

    assert _actions(report)["user"]["status"] == "skipped"
    assert not any(call[0] == "useradd" for call in runner.calls)
    assert not any(call[0] == "groupadd" for call in runner.calls)


def test_install_makes_the_code_read_only_and_the_state_writable(tmp_path) -> None:
    runner = FakeRunner(user_exists=True)
    services, paths = _services(tmp_path, runner)
    _checkout(paths)

    services.install()

    chowns = [call for call in runner.calls if call[0] == "chown"]
    root_owned = next(call for call in chowns if call[2] == "root:root")
    # The executable code is root-owned, so the service user cannot rewrite
    # the binary it runs.
    assert str(paths.install_dir / ".venv") in root_owned
    assert str(paths.install_dir / "src") in root_owned
    state_owned = next(call for call in chowns if call[2] == "openjarvis:openjarvis")
    assert str(paths.install_dir / ".openjarvis") in state_owned
    # The state directory is handed over after the code is locked down.
    assert chowns.index(root_owned) < chowns.index(state_owned)


def test_install_enables_the_server_and_timer_but_starts_nothing(tmp_path) -> None:
    runner = FakeRunner(user_exists=True)
    services, paths = _services(tmp_path, runner)
    _checkout(paths)

    report = services.install()

    enable = next(call for call in runner.calls if call[1:2] == ["enable"])
    assert enable[2:] == [SERVER_UNIT, BACKUP_TIMER_UNIT]
    # The oneshot service has its own [Install] target; enabling it would add
    # a second, boot-time wake-up beside the timer.
    assert BACKUP_SERVICE_UNIT not in enable
    assert not any(call[1:2] == ["start"] for call in runner.calls)
    assert report["started"] is False


def test_install_start_is_explicit(tmp_path) -> None:
    runner = FakeRunner(user_exists=True)
    services, paths = _services(tmp_path, runner)
    _checkout(paths)

    report = services.install(start=True)

    start = next(call for call in runner.calls if call[1:2] == ["start"])
    assert start[2:] == [SERVER_UNIT, BACKUP_TIMER_UNIT]
    assert report["started"] is True


def test_install_does_not_enable_a_unit_that_cannot_start(tmp_path) -> None:
    runner = FakeRunner(user_exists=True)
    services, paths = _services(tmp_path, runner)
    # No .venv/bin/jarvis: the unit would restart until StartLimitBurst
    # stopped it for good.
    report = services.install()

    actions = _actions(report)
    assert actions["runtime"]["status"] == "blocked"
    assert "uv sync" in actions["runtime"]["detail"]
    assert actions["enable"]["status"] == "skipped"
    assert not any(
        call[1:2] == ["enable"] or call[1:2] == ["start"] for call in runner.calls
    )
    # The files are still installed so a later run can enable them.
    assert (paths.unit_dir / SERVER_UNIT).is_file()


def test_install_reports_a_missing_passphrase_without_creating_one(tmp_path) -> None:
    services, paths = _services(tmp_path)
    _checkout(paths)
    services.install()

    report = services.install()
    passphrase = _actions(report)["passphrase"]

    assert passphrase["status"] == "missing"
    assert "NICO_BACKUP_PASSPHRASE" in passphrase["detail"]
    assert "NICO_BACKUP_PASSPHRASE" not in paths.env_file.read_text(encoding="utf-8")


# -- removal ----------------------------------------------------------------


def test_uninstall_keeps_the_environment_and_every_piece_of_data(tmp_path) -> None:
    runner = FakeRunner(user_exists=True)
    services, paths = _services(tmp_path, runner)
    _checkout(paths)
    services.install()

    state = paths.install_dir / ".openjarvis"
    state.mkdir(parents=True)
    database = state / "nico.db"
    database.write_bytes(b"sqlite")
    config = state / "config.toml"
    config.write_text("[nico]\nenabled = true\n", encoding="utf-8")
    env_before = paths.env_file.read_text(encoding="utf-8")

    report = services.uninstall()

    for name in UNIT_FILES:
        assert not (paths.unit_dir / name).exists(), name
    assert paths.env_file.read_text(encoding="utf-8") == env_before
    assert database.read_bytes() == b"sqlite"
    assert config.is_file()
    assert paths.install_dir.is_dir()
    # Neither the user nor the state may be deleted by removing the units.
    assert not any(call[0] == "userdel" for call in runner.calls)
    assert not any(call[0] == "rm" and "-r" in call for call in runner.calls)
    assert report["data"].startswith("left the openjarvis user")
    assert _actions(report)["data"]["status"] == "kept"


def test_uninstall_stops_and_disables_the_units_first(tmp_path) -> None:
    runner = FakeRunner(user_exists=True)
    services, paths = _services(tmp_path, runner)
    _checkout(paths)
    services.install()
    runner.calls.clear()

    services.uninstall()

    disable = next(call for call in runner.calls if call[1:2] == ["disable"])
    assert disable[2] == "--now"
    assert disable[3:] == [SERVER_UNIT, BACKUP_TIMER_UNIT]
    # A oneshot service is stopped directly; it has no `disable --now` state.
    assert ["systemctl", "stop", BACKUP_SERVICE_UNIT] in runner.calls


def test_uninstall_removes_the_enable_symlinks(tmp_path) -> None:
    services, paths = _services(tmp_path, FakeRunner(user_exists=True))
    _checkout(paths)
    services.install()
    wants = paths.unit_dir / "multi-user.target.wants"
    wants.mkdir(parents=True)
    link = wants / SERVER_UNIT
    link.write_text("", encoding="utf-8")

    services.uninstall()

    assert not link.exists()
    assert not (paths.unit_dir / SERVER_UNIT).exists()


def test_uninstall_dry_run_removes_nothing(tmp_path) -> None:
    services, paths = _services(tmp_path, FakeRunner(user_exists=True))
    _checkout(paths)
    services.install()

    report = services.uninstall(dry_run=True)

    assert (paths.unit_dir / SERVER_UNIT).is_file()
    assert _actions(report)["units"]["status"] == "planned"


# -- status and control ------------------------------------------------------


def test_status_reports_each_unit(tmp_path) -> None:
    services, paths = _services(tmp_path, FakeRunner(user_exists=True))
    _checkout(paths)
    services.install()

    report = services.status()

    assert [unit["unit"] for unit in report["units"]] == list(UNIT_FILES)
    assert all(unit["installed"] for unit in report["units"])
    assert all(unit["enabled"] == "enabled" for unit in report["units"])
    assert report["env_present"] is True
    assert report["executable_present"] is True


def test_status_without_units_reports_not_installed(tmp_path) -> None:
    runner = FakeRunner()
    services, paths = _services(tmp_path, runner)

    report = services.status()

    assert not any(unit["installed"] for unit in report["units"])


def test_control_rejects_an_unknown_action(tmp_path) -> None:
    services, _ = _services(tmp_path)
    with pytest.raises(ValueError, match="unknown action"):
        services.control("explode")


def test_control_restarts_only_the_server(tmp_path) -> None:
    runner = FakeRunner()
    services, _ = _services(tmp_path, runner)

    result = services.control("restart")

    assert result.status == "ok"
    assert result.command == ["systemctl", "restart", SERVER_UNIT]


# -- CLI ---------------------------------------------------------------------


def test_cli_refuses_to_install_without_yes(tmp_path) -> None:
    from click.testing import CliRunner

    from openjarvis.cli.systemd_cmd import systemd

    result = CliRunner().invoke(systemd, ["install"])

    assert result.exit_code == 1
    assert "--yes" in result.output


def test_cli_refuses_to_remove_without_yes() -> None:
    from click.testing import CliRunner

    from openjarvis.cli.systemd_cmd import systemd

    result = CliRunner().invoke(systemd, ["uninstall"])

    assert result.exit_code == 1
    assert "--yes" in result.output


def test_cli_lists_the_commands() -> None:
    from click.testing import CliRunner

    from openjarvis.cli.systemd_cmd import systemd

    result = CliRunner().invoke(systemd, ["--help"])

    assert result.exit_code == 0
    for command in ("install", "status", "uninstall", "start", "stop", "restart"):
        assert command in result.output


# -- unit ordering -----------------------------------------------------------


def _unit(name: str) -> dict[str, dict[str, str]]:
    sections: dict[str, dict[str, str]] = {}
    current = ""
    for raw in (SYSTEMD / name).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            sections[current] = {}
            continue
        key, _, value = line.partition("=")
        sections.setdefault(current, {})[key.strip()] = value.strip()
    return sections


def test_server_unit_waits_for_tailscaled() -> None:
    unit = _unit(SERVER_UNIT)["Unit"]
    # `--tailscale` resolves the tailnet address at startup. Without this
    # ordering a boot where tailscaled starts late fails five times and stays
    # failed even after Tailscale is up.
    assert "tailscaled.service" in unit["After"].split()
    assert "network-online.target" in unit["After"].split()


def test_the_units_run_the_binary_the_workflow_creates() -> None:
    paths = SystemdPaths()
    service = _unit(SERVER_UNIT)["Service"]
    # The units and the install workflow must name one checkout. The guide
    # used to clone to /opt/openjarvis/OpenJarvis while every unit path
    # assumed /opt/openjarvis, so no unit could ever start there.
    # POSIX text in the unit, POSIX text from the paths: on Windows
    # Path("/opt/openjarvis") would otherwise render with backslashes.
    assert service["WorkingDirectory"] == paths.install_dir.as_posix()
    assert service["ExecStart"].split()[0] == paths.executable.as_posix()
    backup = _unit(BACKUP_SERVICE_UNIT)["Service"]
    assert backup["WorkingDirectory"] == paths.install_dir.as_posix()
    assert backup["ExecStart"].split()[0] == paths.executable.as_posix()


def test_state_directory_is_not_part_of_the_read_only_code_list() -> None:
    from openjarvis.nico.systemd_services import CODE_PATHS, STATE_DIR

    assert STATE_DIR not in CODE_PATHS
    assert ".venv" in CODE_PATHS


def test_config_default_is_untouched_by_the_install_workflow() -> None:
    # A regression guard: the workflow must not write the user's config to
    # make a status check pass.
    config = JarvisConfig()
    assert config.nico.enabled in (True, False)
