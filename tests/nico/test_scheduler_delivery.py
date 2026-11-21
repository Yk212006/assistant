"""Scheduler notification delivery: state, retries, dedupe and runtime."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from openjarvis.channels._stubs import ChannelStatus
from openjarvis.core.config import JarvisConfig
from openjarvis.nico import briefing
from openjarvis.nico.health import FAIL, OK, SKIPPED, WARN, run_health_checks
from openjarvis.nico.notifier import (
    DELIVERED,
    FAILED,
    SENT,
    UNAVAILABLE,
    DeliveryOutcome,
)
from openjarvis.nico.runtime import (
    runtime_status,
    start_nico_runtime,
    stop_nico_runtime,
)
from openjarvis.nico.scheduler import DEFERRED_RETRY_SECONDS, NicoTaskScheduler
from openjarvis.scheduler.store import SchedulerStore

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
PAST = "2026-01-01T11:00:00+00:00"


class _System:
    """Inference stand-in: the scheduler only needs ``ask``."""

    def ask(self, prompt, **kwargs):
        return "body"


class _Recorder:
    """Notifier double that returns canned outcomes and records calls."""

    channel = "whatsapp"

    def __init__(self, outcomes=(), default=None):
        self.outcomes = list(outcomes)
        self.default = default or DeliveryOutcome(SENT)
        self.calls: list[tuple[str, str]] = []

    def __call__(self, title, body):
        self.calls.append((title, body))
        if self.outcomes:
            return self.outcomes.pop(0)
        return self.default


def _config(**overrides) -> JarvisConfig:
    config = JarvisConfig()
    config.engine.default = "ollama"
    config.nico.quiet_hours_enabled = False
    config.nico.quiet_hours_start = "22:00"
    config.nico.quiet_hours_end = "07:00"
    for key, value in overrides.items():
        setattr(config.nico, key, value)
    return config


def _insert(
    store: SchedulerStore,
    task_id: str = "t1",
    *,
    next_run: str = PAST,
    metadata=None,
    tools: str = "think",
) -> None:
    store.save_task(
        {
            "id": task_id,
            "prompt": "report",
            "schedule_type": "interval",
            "schedule_value": "3600",
            "context_mode": "isolated",
            "status": "active",
            "next_run": next_run,
            "last_run": None,
            "agent": "simple",
            "tools": tools,
            "metadata": metadata or {},
        }
    )


def _scheduler(store, notifier, *, config=None, gateway=None, clock=None, **kwargs):
    return NicoTaskScheduler(
        store,
        _System(),
        config=config or _config(),
        gateway=gateway,
        notifier=notifier,
        clock=clock or (lambda: NOW),
        **kwargs,
    )


@pytest.fixture
def store(tmp_path):
    instance = SchedulerStore(str(tmp_path / "scheduler.db"))
    yield instance
    instance.close()


@pytest.fixture(autouse=True)
def _clean_runtime():
    stop_nico_runtime()
    yield
    stop_nico_runtime()


# ---------------------------------------------------------------------------
# Persistent delivery state
# ---------------------------------------------------------------------------


def test_delivery_state_is_persisted(store, gateway):
    recorder = _Recorder([DeliveryOutcome(SENT, message_id="m1")])
    scheduler = _scheduler(store, recorder, gateway=gateway)
    _insert(store)

    scheduler.tick()

    row = store.get_notification(1)
    assert row is not None
    assert row["status"] == "sent"
    assert row["attempts"] == 1
    assert row["last_attempt_at"] is not None
    assert row["sent_at"] is not None
    # Accepted by the bridge is not a provider delivery receipt.
    assert row["delivered_at"] is None
    assert row["provider_message_id"] == "m1"
    assert row["channel"] == "whatsapp"
    assert row["last_error"] == ""


def test_provider_receipt_marks_the_notification_delivered(store, gateway):
    recorder = _Recorder([DeliveryOutcome(DELIVERED, message_id="wamid.9")])
    scheduler = _scheduler(store, recorder, gateway=gateway)
    _insert(store)

    scheduler.tick()

    row = store.get_notification(1)
    assert row["status"] == "delivered"
    assert row["delivered_at"] is not None


def test_a_permanent_failure_is_kept_and_not_retried(store, gateway):
    recorder = _Recorder([DeliveryOutcome(FAILED, "contact not allow-listed")])
    scheduler = _scheduler(store, recorder, gateway=gateway)
    _insert(store)

    scheduler.tick()
    scheduler.deliver_due(now=NOW + timedelta(hours=1))

    row = store.get_notification(1)
    assert row["status"] == "failed"
    assert row["attempts"] == 1
    assert "allow-listed" in row["last_error"]
    assert len(recorder.calls) == 1
    history = store.list_deferred_notifications(include_delivered=True)
    assert [r["id"] for r in history] == [1]


# ---------------------------------------------------------------------------
# Migration of an existing scheduler database
# ---------------------------------------------------------------------------


def _legacy_database(path) -> None:
    import sqlite3

    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE deferred_notifications ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, "
        "created_at TEXT NOT NULL, deliver_after TEXT NOT NULL, "
        "title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '', delivered_at TEXT)"
    )
    conn.execute(
        "INSERT INTO deferred_notifications "
        "(task_id, created_at, deliver_after, title, body) "
        "VALUES ('t1', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00',"
        " 'Legacy report', 'body')"
    )
    conn.commit()
    conn.close()


def test_a_legacy_notification_table_is_migrated_without_data_loss(tmp_path):
    db = str(tmp_path / "legacy.db")
    _legacy_database(db)

    store = SchedulerStore(db)
    try:
        row = store.get_notification(1)
        assert row is not None
        assert row["title"] == "Legacy report"
        assert row["status"] == "pending"
        assert row["attempts"] == 0
        assert row["delivered_at"] is None
        assert [r["id"] for r in store.list_deferred_notifications()] == [1]
    finally:
        store.close()

    # Reopening must be idempotent, not a second migration attempt.
    reopened = SchedulerStore(db)
    try:
        assert reopened.get_notification(1)["title"] == "Legacy report"
    finally:
        reopened.close()


def test_duplicate_dedupe_keys_do_not_block_the_migration(tmp_path):
    import sqlite3

    db = str(tmp_path / "dirty.db")
    SchedulerStore(db).close()
    conn = sqlite3.connect(db)
    conn.execute("DROP INDEX IF EXISTS deferred_notifications_dedupe")
    for _ in range(2):
        conn.execute(
            "INSERT INTO deferred_notifications "
            "(task_id, created_at, deliver_after, title, body, dedupe_key) "
            "VALUES ('t1', 'x', 'x', 'T', 'b', 't1:slot')"
        )
    conn.commit()
    conn.close()

    store = SchedulerStore(db)
    try:
        keys = [
            row["dedupe_key"]
            for row in store._conn.execute(
                "SELECT dedupe_key FROM deferred_notifications ORDER BY id"
            )
        ]
        # Both rows survive; only the later duplicate loses its key.
        assert keys == ["t1:slot", None]
        assert len(store.list_deferred_notifications(include_delivered=True)) == 2
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Deduplication
# ---------------------------------------------------------------------------


def test_the_same_occurrence_is_not_notified_twice(store, gateway):
    recorder = _Recorder()
    scheduler = _scheduler(store, recorder, gateway=gateway)
    _insert(store)
    task = scheduler.list_tasks()[0]

    scheduler._announce(task, success=True, result="body", error="")
    scheduler._announce(task, success=True, result="body", error="")

    assert len(recorder.calls) == 1
    assert len(store.list_deferred_notifications(include_delivered=True)) == 1


def test_deduplication_survives_a_process_restart(tmp_path, gateway):
    db = str(tmp_path / "scheduler.db")
    first = SchedulerStore(db)
    try:
        _insert(first)
        recorder = _Recorder()
        scheduler = _scheduler(first, recorder, gateway=gateway)
        task = scheduler.list_tasks()[0]
        scheduler._announce(task, success=True, result="body", error="")
        assert len(recorder.calls) == 1
    finally:
        first.close()

    reopened = SchedulerStore(db)
    try:
        second_recorder = _Recorder()
        restarted = _scheduler(reopened, second_recorder, gateway=gateway)
        same_task = restarted.list_tasks()[0]
        restarted._announce(same_task, success=True, result="body", error="")

        assert second_recorder.calls == []
        assert len(reopened.list_deferred_notifications(include_delivered=True)) == 1
    finally:
        reopened.close()


def test_overlapping_cycles_deliver_once(tmp_path, gateway):
    db = str(tmp_path / "scheduler.db")
    store_a = SchedulerStore(db)
    store_b = SchedulerStore(db)
    recorder_a = _Recorder()
    recorder_b = _Recorder()
    try:
        store_a.add_notification(
            task_id="t1",
            title="Held",
            body="body",
            deliver_after="2026-01-01T00:00:00+00:00",
        )
        first = _scheduler(store_a, recorder_a, gateway=gateway)
        second = _scheduler(store_b, recorder_b, gateway=gateway)

        assert len(first.deliver_due(now=NOW)) == 1
        assert second.deliver_due(now=NOW) == []

        assert len(recorder_a.calls) == 1
        assert recorder_b.calls == []
        assert store_a.get_notification(1)["attempts"] == 1
    finally:
        store_a.close()
        store_b.close()


# ---------------------------------------------------------------------------
# Retries and recovery
# ---------------------------------------------------------------------------


def test_transient_failure_retries_with_bounded_backoff(store, gateway):
    recorder = _Recorder(
        [
            DeliveryOutcome(UNAVAILABLE, "offline", retryable=True),
            DeliveryOutcome(UNAVAILABLE, "still offline", retryable=True),
        ]
    )
    scheduler = _scheduler(store, recorder, gateway=gateway, retry_base_seconds=60)
    _insert(store)

    scheduler.tick()

    row = store.get_notification(1)
    assert row["status"] == "retrying"
    assert row["attempts"] == 1
    assert row["last_error"] == "offline"
    expected = datetime.fromisoformat(row["next_attempt_at"])
    assert expected == NOW + timedelta(seconds=60)

    # Not due yet: the backoff is respected and nothing is sent early.
    assert scheduler.deliver_due(now=NOW + timedelta(seconds=30)) == []
    assert store.get_notification(1)["attempts"] == 1

    # Due again: a second attempt, with a doubled delay.
    assert scheduler.deliver_due(now=NOW + timedelta(seconds=61)) == []
    row = store.get_notification(1)
    assert row["attempts"] == 2
    assert datetime.fromisoformat(row["next_attempt_at"]) == NOW + timedelta(
        seconds=61 + 120
    )


def test_retries_stop_at_the_configured_maximum(store, gateway):
    recorder = _Recorder(
        default=DeliveryOutcome(UNAVAILABLE, "offline", retryable=True)
    )
    scheduler = _scheduler(
        store,
        recorder,
        gateway=gateway,
        retry_base_seconds=1,
        max_delivery_attempts=2,
    )
    _insert(store)

    scheduler.tick()
    assert store.get_notification(1)["status"] == "retrying"
    scheduler.deliver_due(now=NOW + timedelta(seconds=5))

    row = store.get_notification(1)
    assert row["status"] == "failed"
    assert row["attempts"] == 2


def test_a_recoverable_failure_never_loses_the_notification(store, gateway):
    recorder = _Recorder(
        [
            DeliveryOutcome(UNAVAILABLE, "bridge offline", retryable=True),
            DeliveryOutcome(SENT),
        ]
    )
    scheduler = _scheduler(store, recorder, gateway=gateway, retry_base_seconds=1)
    _insert(store)

    scheduler.tick()
    assert store.get_notification(1)["status"] == "retrying"

    assert len(scheduler.deliver_due(now=NOW + timedelta(seconds=2))) == 1
    row = store.get_notification(1)
    assert row["status"] == "sent"
    assert row["attempts"] == 2
    assert len(recorder.calls) == 2


class _ClientIdRecorder:
    """Notifier double that records the idempotency key of every attempt."""

    channel = "whatsapp"
    supports_client_id = True

    def __init__(self, outcomes=()):
        self.outcomes = list(outcomes)
        self.client_ids: list[str] = []

    def __call__(self, title, body, *, client_id=""):
        self.client_ids.append(client_id)
        return self.outcomes.pop(0)


def test_a_retryable_nack_is_retried_with_the_persisted_client_id(store, gateway):
    """A failed attempt must not make the key unusable for the retry."""
    recorder = _ClientIdRecorder(
        [
            DeliveryOutcome(UNAVAILABLE, "not-connected", retryable=True),
            DeliveryOutcome(SENT, message_id="wamid.2"),
        ]
    )
    scheduler = _scheduler(store, recorder, gateway=gateway, retry_base_seconds=1)
    _insert(store)

    scheduler.tick()
    row = store.get_notification(1)
    assert row["status"] == "retrying"
    key = row["client_id"]
    assert key

    assert len(scheduler.deliver_due(now=NOW + timedelta(seconds=2))) == 1
    row = store.get_notification(1)
    assert row["status"] == "sent"
    assert row["attempts"] == 2
    # The same key on both attempts: the bridge can dedupe the success and
    # treat the failure as an attempt, not as a permanent answer.
    assert recorder.client_ids == [key, key]


def test_an_unconfigured_channel_defers_without_consuming_attempts(store, gateway):
    class _Unconfigured:
        channel = "whatsapp"
        configured = False

        def __call__(self, title, body):  # pragma: no cover - must not be used
            raise AssertionError("an unconfigured channel must not be called")

    scheduler = _scheduler(store, _Unconfigured(), gateway=gateway)
    _insert(store)

    scheduler.tick()

    row = store.get_notification(1)
    assert row["status"] == "pending"
    assert row["attempts"] == 0
    assert row["last_error"] == "delivery channel is not configured"
    assert datetime.fromisoformat(row["next_attempt_at"]) == NOW + timedelta(
        seconds=DEFERRED_RETRY_SECONDS
    )

    # Configuring the channel later still delivers the same notification.
    recorder = _Recorder()
    scheduler._notifier = recorder
    later = NOW + timedelta(seconds=DEFERRED_RETRY_SECONDS + 1)

    assert len(scheduler.deliver_due(now=later)) == 1
    assert len(recorder.calls) == 1
    assert store.get_notification(1)["status"] == "sent"


def test_an_interrupted_send_is_returned_to_the_queue(store, gateway):
    scheduler = _scheduler(store, _Recorder(), gateway=gateway, clock=lambda: NOW)
    notification_id = store.add_notification(
        task_id="t1",
        title="Held",
        body="body",
        deliver_after="2026-01-01T00:00:00+00:00",
    )
    stale = (NOW - timedelta(hours=1)).isoformat()
    assert store.claim_notification(notification_id, stale) is True
    assert store.get_notification(notification_id)["status"] == "sending"

    scheduler.recover()

    row = store.get_notification(notification_id)
    assert row["status"] == "retrying"
    assert row["next_attempt_at"] is not None


# ---------------------------------------------------------------------------
# Quiet hours and schedule shape
# ---------------------------------------------------------------------------


def test_quiet_hours_hold_the_notification_until_the_window_ends(store, gateway):
    recorder = _Recorder()
    night = datetime(2026, 1, 1, 23, 0, tzinfo=timezone.utc)
    scheduler = _scheduler(
        store,
        recorder,
        config=_config(quiet_hours_enabled=True),
        gateway=gateway,
        clock=lambda: night,
    )
    _insert(store)

    scheduler.tick()

    assert recorder.calls == []
    held = store.list_deferred_notifications()
    assert len(held) == 1
    assert held[0]["status"] == "pending"
    assert held[0]["deliver_after"].startswith("2026-01-02T07:00")

    morning = datetime(2026, 1, 2, 7, 1, tzinfo=timezone.utc)
    assert len(scheduler.deliver_due(now=morning)) == 1
    assert len(recorder.calls) == 1
    assert store.list_deferred_notifications() == []


def test_hourly_briefing_is_scheduled_in_the_configured_timezone(store, gateway):
    config = _config(timezone="Asia/Kolkata", briefing_enabled=True)
    scheduler = _scheduler(store, _Recorder(), config=config, gateway=gateway)

    task = briefing.schedule(config, scheduler=scheduler)

    assert task.schedule_value == briefing.HOURLY_CRON == "0 8-23 * * *"
    assert task.metadata["timezone"] == "Asia/Kolkata"
    scheduled = datetime.fromisoformat(task.next_run)
    local = scheduled.astimezone(ZoneInfo("Asia/Kolkata"))
    # Hourly on the local clock inside the 08:00–23:00 window...
    assert 8 <= local.hour <= 23
    assert local.minute == 0
    # ...which is a half hour past the UTC hour because only the timezone
    # evaluation of the cron expression can produce :30 in UTC.
    assert scheduled.astimezone(timezone.utc).minute == 30


# ---------------------------------------------------------------------------
# Lifecycle: scheduler threads and the process-wide runtime
# ---------------------------------------------------------------------------


def test_scheduler_starts_and_stops_cleanly(store, gateway):
    scheduler = _scheduler(store, _Recorder(), gateway=gateway, poll_interval=5)

    scheduler.start()
    assert scheduler._thread is not None
    assert scheduler._thread.is_alive()

    scheduler.stop()
    assert scheduler._thread is None
    scheduler.stop()  # idempotent


def test_runtime_starts_once_and_reports_status():
    config = _config()
    config.nico.enabled = True

    first = start_nico_runtime(config, system=_System(), notifier=_Recorder())
    second = start_nico_runtime(config, system=_System(), notifier=_Recorder())

    assert first is not None
    assert second is first
    status = runtime_status()
    assert status["scheduler_running"] is True
    assert status["active"] is True
    assert status["notifier"]["configured"] is True

    stop_nico_runtime()
    assert runtime_status()["active"] is False


def test_runtime_reports_a_startup_failure(monkeypatch):
    config = _config()
    config.nico.enabled = True

    def _fail(*args, **kwargs):
        raise RuntimeError("scheduler database is locked")

    monkeypatch.setattr("openjarvis.nico.scheduler.nico_scheduler", _fail)

    assert start_nico_runtime(config, system=_System()) is None
    status = runtime_status()
    assert status["active"] is False
    assert "locked" in status["error"]


def test_runtime_is_inactive_for_a_disabled_nico():
    assert start_nico_runtime(_config(), system=_System()) is None
    assert runtime_status()["active"] is False


def test_serve_starts_and_stops_the_nico_runtime(monkeypatch):
    from openjarvis.cli.serve import _start_nico_runtime, _stop_nico_runtime

    calls: dict = {}

    def _start(config, system=None, *, build_system=False):
        calls.update(config=config, system=system, build_system=build_system)
        return object()

    monkeypatch.setattr("openjarvis.nico.runtime.start_nico_runtime", _start)
    config = _config()
    config.nico.enabled = True

    assert _start_nico_runtime(config, "SYSTEM") is not None
    assert calls["system"] == "SYSTEM"
    # Without an engine built by the agent manager, serve lets the runtime
    # build one instead of running tasks against nothing.
    assert calls["build_system"] is True

    stopped: list[bool] = []
    monkeypatch.setattr(
        "openjarvis.nico.runtime.stop_nico_runtime", lambda: stopped.append(True)
    )
    _stop_nico_runtime()
    assert stopped == [True]


def test_serve_does_not_start_the_runtime_for_a_disabled_nico(monkeypatch):
    from openjarvis.cli.serve import _start_nico_runtime

    called: list[int] = []
    monkeypatch.setattr(
        "openjarvis.nico.runtime.start_nico_runtime", lambda *a, **k: called.append(1)
    )

    assert _start_nico_runtime(_config()) is None
    assert called == []


# ---------------------------------------------------------------------------
# Health and doctor see delivery state
# ---------------------------------------------------------------------------


def _notifications_check(config):
    return next(
        c
        for c in run_health_checks(config, probe_network=False).checks
        if c.name == "notifications"
    )


def test_health_skips_delivery_when_nico_is_not_active(tmp_path, monkeypatch):
    """A plain installation must not warn about a channel it never needs."""
    monkeypatch.setattr("openjarvis.nico.identity.is_nico_identity", lambda: False)
    config = _config(whatsapp_enabled=False)
    config.nico.enabled = False
    config.security.audit_log_path = str(tmp_path / "audit.db")

    check = _notifications_check(config)

    assert check.status == SKIPPED
    assert check.required is False
    assert "not active" in check.detail
    assert "unavailable" not in check.detail.lower()


def test_health_reports_delivery_unavailable(tmp_path):
    config = _config(whatsapp_enabled=False)
    config.nico.enabled = True
    config.security.audit_log_path = str(tmp_path / "audit.db")

    check = next(
        c
        for c in run_health_checks(config, probe_network=False).checks
        if c.name == "notifications"
    )

    assert check.status == WARN
    assert check.required is False
    assert "unavailable" in check.detail.lower()


def test_health_reports_a_missing_whatsapp_session(tmp_path):
    config = _config(whatsapp_enabled=True, whatsapp_allowlist="15551234567")
    config.nico.enabled = True
    config.security.audit_log_path = str(tmp_path / "audit.db")
    config.nico.whatsapp_accounts = [
        {
            "id": "nico",
            "auth_dir": str(tmp_path / "auth"),
            "role": "assistant",
        }
    ]

    check = _notifications_check(config)

    assert check.status == WARN
    assert "no authenticated WhatsApp session" in check.detail
    assert "scheduler running" not in check.detail


def test_health_reports_a_scheduler_startup_failure(tmp_path, monkeypatch):
    auth = tmp_path / "auth"
    auth.mkdir()
    (auth / "creds.json").write_text("{}", encoding="utf-8")
    config = _config(whatsapp_enabled=True, whatsapp_allowlist="15551234567")
    config.nico.enabled = True
    config.security.audit_log_path = str(tmp_path / "audit.db")
    config.nico.whatsapp_accounts = [
        {"id": "nico", "auth_dir": str(auth), "role": "assistant"}
    ]
    monkeypatch.setattr(
        "openjarvis.nico.runtime.runtime_status",
        lambda: {
            "active": False,
            "scheduler_running": False,
            "error": "scheduler database is locked",
        },
    )

    check = _notifications_check(config)

    assert check.status == FAIL
    assert check.required is True
    assert "failed to start" in check.detail
    assert "locked" in check.detail


def test_health_and_doctor_agree_about_delivery(tmp_path, monkeypatch):
    from openjarvis.cli import doctor_cmd

    monkeypatch.setattr("openjarvis.nico.identity.is_nico_identity", lambda: False)
    config = _config(whatsapp_enabled=False)
    config.nico.enabled = True
    config.security.audit_log_path = str(tmp_path / "audit.db")
    monkeypatch.setattr(
        "openjarvis.nico.runtime.runtime_status",
        lambda: {"active": False, "scheduler_running": False, "error": ""},
    )

    health = _notifications_check(config)
    doctor = doctor_cmd._check_nico_notifications(config)

    assert health.status == WARN
    assert doctor.status == "warn"
    # Same decision, same sentence: the two diagnostics cannot disagree.
    assert doctor.message == health.detail


def test_credentials_without_a_verified_connection_are_not_healthy(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("openjarvis.nico.notifier._bridge_installed", lambda: True)
    auth = tmp_path / "auth"
    auth.mkdir()
    (auth / "creds.json").write_text("{}", encoding="utf-8")
    config = _config(whatsapp_enabled=True, whatsapp_allowlist="15551234567")
    config.nico.enabled = True
    config.security.audit_log_path = str(tmp_path / "audit.db")
    config.nico.whatsapp_accounts = [
        {"id": "nico", "auth_dir": str(auth), "role": "assistant"}
    ]
    monkeypatch.setattr(
        "openjarvis.nico.runtime.runtime_status",
        lambda: {"active": True, "scheduler_running": True, "error": ""},
    )

    check = _notifications_check(config)

    # Stored credentials prove a login once happened, not a live session.
    assert check.status == WARN
    assert "unverified" in check.detail.lower()
    assert "session verified" not in check.detail
    assert "scheduler running" not in check.detail


def test_health_is_ok_when_the_bridge_reports_a_connected_session(
    tmp_path, monkeypatch
):
    from openjarvis.nico import notifier as notifier_module
    from openjarvis.nico.whatsapp import NicoWhatsApp

    monkeypatch.setattr("openjarvis.nico.notifier._bridge_installed", lambda: True)
    config = _config(whatsapp_enabled=True, whatsapp_allowlist="15551234567")
    config.nico.enabled = True
    config.security.audit_log_path = str(tmp_path / "audit.db")
    config.nico.whatsapp_accounts = [
        {"id": "nico", "auth_dir": str(tmp_path / "auth"), "role": "assistant"}
    ]

    class _ConnectedChannel:
        def status(self) -> ChannelStatus:
            return ChannelStatus.CONNECTED

        def status_detail(self) -> dict:
            return {
                "status": "connected",
                "logged_out": False,
                "error": False,
                "qr_pending": False,
            }

    channel = _ConnectedChannel()
    service = NicoWhatsApp(
        config.nico,
        config.channel.whatsapp_baileys,
        channel_factory=lambda account: channel,
    )
    service.channel_for("nico")
    monkeypatch.setattr(
        "openjarvis.nico.notifier.notifier_status",
        lambda cfg: notifier_module.WhatsAppNotifier(cfg, service=service).describe(),
    )
    monkeypatch.setattr(
        "openjarvis.nico.runtime.runtime_status",
        lambda: {
            "active": True,
            "scheduler_running": True,
            "error": "",
            "notifier": {},
        },
    )

    check = _notifications_check(config)

    assert check.status == OK
    assert "session verified" in check.detail
    assert "scheduler running" in check.detail


def test_health_says_when_the_scheduler_is_not_running_here(tmp_path, monkeypatch):
    from openjarvis.channels._stubs import ChannelStatus
    from openjarvis.nico import notifier as notifier_module
    from openjarvis.nico.notifier import DELIVERY_SCHEDULER_STOPPED, evaluate_delivery
    from openjarvis.nico.whatsapp import NicoWhatsApp

    monkeypatch.setattr("openjarvis.nico.notifier._bridge_installed", lambda: True)
    config = _config(whatsapp_enabled=True, whatsapp_allowlist="15551234567")
    config.nico.enabled = True
    config.security.audit_log_path = str(tmp_path / "audit.db")
    config.nico.whatsapp_accounts = [
        {"id": "nico", "auth_dir": str(tmp_path / "auth"), "role": "assistant"}
    ]

    class _ConnectedChannel:
        def status(self) -> ChannelStatus:
            return ChannelStatus.CONNECTED

        def status_detail(self) -> dict:
            return {
                "status": "connected",
                "logged_out": False,
                "error": False,
                "qr_pending": False,
            }

    channel = _ConnectedChannel()
    service = NicoWhatsApp(
        config.nico,
        config.channel.whatsapp_baileys,
        channel_factory=lambda account: channel,
    )
    service.channel_for("nico")
    monkeypatch.setattr(
        "openjarvis.nico.notifier.notifier_status",
        lambda cfg: notifier_module.WhatsAppNotifier(cfg, service=service).describe(),
    )
    monkeypatch.setattr(
        "openjarvis.nico.runtime.runtime_status",
        lambda: {
            "active": True,
            "scheduler_running": False,
            "error": "",
            "notifier": {},
        },
    )

    check = _notifications_check(config)
    view = evaluate_delivery(config)

    # The session is real but nothing delivers it: say exactly that rather than
    # claiming delivery works in a process that has no scheduler.
    assert check.status == WARN
    assert "not running in this process" in check.detail
    assert "scheduler running" not in check.detail
    assert view["state"] == DELIVERY_SCHEDULER_STOPPED
    assert "jarvis serve" in view["details"]


def test_health_and_doctor_report_a_personal_account_identically(tmp_path, monkeypatch):
    from openjarvis.cli import doctor_cmd

    monkeypatch.setattr("openjarvis.nico.identity.is_nico_identity", lambda: False)
    config = _config(whatsapp_enabled=True, whatsapp_allowlist="15551234567")
    config.nico.enabled = True
    config.security.audit_log_path = str(tmp_path / "audit.db")
    config.nico.whatsapp_accounts = [
        {"id": "mine", "auth_dir": str(tmp_path / "mine"), "role": "user"}
    ]
    monkeypatch.setattr(
        "openjarvis.nico.runtime.runtime_status",
        lambda: {"active": False, "scheduler_running": False, "error": ""},
    )

    health = _notifications_check(config)
    doctor = doctor_cmd._check_nico_notifications(config)

    assert health.status == WARN
    assert doctor.status == "warn"
    assert doctor.message == health.detail
    assert "role='assistant'" in health.detail
    assert "personal (role='user')" in health.detail


def test_health_and_doctor_agree_after_an_expired_login(tmp_path, monkeypatch):
    from openjarvis.channels.whatsapp_baileys import WhatsAppBaileysChannel
    from openjarvis.cli import doctor_cmd
    from openjarvis.nico import notifier as notifier_module
    from openjarvis.nico.whatsapp import NicoWhatsApp

    monkeypatch.setattr("openjarvis.nico.identity.is_nico_identity", lambda: False)
    monkeypatch.setattr("openjarvis.nico.notifier._bridge_installed", lambda: True)
    config = _config(whatsapp_enabled=True, whatsapp_allowlist="15551234567")
    config.nico.enabled = True
    config.security.audit_log_path = str(tmp_path / "audit.db")
    config.nico.whatsapp_accounts = [
        {"id": "nico", "auth_dir": str(tmp_path / "auth"), "role": "assistant"}
    ]
    channel = WhatsAppBaileysChannel(auth_dir=str(tmp_path / "auth"))
    service = NicoWhatsApp(
        config.nico,
        config.channel.whatsapp_baileys,
        channel_factory=lambda account: channel,
    )
    service.channel_for("nico")
    # The bridge's real logged-out sequence: disconnect, then the error event.
    channel._handle_bridge_event({"type": "status", "status": "disconnected"})
    channel._handle_bridge_event(
        {"type": "error", "message": "Logged out from WhatsApp"}
    )
    monkeypatch.setattr(
        "openjarvis.nico.notifier.notifier_status",
        lambda cfg: notifier_module.WhatsAppNotifier(cfg, service=service).describe(),
    )
    monkeypatch.setattr(
        "openjarvis.nico.runtime.runtime_status",
        lambda: {
            "active": False,
            "scheduler_running": False,
            "error": "",
            "notifier": {},
        },
    )

    health = _notifications_check(config)
    doctor = doctor_cmd._check_nico_notifications(config)

    assert health.status == WARN
    assert doctor.status == "warn"
    assert doctor.message == health.detail
    assert "invalid or expired" in health.detail
    # The bridge's raw reason is never echoed with its own wording.
    assert "logged out from whatsapp" not in health.detail.lower()


def test_doctor_skips_delivery_when_nico_is_not_active(monkeypatch):
    from openjarvis.cli import doctor_cmd

    monkeypatch.setattr("openjarvis.nico.identity.is_nico_identity", lambda: False)

    result = doctor_cmd._check_nico_notifications(_config())

    assert result.status == "info"
    assert "not active" in result.message


def test_doctor_reports_notification_delivery(monkeypatch):
    from openjarvis.cli import doctor_cmd

    config = _config()
    config.nico.enabled = True
    monkeypatch.setattr(
        "openjarvis.nico.notifier.notifier_status",
        lambda config: {"configured": False, "reason": "WhatsApp not configured"},
    )

    result = doctor_cmd._check_nico_notifications(config)

    assert result.status == "warn"
    assert "WhatsApp not configured" in result.message

    monkeypatch.setattr(
        "openjarvis.nico.notifier.notifier_status",
        lambda config: {
            "configured": True,
            "account": "nico",
            "recipient": "***67",
            "session": "connected",
        },
    )
    monkeypatch.setattr(
        "openjarvis.nico.runtime.runtime_status",
        lambda: {"scheduler_running": True, "error": ""},
    )

    result = doctor_cmd._check_nico_notifications(config)

    assert result.status == "ok"
    assert "scheduler running" in result.message
    # An accepted send is not a provider receipt; the message must not imply one.
    assert "delivery receipt" in result.message


def test_scheduler_status_exposes_delivery_state(store, gateway):
    recorder = _Recorder(
        [DeliveryOutcome(UNAVAILABLE, "bridge offline", retryable=True)]
    )
    scheduler = _scheduler(store, recorder, gateway=gateway)
    _insert(store)
    scheduler.tick()

    report = scheduler.status()

    assert report["delivery"]["statuses"]["retrying"] == 1
    assert "bridge offline" in report["delivery"]["last_error"]["last_error"]
    assert report["pending_notifications"] == 1


# ---------------------------------------------------------------------------
# A dead bridge process is not a live error and not a pending login
# ---------------------------------------------------------------------------


class _CrashedBridge:
    """A dead bridge process: ``poll()`` already reports an exit code."""

    pid = 5151

    def poll(self) -> int:
        return 1


class _LiveBridge:
    """A running bridge process."""

    pid = 5152

    def poll(self) -> None:
        return None


def _bridge_config(tmp_path, *, process, status):
    from openjarvis.channels.whatsapp_baileys import WhatsAppBaileysChannel
    from openjarvis.nico.whatsapp import NicoWhatsApp

    config = _config(whatsapp_enabled=True, whatsapp_allowlist="15551234567")
    config.nico.enabled = True
    config.security.audit_log_path = str(tmp_path / "audit.db")
    auth = tmp_path / "auth"
    auth.mkdir(exist_ok=True)
    (auth / "creds.json").write_text("{}", encoding="utf-8")
    config.nico.whatsapp_accounts = [
        {"id": "nico", "auth_dir": str(auth), "role": "assistant"}
    ]
    channel = WhatsAppBaileysChannel(auth_dir=str(auth))
    channel._process = process
    channel._status = status
    service = NicoWhatsApp(
        config.nico,
        config.channel.whatsapp_baileys,
        channel_factory=lambda account: channel,
    )
    service.channel_for("nico")
    return config, channel, service


def _use_service(monkeypatch, service) -> None:
    from openjarvis.nico import notifier as notifier_module

    monkeypatch.setattr(
        "openjarvis.nico.notifier.notifier_status",
        lambda cfg: notifier_module.WhatsAppNotifier(cfg, service=service).describe(),
    )
    monkeypatch.setattr(
        "openjarvis.nico.runtime.runtime_status",
        lambda: {
            "active": False,
            "scheduler_running": False,
            "error": "",
            "notifier": {},
        },
    )


def test_health_and_doctor_report_an_exited_bridge_as_a_crash(tmp_path, monkeypatch):
    from openjarvis.cli import doctor_cmd
    from openjarvis.nico.notifier import (
        DELIVERY_SESSION_DISCONNECTED,
        evaluate_delivery,
    )

    monkeypatch.setattr("openjarvis.nico.identity.is_nico_identity", lambda: False)
    monkeypatch.setattr("openjarvis.nico.notifier._bridge_installed", lambda: True)
    config, channel, service = _bridge_config(
        tmp_path, process=_CrashedBridge(), status=ChannelStatus.CONNECTED
    )
    _use_service(monkeypatch, service)

    health = _notifications_check(config)
    doctor = doctor_cmd._check_nico_notifications(config)

    # The stale CONNECTED is reconciled by the status query itself.
    assert channel.status_detail()["process"] == "exited"
    assert health.status == WARN
    assert doctor.status == "warn"
    assert doctor.message == health.detail
    assert "process exited" in health.detail

    view = evaluate_delivery(config)
    assert view["state"] == DELIVERY_SESSION_DISCONNECTED
    assert "process exited" in view["message"]
    # A crash is neither a missing runtime nor a login that needs a QR scan.
    assert "Node.js" not in view["message"]
    assert "never restarts a bridge" in view["details"]


def test_health_reports_a_live_bridge_error_without_node_advice(tmp_path, monkeypatch):
    from openjarvis.cli import doctor_cmd
    from openjarvis.nico.notifier import DELIVERY_BRIDGE_ERROR, evaluate_delivery

    monkeypatch.setattr("openjarvis.nico.identity.is_nico_identity", lambda: False)
    monkeypatch.setattr("openjarvis.nico.notifier._bridge_installed", lambda: True)
    config, channel, service = _bridge_config(
        tmp_path, process=_LiveBridge(), status=ChannelStatus.CONNECTED
    )
    channel._handle_bridge_event({"type": "error", "message": "Send failed"})
    _use_service(monkeypatch, service)

    health = _notifications_check(config)
    doctor = doctor_cmd._check_nico_notifications(config)

    assert channel.status_detail()["process"] == "running"
    assert channel.status_detail()["status"] == "error"
    assert doctor.message == health.detail

    view = evaluate_delivery(config)
    assert view["state"] == DELIVERY_BRIDGE_ERROR
    assert "running" in view["message"]
    assert "Node.js" not in view["message"]
    assert "Node.js" not in view["details"]
    assert "retries" in view["details"]
