"""Tests for UPS power monitoring and scheduled backups."""

from __future__ import annotations

from pathlib import Path

import pytest

from openjarvis.core.config import JarvisConfig
from openjarvis.nico import backup as backup_module
from openjarvis.nico import backup_schedule
from openjarvis.nico.power import (
    NicoPowerError,
    PowerMonitor,
    PowerStatus,
    clear_simulation,
    read_status,
    simulate,
)


def _config(tmp_path: Path, **nico: object) -> JarvisConfig:
    config = JarvisConfig()
    config.nico.enabled = True
    config.nico.user_id = "tester"
    for key, value in nico.items():
        setattr(config.nico, key, value)
    return config


# -- power -----------------------------------------------------------------


def test_simulation_round_trips(tmp_path, monkeypatch):
    monkeypatch.setenv("NICO_POWER_STATE", str(tmp_path / "power.json"))
    config = _config(tmp_path)
    simulate(config, percent=42, on_battery=True)
    status = read_status(config)
    assert status.source == "simulated"
    assert status.percent == 42 and status.on_battery
    assert clear_simulation(config) is True
    assert clear_simulation(config) is False


def test_simulation_rejects_invalid_percent(tmp_path, monkeypatch):
    monkeypatch.setenv("NICO_POWER_STATE", str(tmp_path / "power.json"))
    with pytest.raises(NicoPowerError, match="between 0 and 100"):
        simulate(_config(tmp_path), percent=140)


def test_monitoring_disabled_reports_disabled(tmp_path):
    monitor = PowerMonitor(
        _config(tmp_path, ups_enabled=False),
        status_reader=lambda: PowerStatus(on_battery=True, percent=5),
    )
    assert monitor.evaluate(monitor.read())["action"] == "disabled"


def test_ac_power_and_low_battery_decisions(tmp_path):
    monitor = PowerMonitor(
        _config(
            tmp_path,
            ups_enabled=True,
            ups_low_battery_percent=20,
            ups_critical_battery_percent=10,
        ),
        status_reader=lambda: PowerStatus(on_battery=False, percent=100),
    )
    assert monitor.evaluate(monitor.read())["action"] == "none"

    monitor._reader = lambda: PowerStatus(on_battery=True, percent=18)
    assert monitor.evaluate(monitor.read())["action"] == "warn"

    monitor._reader = lambda: PowerStatus(on_battery=True, percent=9)
    assert monitor.evaluate(monitor.read())["action"] == "shutdown"

    monitor._reader = lambda: PowerStatus(on_battery=True, percent=None)
    assert monitor.evaluate(monitor.read())["action"] == "unknown"


def test_critical_without_a_configured_command_only_warns(tmp_path, monkeypatch):
    monkeypatch.setenv("NICO_POWER_STATE", str(tmp_path / "power.json"))
    monkeypatch.setattr(backup_module, "state_files", lambda config=None: [])
    monitor = PowerMonitor(
        _config(tmp_path, ups_enabled=True, ups_dry_run=False),
        status_reader=lambda: PowerStatus(on_battery=True, percent=5),
        journal_path=tmp_path / "journal.jsonl",
    )
    report = monitor.run_once()
    assert report["action"] == "warning-only"
    assert "will not shut the machine down" in report["reason"]
    assert (tmp_path / "journal.jsonl").exists()


def test_dry_run_does_not_execute_the_command(tmp_path):
    calls: list[list[str]] = []
    monitor = PowerMonitor(
        _config(
            tmp_path,
            ups_enabled=True,
            ups_dry_run=True,
            ups_shutdown_command="shutdown /s /t 60",
        ),
        status_reader=lambda: PowerStatus(on_battery=True, percent=3),
        runner=lambda command: calls.append(command),
        journal_path=tmp_path / "journal.jsonl",
    )
    report = monitor.run_once()
    assert report["action"] == "shutdown-dry-run"
    assert calls == []
    assert report["command"] == ["shutdown", "/s", "/t", "60"]


def test_live_shutdown_runs_the_configured_command(tmp_path):
    calls: list[list[str]] = []

    class Result:
        returncode = 0

    monitor = PowerMonitor(
        _config(
            tmp_path,
            ups_enabled=True,
            ups_dry_run=False,
            ups_shutdown_command="shutdown /s /t 60",
        ),
        status_reader=lambda: PowerStatus(on_battery=True, percent=3),
        runner=lambda command: calls.append(command) or Result(),
        journal_path=tmp_path / "journal.jsonl",
    )
    report = monitor.run_once()
    assert report["action"] == "shutdown-issued"
    assert calls == [["shutdown", "/s", "/t", "60"]]


# -- scheduled backups -----------------------------------------------------


def _backup_config(tmp_path: Path, **nico: object) -> JarvisConfig:
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text("[nico]\nenabled = true\n", encoding="utf-8")
    (tmp_path / "ssd").mkdir()
    return _config(
        tmp_path,
        backup_dir=str(tmp_path / "ssd"),
        backup_interval_hours=24.0,
        backup_keep=2,
        **nico,
    )


