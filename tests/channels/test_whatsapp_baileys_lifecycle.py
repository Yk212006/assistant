"""Bridge lifecycle: one process, one reader thread, no duplicate bridges.

The bridge subprocess keeps its own WhatsApp socket and retries that socket
itself, so an ``error`` event never means the process exited. These tests use a
fake process (no Node.js, no WhatsApp account, no QR login) to prove the
channel starts a bridge only when none is running, reaps one that really
exited, and never leaks a reader thread across restarts.
"""

from __future__ import annotations

import json
import queue
import threading
import time
from io import StringIO
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from openjarvis.channels._stubs import ChannelStatus
from openjarvis.channels.whatsapp_baileys import WhatsAppBaileysChannel

READER_THREAD_NAME = "whatsapp-baileys-reader"

CONNECTED = {"type": "status", "status": "connected"}
DISCONNECTED = {"type": "status", "status": "disconnected"}
ERROR = {"type": "error", "message": "Send failed: socket closed"}
LOGGED_OUT = {"type": "error", "message": "Logged out from WhatsApp"}


class _BridgeStdout:
    """A bridge stdout stand-in: lines arrive on demand, EOF closes the pipe.

    A real ``Popen.stdout`` blocks on ``read`` until the bridge writes or the
    process exits; this mimics both so the reader thread has the same
    lifetime as in production.
    """

    def __init__(self) -> None:
        self._lines: "queue.Queue[Any]" = queue.Queue()
        self._closed = threading.Event()

    def push(self, event: Dict[str, Any]) -> None:
        self._lines.put(json.dumps(event) + "\n")

    def close(self) -> None:
        self._closed.set()
        self._lines.put(None)

    def __iter__(self) -> "_BridgeStdout":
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


class _FakeProcess:
    """A fake bridge process that exits only when the test makes it exit."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.stdin = StringIO()
        self.stdout = _BridgeStdout()
        self.stderr = StringIO()
        self.returncode: int | None = None
        self.terminations = 0

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminations += 1
        self.returncode = 0
        # Terminating a real bridge closes its pipes, which ends the reader.
        self.stdout.close()

    def wait(self, timeout: float | None = None) -> int | None:
        return self.returncode

    def crash(self, code: int = 1) -> None:
        """Exit without being asked: the process died on its own."""
        self.returncode = code
        self.stdout.close()


@pytest.fixture
def bridge(monkeypatch, tmp_path):
    """A channel whose bridge setup and process creation are faked."""
    channel = WhatsAppBaileysChannel(auth_dir=str(tmp_path / "auth"))
    channel._runtime_dir = tmp_path
    spawned: List[_FakeProcess] = []

    def _popen(command, **kwargs):  # noqa: ANN001 - mirrors Popen's signature
        process = _FakeProcess(pid=1000 + len(spawned))
        spawned.append(process)
        return process

    monkeypatch.setattr(
        WhatsAppBaileysChannel, "_ensure_bridge", lambda self: tmp_path / "bridge.js"
    )
    monkeypatch.setattr("openjarvis.channels.whatsapp_baileys.subprocess.Popen", _popen)
    try:
        yield channel, spawned
    finally:
        channel.disconnect()


def _reader(channel: WhatsAppBaileysChannel) -> threading.Thread:
    """Return this channel's reader thread (exactly one is ever owned)."""
    thread = channel._reader_thread
    assert thread is not None
    assert thread.name == READER_THREAD_NAME
    return thread


def _wait_for(predicate, timeout: float = 3.0) -> bool:  # noqa: ANN001
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# ---------------------------------------------------------------------------
# An error event must not spawn a second bridge
# ---------------------------------------------------------------------------


def test_an_error_while_the_process_is_alive_does_not_spawn_another_bridge(
    bridge,
):
    channel, spawned = bridge

    channel.connect()
    assert len(spawned) == 1
    first = spawned[0]

    channel._handle_bridge_event(ERROR)
    assert channel.status() == ChannelStatus.ERROR

    # This is the send path: status is ERROR, so a naive connect() spawns.
    channel.connect()

    assert len(spawned) == 1
    assert channel._process is first
    # The live process is reused as-is; the reported error is not rewritten.
    assert channel.status() == ChannelStatus.ERROR


