"""Tests for the WhatsAppBaileysChannel adapter."""

from __future__ import annotations

import json
import queue
import threading
from io import StringIO
from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import MagicMock, patch

import pytest

from openjarvis.channels._stubs import ChannelMessage, ChannelStatus
from openjarvis.channels.whatsapp_baileys import WhatsAppBaileysChannel
from openjarvis.core.events import EventBus, EventType
from openjarvis.core.registry import ChannelRegistry


@pytest.fixture(autouse=True)
def _register_whatsapp_baileys():
    """Re-register after any registry clear."""
    if not ChannelRegistry.contains("whatsapp_baileys"):
        ChannelRegistry.register_value("whatsapp_baileys", WhatsAppBaileysChannel)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


class TestRegistration:
    def test_registry_key(self):
        assert ChannelRegistry.contains("whatsapp_baileys")

    def test_channel_id(self):
        ch = WhatsAppBaileysChannel()
        assert ch.channel_id == "whatsapp_baileys"


# ---------------------------------------------------------------------------
# Init
# ---------------------------------------------------------------------------


class TestInit:
    def test_defaults(self):
        ch = WhatsAppBaileysChannel()
        assert ch._auth_dir == ""
        assert ch._assistant_name == "Jarvis"
        assert ch._assistant_has_own_number is False
        assert ch._status == ChannelStatus.DISCONNECTED
        assert ch._process is None
        assert ch._handlers == []

    def test_custom_params(self):
        ch = WhatsAppBaileysChannel(
            auth_dir="/tmp/auth",
            assistant_name="Bot",
            assistant_has_own_number=True,
        )
        assert ch._auth_dir == "/tmp/auth"
        assert ch._assistant_name == "Bot"
        assert ch._assistant_has_own_number is True


# ---------------------------------------------------------------------------
# _ensure_bridge
# ---------------------------------------------------------------------------


class TestEnsureBridge:
    def test_raises_when_node_not_found(self):
        ch = WhatsAppBaileysChannel()
        with patch("shutil.which", return_value=None):
            with pytest.raises(RuntimeError, match="Node.js is required"):
                ch._ensure_bridge()


# ---------------------------------------------------------------------------
# Connect / Disconnect lifecycle
# ---------------------------------------------------------------------------


class TestConnectDisconnect:
    def test_connect_spawns_subprocess(self, tmp_path):
        ch = WhatsAppBaileysChannel()
        ch._runtime_dir = tmp_path

        mock_proc = MagicMock()
        mock_proc.stdin = MagicMock()
        mock_proc.stdout = StringIO("")
        mock_proc.stderr = MagicMock()
        mock_proc.pid = 12345

        bridge_js = tmp_path / "dist" / "bridge.js"
        bridge_js.parent.mkdir(parents=True, exist_ok=True)
        bridge_js.write_text("// bridge")

        with (
            patch("shutil.which", return_value="/usr/bin/node"),
            # npm install succeeds; the bridge still has to be spawned.
            patch(
                "subprocess.run",
                return_value=SimpleNamespace(returncode=0, stderr="", stdout=""),
            ),
            patch("subprocess.Popen", return_value=mock_proc) as mock_popen,
        ):
            # Pretend node_modules already exists to skip npm install.
            (tmp_path / "node_modules").mkdir()
            ch.connect()

            mock_popen.assert_called_once()
            call_args = mock_popen.call_args
            assert "node" in call_args[0][0][0]
            assert str(bridge_js) in call_args[0][0][1]

        # Cleanup.
        ch._stop_event.set()
        ch._process = None

    def test_connect_sets_error_when_node_missing(self):
        ch = WhatsAppBaileysChannel()
        with patch("shutil.which", return_value=None):
            ch.connect()
            assert ch.status() == ChannelStatus.ERROR

    def test_disconnect_terminates_process(self):
        ch = WhatsAppBaileysChannel()
        mock_proc = MagicMock()
        mock_proc.stdin = MagicMock()
        ch._process = mock_proc
        ch._status = ChannelStatus.CONNECTED

        ch.disconnect()

        mock_proc.terminate.assert_called_once()
        assert ch.status() == ChannelStatus.DISCONNECTED
        assert ch._process is None

    def test_disconnect_when_not_connected(self):
        ch = WhatsAppBaileysChannel()
        ch.disconnect()
        assert ch.status() == ChannelStatus.DISCONNECTED


