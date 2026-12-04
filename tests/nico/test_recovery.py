"""Tests for the server crash-recovery watchdog."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import pytest
from click.testing import CliRunner

from openjarvis.nico import recovery
from openjarvis.nico.recovery import (
    RecoveryReport,
    RecoverySupervisor,
    parse_target,
    probe,
    recent_restarts,
)


def _supervisor(
    tmp_path,
    *,
    healthy=False,
    starter=None,
    max_restarts=3,
    url="http://127.0.0.1:9999",
):
    calls = {"probes": 0, "starts": 0}
    state = {"healthy": healthy}

    def fake_probe(url):
        calls["probes"] += 1
        return state["healthy"]

    def fake_start():
        calls["starts"] += 1
        state["healthy"] = True
        return 0

    supervisor = RecoverySupervisor(
        url,
        starter=starter or fake_start,
        probe_fn=fake_probe,
        journal_path=tmp_path / "watchdog.log",
        max_restarts=max_restarts,
        wait_seconds=0,
        sleep=lambda seconds: None,
    )
    return supervisor, calls, state


def test_healthy_server_is_not_restarted(tmp_path):
    supervisor, calls, _ = _supervisor(tmp_path, healthy=True)
    report = supervisor.check_once()
    assert report.healthy is True
    assert report.restarted is False
    assert calls["starts"] == 0
    assert (
        json.loads((tmp_path / "watchdog.log").read_text().strip())["healthy"] is True
    )


def test_crashed_server_is_restarted_once(tmp_path):
    supervisor, calls, state = _supervisor(tmp_path, healthy=False)
    report = supervisor.check_once()
    assert report.restarted is True
    assert report.restarts == 1
    assert calls["starts"] == 1
    assert state["healthy"] is True
    assert report.healthy is True

    second = supervisor.check_once()
    assert second.healthy is True
    assert second.restarted is False
    assert calls["starts"] == 1


def test_restart_budget_is_bounded(tmp_path):
    def failing_probe(url):
        return False

    def failing_start():
        raise RuntimeError("port in use")

    supervisor = RecoverySupervisor(
        "http://127.0.0.1:9999",
        starter=failing_start,
        probe_fn=failing_probe,
        journal_path=tmp_path / "watchdog.log",
        max_restarts=2,
        wait_seconds=0,
        sleep=lambda seconds: None,
    )
    first = supervisor.check_once()
    assert first.restarted is False
    assert "port in use" in first.detail

    supervisor.restarts = 2
    exhausted = supervisor.check_once()
    assert exhausted.restarted is False
    assert "budget exhausted" in exhausted.detail


def test_non_zero_restart_exit_is_reported(tmp_path):
    supervisor, _, _ = _supervisor(tmp_path, healthy=False, starter=lambda: 3)
    report = supervisor.check_once()
    assert report.restarted is False
    assert "exited 3" in report.detail


def test_failed_restarts_consume_the_budget(tmp_path):
    starts = {"count": 0}

    def failing_start():
        starts["count"] += 1
        raise RuntimeError("port in use")

    supervisor = RecoverySupervisor(
        "http://127.0.0.1:9999",
        starter=failing_start,
        probe_fn=lambda url: False,
        journal_path=tmp_path / "watchdog.log",
        max_restarts=2,
        wait_seconds=0,
        sleep=lambda seconds: None,
    )
    reports = [supervisor.check_once() for _ in range(3)]
    assert starts["count"] == 2
    assert "budget exhausted" in reports[-1].detail


def test_run_stops_after_max_ticks(tmp_path):
    supervisor, calls, _ = _supervisor(tmp_path, healthy=True)
    reports = supervisor.run(interval=1, max_ticks=3)
    assert len(reports) == 3
    assert calls["probes"] == 3
    assert all(isinstance(report, RecoveryReport) for report in reports)


def test_run_honours_the_stop_flag(tmp_path):
    supervisor, calls, _ = _supervisor(tmp_path, healthy=True)
    reports = supervisor.run(interval=1, max_ticks=5, stop_flag=lambda: True)
    assert reports == []
    assert calls["probes"] == 0


def test_url_must_be_http():
    with pytest.raises(ValueError, match="http"):
        RecoverySupervisor("file:///etc/passwd")


def test_probe_returns_false_for_a_dead_port():
    assert probe("http://127.0.0.1:9", timeout=0.5) is False


def test_cli_surface_is_registered():
    from click.testing import CliRunner

    from openjarvis.cli import cli

    result = CliRunner().invoke(cli, ["watchdog", "--help"])
    assert result.exit_code == 0
    assert "--max-restarts" in result.output


def test_restart_command_reuses_the_watched_port(tmp_path):
    supervisor = RecoverySupervisor(
        "http://127.0.0.1:8898",
        starter=lambda: 0,
        probe_fn=lambda url: False,
        journal_path=tmp_path / "watchdog.log",
        wait_seconds=0,
        sleep=lambda seconds: None,
    )
    command = supervisor.start_command
    assert command[-4:] == ["--host", "127.0.0.1", "--port", "8898"]


def test_cli_start_passes_the_watched_port_to_the_daemon(tmp_path, monkeypatch):
    seen = {}

    class Result:
        returncode = 0

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return Result()

    monkeypatch.setattr("subprocess.run", fake_run)
    supervisor = RecoverySupervisor(
        "http://127.0.0.1:8898",
        journal_path=tmp_path / "watchdog.log",
        wait_seconds=0,
    )
    assert supervisor._cli_start() == 0
    assert seen["argv"][-2:] == ["--port", "8898"]


def test_a_restart_on_a_non_default_port_becomes_healthy(tmp_path):
    state = {"healthy": False, "starts": 0}

    def fake_start():
        state["starts"] += 1
        state["healthy"] = True
        return 0

    supervisor = RecoverySupervisor(
        "http://127.0.0.1:8898",
        starter=fake_start,
        probe_fn=lambda url: state["healthy"],
        journal_path=tmp_path / "watchdog.log",
        wait_seconds=0,
        sleep=lambda seconds: None,
    )
    report = supervisor.check_once()
    assert report.healthy is True
    assert report.restarted is True
    assert state["starts"] == 1
    assert supervisor.start_command[-1] == "8898"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://127.0.0.1:8898", ("127.0.0.1", 8898)),
        ("http://localhost", ("localhost", 80)),
        ("https://jarvis.example/", ("jarvis.example", 443)),
        ("http://[::1]:8899", ("::1", 8899)),
    ],
)
def test_parse_target(url, expected):
    assert parse_target(url) == expected


def test_parse_target_rejects_a_bad_port():
    with pytest.raises(ValueError, match="invalid port"):
        parse_target("http://127.0.0.1:99999")


# -- journal-backed restart budget ------------------------------------------


def _journal_entry(journal, *, restarts, age_seconds=0.0):
    stamp = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat()
    entry = {
        "checked_at": stamp,
        "healthy": False,
        "restarted": restarts > 0,
        "detail": "",
        "restarts": restarts,
    }
    with journal.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")


def _seeded_supervisor(journal, *, max_restarts=3, budget_window=3600.0):
    starts = {"count": 0}

    def fake_start():
        starts["count"] += 1
        return 0

    supervisor = RecoverySupervisor(
        "http://127.0.0.1:9999",
        starter=fake_start,
        probe_fn=lambda url: False,
        journal_path=journal,
        max_restarts=max_restarts,
        budget_window=budget_window,
        wait_seconds=0,
        sleep=lambda seconds: None,
    )
    return supervisor, starts


def test_restart_budget_survives_a_watchdog_restart(tmp_path):
    journal = tmp_path / "watchdog.log"
    _journal_entry(journal, restarts=3)

    supervisor, starts = _seeded_supervisor(journal)

    assert supervisor.restarts == 3
    report = supervisor.check_once()
    assert "budget exhausted" in report.detail
    assert starts["count"] == 0


def test_restart_budget_forgets_entries_outside_the_window(tmp_path):
    journal = tmp_path / "watchdog.log"
    _journal_entry(journal, restarts=3, age_seconds=7200)

    supervisor, _ = _seeded_supervisor(journal, budget_window=3600)

    assert supervisor.restarts == 0


def test_restart_budget_window_zero_disables_the_history(tmp_path):
    journal = tmp_path / "watchdog.log"
    _journal_entry(journal, restarts=2)

    supervisor, _ = _seeded_supervisor(journal, budget_window=0)

    assert supervisor.restarts == 0


def test_restart_budget_uses_the_highest_count_in_the_window(tmp_path):
    journal = tmp_path / "watchdog.log"
    _journal_entry(journal, restarts=2)
    _journal_entry(journal, restarts=5)

    assert recent_restarts(journal, window_seconds=3600) == 5


def test_restart_budget_ignores_damaged_journal_lines(tmp_path):
    journal = tmp_path / "watchdog.log"
    journal.write_text('not json\n{"restarts": 4}\n', encoding="utf-8")
    _journal_entry(journal, restarts=1)

    assert recent_restarts(journal, window_seconds=3600) == 1


def test_restart_budget_tolerates_a_missing_journal(tmp_path):
    assert recent_restarts(tmp_path / "absent.log", window_seconds=3600) == 0


# -- detached watchdog lifecycle -------------------------------------------


def _isolate_daemon_files(tmp_path, monkeypatch):
    monkeypatch.setattr(recovery, "_WATCHDOG_PID", tmp_path / "watchdog.pid")
    monkeypatch.setattr(recovery, "_WATCHDOG_STATE", tmp_path / "watchdog.json")
    monkeypatch.setattr(recovery, "_WATCHDOG_LOG", tmp_path / "watchdog.daemon.log")
    monkeypatch.setattr(
        recovery, "process_alive", lambda pid: pid in {3131, 4242, 5151}
    )


def test_watchdog_daemon_lifecycle(tmp_path, monkeypatch):
    _isolate_daemon_files(tmp_path, monkeypatch)
    spawned = {}

    def fake_spawn(argv, log_path, *, env=None):
        spawned["argv"] = argv
        spawned["log"] = log_path
        spawned["env"] = env
        # The launcher is not the watcher: the child publishes its own PID.
        (tmp_path / "watchdog.pid").write_text("5151", encoding="utf-8")
        return 3131

    monkeypatch.setattr(recovery, "_spawn_detached", fake_spawn)
    terminated = []
    monkeypatch.setattr(
        recovery, "terminate_process", lambda pid, **kwargs: terminated.append(pid)
    )

    pid = recovery.start_watchdog(
        "http://127.0.0.1:8898", interval=5, max_restarts=2, budget_window=600
    )

    assert pid == 5151
    argv = spawned["argv"]
    assert argv[argv.index("--url") + 1] == "http://127.0.0.1:8898"
    assert argv[argv.index("--interval") + 1] == "5"
    assert argv[argv.index("--max-restarts") + 1] == "2"
    assert argv[argv.index("--budget-window") + 1] == "600"
    assert spawned["log"] == tmp_path / "watchdog.daemon.log"
    assert spawned["env"][recovery.DAEMON_ENV] == "1"

    state = recovery.watchdog_state()
    assert state["pid"] == 5151
    assert state["launcher_pid"] == 3131
    assert state["url"] == "http://127.0.0.1:8898"
    assert state["max_restarts"] == 2
    assert state["journal"].endswith("watchdog.log")

    assert recovery.stop_watchdog() == 5151
    assert terminated == [5151]
    assert recovery.watchdog_state() is None
    assert not (tmp_path / "watchdog.pid").exists()


def test_start_watchdog_refuses_a_second_instance(tmp_path, monkeypatch):
    _isolate_daemon_files(tmp_path, monkeypatch)
    (tmp_path / "watchdog.pid").write_text("4242", encoding="utf-8")
    monkeypatch.setattr(
        recovery, "_spawn_detached", lambda *args: pytest.fail("spawned twice")
    )

    with pytest.raises(RuntimeError, match="already running"):
        recovery.start_watchdog("http://127.0.0.1:8898")


def test_start_watchdog_rejects_a_bad_url_before_spawning(tmp_path, monkeypatch):
    _isolate_daemon_files(tmp_path, monkeypatch)
    monkeypatch.setattr(
        recovery, "_spawn_detached", lambda *args: pytest.fail("spawned a bad URL")
    )

    with pytest.raises(ValueError, match="http"):
        recovery.start_watchdog("file:///etc/passwd")


def test_watchdog_pid_clears_a_stale_registration(tmp_path, monkeypatch):
    _isolate_daemon_files(tmp_path, monkeypatch)
    monkeypatch.setattr(recovery, "process_alive", lambda pid: False)
    (tmp_path / "watchdog.pid").write_text("4242", encoding="utf-8")
    (tmp_path / "watchdog.json").write_text("{}", encoding="utf-8")

    assert recovery.watchdog_pid() is None
    assert not (tmp_path / "watchdog.pid").exists()
    assert not (tmp_path / "watchdog.json").exists()


def test_watchdog_stop_is_idempotent(tmp_path, monkeypatch):
    _isolate_daemon_files(tmp_path, monkeypatch)

    assert recovery.stop_watchdog() is None


def test_start_watchdog_cleans_up_when_the_child_never_registers(tmp_path, monkeypatch):
    _isolate_daemon_files(tmp_path, monkeypatch)
    monkeypatch.setattr(recovery, "_spawn_detached", lambda argv, log, **kw: 3131)
    terminated = []
    monkeypatch.setattr(
        recovery, "terminate_process", lambda pid, **kwargs: terminated.append(pid)
    )

    with pytest.raises(RuntimeError, match="did not start"):
        recovery.start_watchdog("http://127.0.0.1:8898", register_timeout=0.2)

    assert terminated == [3131]
    assert not (tmp_path / "watchdog.pid").exists()


def test_clear_watchdog_pid_ignores_another_process(tmp_path, monkeypatch):
    _isolate_daemon_files(tmp_path, monkeypatch)
    (tmp_path / "watchdog.pid").write_text("5151", encoding="utf-8")

    recovery.clear_watchdog_pid(9999)
    assert (tmp_path / "watchdog.pid").exists()

    recovery.clear_watchdog_pid(5151)
    assert not (tmp_path / "watchdog.pid").exists()


def test_cli_detached_run_registers_and_clears_its_pid(monkeypatch):
    from openjarvis.cli import cli, watchdog_cmd

    class FakeSupervisor:
        url = "http://127.0.0.1:9999"
        journal = "journal"

        def run(self, interval):
            return []

    recorded, cleared = [], []
    monkeypatch.setattr(
        watchdog_cmd, "RecoverySupervisor", lambda *args, **kwargs: FakeSupervisor()
    )
    monkeypatch.setattr(watchdog_cmd, "record_watchdog_pid", recorded.append)
    monkeypatch.setattr(watchdog_cmd, "clear_watchdog_pid", cleared.append)
    monkeypatch.setenv(watchdog_cmd.DAEMON_ENV, "1")

    result = CliRunner().invoke(cli, ["watchdog", "--url", "http://127.0.0.1:9999"])

    assert result.exit_code == 0
    assert recorded == [os.getpid()]
    assert cleared == [os.getpid()]


# -- CLI surface ------------------------------------------------------------


def test_cli_watchdog_lists_the_lifecycle():
    from openjarvis.cli import cli

    result = CliRunner().invoke(cli, ["watchdog", "--help"])

    assert result.exit_code == 0
    commands = result.output.split("Commands:", 1)[1]
    for name in ("start", "stop", "status"):
        assert name in commands


def test_cli_watchdog_status_when_idle(monkeypatch):
    from openjarvis.cli import cli, watchdog_cmd

    monkeypatch.setattr(watchdog_cmd, "watchdog_state", lambda: None)
    result = CliRunner().invoke(cli, ["watchdog", "status", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.output)["running"] is False


def test_cli_watchdog_status_reports_the_spent_budget(tmp_path, monkeypatch):
    from openjarvis.cli import cli, watchdog_cmd

    journal = tmp_path / "watchdog.log"
    _journal_entry(journal, restarts=4)
    monkeypatch.setattr(
        watchdog_cmd,
        "watchdog_state",
        lambda: {
            "pid": 42,
            "url": "http://127.0.0.1:8898",
            "interval": 15.0,
            "max_restarts": 10,
            "budget_window": 3600.0,
            "journal": str(journal),
        },
    )
    result = CliRunner().invoke(cli, ["watchdog", "status", "--json"])

    payload = json.loads(result.output)
    assert payload["running"] is True
    assert payload["restarts_in_window"] == 4


def test_cli_watchdog_start_reports_the_pid(monkeypatch):
    from openjarvis.cli import cli, watchdog_cmd

    seen = {}

    def fake_start(url, **kwargs):
        seen["url"] = url
        seen.update(kwargs)
        return 777

    monkeypatch.setattr(watchdog_cmd, "start_watchdog", fake_start)
    result = CliRunner().invoke(
        cli,
        ["watchdog", "start", "--url", "http://127.0.0.1:8898", "--max-restarts", "4"],
    )

    assert result.exit_code == 0
    assert "777" in result.output
    assert seen["url"] == "http://127.0.0.1:8898"
    assert seen["max_restarts"] == 4


def test_cli_watchdog_stop_when_idle_exits_nonzero(monkeypatch):
    from openjarvis.cli import cli, watchdog_cmd

    monkeypatch.setattr(watchdog_cmd, "stop_watchdog", lambda: None)
    result = CliRunner().invoke(cli, ["watchdog", "stop"])

    assert result.exit_code == 1
    assert "No watchdog" in result.output