def test_a_transient_disconnect_does_not_spawn_a_second_bridge(bridge):
    channel, spawned = bridge

    channel.connect()
    channel._handle_bridge_event(DISCONNECTED)
    channel.connect()

    # The bridge reconnects its own socket after a transient close.
    assert len(spawned) == 1


def test_connect_is_idempotent_while_the_bridge_is_connected(bridge):
    channel, spawned = bridge

    channel.connect()
    channel._handle_bridge_event(CONNECTED)
    channel.connect()
    channel.connect()

    assert len(spawned) == 1
    assert _reader(channel).is_alive()


def test_connect_never_spawns_when_a_bridge_is_already_starting(bridge):
    channel, spawned = bridge

    channel.connect()
    assert channel.status() == ChannelStatus.CONNECTING
    channel.connect()

    assert len(spawned) == 1


# ---------------------------------------------------------------------------
# A bridge that really exited is replaced, once
# ---------------------------------------------------------------------------


def test_a_dead_bridge_is_restarted_without_keeping_its_reader(bridge):
    channel, spawned = bridge

    channel.connect()
    channel._handle_bridge_event(CONNECTED)
    old_reader = _reader(channel)
    spawned[0].crash()
    # The bridge closing its stdout ends the reader on its own.
    assert _wait_for(lambda: not old_reader.is_alive())

    channel.connect()

    assert len(spawned) == 2
    assert channel._process is spawned[1]
    assert channel.status() == ChannelStatus.CONNECTING
    assert not old_reader.is_alive()
    assert _reader(channel) is not old_reader
    assert _reader(channel).is_alive()


def test_a_bridge_that_exited_after_an_error_can_be_restarted(bridge):
    channel, spawned = bridge

    channel.connect()
    channel._handle_bridge_event(ERROR)
    old_reader = _reader(channel)
    spawned[0].crash()
    assert _wait_for(lambda: not old_reader.is_alive())

    channel.connect()

    assert len(spawned) == 2
    assert channel._process is spawned[1]
    assert not old_reader.is_alive()


def test_repeated_connect_calls_create_one_process(bridge):
    channel, spawned = bridge

    for _ in range(5):
        channel.connect()

    assert len(spawned) == 1
    assert _reader(channel).is_alive()


def test_concurrent_connect_calls_create_one_process(monkeypatch, tmp_path):
    channel = WhatsAppBaileysChannel(auth_dir=str(tmp_path / "auth"))
    channel._runtime_dir = tmp_path
    spawned: List[_FakeProcess] = []

    def _popen(command, **kwargs):  # noqa: ANN001 - mirrors Popen's signature
        process = _FakeProcess(pid=2000 + len(spawned))
        spawned.append(process)
        # Hold the lifecycle lock long enough for the other threads to reach it.
        time.sleep(0.05)
        return process

    monkeypatch.setattr(
        WhatsAppBaileysChannel, "_ensure_bridge", lambda self: tmp_path / "bridge.js"
    )
    monkeypatch.setattr("openjarvis.channels.whatsapp_baileys.subprocess.Popen", _popen)

    barrier = threading.Barrier(4)

    def _connect() -> None:
        barrier.wait()
        channel.connect()

    callers = [threading.Thread(target=_connect) for _ in range(4)]
    for thread in callers:
        thread.start()
    for thread in callers:
        thread.join(timeout=5.0)

    try:
        assert len(spawned) == 1
        assert _reader(channel).is_alive()
    finally:
        channel.disconnect()


# ---------------------------------------------------------------------------
# Shutdown and restart hygiene
# ---------------------------------------------------------------------------