# ---------------------------------------------------------------------------
# Send
# ---------------------------------------------------------------------------


class _BridgeLineSource:
    """A queue-backed stdout: lines arrive on demand, EOF ends the reader."""

    def __init__(self) -> None:
        self._lines: "queue.Queue[Any]" = queue.Queue()
        self._closed = threading.Event()

    def push(self, event: Dict[str, Any]) -> None:
        self._lines.put(json.dumps(event) + "\n")

    def close(self) -> None:
        self._closed.set()
        self._lines.put(None)

    def __iter__(self) -> "_BridgeLineSource":
        return self

    def __next__(self) -> str:
        while True:
            try:
                item = self._lines.get(timeout=0.02)
            except queue.Empty:
                if self._closed.is_set():
                    raise StopIteration
                continue
            if item is None:
                raise StopIteration
            return item


class _AnsweringStdin:
    """stdin stand-in that answers a send with its correlated acknowledgement."""

    def __init__(self, source: _BridgeLineSource, *, ack: bool = True) -> None:
        self._source = source
        self._ack = ack
        self.writes: list[str] = []

    def write(self, line: str) -> None:
        self.writes.append(line)
        payload = json.loads(line)
        if payload.get("type") != "send":
            return
        if self._ack:
            self._source.push(
                {
                    "type": "send_ack",
                    "client_id": payload["client_id"],
                    "message_id": "wamid.test",
                }
            )
        else:
            self._source.push(
                {
                    "type": "send_nack",
                    "client_id": payload["client_id"],
                    "code": "not-connected",
                    "message": "socket closed",
                }
            )

    def flush(self) -> None:
        return None


class _AnsweringProcess:
    """A fake bridge that is alive and answers only what it is told to."""

    def __init__(self, *, ack: bool = True) -> None:
        self.pid = 4321
        self.stdout = _BridgeLineSource()
        self.stdin = _AnsweringStdin(self.stdout, ack=ack)
        self.stderr = StringIO()
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.returncode = 0
        self.stdout.close()

    def wait(self, timeout: float | None = None) -> int | None:
        return self.returncode


def _answering_channel(bus: EventBus | None = None, *, ack: bool = True):
    """A connected channel with a running reader over an answering bridge."""
    channel = WhatsAppBaileysChannel(bus=bus)
    process = _AnsweringProcess(ack=ack)
    channel._process = process
    channel._status = ChannelStatus.CONNECTED
    channel._generation = 1
    reader = threading.Thread(
        target=channel._reader_loop, args=(1,), name="test-reader", daemon=True
    )
    channel._reader_thread = reader
    reader.start()
    return channel, process


class TestSend:
    def test_send_writes_a_correlated_command(self):
        ch, process = _answering_channel()
        try:
            result = ch.send("123456@s.whatsapp.net", "Hello!")
            assert result is True

            payload = json.loads(process.stdin.writes[0].strip())
            assert payload["type"] == "send"
            assert payload["jid"] == "123456@s.whatsapp.net"
            assert payload["text"] == "Hello!"
            # The correlation id is what makes an acknowledgement unambiguous.
            assert payload["client_id"]
        finally:
            ch.disconnect()

    def test_send_fails_when_not_connected(self):
        ch = WhatsAppBaileysChannel()
        result = ch.send("123456@s.whatsapp.net", "Hello!")
        assert result is False

    def test_send_publishes_event_only_after_an_acknowledgement(self):
        bus = EventBus(record_history=True)
        ch, _ = _answering_channel(bus)
        try:
            ch.send("123@s.whatsapp.net", "Hi!")
        finally:
            ch.disconnect()
        event_types = [e.event_type for e in bus.history]
        assert EventType.CHANNEL_MESSAGE_SENT in event_types

    def test_a_negative_acknowledgement_is_not_a_send(self):
        bus = EventBus(record_history=True)
        ch, _ = _answering_channel(bus, ack=False)
        try:
            result = ch.send_detailed("123@s.whatsapp.net", "Hi!")
        finally:
            ch.disconnect()
        assert result.ok is False
        assert result.status == "failed"
        assert result.code == "not-connected"
        assert EventType.CHANNEL_MESSAGE_SENT not in [
            event.event_type for event in bus.history
        ]


