"""Offline tests for NICO autonomy tiers, quiet hours and scheduled work."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from openjarvis.cli.autonomy_cmd import autonomy
from openjarvis.core.config import load_config
from openjarvis.nico.autonomy import (
    NicoAutonomyError,
    QuietHours,
    autonomy_tier,
    evaluate_task,
    normalise_tools,
    notification_decision,
    parse_hhmm,
    quiet_hours,
)
from openjarvis.nico.profile import NicoConfigurationError
from openjarvis.nico.scheduler import (
    NicoSchedulerError,
    NicoTaskScheduler,
    nico_scheduler,
)
from openjarvis.scheduler.scheduler import ScheduledTask
from openjarvis.scheduler.store import SchedulerStore
from openjarvis.security.permission_gateway import PermissionGateway, RiskLevel

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _config(**overrides):
    settings = {
        "auto_approve_max_risk": "low",
        "approval_ttl_seconds": 60,
        "approvals_db_path": "",
        "quiet_hours_enabled": False,
        "quiet_hours_start": "22:00",
        "quiet_hours_end": "07:00",
        "timezone": "UTC",
    }
    settings.update(overrides)
    return SimpleNamespace(
        nico=SimpleNamespace(**settings),
        scheduler=SimpleNamespace(db_path="", poll_interval=60),
    )


def _gateway(tmp_path, risk: RiskLevel = RiskLevel.LOW) -> PermissionGateway:
    return PermissionGateway(
        db_path=str(tmp_path / f"gateway-{risk.value}.db"),
        auto_approve_max_risk=risk,
        approval_ttl_seconds=60,
    )


class FakeSystem:
    def __init__(self, reply: str = "done", error: Exception | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.reply = reply
        self.error = error

    def ask(self, prompt: str, **kwargs):
        self.calls.append((prompt, kwargs))
        if self.error is not None:
            raise self.error
        return self.reply


def _insert(
    store: SchedulerStore,
    *,
    task_id: str = "t1",
    prompt: str = "report",
    tools: str = "",
    metadata: dict | None = None,
    status: str = "active",
    next_run: str | None = None,
) -> ScheduledTask:
    task = ScheduledTask(
        id=task_id,
        prompt=prompt,
        schedule_type="interval",
        schedule_value="3600",
        tools=tools,
        status=status,
        metadata=metadata or {},
    )
    row = task.to_dict()
    row["next_run"] = next_run or datetime.now(timezone.utc).isoformat()
    store.save_task(row)
    return task


@pytest.fixture()
def store(tmp_path):
    instance = SchedulerStore(tmp_path / "scheduler.db")
    yield instance
    instance.close()


@pytest.fixture()
def gateway(tmp_path):
    instance = _gateway(tmp_path)
    yield instance
    instance.close()


# ---------------------------------------------------------------------------
# Tier classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("risk", "label"),
    [
        (RiskLevel.READ_ONLY, "observe"),
        (RiskLevel.LOW, "assist"),
        (RiskLevel.MEDIUM, "delegate"),
        (RiskLevel.HIGH, "trusted"),
        (RiskLevel.CRITICAL, "unrestricted"),
    ],
)
def test_tier_label_follows_auto_approve_ceiling(risk, label):
    tier, ceiling = autonomy_tier(SimpleNamespace(auto_approve_max_risk=risk))
    assert tier == label
    assert ceiling == risk


def test_task_tools_are_normalised():
    assert normalise_tools(" think , calculator ,think,,") == ["think", "calculator"]
    assert normalise_tools(["think", " think", "web_search"]) == [
        "think",
        "web_search",
    ]
    assert normalise_tools("") == []


def test_low_tier_allows_read_only_and_low_tools(gateway):
    task = ScheduledTask(
        id="t1",
        prompt="p",
        schedule_type="interval",
        schedule_value="60",
        tools="think,web_search",
    )
    decision = evaluate_task(task, gateway)
    assert decision.allowed is True
    assert decision.tier == "assist"
    assert decision.blocked == ()


def test_medium_tool_is_blocked_at_low_tier(gateway):
    task = ScheduledTask(
        id="t1",
        prompt="p",
        schedule_type="interval",
        schedule_value="60",
        tools="think,home_assistant_control",
    )
    decision = evaluate_task(task, gateway)
    assert decision.allowed is False
    assert [item.name for item in decision.blocked] == ["home_assistant_control"]
    assert decision.blocked[0].risk == RiskLevel.MEDIUM
    assert "above the current autonomy tier" in decision.reason


def test_unknown_tool_is_medium_and_blocked(gateway):
    task = ScheduledTask(
        id="t1",
        prompt="p",
        schedule_type="interval",
        schedule_value="60",
        tools="mystery_tool",
    )
    decision = evaluate_task(task, gateway)
    assert decision.allowed is False
    assert decision.blocked[0].risk == RiskLevel.MEDIUM


def test_read_only_tier_blocks_low_tools(tmp_path):
    read_only = _gateway(tmp_path, RiskLevel.READ_ONLY)
    try:
        task = ScheduledTask(
            id="t1",
            prompt="p",
            schedule_type="interval",
            schedule_value="60",
            tools="think,web_search",
        )
        decision = evaluate_task(task, read_only)
        assert [item.name for item in decision.blocked] == ["web_search"]
    finally:
        read_only.close()


def test_high_tier_allows_high_tools(tmp_path):
    high = _gateway(tmp_path, RiskLevel.HIGH)
    try:
        task = ScheduledTask(
            id="t1",
            prompt="p",
            schedule_type="interval",
            schedule_value="60",
            tools="shell_exec,whatsapp_send",
        )
        assert evaluate_task(task, high).allowed is True
    finally:
        high.close()


def test_critical_tool_still_needs_an_unrestricted_tier(tmp_path):
    high = _gateway(tmp_path, RiskLevel.HIGH)
    try:
        task = ScheduledTask(
            id="t1",
            prompt="p",
            schedule_type="interval",
            schedule_value="60",
            tools="docker_shell_exec",
        )
        decision = evaluate_task(task, high)
        assert decision.allowed is False
        assert decision.blocked[0].risk == RiskLevel.CRITICAL
    finally:
        high.close()


# ---------------------------------------------------------------------------
# Creation rules
# ---------------------------------------------------------------------------


def test_create_task_refuses_tools_above_the_tier(store, gateway):
    scheduler = NicoTaskScheduler(
        store, FakeSystem(), config=_config(), gateway=gateway
    )
    with pytest.raises(NicoAutonomyError, match="above the current autonomy tier"):
        scheduler.create_task(
            "unlock the door", "interval", "600", tools="home_assistant_lock"
        )
    assert store.list_tasks() == []


def test_create_task_normalises_tools(store, gateway):
    scheduler = NicoTaskScheduler(
        store, FakeSystem(), config=_config(), gateway=gateway
    )
    task = scheduler.create_task(
        "report", "interval", "600", tools=" think , calculator ,think"
    )
    assert task.tools == "think,calculator"
    assert store.get_task(task.id)["tools"] == "think,calculator"


@pytest.mark.parametrize(
    ("schedule_type", "value", "match"),
    [
        ("weekly", "60", "Schedule type must be"),
        ("interval", "0", "greater than zero"),
        ("interval", "soon", "number of seconds"),
        ("once", "tomorrow", "ISO datetime"),
        ("cron", "not a cron", "valid cron expression"),
    ],
)
def test_create_task_validates_the_schedule(
    store, gateway, schedule_type, value, match
):
    scheduler = NicoTaskScheduler(
        store, FakeSystem(), config=_config(), gateway=gateway
    )
    with pytest.raises(NicoSchedulerError, match=match):
        scheduler.create_task("report", schedule_type, value, tools="think")


def test_create_task_requires_a_prompt(store, gateway):
    scheduler = NicoTaskScheduler(
        store, FakeSystem(), config=_config(), gateway=gateway
    )
    with pytest.raises(NicoSchedulerError, match="prompt is required"):
        scheduler.create_task("   ", "interval", "60", tools="think")


def test_create_task_bounds_the_tool_list(store, gateway):
    scheduler = NicoTaskScheduler(
        store, FakeSystem(), config=_config(), gateway=gateway
    )
    with pytest.raises(NicoSchedulerError, match="at most"):
        scheduler.create_task(
            "report", "interval", "60", tools=",".join(f"tool_{i}" for i in range(60))
        )


def test_once_schedule_is_normalised_to_utc(store, gateway):
    scheduler = NicoTaskScheduler(
        store, FakeSystem(), config=_config(), gateway=gateway
    )
    task = scheduler.create_task("report", "once", "2030-01-01T00:00:00", tools="think")
    assert task.schedule_value.endswith("+00:00")


def test_create_task_refuses_without_a_gateway(store):
    scheduler = NicoTaskScheduler(store, FakeSystem(), config=None)
    with pytest.raises(NicoSchedulerError, match="permission gateway"):
        scheduler.create_task("report", "interval", "60", tools="think")


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def test_tick_runs_a_due_task_and_reschedules(store, gateway):
    system = FakeSystem("report ready")
    scheduler = NicoTaskScheduler(store, system, config=_config(), gateway=gateway)
    _insert(store, tools="think")

    outcomes = scheduler.tick()

    assert len(outcomes) == 1
    assert outcomes[0].executed is True
    assert outcomes[0].success is True
    assert system.calls[0][0] == "report"
    assert system.calls[0][1]["tools"] == ["think"]
    row = store.get_task("t1")
    assert row["status"] == "active"
    assert row["last_run"] is not None
    assert row["next_run"] is not None
    logs = store.get_run_logs("t1")
    assert logs[0]["success"] == 1
    assert "report ready" in logs[0]["result"]


def test_tick_records_a_failed_run(store, gateway):
    system = FakeSystem(error=RuntimeError("ollama is down"))
    scheduler = NicoTaskScheduler(store, system, config=_config(), gateway=gateway)
    _insert(store, tools="think")

    outcomes = scheduler.tick()

    assert outcomes[0].executed is True
    assert outcomes[0].success is False
    assert "ollama is down" in outcomes[0].detail
    logs = store.get_run_logs("t1")
    assert logs[0]["success"] == 0
    assert "ollama is down" in logs[0]["error"]
    assert store.get_task("t1")["status"] == "active"


def test_structured_results_are_logged_as_json(store, gateway):
    system = FakeSystem({"answer": "ready", "tokens": 3})
    scheduler = NicoTaskScheduler(store, system, config=_config(), gateway=gateway)
    _insert(store, tools="think")

    outcomes = scheduler.tick()

    assert outcomes[0].success is True
    result = store.get_run_logs("t1")[0]["result"]
    assert json.loads(result) == {"answer": "ready", "tokens": 3}


def test_tick_without_a_system_marks_a_dry_run(store, gateway):
    scheduler = NicoTaskScheduler(store, None, config=_config(), gateway=gateway)
    _insert(store, tools="think")

    outcomes = scheduler.tick()

    assert outcomes[0].success is True
    assert store.get_run_logs("t1")[0]["result"].startswith("[dry-run]")


def test_blocked_task_is_paused_and_never_reaches_the_system(store, gateway):
    system = FakeSystem()
    scheduler = NicoTaskScheduler(store, system, config=_config(), gateway=gateway)
    _insert(store, tools="home_assistant_control")

    outcomes = scheduler.tick()

    assert system.calls == []
    assert outcomes[0].executed is False
    assert outcomes[0].status == "paused"
    assert "above the current autonomy tier" in outcomes[0].detail
    row = store.get_task("t1")
    assert row["status"] == "paused"
    assert "home_assistant_control" in json.dumps(row["metadata"]["autonomy_blocked"])
    logs = store.get_run_logs("t1")
    assert logs[0]["success"] == 0
    assert "above the current autonomy tier" in logs[0]["error"]

    # A paused task is not due again: the user must decide, not the clock.
    assert scheduler.tick() == []
    assert len(store.get_run_logs("t1")) == 1


def test_blocked_task_without_a_gateway_is_paused(store):
    scheduler = NicoTaskScheduler(store, FakeSystem(), config=None)
    _insert(store, tools="think")

    outcomes = scheduler.tick()

    assert outcomes[0].executed is False
    assert "permission gateway" in outcomes[0].detail
    assert store.get_task("t1")["status"] == "paused"


def test_dry_run_tick_does_not_execute_or_log(store, gateway):
    system = FakeSystem()
    scheduler = NicoTaskScheduler(store, system, config=_config(), gateway=gateway)
    _insert(store, tools="think")

    outcomes = scheduler.tick(dry_run=True)

    assert system.calls == []
    assert outcomes[0].status == "dry-run"
    assert outcomes[0].executed is False
    assert store.get_run_logs("t1") == []
    assert store.get_task("t1")["last_run"] is None


def test_resumed_task_runs_once_the_tier_allows_it(store, tmp_path):
    low = _gateway(tmp_path, RiskLevel.LOW)
    high = _gateway(tmp_path, RiskLevel.HIGH)
    try:
        system = FakeSystem("unlocked")
        blocking = NicoTaskScheduler(store, system, config=_config(), gateway=low)
        _insert(store, tools="shell_exec")
        assert blocking.tick()[0].status == "paused"

        relaxed = NicoTaskScheduler(store, system, config=_config(), gateway=high)
        relaxed.resume_task("t1")
        row = store.get_task("t1")
        row["next_run"] = datetime.now(timezone.utc).isoformat()
        store.update_task(row)

        outcomes = relaxed.tick()
        assert outcomes[0].success is True
        assert system.calls[0][0] == "report"
        assert "autonomy_blocked" not in store.get_task("t1")["metadata"]
    finally:
        low.close()
        high.close()


# ---------------------------------------------------------------------------
# Quiet hours
# ---------------------------------------------------------------------------


def test_parse_hhmm_accepts_single_digit_hours():
    assert parse_hhmm("7:00") == 420
    assert parse_hhmm("22:30") == 22 * 60 + 30


@pytest.mark.parametrize("value", ["", "7pm", "24:00", "22:60", "22-00"])
def test_parse_hhmm_refuses_bad_values(value):
    with pytest.raises(NicoAutonomyError, match="24-hour time"):
        parse_hhmm(value)


def test_quiet_hours_wrap_past_midnight():
    window = QuietHours(True, 22 * 60, 7 * 60, "UTC")
    assert window.is_quiet(datetime(2026, 1, 1, 23, 30, tzinfo=timezone.utc))
    assert window.is_quiet(datetime(2026, 1, 2, 2, 0, tzinfo=timezone.utc))
    assert not window.is_quiet(datetime(2026, 1, 1, 21, 59, tzinfo=timezone.utc))
    assert not window.is_quiet(datetime(2026, 1, 2, 7, 0, tzinfo=timezone.utc))


def test_quiet_hours_daytime_window():
    window = QuietHours(True, 9 * 60, 17 * 60, "UTC")
    assert window.is_quiet(datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc))
    assert not window.is_quiet(datetime(2026, 1, 1, 18, 0, tzinfo=timezone.utc))


def test_quiet_hours_disabled_or_empty_window():
    assert not QuietHours(False, 22 * 60, 7 * 60).is_quiet(
        datetime(2026, 1, 1, 23, 0, tzinfo=timezone.utc)
    )
    assert not QuietHours(True, 0, 0).is_quiet(
        datetime(2026, 1, 1, 23, 0, tzinfo=timezone.utc)
    )


def test_quiet_hours_uses_the_configured_timezone():
    window = QuietHours(True, 22 * 60, 7 * 60, "Asia/Kolkata")
    # 17:00 UTC is 22:30 in Kolkata.
    assert window.is_quiet(datetime(2026, 1, 1, 17, 0, tzinfo=timezone.utc))
    assert not window.is_quiet(datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc))


def test_next_end_moves_to_the_following_day():
    window = QuietHours(True, 22 * 60, 7 * 60, "UTC")
    end = window.next_end(datetime(2026, 1, 1, 23, 30, tzinfo=timezone.utc))
    assert end == datetime(2026, 1, 2, 7, 0, tzinfo=timezone.utc)


def test_invalid_quiet_hours_settings_are_refused():
    with pytest.raises(NicoAutonomyError, match="nico.quiet_hours_start"):
        quiet_hours(_config(quiet_hours_start="25:00"))
    with pytest.raises(NicoAutonomyError, match="Unknown timezone"):
        quiet_hours(_config(timezone="Mars/Olympus"))


def test_notification_decision_outside_quiet_hours():
    decision = notification_decision(
        _config(), datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    )
    assert decision.deliver is True
    assert decision.deliver_after is None


def test_notification_decision_holds_during_quiet_hours():
    decision = notification_decision(
        _config(quiet_hours_enabled=True),
        datetime(2026, 1, 1, 23, 0, tzinfo=timezone.utc),
    )
    assert decision.deliver is False
    assert decision.quiet is True
    assert decision.deliver_after == datetime(2026, 1, 2, 7, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Notification delivery
# ---------------------------------------------------------------------------


FIXED_NIGHT = datetime(2026, 1, 1, 23, 0, tzinfo=timezone.utc)


def test_notification_is_held_overnight_then_delivered(store, gateway):
    delivered: list[tuple[str, str]] = []
    scheduler = NicoTaskScheduler(
        store,
        FakeSystem("nightly report"),
        config=_config(quiet_hours_enabled=True),
        gateway=gateway,
        notifier=lambda title, body: delivered.append((title, body)),
        clock=lambda: FIXED_NIGHT,
    )
    _insert(store, tools="think", next_run="2026-01-01T22:00:00+00:00")

    outcomes = scheduler.tick()
    assert outcomes[0].success is True
    assert delivered == []

    held = store.list_deferred_notifications()
    assert len(held) == 1
    assert held[0]["deliver_after"].startswith("2026-01-02T07:00")
    assert "nightly report" in held[0]["body"]

    assert scheduler.deliver_due() == []  # still inside quiet hours
    released = scheduler.deliver_due(
        now=datetime(2026, 1, 2, 7, 1, tzinfo=timezone.utc)
    )
    assert len(released) == 1
    assert delivered[0][0].startswith("Scheduled task")
    assert delivered[0][1] == "nightly report"
    assert store.list_deferred_notifications() == []
    assert (
        scheduler.deliver_due(now=datetime(2026, 1, 2, 8, 0, tzinfo=timezone.utc)) == []
    )


def test_notification_is_immediate_outside_quiet_hours(store, gateway):
    delivered: list[tuple[str, str]] = []
    scheduler = NicoTaskScheduler(
        store,
        FakeSystem("daytime report"),
        config=_config(),
        gateway=gateway,
        notifier=lambda title, body: delivered.append((title, body)),
        clock=lambda: datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
    )
    _insert(store, tools="think", next_run="2026-01-01T11:00:00+00:00")

    scheduler.tick()

    assert delivered == [("Scheduled task: report", "daytime report")]
    assert store.list_deferred_notifications() == []
    history = store.list_deferred_notifications(include_delivered=True)
    assert len(history) == 1
    # The notifier accepted the message. That is not a provider delivery
    # receipt, so the row is `sent` and `delivered_at` stays unset.
    assert history[0]["status"] == "sent"
    assert history[0]["sent_at"] is not None
    assert history[0]["delivered_at"] is None


def test_notifications_can_be_opted_out_per_task(store, gateway):
    scheduler = NicoTaskScheduler(
        store,
        FakeSystem(),
        config=_config(),
        gateway=gateway,
        notifier=lambda title, body: None,
    )
    _insert(store, tools="think", metadata={"notify": False})

    scheduler.tick()

    assert store.list_deferred_notifications(include_delivered=True) == []


def test_blocked_tasks_produce_a_notification(store, gateway):
    scheduler = NicoTaskScheduler(
        store,
        FakeSystem(),
        config=_config(),
        gateway=gateway,
        notifier=lambda title, body: None,
    )
    _insert(store, tools="home_assistant_lock")

    scheduler.tick()

    history = store.list_deferred_notifications(include_delivered=True)
    assert len(history) == 1
    assert "above the current autonomy tier" in history[0]["body"]


def test_failed_delivery_stays_held_for_retry(store, gateway):
    attempts: list[str] = []

    def broken(title: str, body: str) -> None:
        attempts.append(title)
        raise RuntimeError("no notification channel")

    scheduler = NicoTaskScheduler(
        store,
        FakeSystem(),
        config=_config(),
        gateway=gateway,
        notifier=broken,
        clock=lambda: datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
    )
    _insert(store, tools="think", next_run="2026-01-01T11:00:00+00:00")

    scheduler.tick()

    assert len(attempts) == 1
    held = store.list_deferred_notifications()
    assert len(held) == 1
    assert held[0]["delivered_at"] is None


def test_flush_delivers_held_notifications_now(store, gateway):
    delivered: list[str] = []
    scheduler = NicoTaskScheduler(
        store,
        FakeSystem(),
        config=_config(),
        gateway=gateway,
        notifier=lambda title, body: delivered.append(title),
    )
    store.add_notification(
        task_id="t1",
        title="Held report",
        body="body",
        deliver_after="2999-01-01T00:00:00+00:00",
    )

    assert len(scheduler.flush()) == 1
    assert delivered == ["Held report"]
    assert scheduler.flush() == []


# ---------------------------------------------------------------------------
# Restart recovery and reporting
# ---------------------------------------------------------------------------


def test_recover_returns_interrupted_tasks_to_the_queue(store, gateway):
    scheduler = NicoTaskScheduler(
        store, FakeSystem(), config=_config(), gateway=gateway
    )
    _insert(store, status="running", next_run=None)

    recovered = scheduler.recover(now=datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc))

    assert recovered == ["t1"]
    row = store.get_task("t1")
    assert row["status"] == "active"
    assert row["next_run"].startswith("2026-01-01T09:00")
    assert row["metadata"]["recovered_at"].startswith("2026-01-01T09:00")
    assert scheduler.recover() == []


def test_tick_recovers_a_crashed_run_before_polling(store, gateway):
    system = FakeSystem("recovered")
    scheduler = NicoTaskScheduler(store, system, config=_config(), gateway=gateway)
    _insert(store, tools="think", status="running", next_run=None)

    outcomes = scheduler.tick()

    assert system.calls[0][0] == "report"
    assert outcomes[0].task_id == "t1"
    assert outcomes[0].success is True
    assert store.get_task("t1")["status"] in {"active", "completed"}


def test_recover_leaves_healthy_tasks_alone(store, gateway):
    scheduler = NicoTaskScheduler(
        store, FakeSystem(), config=_config(), gateway=gateway
    )
    healthy_next_run = "2026-02-01T00:00:00+00:00"
    _insert(store, status="active", next_run=healthy_next_run)

    assert scheduler.recover() == []
    row = store.get_task("t1")
    assert row["status"] == "active"
    assert row["next_run"] == healthy_next_run


def test_status_reports_tier_quiet_hours_and_blocked_work(store, gateway):
    scheduler = NicoTaskScheduler(
        store,
        FakeSystem(),
        config=_config(quiet_hours_enabled=True),
        gateway=gateway,
    )
    _insert(store, tools="home_assistant_lock")
    scheduler.tick()

    report = scheduler.status()

    assert report["gateway_installed"] is True
    assert report["tier"] == "assist"
    assert report["auto_approve_max_risk"] == "low"
    assert report["quiet_hours"]["enabled"] is True
    assert report["tasks"] == {"paused": 1}
    assert report["blocked_tasks"][0]["task_id"] == "t1"
    assert "above the current autonomy tier" in report["blocked_tasks"][0]["reason"]


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def _write_config(home, *, start="22:00", end="07:00", zone="UTC") -> None:
    (home / "config.toml").write_text(
        "[engine]\n"
        'default = "ollama"\n\n'
        "[nico]\n"
        "enabled = true\n"
        'auto_approve_max_risk = "low"\n'
        "quiet_hours_enabled = true\n"
        f'quiet_hours_start = "{start}"\n'
        f'quiet_hours_end = "{end}"\n'
        f'timezone = "{zone}"\n',
        encoding="utf-8",
    )
    load_config.cache_clear()


def test_config_parses_autonomy_settings(isolated_openjarvis_home):
    _write_config(isolated_openjarvis_home, start="23:15", end="06:45")

    config = load_config()

    assert config.nico.quiet_hours_enabled is True
    assert config.nico.timezone == "UTC"
    window = quiet_hours(config)
    assert window.start_minutes == 23 * 60 + 15
    assert window.end_minutes == 6 * 60 + 45


def test_config_refuses_invalid_quiet_hours(isolated_openjarvis_home):
    _write_config(isolated_openjarvis_home, start="25:00")

    with pytest.raises(NicoConfigurationError, match="nico.quiet_hours_start"):
        load_config()


def test_config_refuses_unknown_timezone(isolated_openjarvis_home):
    _write_config(isolated_openjarvis_home, zone="Mars/Olympus")

    with pytest.raises(NicoConfigurationError, match="Unknown timezone"):
        load_config()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _cli_config(home) -> object:
    (home / "config.toml").write_text(
        "[engine]\n"
        'default = "ollama"\n\n'
        "[scheduler]\n"
        f'db_path = "{(home / "sched.db").as_posix()}"\n\n'
        "[nico]\n"
        "enabled = true\n"
        'auto_approve_max_risk = "low"\n'
        "quiet_hours_enabled = false\n"
        'quiet_hours_start = "22:00"\n'
        'quiet_hours_end = "07:00"\n'
        'timezone = "UTC"\n',
        encoding="utf-8",
    )
    load_config.cache_clear()
    return load_config()


def test_cli_add_schedules_an_allowed_task(isolated_openjarvis_home):
    _cli_config(isolated_openjarvis_home)

    result = CliRunner().invoke(
        autonomy,
        [
            "add",
            "morning report",
            "--type",
            "interval",
            "--value",
            "600",
            "--tools",
            "think",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Scheduled" in result.output
    store = SchedulerStore(str(isolated_openjarvis_home / "sched.db"))
    try:
        tasks = store.list_tasks()
        assert len(tasks) == 1
        assert tasks[0]["tools"] == "think"
    finally:
        store.close()


def test_cli_add_refuses_tools_above_the_tier(isolated_openjarvis_home):
    _cli_config(isolated_openjarvis_home)

    result = CliRunner().invoke(
        autonomy,
        [
            "add",
            "open the door",
            "--type",
            "interval",
            "--value",
            "600",
            "--tools",
            "home_assistant_lock",
        ],
    )

    assert result.exit_code == 1, result.output
    assert "above the current autonomy tier" in result.output
    store = SchedulerStore(str(isolated_openjarvis_home / "sched.db"))
    try:
        assert store.list_tasks() == []
    finally:
        store.close()


def test_cli_status_reports_the_tier(isolated_openjarvis_home):
    _cli_config(isolated_openjarvis_home)

    result = CliRunner().invoke(autonomy, ["status", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["tier"] == "assist"
    assert payload["gateway_installed"] is True
    assert payload["quiet_hours"]["enabled"] is False


def test_cli_tick_dry_run_lists_due_tasks(isolated_openjarvis_home):
    config = _cli_config(isolated_openjarvis_home)
    scheduler = nico_scheduler(config)
    scheduler.create_task(
        "morning report", "once", "2020-01-01T00:00:00", tools="think"
    )
    scheduler.store.close()

    result = CliRunner().invoke(autonomy, ["tick", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "dry-run" in result.output
    assert "morning report" not in result.output  # only ids and status are echoed


def test_cli_tick_fails_when_a_task_is_outside_the_tier(isolated_openjarvis_home):
    _cli_config(isolated_openjarvis_home)
    store = SchedulerStore(str(isolated_openjarvis_home / "sched.db"))
    _insert(store, tools="home_assistant_lock")
    store.close()

    result = CliRunner().invoke(autonomy, ["tick", "--dry-run"])

    assert result.exit_code == 1, result.output
    assert "above the current autonomy tier" in result.output


def test_cli_inbox_lists_held_notifications_and_flush_delivers(
    isolated_openjarvis_home,
):
    _cli_config(isolated_openjarvis_home)
    store = SchedulerStore(str(isolated_openjarvis_home / "sched.db"))
    store.add_notification(
        task_id="t1",
        title="Held report",
        body="body",
        deliver_after="2999-01-01T00:00:00+00:00",
    )
    store.close()

    inbox = CliRunner().invoke(autonomy, ["inbox"])
    assert inbox.exit_code == 0, inbox.output
    assert "Held report" in inbox.output
    assert "held" in inbox.output

    # No WhatsApp account is configured here, so the flush must report the
    # delivery failure instead of the old "delivered" it merely logged.
    flush = CliRunner().invoke(autonomy, ["flush"])
    assert flush.exit_code == 1, flush.output
    assert "could not be delivered" in flush.output

    history = CliRunner().invoke(autonomy, ["inbox", "--all", "--json"])
    rows = json.loads(history.output)
    assert len(rows) == 1
    assert rows[0]["status"] == "pending"
    assert rows[0]["attempts"] == 0
    assert rows[0]["delivered_at"] is None
    assert rows[0]["last_error"]