def test_disconnect_and_reconnect_do_not_leak_reader_threads(bridge):
    channel, spawned = bridge
    readers: List[threading.Thread] = []

    for _ in range(3):
        channel.connect()
        channel._handle_bridge_event(CONNECTED)
        assert channel.status() == ChannelStatus.CONNECTED
        readers.append(_reader(channel))

        channel.disconnect()

        assert channel._process is None
        assert channel._reader_thread is None
        assert channel.status() == ChannelStatus.DISCONNECTED
        # Every generation's reader is joined, not just forgotten.
        assert [thread.is_alive() for thread in readers] == [False] * len(readers)

    assert len(spawned) == 3
    assert len(set(readers)) == 3
    assert [process.terminations for process in spawned] == [1, 1, 1]


def test_a_clean_shutdown_terminates_the_process_and_clears_transient_state(bridge):
    channel, spawned = bridge

    channel.connect()
    process = spawned[0]
    channel._handle_bridge_event({"type": "qr", "data": "2@qr"})
    channel._handle_bridge_event(ERROR)

    channel.disconnect()

    assert process.terminations == 1
    assert channel._process is None
    assert channel._reader_thread is None
    assert channel.status_detail() == {
        "status": "disconnected",
        "logged_out": False,
        "error": False,
        "qr_pending": False,
        "process": "none",
    }


def test_an_invalidated_login_survives_shutdown_and_restart(bridge):
    channel, _ = bridge

    channel.connect()
    channel._handle_bridge_event(DISCONNECTED)
    channel._handle_bridge_event(LOGGED_OUT)
    assert channel.status_detail()["logged_out"] is True

    channel.disconnect()
    assert channel.status_detail()["logged_out"] is True

    channel.connect()
    # Restarting the bridge does not re-authenticate the account.
    assert channel.status_detail()["logged_out"] is True
    assert channel.status() == ChannelStatus.CONNECTING

    channel._handle_bridge_event(CONNECTED)
    assert channel.status_detail()["logged_out"] is False


def test_a_failed_spawn_is_reported_and_leaves_no_process_behind(monkeypatch, tmp_path):
    channel = WhatsAppBaileysChannel(auth_dir=str(tmp_path / "auth"))
    channel._runtime_dir = tmp_path
    monkeypatch.setattr(
        WhatsAppBaileysChannel, "_ensure_bridge", lambda self: tmp_path / "bridge.js"
    )

    with patch(
        "openjarvis.channels.whatsapp_baileys.subprocess.Popen",
        side_effect=OSError("node vanished"),
    ):
        channel.connect()

    assert channel.status() == ChannelStatus.ERROR
    assert channel._process is None
    assert channel._reader_thread is None


# ---------------------------------------------------------------------------
# One consistent status snapshot
# ---------------------------------------------------------------------------


def test_status_snapshots_never_combine_connected_with_a_stale_flag():
    channel = WhatsAppBaileysChannel()
    stop = threading.Event()

    def _drive_bridge() -> None:
        while not stop.is_set():
            channel._handle_bridge_event(CONNECTED)
            channel._handle_bridge_event({"type": "qr", "data": "2@qr"})
            channel._handle_bridge_event(ERROR)
            channel._handle_bridge_event(LOGGED_OUT)

    writer = threading.Thread(target=_drive_bridge, daemon=True)
    writer.start()
    try:
        for _ in range(3000):
            detail = channel.status_detail()
            if detail["status"] == "connected":
                # The only state a successful login may report: no leftover
                # error, logout or QR flag from the previous event.
                assert detail == {
                    "status": "connected",
                    "logged_out": False,
                    "error": False,
                    "qr_pending": False,
                    "process": "none",
                }
            if detail["logged_out"] or detail["qr_pending"]:
                assert detail["status"] != "connected"
    finally:
        stop.set()
        writer.join(timeout=2.0)

    assert not writer.is_alive()


def test_an_unknown_status_from_the_snapshot_keeps_account_session_consistent(
    tmp_path,
):
    """``account_session`` reads status and flags from the same snapshot."""

    from openjarvis.nico.whatsapp import NicoWhatsApp

    class _Channel:
        def status(self) -> ChannelStatus:  # pragma: no cover - must not be used
            raise AssertionError("account_session should use the snapshot status")

        def status_detail(self) -> dict:
            return {
                "status": "connected",
                "logged_out": False,
                "error": False,
                "qr_pending": False,
            }

    service = NicoWhatsApp(
        _NicoConfig(),
        _BaileysConfig(tmp_path),
        channel_factory=lambda account: _Channel(),
    )
    service.channel_for("default")

    session = service.account_session("default")

    assert session["status"] == "connected"
    assert session["logged_out"] is False