# ---------------------------------------------------------------------------
# on_message
# ---------------------------------------------------------------------------


class TestOnMessage:
    def test_handler_registration(self):
        ch = WhatsAppBaileysChannel()
        handler = MagicMock()
        ch.on_message(handler)
        assert handler in ch._handlers


# ---------------------------------------------------------------------------
# list_channels / status
# ---------------------------------------------------------------------------


class TestListChannelsAndStatus:
    def test_list_channels(self):
        ch = WhatsAppBaileysChannel()
        assert ch.list_channels() == ["whatsapp_baileys"]

    def test_initial_status(self):
        ch = WhatsAppBaileysChannel()
        assert ch.status() == ChannelStatus.DISCONNECTED


# ---------------------------------------------------------------------------
# _reader_loop + _handle_bridge_event
# ---------------------------------------------------------------------------


class TestReaderLoop:
    def test_parses_message_event(self):
        ch = WhatsAppBaileysChannel()
        handler = MagicMock()
        ch.on_message(handler)

        event = {
            "type": "message",
            "jid": "123@s.whatsapp.net",
            "sender": "456@s.whatsapp.net",
            "text": "Hello from WhatsApp",
            "message_id": "msg-001",
        }
        ch._handle_bridge_event(event)

        handler.assert_called_once()
        msg: ChannelMessage = handler.call_args[0][0]
        assert msg.channel == "whatsapp_baileys"
        assert msg.sender == "456@s.whatsapp.net"
        assert msg.content == "Hello from WhatsApp"
        assert msg.message_id == "msg-001"
        assert msg.conversation_id == "123@s.whatsapp.net"

    def test_parses_status_connected(self):
        ch = WhatsAppBaileysChannel()
        ch._handle_bridge_event({"type": "status", "status": "connected"})
        assert ch.status() == ChannelStatus.CONNECTED

    def test_parses_status_disconnected(self):
        ch = WhatsAppBaileysChannel()
        ch._status = ChannelStatus.CONNECTED
        ch._handle_bridge_event({"type": "status", "status": "disconnected"})
        assert ch.status() == ChannelStatus.DISCONNECTED

    def test_parses_qr_event(self):
        ch = WhatsAppBaileysChannel()
        ch._handle_bridge_event({"type": "qr", "data": "qr-code-string"})
        assert ch._last_qr == "qr-code-string"

    def test_parses_error_event(self):
        ch = WhatsAppBaileysChannel()
        ch._handle_bridge_event({"type": "error", "message": "something broke"})
        assert ch.status() == ChannelStatus.ERROR

    def test_message_event_publishes_to_bus(self):
        bus = EventBus(record_history=True)
        ch = WhatsAppBaileysChannel(bus=bus)

        ch._handle_bridge_event(
            {
                "type": "message",
                "jid": "123@s.whatsapp.net",
                "sender": "456@s.whatsapp.net",
                "text": "Bus test",
                "message_id": "msg-002",
            }
        )

        event_types = [e.event_type for e in bus.history]
        assert EventType.CHANNEL_MESSAGE_RECEIVED in event_types

    def test_reader_loop_processes_lines(self):
        ch = WhatsAppBaileysChannel()
        ch._stop_event = threading.Event()

        lines = [
            json.dumps({"type": "status", "status": "connected"}) + "\n",
            json.dumps(
                {
                    "type": "message",
                    "jid": "j",
                    "sender": "s",
                    "text": "t",
                    "message_id": "m",
                }
            )
            + "\n",
        ]

        mock_proc = MagicMock()
        mock_proc.stdout = lines
        ch._process = mock_proc

        ch._reader_loop()

        assert ch.status() == ChannelStatus.CONNECTED

    def test_reader_loop_skips_non_json(self):
        ch = WhatsAppBaileysChannel()
        ch._stop_event = threading.Event()

        lines = [
            "not json at all\n",
            json.dumps({"type": "status", "status": "connected"}) + "\n",
        ]

        mock_proc = MagicMock()
        mock_proc.stdout = lines
        ch._process = mock_proc

        ch._reader_loop()

        assert ch.status() == ChannelStatus.CONNECTED

    def test_handler_exception_does_not_crash(self):
        ch = WhatsAppBaileysChannel()
        bad_handler = MagicMock(side_effect=ValueError("boom"))
        ch.on_message(bad_handler)

        # Should not raise.
        ch._handle_bridge_event(
            {
                "type": "message",
                "jid": "j",
                "sender": "s",
                "text": "t",
                "message_id": "m",
            }
        )
        bad_handler.assert_called_once()


