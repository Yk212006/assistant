"""The bridge protocol: correlated acknowledgements, status queries, recovery.

Every test here uses a fake bridge process. No Node runtime, no WhatsApp
account and no network access is involved: the point is the protocol contract,
not a live session.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
from io import StringIO
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest

from openjarvis.channels._stubs import ChannelStatus
from openjarvis.channels.whatsapp_baileys import (
    QR_TTL_SECONDS,
    SEND_UNCERTAIN,
    SendResult,
    WhatsAppBaileysChannel,
)
from openjarvis.core.events import EventBus, EventType

SENSITIVE_JID = "15551234567@s.whatsapp.net"


# ---------------------------------------------------------------------------
# A fake bridge that answers exactly what a test tells it to
# ---------------------------------------------------------------------------


class _Stdout:
    """Queue-backed stdout stand-in: lines arrive on demand, EOF ends it."""

    def __init__(self) -> None:
        self._lines: "queue.Queue[Any]" = queue.Queue()
        self._closed = threading.Event()

    def push(self, event: Dict[str, Any]) -> None:
        self._lines.put(json.dumps(event) + "\n")

    def close(self) -> None:
        self._closed.set()
        self._lines.put(None)

    def __iter__(self) -> "_Stdout":
        return self

    def __next__(self) -> str:
        while True:
            try:
                item = self._lines.get(timeout=0.01)
            except queue.Empty:
                if self._closed.is_set():
                    raise StopIteration
                continue
            if item is None:
                raise StopIteration
            return item


class _Stdin:
    """stdin stand-in that answers commands according to the bridge 'mode'."""

    def __init__(
        self,
        stdout: _Stdout,
        *,
        mode: str = "ack",
        delay: float = 0.0,
        state: str = "connected",
        message_id: str = "wamid.1",
    ) -> None:
        self._stdout = stdout
        self._mode = mode
        self._delay = delay
        self._state = state
        self._message_id = message_id
        self.commands: List[Dict[str, Any]] = []
        # How many times this fake bridge actually reached the provider, as
        # opposed to replaying a remembered acknowledgement.
        self.send_attempts = 0
        self._acked: Dict[str, Dict[str, Any]] = {}

    def write(self, line: str) -> None:
        payload = json.loads(line)
        self.commands.append(payload)
        kind = payload.get("type")
        if self._mode == "silent":
            # A wedged bridge: it accepts the write and never answers.
            return
        if kind == "send":
            for reply in self._send_replies(payload):
                self._emit(reply)
        elif kind == "status":
            self._emit(
                {
                    "type": "status_result",
                    "request_id": payload.get("request_id"),
                    "state": self._state,
                    "logged_out": self._state == "logged_out",
                }
            )

    def flush(self) -> None:
        return None

    def _send_replies(self, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        client_id = payload.get("client_id")
        if self._mode == "ack":
            self.send_attempts += 1
            return [
                {
                    "type": "send_ack",
                    "client_id": client_id,
                    "message_id": self._message_id,
                }
            ]
        if self._mode == "nack":
            return [
                {
                    "type": "send_nack",
                    "client_id": client_id,
                    "code": "not-connected",
                    "message": f"socket closed for {SENSITIVE_JID}",
                }
            ]
        if self._mode == "duplicate-ack":
            reply = {
                "type": "send_ack",
                "client_id": client_id,
                "message_id": self._message_id,
            }
            return [reply, dict(reply)]
        if self._mode == "wrong-id":
            return [
                {
                    "type": "send_ack",
                    "client_id": "some-other-request",
                    "message_id": "wamid.wrong",
                }
            ]
        if self._mode == "nack-then-ack":
            # The socket was down for the first attempt only. The bridge does
            # not remember a failure, so the same client id must reach the
            # provider again after the reconnect.
            self.send_attempts += 1
            if self.send_attempts == 1:
                return [self._nack(client_id, "not-connected")]
            return [self._ack(client_id)]
        if self._mode == "transient-then-ack":
            self.send_attempts += 1
            if self.send_attempts == 1:
                return [self._nack(client_id, "transient")]
            return [self._ack(client_id)]
        if self._mode == "dedupe":
            # Mirrors the bridge's registry: only acknowledgements are
            # remembered, a repeated id replays the ack without sending twice.
            prior = self._acked.get(str(client_id))
            if prior is not None:
                return [dict(prior, duplicate=True)]
            self.send_attempts += 1
            reply = self._ack(client_id)
            self._acked[str(client_id)] = reply
            return [reply]
        return []  # "silent": never answers

    def _ack(self, client_id: Any) -> Dict[str, Any]:
        return {
            "type": "send_ack",
            "client_id": client_id,
            "message_id": self._message_id,
        }

    def _nack(self, client_id: Any, code: str) -> Dict[str, Any]:
        return {
            "type": "send_nack",
            "client_id": client_id,
            "code": code,
            "message": f"send failed for {SENSITIVE_JID}",
        }

    def _emit(self, reply: Dict[str, Any]) -> None:
        if self._delay <= 0:
            self._stdout.push(reply)
            return

        def _later() -> None:
            time.sleep(self._delay)
            self._stdout.push(reply)

        threading.Thread(target=_later, daemon=True).start()


class _FakeBridge:
    """A fake bridge process; ``crash`` simulates the process dying."""

    def __init__(self, **kwargs: Any) -> None:
        self.pid = 6000
        self.stdout = _Stdout()
        self.stdin = _Stdin(self.stdout, **kwargs)
        self.stderr = StringIO()
        self.returncode: Optional[int] = None
        self.terminations = 0

    @property
    def commands(self) -> List[Dict[str, Any]]:
        return self.stdin.commands

    def poll(self) -> Optional[int]:
        return self.returncode

    def terminate(self) -> None:
        self.terminations += 1
        self.returncode = 0
        self.stdout.close()

    def wait(self, timeout: float | None = None) -> Optional[int]:
        return self.returncode

    def crash(self, code: int = 1) -> None:
        self.returncode = code
        self.stdout.close()


def _channel(
    bridge: _FakeBridge,
    *,
    status: ChannelStatus = ChannelStatus.CONNECTED,
    bus: EventBus | None = None,
    auth_dir: str = "",
) -> WhatsAppBaileysChannel:
    channel = WhatsAppBaileysChannel(bus=bus, auth_dir=auth_dir)
    channel._process = bridge
    channel._status = status
    channel._generation = 1
    reader = threading.Thread(
        target=channel._reader_loop, args=(1,), name="proto-reader", daemon=True
    )
    channel._reader_thread = reader
    reader.start()
    return channel


def _wait_for(predicate, timeout: float = 3.0) -> bool:  # noqa: ANN001
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


@pytest.fixture(autouse=True)
def _fast_timeouts(monkeypatch):
    """Keep an unanswered request from costing the real 30 s in tests."""
    monkeypatch.setattr(
        "openjarvis.channels.whatsapp_baileys.SEND_ACK_TIMEOUT", 0.4, raising=False
    )
    monkeypatch.setattr(
        "openjarvis.channels.whatsapp_baileys.STATUS_TIMEOUT", 0.4, raising=False
    )


# ---------------------------------------------------------------------------
# Send acknowledgements
# ---------------------------------------------------------------------------


def test_a_positive_acknowledgement_reports_the_provider_message_id():
    bridge = _FakeBridge(mode="ack", message_id="wamid.42")
    channel = _channel(bridge)
    try:
        result = channel.send_detailed(SENSITIVE_JID, "hello")
    finally:
        channel.disconnect()

    assert result.ok is True
    assert result.status == "sent"
    assert result.message_id == "wamid.42"
    assert bridge.commands[0]["type"] == "send"
    assert bridge.commands[0]["client_id"]


def test_a_negative_acknowledgement_is_a_failure_not_a_send():
    bus = EventBus(record_history=True)
    channel = _channel(_FakeBridge(mode="nack"), bus=bus)
    try:
        result = channel.send_detailed(SENSITIVE_JID, "hello")
    finally:
        channel.disconnect()

    assert result.ok is False
    assert result.status == "failed"
    assert result.code == "not-connected"
    assert EventType.CHANNEL_MESSAGE_SENT not in [e.event_type for e in bus.history]


def test_a_missing_acknowledgement_is_uncertain_not_failed():
    channel = _channel(_FakeBridge(mode="silent"))
    try:
        result = channel.send_detailed(SENSITIVE_JID, "hello")
    finally:
        channel.disconnect()

    assert result.ok is False
    # The message may already be on its way: retrying blindly could duplicate it.
    assert result.status == SEND_UNCERTAIN
    assert result.code == "ack-timeout"


def test_a_delayed_acknowledgement_still_completes_the_send():
    channel = _channel(_FakeBridge(mode="ack", delay=0.05))
    try:
        result = channel.send_detailed(SENSITIVE_JID, "hello")
    finally:
        channel.disconnect()

    assert result.ok is True


def test_a_duplicate_acknowledgement_is_ignored_safely():
    bus = EventBus(record_history=True)
    channel = _channel(_FakeBridge(mode="duplicate-ack"), bus=bus)
    try:
        result = channel.send_detailed(SENSITIVE_JID, "hello")
        time.sleep(0.08)
    finally:
        channel.disconnect()

    assert result.ok is True
    assert (
        len([e for e in bus.history if e.event_type == EventType.CHANNEL_MESSAGE_SENT])
        == 1
    )
    assert channel._pending == {}


def test_an_acknowledgement_for_another_request_never_resolves_this_one():
    channel = _channel(_FakeBridge(mode="wrong-id"))
    try:
        result = channel.send_detailed(SENSITIVE_JID, "hello")
    finally:
        channel.disconnect()

    # The unrelated ack must not be mistaken for this request's answer.
    assert result.ok is False
    assert result.status == SEND_UNCERTAIN


def test_simultaneous_sends_receive_their_own_acknowledgements():
    channel = _channel(_FakeBridge(mode="ack", delay=0.03))
    results: Dict[str, SendResult] = {}

    def _send(name: str) -> None:
        results[name] = channel.send_detailed(SENSITIVE_JID, name)

    threads = [
        threading.Thread(target=_send, args=(f"message-{index}",)) for index in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5.0)

    try:
        assert all(thread.is_alive() is False for thread in threads)
        assert sorted(results) == [f"message-{index}" for index in range(4)]
        assert all(result.ok for result in results.values())
        # Each send carried its own correlation id.
        client_ids = {command["client_id"] for command in channel_transport(channel)}
        assert len(client_ids) == 4
        assert channel._pending == {}
    finally:
        channel.disconnect()


def channel_transport(channel: WhatsAppBaileysChannel) -> List[Dict[str, Any]]:
    """Return the commands the channel wrote to its fake bridge."""
    bridge = channel._process
    assert bridge is not None
    return list(bridge.commands)  # type: ignore[attr-defined]


def test_a_bridge_that_exits_while_waiting_resolves_the_send_as_uncertain():
    bridge = _FakeBridge(mode="silent")
    channel = _channel(bridge)

    def _crash() -> None:
        time.sleep(0.05)
        bridge.crash()

    threading.Thread(target=_crash, daemon=True).start()
    try:
        result = channel.send_detailed(SENSITIVE_JID, "hello")
    finally:
        channel.disconnect()

    assert result.ok is False
    assert result.status == SEND_UNCERTAIN
    assert result.code == "bridge-exited"


def test_a_reused_client_id_is_sent_once_and_reported_once():
    bridge = _FakeBridge(mode="ack")
    channel = _channel(bridge)
    try:
        first = channel.send_detailed(
            SENSITIVE_JID, "hello", metadata={"client_id": "fixed-key"}
        )
        second = channel.send_detailed(
            SENSITIVE_JID, "hello", metadata={"client_id": "fixed-key"}
        )
    finally:
        channel.disconnect()

    assert first.ok is True and second.ok is True
    # The channel forwards the caller's key; deduplication is the bridge's job,
    # but the key has to reach it unchanged for that to work.
    assert [
        command["client_id"]
        for command in bridge.commands
        if command.get("type") == "send"
    ] == ["fixed-key", "fixed-key"]


def test_a_retry_after_a_not_connected_nack_is_sent_again():
    """The retry-poisoning defect: a transient socket loss must not stick."""
    bridge = _FakeBridge(mode="nack-then-ack")
    channel = _channel(bridge)
    try:
        first = channel.send_detailed(
            SENSITIVE_JID, "hello", metadata={"client_id": "retry-key"}
        )
        assert first.ok is False
        assert first.code == "not-connected"
        # The nack was accurate at the time: the session really was gone.
        assert channel.status() == ChannelStatus.DISCONNECTED

        # Baileys reconnected and the bridge announced it, exactly as its own
        # reconnect loop does. The scheduler retries with the key it persisted
        # rather than inventing a new one.
        channel._handle_bridge_event({"type": "status", "status": "connected"})
        assert channel.status() == ChannelStatus.CONNECTED
        second = channel.send_detailed(
            SENSITIVE_JID, "hello", metadata={"client_id": "retry-key"}
        )
    finally:
        channel.disconnect()

    assert second.ok is True
    assert second.message_id
    assert bridge.stdin.send_attempts == 2
    sent = [c["client_id"] for c in bridge.commands if c.get("type") == "send"]
    assert sent == ["retry-key", "retry-key"]


def test_a_retry_after_a_transient_nack_is_sent_again():
    bridge = _FakeBridge(mode="transient-then-ack")
    channel = _channel(bridge)
    try:
        first = channel.send_detailed(
            SENSITIVE_JID, "hello", metadata={"client_id": "transient-key"}
        )
        # A provider fault is a definitive failure for this attempt, not a
        # lost session, so the same key retries without a reconnect.
        assert first.ok is False
        assert first.code == "transient"
        assert channel.status() == ChannelStatus.CONNECTED
        second = channel.send_detailed(
            SENSITIVE_JID, "hello", metadata={"client_id": "transient-key"}
        )
    finally:
        channel.disconnect()

    assert second.ok is True
    assert bridge.stdin.send_attempts == 2


def test_a_repeated_client_id_replays_the_bridge_acknowledgement():
    bridge = _FakeBridge(mode="dedupe", message_id="wamid.once")
    channel = _channel(bridge)
    try:
        first = channel.send_detailed(
            SENSITIVE_JID, "hello", metadata={"client_id": "acked-key"}
        )
        second = channel.send_detailed(
            SENSITIVE_JID, "hello", metadata={"client_id": "acked-key"}
        )
    finally:
        channel.disconnect()

    assert first.ok is True and second.ok is True
    assert first.message_id == second.message_id == "wamid.once"
    # Both commands reached the bridge; only one reached the provider.
    assert bridge.stdin.send_attempts == 1
    assert len([c for c in bridge.commands if c.get("type") == "send"]) == 2


def test_send_refuses_without_a_connection_and_writes_nothing():
    bridge = _FakeBridge(mode="ack")
    channel = _channel(bridge, status=ChannelStatus.DISCONNECTED)
    result = channel.send_detailed(SENSITIVE_JID, "hello")

    assert result.status == "not-connected"
    assert bridge.commands == []
    channel.disconnect()


# ---------------------------------------------------------------------------
# Status queries and recovery
# ---------------------------------------------------------------------------


def test_a_connected_status_clears_a_reported_error():
    bridge = _FakeBridge(mode="ack", state="connected")
    channel = _channel(bridge)
    channel._handle_bridge_event({"type": "error", "message": "socket closed"})
    assert channel.status() == ChannelStatus.ERROR

    channel.connect()

    assert channel.status() == ChannelStatus.CONNECTED
    assert channel.status_detail()["error"] is False
    assert [command["type"] for command in bridge.commands][0] == "status"
    channel.disconnect()


def test_a_disconnected_status_is_not_turned_into_connected():
    bridge = _FakeBridge(mode="ack", state="disconnected")
    channel = _channel(bridge)
    channel._handle_bridge_event({"type": "error", "message": "socket closed"})

    channel.connect()

    assert channel.status() == ChannelStatus.DISCONNECTED
    # No second process: the live bridge is the one being asked.
    assert len(bridge.commands) == 1
    channel.disconnect()


def test_an_unanswered_status_query_keeps_the_error_and_spawns_nothing():
    bridge = _FakeBridge(mode="silent")
    channel = _channel(bridge)
    channel._handle_bridge_event({"type": "error", "message": "socket closed"})

    with patch("openjarvis.channels.whatsapp_baileys.subprocess.Popen") as spawn:
        channel.connect()

    spawn.assert_not_called()
    assert channel.status() == ChannelStatus.ERROR
    assert channel.status_detail()["process"] == "running"
    channel.disconnect()


def test_a_bridge_that_reports_connecting_is_left_connecting_and_not_respawned():
    bridge = _FakeBridge(mode="ack", state="connecting")
    channel = _channel(bridge)
    channel._handle_bridge_event({"type": "error", "message": "socket closed"})

    channel.connect()

    assert channel.status() == ChannelStatus.CONNECTING
    assert channel.status_detail()["error"] is False
    # One status command, no second process: the login is still in progress.
    assert [command["type"] for command in bridge.commands] == ["status"]
    channel.disconnect()


def test_an_unknown_status_answer_does_not_clear_the_error():
    bridge = _FakeBridge(mode="ack", state="logged_out")
    channel = _channel(bridge)
    channel._handle_bridge_event({"type": "error", "message": "socket closed"})

    channel.connect()

    assert channel.status() == ChannelStatus.ERROR
    assert channel.status_detail()["error"] is True
    channel.disconnect()


def test_a_status_query_never_reports_connected_for_an_error_state():
    bridge = _FakeBridge(mode="ack", state="error")
    channel = _channel(bridge)
    channel._handle_bridge_event({"type": "error", "message": "socket closed"})

    channel.connect()

    assert channel.status() == ChannelStatus.ERROR
    channel.disconnect()


# ---------------------------------------------------------------------------
# Generations: a stale reader cannot change the current one
# ---------------------------------------------------------------------------


def test_a_late_connected_event_from_a_previous_generation_is_ignored():
    channel = WhatsAppBaileysChannel()
    channel._generation = 2
    channel._status = ChannelStatus.DISCONNECTED

    channel._handle_bridge_event(
        {"type": "status", "status": "connected"}, generation=1
    )

    assert channel.status() == ChannelStatus.DISCONNECTED


def test_a_late_qr_event_from_a_previous_generation_is_ignored():
    channel = WhatsAppBaileysChannel()
    channel._generation = 2

    channel._handle_bridge_event({"type": "qr", "data": "2@stale"}, generation=1)

    detail = channel.status_detail()
    assert detail["qr_pending"] is False
    assert channel._last_qr == ""


def test_a_late_error_from_a_previous_generation_cannot_fail_a_new_one():
    channel = WhatsAppBaileysChannel()
    channel._generation = 2
    channel._status = ChannelStatus.CONNECTED

    channel._handle_bridge_event({"type": "error", "message": "old"}, generation=1)

    assert channel.status() == ChannelStatus.CONNECTED
    assert channel.status_detail()["error"] is False


def test_a_disconnect_invalidates_the_generation_before_shutdown():
    bridge = _FakeBridge(mode="ack")
    channel = _channel(bridge)
    generation = channel._generation

    channel.disconnect()

    assert channel._generation > generation
    channel._handle_bridge_event(
        {"type": "status", "status": "connected"}, generation=generation
    )
    assert channel.status() == ChannelStatus.DISCONNECTED


# ---------------------------------------------------------------------------
# QR lifetime
# ---------------------------------------------------------------------------


def test_a_qr_payload_expires_and_is_cleared(monkeypatch):
    channel = WhatsAppBaileysChannel()
    channel._handle_bridge_event({"type": "qr", "data": "2@runtime-secret"})
    assert channel.status_detail()["qr_pending"] is True

    later = time.monotonic() + QR_TTL_SECONDS + 1
    monkeypatch.setattr(
        "openjarvis.channels.whatsapp_baileys.time.monotonic", lambda: later
    )

    detail = channel.status_detail()
    assert detail["qr_pending"] is False
    # The raw payload does not outlive the window it could be scanned in.
    assert channel._last_qr == ""


def test_a_qr_never_coexists_with_a_connected_status():
    channel = WhatsAppBaileysChannel()
    channel._handle_bridge_event({"type": "status", "status": "connected"})
    assert channel.status() == ChannelStatus.CONNECTED

    # A QR is only emitted when the socket needs a new login, so the previous
    # connected claim cannot survive it.
    channel._handle_bridge_event({"type": "qr", "data": "2@runtime-qr"})

    detail = channel.status_detail()
    assert detail["qr_pending"] is True
    assert detail["status"] == "connecting"


def test_a_connected_event_clears_the_qr_payload():
    channel = WhatsAppBaileysChannel()
    channel._handle_bridge_event({"type": "qr", "data": "2@runtime-qr"})

    channel._handle_bridge_event({"type": "status", "status": "connected"})

    assert channel._last_qr == ""
    assert channel.status_detail()["qr_pending"] is False


def test_a_clean_shutdown_clears_the_qr_payload():
    channel = WhatsAppBaileysChannel()
    channel._handle_bridge_event({"type": "qr", "data": "2@runtime-qr"})

    channel.disconnect()

    assert channel._last_qr == ""
    assert channel.status_detail()["qr_pending"] is False


# ---------------------------------------------------------------------------
# Log safety
# ---------------------------------------------------------------------------


def test_a_bridge_error_never_logs_the_recipient(caplog):
    channel = WhatsAppBaileysChannel()

    with caplog.at_level(logging.DEBUG, logger="openjarvis.channels.whatsapp_baileys"):
        channel._handle_bridge_event(
            {
                "type": "error",
                "message": f"Send failed: {SENSITIVE_JID} is not on WhatsApp",
            }
        )

    assert "15551234567" not in caplog.text
    assert SENSITIVE_JID not in caplog.text
    assert "is not on WhatsApp" in caplog.text


def test_a_rejected_send_never_returns_the_recipient():
    channel = _channel(_FakeBridge(mode="nack"))
    try:
        result = channel.send_detailed(SENSITIVE_JID, "hello")
    finally:
        channel.disconnect()

    assert "15551234567" not in json.dumps(result.to_dict())
    assert "socket closed" in result.detail