# ---------------------------------------------------------------------------
# Status accuracy after an unexpected bridge exit
# ---------------------------------------------------------------------------


def test_a_process_that_exits_without_an_event_is_not_reported_connected(bridge):
    channel, spawned = bridge
    channel.connect()
    channel._handle_bridge_event(CONNECTED)

    # The bridge dies: no `disconnect` event, no error, nothing on stdout.
    spawned[0].crash()

    # A status query -- not a reconnect -- has to notice.
    assert channel.status() == ChannelStatus.DISCONNECTED
    detail = channel.status_detail()
    assert detail["status"] == "disconnected"
    assert detail["process"] == "exited"
    assert detail["error"] is False
    assert channel._process is None


def test_a_buffered_event_from_an_exited_generation_cannot_reinstate_connected(
    bridge,
):
    """A line the bridge wrote before dying is not a session after it died."""
    channel, spawned = bridge
    channel.connect()
    spawned[0].crash()
    # Confirming the exit demotes the status and clears the process reference.
    assert channel.status_detail()["process"] == "exited"

    # The reader thread can still drain whatever the dead bridge buffered.
    channel._handle_bridge_event(CONNECTED)
    channel._handle_bridge_event({"type": "qr", "data": "2@stale"})

    detail = channel.status_detail()
    assert detail["status"] == "disconnected"
    assert detail["process"] == "exited"
    assert detail["qr_pending"] is False
    assert channel.status() == ChannelStatus.DISCONNECTED

    # Why the generation ended is still recorded: a logout outlives its process.
    channel._handle_bridge_event(LOGGED_OUT)
    assert channel.status_detail()["logged_out"] is True

    # A new generation may claim a session again.
    channel.connect()
    channel._handle_bridge_event(CONNECTED)
    assert channel.status() == ChannelStatus.CONNECTED
    assert channel.status_detail()["process"] == "running"


def test_an_exiting_bridge_is_no_longer_reported_connecting(bridge):
    channel, spawned = bridge
    channel.connect()
    assert channel.status() == ChannelStatus.CONNECTING

    spawned[0].crash()

    assert channel.status_detail()["status"] == "disconnected"
    assert channel.status_detail()["process"] == "exited"


def test_a_process_that_exits_while_never_connected_reports_none(bridge):
    channel, _ = bridge

    # No bridge was ever started: nothing is claimed about a process.
    assert channel.status_detail()["process"] == "none"


def test_status_queries_never_restart_the_bridge(bridge):
    channel, spawned = bridge
    channel.connect()
    spawned[0].crash()

    for _ in range(5):
        assert channel.status() == ChannelStatus.DISCONNECTED
        assert channel.status_detail()["process"] == "exited"

    # Inspecting status is read-only: only an explicit connect() restarts.
    assert len(spawned) == 1
    channel.connect()
    assert len(spawned) == 2
    assert channel.status() == ChannelStatus.CONNECTING


def test_a_live_bridge_reporting_an_error_is_not_a_dead_process(bridge):
    channel, spawned = bridge
    channel.connect()
    channel._handle_bridge_event(CONNECTED)
    channel._handle_bridge_event(ERROR)

    detail = channel.status_detail()
    assert detail["status"] == "error"
    assert detail["process"] == "running"
    assert detail["error"] is True
    # A reported error is a bridge fact, never evidence that the process died.
    assert spawned[0].poll() is None
    assert channel._process is spawned[0]

    # When that same process later exits, the error is still named but the
    # process is no longer claimed to be running.
    spawned[0].crash()
    detail = channel.status_detail()
    assert detail["status"] == "error"
    assert detail["process"] == "exited"
    assert channel._process is None