# ---------------------------------------------------------------------------
# Session state: logout, disconnect, QR and error transitions
# ---------------------------------------------------------------------------


class TestSessionStateTransitions:
    """The bridge protocol cannot be asked for state; only its events count."""

    def test_logged_out_event_sets_the_logout_flag(self):
        ch = WhatsAppBaileysChannel()
        ch._status = ChannelStatus.CONNECTED

        # The real bridge emits both events when Baileys reports loggedOut.
        ch._handle_bridge_event({"type": "status", "status": "disconnected"})
        ch._handle_bridge_event(
            {"type": "error", "message": "Logged out from WhatsApp"}
        )

        detail = ch.status_detail()
        assert detail["logged_out"] is True
        assert detail["error"] is True
        assert ch.status() == ChannelStatus.ERROR

    def test_a_plain_disconnect_is_not_an_expired_login(self):
        ch = WhatsAppBaileysChannel()
        ch._status = ChannelStatus.CONNECTED

        ch._handle_bridge_event({"type": "status", "status": "disconnected"})

        detail = ch.status_detail()
        assert detail["logged_out"] is False
        assert detail["error"] is False
        assert ch.status() == ChannelStatus.DISCONNECTED

    def test_a_generic_bridge_error_is_not_an_expired_login(self):
        ch = WhatsAppBaileysChannel()

        ch._handle_bridge_event(
            {"type": "error", "message": "Send failed: socket closed"}
        )

        detail = ch.status_detail()
        assert detail["error"] is True
        assert detail["logged_out"] is False

    def test_a_connected_event_clears_stale_state(self):
        ch = WhatsAppBaileysChannel()
        ch._handle_bridge_event({"type": "qr", "data": "2@qr"})
        ch._handle_bridge_event(
            {"type": "error", "message": "Logged out from WhatsApp"}
        )

        ch._handle_bridge_event({"type": "status", "status": "connected"})

        assert ch.status_detail() == {
            "status": "connected",
            "logged_out": False,
            "error": False,
            "qr_pending": False,
            "process": "none",
        }

    def test_qr_pending_is_not_a_session_and_is_not_exposed(self):
        ch = WhatsAppBaileysChannel()

        ch._handle_bridge_event({"type": "qr", "data": "2@runtime-secret"})

        detail = ch.status_detail()
        assert detail["qr_pending"] is True
        assert ch.status() != ChannelStatus.CONNECTED
        assert "runtime-secret" not in json.dumps(detail)
        # The raw QR stays on the channel attribute the QR flow already uses.
        assert ch._last_qr == "2@runtime-secret"

    def test_a_clean_disconnect_clears_transient_flags_but_keeps_a_logout(self):
        ch = WhatsAppBaileysChannel()
        ch._handle_bridge_event({"type": "qr", "data": "2@qr"})
        ch._handle_bridge_event({"type": "error", "message": "Send failed"})

        ch.disconnect()

        detail = ch.status_detail()
        assert detail["error"] is False
        assert detail["qr_pending"] is False
        assert detail["logged_out"] is False

        ch._handle_bridge_event(
            {"type": "error", "message": "Logged out from WhatsApp"}
        )
        ch.disconnect()
        # An invalidated login survives a shutdown: only a real login clears it.
        assert ch.status_detail()["logged_out"] is True

    def test_status_detail_never_carries_the_bridge_message(self):
        ch = WhatsAppBaileysChannel()
        ch._handle_bridge_event(
            {"type": "error", "message": "Send failed: 15551234567@s.whatsapp.net"}
        )

        assert "15551234567" not in json.dumps(ch.status_detail())
