"""WhatsAppBaileysChannel -- bidirectional WhatsApp messaging via Baileys protocol.

Spawns a Node.js subprocess that runs the Baileys bridge (JSON-line protocol
on stdio).  The bridge handles QR-code authentication, message sending, and
incoming-message forwarding.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from openjarvis.channels._stubs import (
    BaseChannel,
    ChannelHandler,
    ChannelMessage,
    ChannelStatus,
)
from openjarvis.core.events import EventBus, EventType
from openjarvis.core.paths import get_config_dir
from openjarvis.core.registry import ChannelRegistry

logger = logging.getLogger(__name__)

# Path to the bundled bridge shipped inside the package.
# In editable installs this lives next to this file; in wheel installs
# it is placed under _node_modules/ to avoid namespace package conflicts.
_BRIDGE_SRC = Path(__file__).resolve().parent / "whatsapp_baileys_bridge"
if not _BRIDGE_SRC.exists():
    _BRIDGE_SRC = (
        Path(__file__).resolve().parents[2]
        / "_node_modules"
        / "whatsapp_baileys_bridge"
    )

# Default runtime directory (npm install + auth state).
_DEFAULT_RUNTIME_DIR = get_config_dir() / "whatsapp_baileys_bridge"


@ChannelRegistry.register("whatsapp_baileys")
class WhatsAppBaileysChannel(BaseChannel):
    """Bidirectional WhatsApp channel using the Baileys protocol.

    Communicates with a Node.js bridge subprocess over JSON-line stdio.

    Parameters
    ----------
    auth_dir:
        Directory for Baileys auth state persistence.  Defaults to
        ``~/.openjarvis/whatsapp_baileys_bridge/auth``.
    assistant_name:
        Display name used by the assistant in conversations.
    assistant_has_own_number:
        If ``True`` the assistant has a dedicated WhatsApp number and will
        not filter out its own messages.
    bus:
        Optional event bus for publishing channel events.
    """

    channel_id = "whatsapp_baileys"

    def __init__(
        self,
        *,
        auth_dir: str = "",
        assistant_name: str = "Jarvis",
        assistant_has_own_number: bool = False,
        bus: Optional[EventBus] = None,
    ) -> None:
        self._auth_dir = auth_dir
        self._assistant_name = assistant_name
        self._assistant_has_own_number = assistant_has_own_number
        self._bus = bus
        self._handlers: List[ChannelHandler] = []
        self._status = ChannelStatus.DISCONNECTED
        self._process: Optional[subprocess.Popen] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._runtime_dir = _DEFAULT_RUNTIME_DIR
        self._last_qr: str = ""
        # Two locks with distinct jobs, always taken in this order:
        # * ``_lifecycle`` serialises connect/disconnect, so two callers can
        #   never race past the "is a bridge already running?" check and spawn
        #   two processes. It is held across subprocess work, never across
        #   ``_lock``.
        # * ``_lock`` guards the status flags and process/thread references so
        #   a reader gets one consistent snapshot. Its scope stays tiny: no
        #   blocking call, no process wait, no stdio I/O inside it.
        self._lifecycle_lock = threading.RLock()
        self._lock = threading.Lock()
        # Read-only session facts. The bridge reports "Logged out from
        # WhatsApp" as an error event; keeping only booleans (never the event
        # text, which can contain a JID) lets diagnostics distinguish an
        # expired login from an ordinary disconnection without leaking data.
        self._logged_out: bool = False
        self._bridge_error: bool = False
        self._qr_pending: bool = False
        # Set when a recorded bridge process is observed to have exited, so a
        # status snapshot can say "exited" instead of "not connected" after the
        # reference has been reconciled. Reset by a spawn and by a clean
        # shutdown, neither of which is a crash.
        self._last_bridge_exit: bool = False

    # -- bridge lifecycle -------------------------------------------------------

    def _ensure_bridge(self) -> Path:
        """Copy bundled bridge to runtime dir and run ``npm install`` if needed.

        Returns the path to ``dist/bridge.js``.

        Raises
        ------
        RuntimeError
            If ``node`` is not found on ``PATH``.
        """
        if shutil.which("node") is None:
            raise RuntimeError(
                "Node.js is required for WhatsAppBaileysChannel but 'node' "
                "was not found on PATH.  Install Node.js 22+ and try again."
            )

        runtime = self._runtime_dir
        runtime.mkdir(parents=True, exist_ok=True)

        # Copy package.json + dist/ from bundled source if not already present,
        # or if the bundled version is newer.
        pkg_dst = runtime / "package.json"
        pkg_src = _BRIDGE_SRC / "package.json"
        if pkg_src.exists() and (
            not pkg_dst.exists() or pkg_src.stat().st_mtime > pkg_dst.stat().st_mtime
        ):
            shutil.copy2(pkg_src, pkg_dst)

        dist_dst = runtime / "dist"
        dist_src = _BRIDGE_SRC / "dist"
        if dist_src.exists():
            if dist_dst.exists():
                shutil.rmtree(dist_dst)
            shutil.copytree(dist_src, dist_dst)

        # Run npm install if node_modules is missing. On Windows ``npm`` is a
        # .cmd shim that CreateProcess cannot launch by name, so resolve the
        # real path and route batch shims through cmd.exe.
        node_modules = runtime / "node_modules"
        if not node_modules.exists():
            logger.info("Running npm install in %s", runtime)
            npm = shutil.which("npm")
            if npm is None:
                raise RuntimeError(
                    "npm is required to install the WhatsApp bridge"
                    " dependencies but 'npm' was not found on PATH."
                )
            command = [npm, "install", "--production"]
            if os.name == "nt" and npm.lower().endswith((".cmd", ".bat")):
                command = [
                    os.environ.get("COMSPEC", "cmd.exe"),
                    "/d",
                    "/c",
                    npm,
                    "install",
                    "--production",
                ]
            subprocess.run(
                command,
                cwd=str(runtime),
                check=True,
                capture_output=True,
            )

        bridge_js = runtime / "dist" / "bridge.js"
        if not bridge_js.exists():
            raise RuntimeError(
                f"Bridge entry point not found at {bridge_js}.  "
                "Ensure the bridge TypeScript has been compiled."
            )
        return bridge_js

    # -- BaseChannel interface ---------------------------------------------------

    def connect(self) -> None:
        """Spawn the Node.js bridge subprocess and start the reader thread.

        Idempotent and single-owner: while the recorded process is still alive
        no second bridge is started, whatever status the bridge last reported.
        An ``ERROR`` event says the bridge's WhatsApp socket failed, not that
        its process exited -- the bridge retries that socket itself, so the
        live process is the recovery path. Only a process that has actually
        exited is reaped and replaced.
        """
        with self._lifecycle_lock:
            process = self._live_bridge()
            if process is not None:
                if self.status() == ChannelStatus.CONNECTED:
                    return
                logger.warning(
                    "WhatsApp Baileys bridge is still running (pid=%s); "
                    "refusing to start a second bridge",
                    getattr(process, "pid", "unknown"),
                )
                return

            try:
                bridge_js = self._ensure_bridge()
            except RuntimeError as exc:
                logger.error("Bridge setup failed: %s", exc)
                with self._lock:
                    self._status = ChannelStatus.ERROR
                return

            auth = self._auth_dir or str(self._runtime_dir / "auth")

            with self._lock:
                self._stop_event.clear()
                self._bridge_error = False
                self._qr_pending = False
                self._last_bridge_exit = False
                self._status = ChannelStatus.CONNECTING

            process = None
            try:
                process = subprocess.Popen(
                    ["node", str(bridge_js), "--auth-dir", auth],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                )
                reader = threading.Thread(
                    target=self._reader_loop,
                    name="whatsapp-baileys-reader",
                    daemon=True,
                )
                with self._lock:
                    self._process = process
                    self._reader_thread = reader
                reader.start()
                logger.info(
                    "WhatsApp Baileys bridge started (pid=%s)",
                    process.pid,
                )
            except Exception:
                # Never leave a half-started bridge behind: a process without a
                # reader would keep running while nothing drains its stdout.
                logger.exception("Failed to start bridge subprocess")
                with self._lock:
                    self._process = None
                    self._reader_thread = None
                    self._status = ChannelStatus.ERROR
                if process is not None:
                    try:
                        process.terminate()
                    except Exception:
                        logger.debug(
                            "Could not terminate the failed bridge", exc_info=True
                        )

    def disconnect(self) -> None:
        """Send disconnect command to the bridge and terminate the subprocess."""
        with self._lifecycle_lock:
            self._stop_event.set()
            with self._lock:
                process = self._process
                thread = self._reader_thread

            if process is not None and process.stdin is not None:
                try:
                    self._write_command({"type": "disconnect"}, process)
                except Exception:
                    logger.debug("Could not send disconnect command", exc_info=True)

            if process is not None:
                try:
                    process.terminate()
                    process.wait(timeout=5.0)
                except Exception:
                    logger.debug("Bridge process termination error", exc_info=True)

            self._join_reader(thread)

            # An explicit shutdown clears transient error/QR state. A logged-out
            # login is kept: disconnecting does not restore an invalidated
            # session.
            with self._lock:
                self._process = None
                self._reader_thread = None
                self._bridge_error = False
                self._qr_pending = False
                self._last_bridge_exit = False
                self._status = ChannelStatus.DISCONNECTED

    def _live_bridge(self) -> Optional[subprocess.Popen]:
        """Return the running bridge process, or ``None`` when a start is safe.

        A recorded process that has exited is dropped here (with its reader
        thread joined) so a restart never inherits a dead process or a thread
        from the previous generation. Call with ``_lifecycle_lock`` held.
        """
        with self._lock:
            process = self._process
            thread = self._reader_thread

        if process is None:
            self._join_reader(thread)
            with self._lock:
                if self._reader_thread is thread:
                    self._reader_thread = None
            return None

        if self._exit_code(process) is None:
            return process

        logger.info(
            "WhatsApp Baileys bridge process exited (pid=%s)",
            getattr(process, "pid", "unknown"),
        )
        self._mark_bridge_exited(process)
        self._join_reader(thread)
        with self._lock:
            if self._reader_thread is thread:
                self._reader_thread = None
        return None

    @staticmethod
    def _exit_code(process: Any) -> Optional[int]:
        """Return a recorded process's exit code, or ``None`` when unknown.

        Only a real integer exit code is treated as evidence that the process
        ended: a stand-in process that cannot report one is treated as running,
        because starting a second bridge on an unproven exit is exactly the
        duplicate this lifecycle guards against.
        """
        try:
            code = process.poll()
        except Exception:  # noqa: BLE001 - an unreadable process is not evidence
            return None
        return code if isinstance(code, int) else None

    def _mark_bridge_exited(self, process: Optional[subprocess.Popen]) -> bool:
        """Forget one exited bridge generation. Never starts or joins anything.

        A dead process is not a connection: ``CONNECTED`` and ``CONNECTING``
        are demoted, a pending QR scan stops being actionable, and the process
        reference is cleared. ``ERROR`` is kept because it names *why* the
        bridge stopped, and ``logged_out`` is kept because an invalidated login
        outlives the process that reported it.
        """
        with self._lock:
            if process is None or self._process is not process:
                return False
            self._process = None
            self._last_bridge_exit = True
            self._qr_pending = False
            thread = self._reader_thread
            if thread is not None and not thread.is_alive():
                # Still running? Keep the reference so the lifecycle path can
                # join it; dropping a live thread would lose track of it.
                self._reader_thread = None
            if self._status in (ChannelStatus.CONNECTED, ChannelStatus.CONNECTING):
                self._status = ChannelStatus.DISCONNECTED
            return True

    def _reconcile_status(self) -> None:
        """Demote a status whose bridge process has already exited.

        Status queries are read-only: this only observes ``poll()`` on the
        process already recorded -- outside the state lock, since it is a
        syscall -- and never connects, restarts, joins, opens credentials or
        starts a login. A live process, including one that reported an error,
        is left exactly as the bridge described it.
        """
        with self._lock:
            process = self._process
        if process is None or self._exit_code(process) is None:
            return
        self._mark_bridge_exited(process)

    @staticmethod
    def _join_reader(thread: Optional[threading.Thread]) -> None:
        """Wait briefly for a reader thread; never join the calling thread."""
        if thread is None or thread is threading.current_thread():
            return
        if thread.ident is None:  # never started
            return
        thread.join(timeout=5.0)
        if thread.is_alive():  # pragma: no cover - bounds a stuck pipe
            logger.debug("WhatsApp Baileys reader thread did not finish")

    def send(
        self,
        channel: str,
        content: str,
        *,
        conversation_id: str = "",
        metadata: Dict[str, Any] | None = None,
    ) -> bool:
        """Send a message to a WhatsApp JID via the bridge subprocess."""
        with self._lock:
            process = self._process
            status = self._status
        if process is None or status != ChannelStatus.CONNECTED:
            logger.warning("Cannot send: bridge not connected")
            return False

        try:
            self._write_command(
                {
                    "type": "send",
                    "jid": channel,
                    "text": content,
                },
                process,
            )
            self._publish_sent(channel, content, conversation_id)
            return True
        except Exception:
            logger.debug("WhatsApp Baileys send failed", exc_info=True)
            return False

    def status(self) -> ChannelStatus:
        """Return the current connection status.

        Read-only: a bridge process that exited without a ``disconnect`` event
        is reconciled here, so a crashed bridge is never reported as
        ``CONNECTED`` or ``CONNECTING``. Nothing is spawned or restarted.
        """
        self._reconcile_status()
        with self._lock:
            return self._status

    def status_detail(self) -> Dict[str, Any]:
        """Return the bridge's session state as coarse, log-safe facts.

        ``connected`` in ``status()`` means the bridge reported an open,
        authenticated session. These extra booleans separate an expired login
        (``logged_out``) from a plain disconnection and from a pending QR
        login. ``process`` separates the two ways a session can be unusable
        while the status still says ``error``: ``running`` (the bridge is alive
        and reported an error), ``exited`` (its process is gone) and ``none``
        (no bridge was started in this process). No message text, JID or
        credential is ever returned.
        """
        self._reconcile_status()
        # One lock acquisition: a status read separately from its flags could
        # report a combination the bridge never entered (say ``connected`` with
        # the error flag still set from the previous event).
        with self._lock:
            if self._process is not None:
                bridge_process = "running"
            elif self._last_bridge_exit:
                bridge_process = "exited"
            else:
                bridge_process = "none"
            return {
                "status": str(getattr(self._status, "value", self._status)),
                "logged_out": self._logged_out,
                "error": self._bridge_error,
                "qr_pending": self._qr_pending,
                "process": bridge_process,
            }

    def list_channels(self) -> List[str]:
        """Return available channel identifiers."""
        return ["whatsapp_baileys"]

    def on_message(self, handler: ChannelHandler) -> None:
        """Register a callback for incoming messages."""
        self._handlers.append(handler)

    # -- internal helpers -------------------------------------------------------

    def _write_command(
        self,
        cmd: Dict[str, Any],
        process: Optional[subprocess.Popen] = None,
    ) -> None:
        """Write a JSON-line command to a bridge's stdin.

        The target process is passed in when the caller already owns a
        snapshot, so a concurrent reconnect cannot swap it mid-call. The write
        itself happens outside the state lock: stdio can block.
        """
        target = process
        if target is None:
            with self._lock:
                target = self._process
        if target is None or target.stdin is None:
            raise RuntimeError("Bridge process not running")
        line = json.dumps(cmd, separators=(",", ":")) + "\n"
        target.stdin.write(line)
        target.stdin.flush()

    def _reader_loop(self) -> None:
        """Background thread: read JSON lines from bridge stdout."""
        with self._lock:
            proc = self._process
        if proc is None or proc.stdout is None:
            return

        try:
            for raw_line in proc.stdout:
                if self._stop_event.is_set():
                    break

                line = raw_line.strip()
                if not line:
                    continue

                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug("Non-JSON line from bridge: %s", line)
                    continue

                self._handle_bridge_event(event)
        except Exception:
            if not self._stop_event.is_set():
                logger.debug("Reader loop error", exc_info=True)
                with self._lock:
                    self._status = ChannelStatus.ERROR

    def _handle_bridge_event(self, event: Dict[str, Any]) -> None:
        """Dispatch a single JSON event from the bridge."""
        event_type = event.get("type", "")

        if event_type == "status":
            new_status = event.get("status", "")
            if new_status == "connected":
                # Clear the stale flags *and* publish CONNECTED under one lock:
                # this handler runs on the reader thread while
                # ``status_detail()`` reads from others, so a reader must never
                # observe CONNECTED together with an old logged-out flag.
                with self._lock:
                    if self._process is None and self._last_bridge_exit:
                        # The reader can still drain lines the bridge wrote just
                        # before it died. That generation is gone, so no process
                        # is left to honour a session claim: keeping it would be
                        # exactly the stale CONNECTED the status reconcile removes.
                        logger.debug("Ignoring a connected event from an exited bridge")
                        return
                    self._logged_out = False
                    self._bridge_error = False
                    self._qr_pending = False
                    self._status = ChannelStatus.CONNECTED
                logger.info("WhatsApp Baileys bridge connected")
            elif new_status == "disconnected":
                with self._lock:
                    self._status = ChannelStatus.DISCONNECTED

        elif event_type == "qr":
            with self._lock:
                if self._process is None and self._last_bridge_exit:
                    # A QR code from a dead generation cannot be scanned, and an
                    # exited bridge clears ``qr_pending`` for the same reason.
                    logger.debug("Ignoring a QR event from an exited bridge")
                    return
                self._last_qr = event.get("data", "")
                self._qr_pending = True
            logger.info("WhatsApp QR code received -- scan to authenticate")

        elif event_type == "message":
            cm = ChannelMessage(
                channel="whatsapp_baileys",
                sender=event.get("sender", ""),
                content=event.get("text", ""),
                message_id=event.get("message_id", ""),
                conversation_id=event.get("jid", ""),
            )
            for handler in self._handlers:
                try:
                    handler(cm)
                except Exception:
                    logger.exception("WhatsApp Baileys handler error")
            if self._bus is not None:
                self._bus.publish(
                    EventType.CHANNEL_MESSAGE_RECEIVED,
                    {
                        "channel": cm.channel,
                        "sender": cm.sender,
                        "content": cm.content,
                        "message_id": cm.message_id,
                    },
                )

        elif event_type == "error":
            message = str(event.get("message", "") or "")
            with self._lock:
                self._bridge_error = True
                # The bridge emits this exact reason when WhatsApp invalidated
                # the login; that is an expired session, not a transient
                # outage. Only the boolean is kept, never the message.
                if "logged out" in message.lower():
                    self._logged_out = True
                self._status = ChannelStatus.ERROR
            logger.error("Bridge error: %s", message or "unknown")

    def _publish_sent(self, channel: str, content: str, conversation_id: str) -> None:
        """Publish a CHANNEL_MESSAGE_SENT event on the bus."""
        if self._bus is not None:
            self._bus.publish(
                EventType.CHANNEL_MESSAGE_SENT,
                {
                    "channel": channel,
                    "content": content,
                    "conversation_id": conversation_id,
                },
            )


__all__ = ["WhatsAppBaileysChannel"]