def test_a_logout_survives_status_queries_after_the_process_exited(bridge):
    channel, spawned = bridge
    channel.connect()
    channel._handle_bridge_event(DISCONNECTED)
    channel._handle_bridge_event(LOGGED_OUT)
    spawned[0].crash()

    detail = channel.status_detail()
    assert detail["logged_out"] is True
    assert detail["process"] == "exited"

    # A restart does not re-authenticate the account.
    channel.connect()
    assert channel.status_detail()["logged_out"] is True
    channel._handle_bridge_event(CONNECTED)
    assert channel.status_detail()["logged_out"] is False


def test_reconciling_an_exited_bridge_keeps_reader_cleanup_safe(bridge):
    channel, spawned = bridge
    channel.connect()
    channel._handle_bridge_event(CONNECTED)
    reader = _reader(channel)
    spawned[0].crash()

    # The query reconciles without blocking on the reader thread.
    assert channel.status_detail()["process"] == "exited"
    assert channel._process is None
    assert channel._reader_thread in (None, reader)

    # The next connect() joins that generation and starts exactly one bridge.
    channel.connect()
    assert not reader.is_alive()
    assert len(spawned) == 2
    assert _reader(channel).is_alive()
    assert _reader(channel) is not reader


class _NicoConfig:
    whatsapp_enabled = True
    whatsapp_allow_groups = False
    whatsapp_allowlist = ""
    whatsapp_accounts: list = []


class _BaileysConfig:
    def __init__(self, tmp_path) -> None:  # noqa: ANN001
        self.auth_dir = str(tmp_path / "auth")
        self.assistant_name = "NICO"
        self.assistant_has_own_number = False


# ---------------------------------------------------------------------------
# Heartbeat: an idle bridge must stay visible, a dead one must not
# ---------------------------------------------------------------------------


def _record_status_writes(monkeypatch, interval: float = 0.02):
    import openjarvis.channels.whatsapp_baileys as whatsapp_baileys

    writes: List[Dict[str, Any]] = []

    def _write(*args: Any, **kwargs: Any) -> bool:
        writes.append(dict(kwargs))
        return True

    monkeypatch.setattr(
        whatsapp_baileys, "HEARTBEAT_INTERVAL_SECONDS", interval, raising=True
    )
    monkeypatch.setattr(whatsapp_baileys, "write_bridge_status", _write)
    return writes


def test_an_idle_bridge_keeps_publishing_its_shared_status(bridge, monkeypatch):
    channel, spawned = bridge
    writes = _record_status_writes(monkeypatch)

    channel.connect()

    # No state event ever arrives: only the heartbeat can refresh the file.
    assert _wait_for(lambda: len(writes) >= 3)
    assert channel._heartbeat_thread is not None
    assert channel._heartbeat_thread.name == "whatsapp-baileys-heartbeat"
    # An idle bridge is connecting, never "connected": a heartbeat must not
    # manufacture a healthy session that no status event ever reported.
    assert all(entry.get("state") != "connected" for entry in writes)
    assert all(entry.get("bridge_pid") == spawned[0].pid for entry in writes)


def test_the_heartbeat_stops_when_the_bridge_process_dies(bridge, monkeypatch):
    channel, spawned = bridge
    writes = _record_status_writes(monkeypatch)

    channel.connect()
    assert _wait_for(lambda: len(writes) >= 2)

    spawned[0].crash()
    assert _wait_for(lambda: channel.status() == ChannelStatus.DISCONNECTED)

    # The last beat published the demotion; nothing may publish health after.
    count = len(writes)
    time.sleep(0.1)
    assert len(writes) == count
    assert channel._heartbeat_thread is None


def test_a_clean_disconnect_stops_the_heartbeat(bridge, monkeypatch):
    channel, _spawned = bridge
    writes = _record_status_writes(monkeypatch)

    channel.connect()
    assert _wait_for(lambda: len(writes) >= 2)

    channel.disconnect()
    count = len(writes)
    time.sleep(0.1)

    assert len(writes) == count
    assert channel._heartbeat_thread is None