def test_status_reports_disabled_without_a_schedule(tmp_path):
    config = _config(tmp_path, backup_dir="", backup_interval_hours=0)
    report = backup_schedule.status(config)
    assert report["enabled"] is False
    assert report["count"] == 0


def test_scheduled_backup_writes_verifies_and_rotates(tmp_path, monkeypatch):
    # Windows could fall back to DPAPI here; every other platform needs an
    # explicit passphrase, so both paths run with one.
    monkeypatch.setenv("NICO_BACKUP_PASSPHRASE", "platform-neutral-passphrase")
    config = _backup_config(tmp_path)
    monkeypatch.setattr(backup_module, "_home", lambda config=None: tmp_path / "home")
    monkeypatch.setattr(
        backup_module,
        "state_files",
        lambda config=None: [tmp_path / "home" / "config.toml"],
    )

    first = backup_schedule.run_scheduled(config, force=True, now=1_700_000_000)
    assert first["ran"] is True
    assert first["verified"]["verified"] is True
    assert len(backup_schedule.list_backups(config)) == 1

    backup_schedule.run_scheduled(config, force=True, now=1_700_000_100)
    third = backup_schedule.run_scheduled(config, force=True, now=1_700_000_200)
    assert third["ran"] is True
    assert len(backup_schedule.list_backups(config)) == 2
    assert len(third["rotated"]) == 1

    import os

    for archive in backup_schedule.list_backups(config):
        os.utime(archive, (1_700_000_200, 1_700_000_200))
    assert backup_schedule.is_due(config, now=1_700_000_300) is False
    assert backup_schedule.is_due(config, now=1_700_200_000) is True


def test_run_scheduled_skips_when_not_due(tmp_path, monkeypatch):
    monkeypatch.setenv("NICO_BACKUP_PASSPHRASE", "platform-neutral-passphrase")
    config = _backup_config(tmp_path)
    monkeypatch.setattr(backup_module, "_home", lambda config=None: tmp_path / "home")
    monkeypatch.setattr(
        backup_module,
        "state_files",
        lambda config=None: [tmp_path / "home" / "config.toml"],
    )
    backup_schedule.run_scheduled(config, force=True, now=1_700_000_000)
    report = backup_schedule.run_scheduled(config, now=1_700_000_100)
    assert report["ran"] is False
    assert report["reason"] == "not due"


def test_missing_backup_directory_is_reported(tmp_path):
    config = _config(
        tmp_path, backup_dir=str(tmp_path / "missing"), backup_interval_hours=1
    )
    with pytest.raises(backup_schedule.BackupScheduleError, match="does not exist"):
        backup_schedule.run_scheduled(config, force=True)


def test_missed_schedule_runs_one_backup_after_downtime(tmp_path, monkeypatch):
    """A persistent timer wake-up after downtime must not fan out."""
    import os

    monkeypatch.setenv("NICO_BACKUP_PASSPHRASE", "platform-neutral-passphrase")
    config = _backup_config(tmp_path)
    monkeypatch.setattr(backup_module, "_home", lambda config=None: tmp_path / "home")
    monkeypatch.setattr(
        backup_module,
        "state_files",
        lambda config=None: [tmp_path / "home" / "config.toml"],
    )
    first_at = 1_700_000_000
    assert (
        backup_schedule.run_scheduled(config, force=True, now=first_at)["ran"] is True
    )
    # Archive mtimes are wall-clock; pin them to the simulated first run.
    for archive in backup_schedule.list_backups(config):
        os.utime(archive, (first_at, first_at))

    # The timer was off for a week: the first wake after boot writes exactly
    # one archive, not one per missed interval.
    after_downtime = first_at + 7 * 24 * 3600
    recovered = backup_schedule.run_scheduled(config, now=after_downtime)
    assert recovered["ran"] is True
    assert len(backup_schedule.list_backups(config)) == 2

    for archive in backup_schedule.list_backups(config):
        os.utime(archive, (after_downtime, after_downtime))
    skipped = backup_schedule.run_scheduled(config, now=after_downtime + 60)
    assert skipped["ran"] is False
    assert skipped["reason"] == "not due"


def test_missing_passphrase_fails_loudly_and_writes_nothing(tmp_path, monkeypatch):
    """The timer unit must fail (not write an unencrypted archive) without it."""
    from openjarvis.nico.backup import NicoBackupError

    config = _backup_config(tmp_path)
    monkeypatch.setattr(backup_module, "_home", lambda config=None: tmp_path / "home")
    monkeypatch.setattr(
        backup_module,
        "state_files",
        lambda config=None: [tmp_path / "home" / "config.toml"],
    )
    monkeypatch.setattr(backup_module, "_is_windows", lambda: False)
    monkeypatch.delenv("NICO_BACKUP_PASSPHRASE", raising=False)

    with pytest.raises(NicoBackupError, match="NICO_BACKUP_PASSPHRASE"):
        backup_schedule.run_scheduled(config, force=True)
    assert backup_schedule.list_backups(config) == []
