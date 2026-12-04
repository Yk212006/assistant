"""systemd backup timer and oneshot service (Audit Fix 4 finalization).

The units are Linux deployment files, so most checks here are structural:
they prove the timer wakes the existing scheduler (`jarvis backup schedule`)
instead of a second backup engine, keeps the passphrase out of the command
line, cannot overlap, and recovers a missed window. Actually starting the
units needs systemd, which the Windows development host does not run; the
Ubuntu job in `.github/workflows/linux-server.yml` is the real executor.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from openjarvis.core.config import JarvisConfig

ROOT = Path(__file__).resolve().parents[2]
SYSTEMD = ROOT / "deploy" / "systemd"
BACKUP_SERVICE = SYSTEMD / "openjarvis-backup.service"
BACKUP_TIMER = SYSTEMD / "openjarvis-backup.timer"
SERVER_UNIT = SYSTEMD / "openjarvis.service"


def _unit(path: Path) -> dict[str, dict[str, str]]:
    """Parse an ini-style unit file (systemd ignores comments and blanks)."""
    sections: dict[str, dict[str, str]] = {}
    current = ""
    for raw in path.read_text(encoding="utf-8").splitlines():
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


# -- structure -------------------------------------------------------------


def test_backup_service_runs_the_existing_scheduler_as_a_oneshot() -> None:
    text = BACKUP_SERVICE.read_text(encoding="utf-8")
    assert "\r\n" not in text, "a CRLF unit file is parsed as one long line"
    service = _unit(BACKUP_SERVICE)["Service"]
    assert service["Type"] == "oneshot"
    command = service["ExecStart"]
    # Reusing `backup schedule` keeps a second backup engine from drifting
    # from `nico backup create` (cadence, verify, rotation all live there).
    assert command.endswith("backup schedule")
    assert "backup create" not in command
    # The configured cadence decides whether a backup is written.
    assert "--force" not in command
    # The passphrase must never be an argument (process list, journal).
    assert "--passphrase" not in command
    assert service["EnvironmentFile"] == "/etc/openjarvis/env"
    assert service["User"] == "openjarvis"
    assert service["UMask"] == "0077"
    assert service["SyslogIdentifier"] == "openjarvis-backup"
    # Mirrors the server unit: the same user, the same data directory.
    server = _unit(SERVER_UNIT)["Service"]
    assert service["User"] == server["User"]
    assert service["Environment"] == server["Environment"]


def test_backup_timer_is_persistent_and_defines_no_second_cadence() -> None:
    timer = _unit(BACKUP_TIMER)["Timer"]
    # A missed wake-up runs once after downtime instead of being skipped.
    assert timer["Persistent"] == "true"
    assert timer["Unit"] == "openjarvis-backup.service"
    # Only OnCalendar (a wake-up check); an OnUnitActiveSec/OnBootSec would
    # introduce a second cadence beside nico.backup_interval_hours.
    assert "OnUnitActiveSec" not in timer
    assert "OnBootSec" not in timer
    assert _unit(BACKUP_TIMER)["Install"]["WantedBy"] == "timers.target"


def test_backup_timer_wakes_finer_than_the_shortest_interval() -> None:
    timer = _unit(BACKUP_TIMER)["Timer"]
    # `nico.backup_interval_hours` accepts fractions; a daily or hourly wake-up
    # would silently stretch every sub-hour interval. 15 minutes covers the
    # shortest sensible value (0.25 h); the scheduler still decides the due
    # time, so a longer interval is unaffected.
    assert timer["OnCalendar"] == "*:0/15"


def test_backup_service_can_write_the_external_ssd() -> None:
    service = _unit(BACKUP_SERVICE)["Service"]
    # nico.backup_dir is usually an external SSD under /media, /run/media or
    # /mnt; ProtectSystem=strict would make all of them read-only.
    assert service["ProtectSystem"] == "full"
    assert service["ReadWritePaths"] == "/opt/openjarvis"


# -- behaviour on the unit's terms ----------------------------------------


def _scheduled_config(tmp_path: Path) -> JarvisConfig:
    config = JarvisConfig()
    config.nico.enabled = True
    config.nico.backup_dir = str(tmp_path / "ssd")
    config.nico.backup_interval_hours = 24.0
    config.nico.backup_keep = 3
    return config


def _patch_state(tmp_path: Path, monkeypatch) -> None:
    from openjarvis.nico import backup as backup_module

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (home / "config.toml").write_text("[nico]\nenabled = true\n", encoding="utf-8")
    monkeypatch.setattr(backup_module, "_home", lambda config=None: home)
    monkeypatch.setattr(
        backup_module,
        "state_files",
        lambda config=None: [home / "config.toml"],
    )


@pytest.mark.skipif(
    os.name == "nt", reason="POSIX file modes are not enforced on Windows"
)
def test_scheduled_archive_is_owner_only(tmp_path, monkeypatch) -> None:
    from openjarvis.nico import backup_schedule

    monkeypatch.setenv("NICO_BACKUP_PASSPHRASE", "linux-ci-passphrase")
    _patch_state(tmp_path, monkeypatch)
    (tmp_path / "ssd").mkdir()

    report = backup_schedule.run_scheduled(_scheduled_config(tmp_path), force=True)
    mode = os.stat(report["backup"]["path"]).st_mode & 0o777
    # The timer unit sets UMask=0077; the archive itself is written 0600.
    assert mode == 0o600


# -- installer remedies ----------------------------------------------------


def _encryption_check(tmp_path: Path, platform: str, monkeypatch):
    import openjarvis.nico.backup as backup_module
    from openjarvis.nico.installer import CommandResult, Installer, InstallPaths
    from openjarvis.nico.status import read_config_facts

    monkeypatch.setattr(
        backup_module,
        "available_ciphers",
        lambda: {"aes-256-gcm": False, "dpapi": False},
        raising=True,
    )
    paths = InstallPaths(
        root=tmp_path / "root",
        data_home=tmp_path / "data",
        bin_dir=tmp_path / "bin",
        startup=tmp_path / "autostart",
    )
    installer = Installer(
        paths=paths,
        runner=lambda argv, timeout=30.0: CommandResult(argv=list(argv), returncode=1),
        which=lambda name: None,
        ollama_probe=lambda: (False, [], "not running"),
        env={},
        executable="/opt/openjarvis/.venv/bin/jarvis",
        platform=platform,
    )
    checks = installer.checks(
        model="qwen2.5:3b",
        supervision={"running": False},
        facts=read_config_facts(paths.config_path),
    )
    return next(check for check in checks if check.key == "encryption")


def test_linux_installer_never_recommends_windows_dpapi(tmp_path, monkeypatch) -> None:
    check = _encryption_check(tmp_path, "posix", monkeypatch)
    assert check.status == "missing"
    assert "Install the security-signing extra" in check.remedy
    # There is no DPAPI on Linux; advising the owner to "use Windows DPAPI"
    # sends them looking for a fallback their machine does not have.
    assert "use Windows DPAPI" not in check.remedy
    assert "no Windows DPAPI fallback" in check.remedy


def test_windows_installer_keeps_the_dpapi_fallback(tmp_path, monkeypatch) -> None:
    check = _encryption_check(tmp_path, "nt", monkeypatch)
    assert "security-signing" in check.remedy
    assert "use Windows DPAPI" in check.remedy
