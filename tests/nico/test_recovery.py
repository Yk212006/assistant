"""Tests for the server crash-recovery watchdog."""

from __future__ import annotations

import json

import pytest

from openjarvis.nico.recovery import (
    RecoveryReport,
    RecoverySupervisor,
    parse_target,
    probe,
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
