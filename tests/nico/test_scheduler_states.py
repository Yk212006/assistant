"""Notification delivery states beyond success and failure.

Three outcomes the old model could not express:

* a send that is waiting for an operator decision (approval);
* a send whose acknowledgement was lost (uncertain);
* a send whose idempotency key has to survive a restart (client_id).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from openjarvis.core.config import JarvisConfig
from openjarvis.nico.notifier import (
    APPROVAL_REQUIRED,
    SENT,
    UNCERTAIN,
    DeliveryOutcome,
)
from openjarvis.nico.scheduler import DEFERRED_RETRY_SECONDS, NicoTaskScheduler
from openjarvis.scheduler.store import SchedulerStore

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
PAST = "2026-01-01T11:00:00+00:00"


class _System:
    def ask(self, prompt, **kwargs):  # noqa: ANN001, ANN201
        return "body"


class _Notifier:
    """Notifier double with a scripted sequence of outcomes."""

    channel = "whatsapp"
    supports_client_id = True

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    def __call__(self, title, body, *, client_id=""):
        self.calls.append({"title": title, "body": body, "client_id": client_id})
        return self.outcomes.pop(0)


def _config() -> JarvisConfig:
    config = JarvisConfig()
    config.engine.default = "ollama"
    config.nico.quiet_hours_enabled = False
    return config


@pytest.fixture
def store(tmp_path):
    instance = SchedulerStore(str(tmp_path / "scheduler.db"))
    yield instance
    instance.close()


def _scheduler(store, notifier, *, gateway=None):
    return NicoTaskScheduler(
        store,
        _System(),
        config=_config(),
        gateway=gateway,
        notifier=notifier,
        clock=lambda: NOW,
    )


def _insert(store: SchedulerStore, task_id: str = "t1") -> None:
    store.save_task(
        {
            "id": task_id,
            "prompt": "report",
            "schedule_type": "interval",
            "schedule_value": "3600",
            "context_mode": "isolated",
            "status": "active",
            "next_run": PAST,
            "last_run": None,
            "agent": "simple",
            "tools": "think",
            "metadata": {},
        }
    )


# ---------------------------------------------------------------------------
# Approval
# ---------------------------------------------------------------------------


def test_an_approval_waiting_notification_is_kept_and_not_retried_as_a_failure(
    store, gateway
):
    notifier = _Notifier(
        [
            DeliveryOutcome(
                APPROVAL_REQUIRED, "waiting", retryable=True, approval_id="a1"
            )
        ]
    )
    scheduler = _scheduler(store, notifier, gateway=gateway)
    _insert(store)

    scheduler.tick()

    row = store.get_notification(1)
    assert row["status"] == "pending_approval"
    assert row["approval_id"] == "a1"
    assert row["auth_decision"] == "approval-required"
    # Waiting is not an attempt: the retry budget is untouched.
    assert row["attempts"] == 0
    assert row["next_attempt_at"] is not None
    assert row["delivered_at"] is None


def test_an_approved_notification_is_delivered_after_the_wait(store, gateway):
    notifier = _Notifier(
        [
            DeliveryOutcome(APPROVAL_REQUIRED, "waiting", approval_id="a1"),
            DeliveryOutcome(SENT, message_id="m1"),
        ]
    )
    scheduler = _scheduler(store, notifier, gateway=gateway)
    _insert(store)
    scheduler.tick()
    assert store.get_notification(1)["status"] == "pending_approval"

    later = NOW + timedelta(seconds=DEFERRED_RETRY_SECONDS + 1)
    scheduler.deliver_due(later)

    row = store.get_notification(1)
    assert row["status"] == "sent"
    assert row["provider_message_id"] == "m1"
    assert row["ack_at"] is not None
    assert row["delivered_at"] is None


# ---------------------------------------------------------------------------
# Uncertain
# ---------------------------------------------------------------------------


def test_an_uncertain_send_is_held_and_never_retried_automatically(store, gateway):
    notifier = _Notifier(
        [DeliveryOutcome(UNCERTAIN, "no acknowledgement", retryable=False)]
    )
    scheduler = _scheduler(store, notifier, gateway=gateway)
    _insert(store)

    scheduler.tick()

    row = store.get_notification(1)
    assert row["status"] == "uncertain"
    assert row["uncertain_at"] is not None
    assert row["delivered_at"] is None
    assert row["sent_at"] is None

    # A retry could duplicate a message that may already have arrived.
    later = NOW + timedelta(hours=6)
    scheduler.deliver_due(later)
    assert store.get_notification(1)["status"] == "uncertain"
    assert len(notifier.calls) == 1


def test_an_uncertain_notification_is_reported_in_the_queue(store, gateway):
    notifier = _Notifier([DeliveryOutcome(UNCERTAIN, "no acknowledgement")])
    scheduler = _scheduler(store, notifier, gateway=gateway)
    _insert(store)
    scheduler.tick()

    counts = store.notification_status_counts()
    assert counts["uncertain"] == 1
    # It is still visible to the operator rather than lost.
    assert [row["id"] for row in store.list_deferred_notifications()] == [1]


# ---------------------------------------------------------------------------
# Idempotency key
# ---------------------------------------------------------------------------


def test_the_client_id_is_persisted_before_transmission_and_reused(store, gateway):
    notifier = _Notifier(
        [
            DeliveryOutcome(UNCERTAIN, "no acknowledgement"),
            DeliveryOutcome(SENT),
        ]
    )
    scheduler = _scheduler(store, notifier, gateway=gateway)
    _insert(store)
    scheduler.tick()

    first = store.get_notification(1)["client_id"]
    assert first

    # A retry of the same occurrence keeps the same key, so the bridge can
    # recognise the repeat instead of delivering the message twice.
    scheduler.flush()

    assert store.get_notification(1)["client_id"] == first
    assert [call["client_id"] for call in notifier.calls] == [first, first]


def test_a_legacy_queue_is_migrated_with_the_new_delivery_columns(tmp_path):
    import sqlite3

    path = tmp_path / "legacy.db"
    connection = sqlite3.connect(str(path))
    connection.execute(
        "CREATE TABLE deferred_notifications ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " task_id TEXT NOT NULL DEFAULT '',"
        " created_at TEXT NOT NULL,"
        " deliver_after TEXT NOT NULL,"
        " title TEXT NOT NULL DEFAULT '',"
        " body TEXT NOT NULL DEFAULT '',"
        " delivered_at TEXT)"
    )
    connection.execute(
        "INSERT INTO deferred_notifications (created_at, deliver_after, title, body)"
        " VALUES ('2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00',"
        " 'old', 'kept')"
    )
    connection.commit()
    connection.close()

    store = SchedulerStore(str(path))
    try:
        row = store.get_notification(1)
        assert row["title"] == "old"
        assert row["client_id"] == ""
        assert row["approval_id"] == ""
        assert row["ack_at"] is None
        assert row["uncertain_at"] is None
        store.set_notification_client_id(1, "key-1")
        assert store.get_notification(1)["client_id"] == "key-1"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Authorization lifecycle persistence
# ---------------------------------------------------------------------------


def test_the_allowed_verdict_is_persisted_with_its_authorization_context(
    store, gateway
):
    notifier = _Notifier(
        [
            DeliveryOutcome(
                SENT,
                message_id="m1",
                auth_decision="allowed",
                auth_actor="nico.notifier",
                auth_reason="allowed (high)",
                correlation_id="a7",
            )
        ]
    )
    scheduler = _scheduler(store, notifier, gateway=gateway)
    _insert(store)

    scheduler.tick()

    row = store.get_notification(1)
    assert row["status"] == "sent"
    assert row["auth_decision"] == "allowed"
    assert row["auth_actor"] == "nico.notifier"
    assert row["auth_correlation_id"] == "a7"
    assert row["auth_decided_at"]
    assert row["auth_reason"] == "allowed (high)"
    events = store.list_notification_auth_events(1)
    assert [event["decision"] for event in events] == ["allowed"]
    assert events[0]["actor"] == "nico.notifier"


def test_a_denied_verdict_is_persisted_and_the_send_is_not_retried(store, gateway):
    notifier = _Notifier(
        [
            DeliveryOutcome(
                "failed",
                "the permission gateway denied the notification",
                retryable=False,
                auth_decision="denied",
                auth_actor="nico.notifier",
                auth_reason="standing rule denies channel:send",
                correlation_id="a8",
            )
        ]
    )
    scheduler = _scheduler(store, notifier, gateway=gateway)
    _insert(store)

    scheduler.tick()

    row = store.get_notification(1)
    assert row["status"] == "failed"
    assert row["auth_decision"] == "denied"
    assert row["auth_correlation_id"] == "a8"
    assert row["auth_reason"] == "standing rule denies channel:send"
    # A denial is permanent: the next tick must not re-attempt it.
    scheduler.tick()
    assert len(notifier.calls) == 1
    assert len(store.list_notification_auth_events(1)) == 1


def test_an_approval_request_is_persisted_before_the_operator_decides(store, gateway):
    notifier = _Notifier(
        [
            DeliveryOutcome(
                APPROVAL_REQUIRED,
                "waiting",
                retryable=True,
                approval_id="a9",
                auth_decision="approval-required",
                auth_actor="nico.notifier",
                auth_reason="explicit approval required (high)",
                correlation_id="a9",
            )
        ]
    )
    scheduler = _scheduler(store, notifier, gateway=gateway)
    _insert(store)

    scheduler.tick()

    row = store.get_notification(1)
    assert row["status"] == "pending_approval"
    assert row["auth_decision"] == "approval-required"
    assert row["auth_actor"] == "nico.notifier"
    assert row["auth_correlation_id"] == "a9"
    assert row["auth_decided_at"]
    # Waiting must not consume the retry budget.
    assert row["attempts"] == 0


def test_an_unknown_verdict_cannot_be_recorded(store):
    _insert(store)
    store.add_notification(task_id="t1", deliver_after=PAST, title="t", body="b")

    assert store.set_notification_auth_decision(1, "totally-allowed") is False
    assert store.get_notification(1)["auth_decision"] == ""

    assert store.set_notification_auth_decision(1, "allowed") is True
    assert store.get_notification(1)["auth_decision"] == "allowed"


def test_recording_the_same_verdict_twice_keeps_one_history_row(store):
    _insert(store)
    store.add_notification(task_id="t1", deliver_after=PAST, title="t", body="b")
    decision_at = "2026-01-01T12:00:00+00:00"

    for _ in range(2):
        assert (
            store.set_notification_auth_decision(
                1,
                "allowed",
                actor="nico.notifier",
                reason="allowed",
                correlation_id="a1",
                decided_at=decision_at,
            )
            is True
        )

    assert len(store.list_notification_auth_events(1)) == 1
    # A different decision is still preserved rather than merged away.
    store.set_notification_auth_decision(
        1, "revoked", actor="local-user", decided_at="2026-01-02T00:00:00+00:00"
    )
    assert [row["decision"] for row in store.list_notification_auth_events(1)] == [
        "allowed",
        "revoked",
    ]


def test_a_retry_with_the_same_verdict_does_not_duplicate_history(store):
    """Retries happen at new timestamps; the verdict is still one fact."""
    _insert(store)
    store.add_notification(task_id="t1", deliver_after=PAST, title="t", body="b")

    for moment in (
        "2026-01-01T12:00:00+00:00",
        "2026-01-01T12:01:00+00:00",
        "2026-01-01T12:02:00+00:00",
    ):
        assert (
            store.set_notification_auth_decision(
                1,
                "allowed",
                actor="nico.notifier",
                reason="allowed",
                correlation_id="a1",
                decided_at=moment,
            )
            is True
        )

    events = store.list_notification_auth_events(1)
    assert len(events) == 1
    # The first occurrence keeps the time the decision was first observed.
    assert events[0]["created_at"] == "2026-01-01T12:00:00+00:00"
    assert store.get_notification(1)["auth_decided_at"] == ("2026-01-01T12:02:00+00:00")
