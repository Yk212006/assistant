"""WhatsAppBaileysChannel -- bidirectional WhatsApp messaging via Baileys protocol.

Spawns a Node.js subprocess that runs the Baileys bridge (JSON-line protocol
on stdio).  The bridge handles QR-code authentication, message sending, and
incoming-message forwarding.

Protocol
--------
Commands are JSON lines on stdin, events are JSON lines on stdout. A command
that has an outcome carries a unique correlation id and the bridge answers with
that id, so a result can never be attributed to the wrong request:

``{"type":"send","client_id":"<id>","jid":"<jid>","text":"<text>"}``
    answered by ``{"type":"send_ack","client_id":"<id>","message_id":"<id>"}``
    or ``{"type":"send_nack","client_id":"<id>","code":"<class>","message":"..."}``

``{"type":"status","request_id":"<id>"}``
    answered by ``{"type":"status_result","request_id":"<id>","state":
    "connected"|"connecting"|"disconnected"|"error","logged_out":bool}``

``{"type":"disconnect"}``
    no reply; the bridge closes the socket and exits.

A send is only reported as sent once its positive acknowledgement arrives. A
timeout is reported as *uncertain*, never as success: the bridge may have
accepted the message and lost the acknowledgement.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from openjarvis.channels._stubs import (
    BaseChannel,
    ChannelHandler,
    ChannelMessage,
    ChannelStatus,
)
from openjarvis.channels.bridge_ownership import (
    STATE_CONNECTED,
    STATE_CONNECTING,
    STATE_DISCONNECTED,
    STATE_ERROR,
    AuthDirLock,
    clear_bridge_status,
    describe_owner,
    write_bridge_status,
)
from openjarvis.channels.whatsapp_safety import sanitize, sanitize_error_code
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

#: A QR code is only useful until WhatsApp rotates it. Keeping it longer would
#: leave a live login token in memory after the window it could be scanned in.
QR_TTL_SECONDS = 60.0

# Reachability outcomes for an outbound send.
SEND_SENT = "sent"
SEND_FAILED = "failed"
SEND_UNCERTAIN = "uncertain"
SEND_NOT_CONNECTED = "not-connected"

#: How long a send waits for its acknowledgement. Baileys' own send is bounded
#: by the socket, so a longer wait only delays the scheduler's retry decision.
SEND_ACK_TIMEOUT = 30.0
#: A status query answers immediately unless the bridge is wedged; waiting
#: longer than this only delays a `connect()` that is going to fail anyway.
STATUS_TIMEOUT = 1.0

#: How often a running bridge republishes its shared status while idle. The
#: status file is only trusted for ``STATUS_TTL_SECONDS`` (90s), so a healthy
#: but quiet bridge must refresh it well within that window or every other
#: process would read "unknown" and report a working bridge as missing.
HEARTBEAT_INTERVAL_SECONDS = 30.0


class BridgeSetupError(RuntimeError):
    """A bridge could not be prepared. ``kind`` is a stable classification."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True, slots=True)
class SendResult:
    """The outcome of one bridge send.

    ``status`` separates a confirmed send from a failed one and from an
    *uncertain* one: a send whose acknowledgement never arrived may still have
    reached the recipient, so it must not be retried blindly.
    """

    ok: bool
    status: str
    message_id: str = ""
    code: str = ""
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "message_id": self.message_id,
            "code": self.code,
            "detail": self.detail,
        }


@dataclass(slots=True)
class _PendingRequest:
    """One command awaiting its correlated reply."""

    types: frozenset[str]
    generation: int
    event: threading.Event
    payload: Optional[Dict[str, Any]] = None


@dataclass(frozen=True, slots=True)
class _Reply:
    """Internal exchange result: ``reply``, ``timeout``, ``closed`` or ``write``."""

    kind: str
    event: Dict[str, Any]


_REPLY_TYPES = frozenset({"send_ack", "send_nack", "status_result"})


@ChannelRegistry.register("whatsapp_baileys")
class WhatsAppBaileysChannel(BaseChannel):
    """Bidirectional WhatsApp channel using the Baileys protocol.

    Communicates with a Node.js bridge subprocess over JSON-line stdio.

    Parameters
    ----------
    auth_dir:
        Directory for Baileys auth state persistence.  Defaults to
        ``~/.openjarvis/whatsapp_baileys_bridge/auth``. It is exclusively
        owned: a second process that tries to bridge the same directory is
        refused rather than allowed to invalidate the login.
    assistant_name:
        Display name used by the assistant in conversations.
    assistant_has_own_number:
        If ``True`` the assistant has a dedicated WhatsApp number and will
        not filter out its own messages.
    bus:
        Optional event bus for publishing channel events.
    role:
        Why this process owns the bridge (``serve``, ``cli``, ``test``). Only
        recorded in the ownership lock, for diagnostics.
    """

    channel_id = "whatsapp_baileys"

    def __init__(
        self,
        *,
        auth_dir: str = "",
        assistant_name: str = "Jarvis",
        assistant_has_own_number: bool = False,
        bus: Optional[EventBus] = None,
        role: str = "serve",
    ) -> None:
        self._auth_dir = auth_dir
        self._assistant_name = assistant_name
        self._assistant_has_own_number = assistant_has_own_number
        self._bus = bus
        self._role = role
        self._handlers: List[ChannelHandler] = []
        self._status = ChannelStatus.DISCONNECTED
        self._process: Optional[subprocess.Popen] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        # Periodic status publisher for an idle bridge. Without it the shared
        # status file only changes on state transitions, so a connected but
        # silent bridge ages past the reader's TTL and looks like no bridge at
        # all. The thread belongs to one generation and stops with it.
        self._heartbeat_thread: Optional[threading.Thread] = None
        self._heartbeat_stop = threading.Event()
        self._runtime_dir = _DEFAULT_RUNTIME_DIR
        self._last_qr: str = ""
        self._qr_deadline: Optional[float] = None
        # Two locks with distinct jobs, always taken in this order:
        # * ``_lifecycle`` serialises connect/disconnect, so two callers can
        #   never race past the "is a bridge already running?" check and spawn
        #   two processes. It is held across subprocess work, never across
        #   ``_lock``, and never across package installation.
        # * ``_lock`` guards the status flags and process/thread references so
        #   a reader gets one consistent snapshot. Its scope stays tiny: no
        #   blocking call, no process wait, no stdio I/O inside it.
        self._lifecycle_lock = threading.RLock()
        self._lock = threading.Lock()
        # A slow ``npm ci`` must not serialise two connects behind the
        # lifecycle lock: installation is guarded by its own lock instead.
        self._setup_lock = threading.Lock()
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
        # Every spawned bridge is one generation. A reader belongs to exactly
        # one generation, and an event from any other generation is discarded:
        # that is what stops a late ``connected`` line from a finished bridge
        # resurrecting a session nobody owns any more.
        self._generation: int = 0
        # Correlated command replies, keyed by client_id/request_id.
        self._pending: Dict[str, _PendingRequest] = {}
        # The auth-directory lock this process holds while it owns a bridge.
        self._owner: Optional[AuthDirLock] = None
        self._last_connected_at: Optional[float] = None

    # -- bridge lifecycle -------------------------------------------------------

    def _auth_path(self) -> str:
        """Return the auth directory this channel would own."""
        return self._auth_dir or str(self._runtime_dir / "auth")

    def _ensure_bridge(self) -> Path:
        """Prepare the runtime bridge directory and return ``dist/bridge.js``.

        The work is idempotent and skipped when it is already up to date:
        copying ``dist`` wholesale and running ``npm ci`` on every connection
        made a reconnect needlessly slow and could fail offline for no reason.

        Raises
        ------
        BridgeSetupError
            With ``kind`` set to one of ``node-missing``, ``npm-missing``,
            ``install-failed``, ``copy-failed`` or ``entry-point-missing``.
        """
        if shutil.which("node") is None:
            raise BridgeSetupError(
                "node-missing",
                "Node.js is required for WhatsAppBaileysChannel but 'node' "
                "was not found on PATH.  Install Node.js 22+ and try again.",
            )

        with self._setup_lock:
            runtime = self._runtime_dir
            try:
                runtime.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise BridgeSetupError(
                    "copy-failed",
                    f"The WhatsApp bridge runtime directory cannot be created: "
                    f"{type(exc).__name__}.",
                ) from exc

            for name in ("package.json", "package-lock.json"):
                source = _BRIDGE_SRC / name
                target = runtime / name
                if not source.is_file():
                    continue
                try:
                    if (
                        not target.is_file()
                        or source.stat().st_mtime > target.stat().st_mtime
                    ):
                        shutil.copy2(source, target)
                except OSError as exc:
                    raise BridgeSetupError(
                        "copy-failed",
                        f"The WhatsApp bridge {name} could not be copied: "
                        f"{type(exc).__name__}.",
                    ) from exc

            try:
                self._sync_bridge_dist(runtime)
                self._sync_bridge_source(runtime)
            except OSError as exc:
                raise BridgeSetupError(
                    "copy-failed",
                    f"The WhatsApp bridge build could not be copied: "
                    f"{type(exc).__name__}.",
                ) from exc

            if self._install_needed(runtime):
                self._install_bridge(runtime)

            bridge_js = runtime / "dist" / "bridge.js"
            if not bridge_js.is_file():
                # A source distribution may not carry the compiled build (the
                # repository ignores ``dist/``). Compiling from the shipped
                # TypeScript with the already-installed compiler keeps a fresh
                # checkout usable without network access.
                self._build_bridge(runtime)
            if not bridge_js.is_file():
                raise BridgeSetupError(
                    "entry-point-missing",
                    "The WhatsApp bridge entry point is missing from the"
                    " runtime directory (dist/bridge.js). Reinstall the"
                    " package so the compiled bridge ships with it.",
                )
            return bridge_js

    @staticmethod
    def _sync_bridge_dist(runtime: Path) -> None:
        """Copy changed files from the bundled build into the runtime build."""
        source = _BRIDGE_SRC / "dist"
        if not source.is_dir():
            return
        target = runtime / "dist"
        target.mkdir(parents=True, exist_ok=True)
        for item in source.rglob("*"):
            if not item.is_file():
                continue
            destination = target / item.relative_to(source)
            if destination.is_file() and (
                destination.stat().st_mtime >= item.stat().st_mtime
            ):
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, destination)

    @staticmethod
    def _sync_bridge_source(runtime: Path) -> None:
        """Copy the TypeScript source so a missing build can be compiled."""
        for name in ("tsconfig.json",):
            source = _BRIDGE_SRC / name
            if not source.is_file():
                continue
            destination = runtime / name
            if destination.is_file() and (
                destination.stat().st_mtime >= source.stat().st_mtime
            ):
                continue
            shutil.copy2(source, destination)
        source = _BRIDGE_SRC / "src"
        if not source.is_dir():
            return
        target = runtime / "src"
        target.mkdir(parents=True, exist_ok=True)
        for item in source.rglob("*.ts"):
            destination = target / item.relative_to(source)
            if destination.is_file() and (
                destination.stat().st_mtime >= item.stat().st_mtime
            ):
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, destination)

    @staticmethod
    def _build_bridge(runtime: Path) -> None:
        """Compile the bridge from its TypeScript when no build shipped."""
        compiler = runtime / "node_modules" / "typescript" / "bin" / "tsc"
        source = runtime / "src" / "bridge.ts"
        if not compiler.is_file() or not source.is_file():
            return
        logger.info("Compiling the WhatsApp bridge in %s", runtime)
        try:
            completed = subprocess.run(
                ["node", str(compiler)],
                cwd=str(runtime),
                check=False,
                capture_output=True,
                text=True,
            )
        except OSError as exc:
            raise BridgeSetupError(
                "build-failed",
                f"The WhatsApp bridge could not be compiled: {type(exc).__name__}.",
            ) from exc
        if completed.returncode != 0:
            detail = sanitize((completed.stderr or "").strip().splitlines()[-1:])
            raise BridgeSetupError(
                "build-failed",
                "Compiling the WhatsApp bridge failed"
                + (f" ({detail})" if detail else "")
                + ".",
            )

    @staticmethod
    def _install_needed(runtime: Path) -> bool:
        """Return whether the installed dependencies are absent or stale."""
        modules = runtime / "node_modules"
        if not modules.is_dir():
            return True
        marker = modules / ".package-lock.json"
        lock = runtime / "package-lock.json"
        if not lock.is_file():
            # Without a lockfile there is nothing to compare against; the
            # presence of node_modules is the only signal available.
            return False
        if not marker.is_file():
            return True
        return lock.stat().st_mtime > marker.stat().st_mtime

    def _install_bridge(self, runtime: Path) -> None:
        """Install bridge dependencies exactly as the lockfile records them."""
        npm = shutil.which("npm")
        if npm is None:
            raise BridgeSetupError(
                "npm-missing",
                "npm is required to install the WhatsApp bridge dependencies"
                " but 'npm' was not found on PATH.",
            )
        # ``npm ci`` removes node_modules and installs strictly from the
        # lockfile, which is what makes two installs reproducible. ``npm
        # install`` is only the fallback when no lockfile shipped.
        has_lock = (runtime / "package-lock.json").is_file()
        args = ["ci", "--omit=dev"] if has_lock else ["install", "--production"]
        command = [npm, *args]
        if os.name == "nt" and npm.lower().endswith((".cmd", ".bat")):
            # Windows ``npm`` is a batch shim that CreateProcess cannot launch
            # by name, so route it through the command interpreter.
            command = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", *command]
        logger.info("Installing WhatsApp bridge dependencies in %s", runtime)
        try:
            completed = subprocess.run(
                command,
                cwd=str(runtime),
                check=False,
                capture_output=True,
                text=True,
            )
        except OSError as exc:
            raise BridgeSetupError(
                "install-failed",
                f"The WhatsApp bridge dependency install could not start: "
                f"{type(exc).__name__}.",
            ) from exc
        if completed.returncode != 0:
            detail = sanitize((completed.stderr or "").strip().splitlines()[-1:])
            raise BridgeSetupError(
                "install-failed",
                "Installing the WhatsApp bridge dependencies failed"
                + (f" ({detail})" if detail else "")
                + ".",
            )

    # -- BaseChannel interface ---------------------------------------------------

    def connect(self) -> None:
        """Spawn the Node.js bridge subprocess and start the reader thread.

        Single-owner and fail-closed. While the recorded process is alive no
        second bridge is started; instead the live bridge is *asked* for its
        real socket state, which is the supported way out of a reported error.
        A bridge that answers ``connected`` clears the error state, one that
        answers ``disconnected`` has its own reconnect loop, and an unanswered
        or failing bridge keeps an accurate error.
        """
        with self._lifecycle_lock:
            process = self._live_bridge()
            if process is not None:
                if self.status() == ChannelStatus.CONNECTED:
                    return
                # Only a bridge that reported an *error* needs asking: a
                # connecting or disconnected bridge owns that transition
                # itself, and querying it would just delay the caller.
                with self._lock:
                    wedged = self._status == ChannelStatus.ERROR
                if wedged and self._recover_live_bridge(process):
                    return
                logger.warning(
                    "WhatsApp Baileys bridge is still running (pid=%s); "
                    "refusing to start a second bridge",
                    getattr(process, "pid", "unknown"),
                )
                return

        # Setup copies files and may install dependencies: do it outside the
        # lifecycle lock so a slow install cannot block disconnect/status.
        try:
            bridge_js = self._ensure_bridge()
        except BridgeSetupError as exc:
            logger.error(
                "WhatsApp bridge setup failed (%s): %s", exc.kind, sanitize(exc)
            )
            self._fail_startup(f"setup-{exc.kind}")
            return
        except Exception as exc:  # noqa: BLE001 - never leak a setup exception
            logger.error(
                "WhatsApp bridge setup failed unexpectedly: %s", type(exc).__name__
            )
            self._fail_startup("setup-unexpected")
            return

        auth = self._auth_path()
        with self._lifecycle_lock:
            if self._live_bridge() is not None:
                # Another caller won the race while setup ran.
                return
            if self._owner is None or not self._owner.held:
                # Ownership is taken once and kept across generations of this
                # channel: a crash-and-restart of the same process is not a
                # second owner, while another process (or another channel in
                # this process) is refused outright.
                owner = AuthDirLock(auth, role=self._role)
                if not owner.acquire():
                    holder = describe_owner(auth)
                    logger.warning(
                        "Refusing to start a second WhatsApp bridge for this"
                        " auth directory: it is already owned by pid %s",
                        holder.get("pid") or "unknown",
                    )
                    self._fail_startup("owned-elsewhere")
                    return
                self._owner = owner

            with self._lock:
                self._stop_event.clear()
                self._bridge_error = False
                self._qr_pending = False
                self._last_qr = ""
                self._qr_deadline = None
                self._last_bridge_exit = False
                self._generation += 1
                generation = self._generation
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
                    args=(generation,),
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
                self._publish_shared_status()
                self._start_heartbeat(generation)
            except Exception:
                # Never leave a half-started bridge behind: a process without a
                # reader would keep running while nothing drains its stdout.
                logger.exception("Failed to start bridge subprocess")
                with self._lock:
                    self._process = None
                    self._reader_thread = None
                    self._bridge_error = True
                    self._status = ChannelStatus.ERROR
                if process is not None:
                    try:
                        process.terminate()
                    except Exception:
                        logger.debug(
                            "Could not terminate the failed bridge", exc_info=True
                        )
                self._release_ownership()

    def _fail_startup(self, code: str) -> None:
        """Record a startup failure accurately (no process, error status)."""
        with self._lock:
            self._process = None
            self._reader_thread = None
            self._bridge_error = True
            self._qr_pending = False
            self._last_qr = ""
            self._qr_deadline = None
            self._status = ChannelStatus.ERROR
        logger.debug("WhatsApp bridge startup failed: %s", sanitize_error_code(code))

    def _recover_live_bridge(self, process: subprocess.Popen) -> bool:
        """Ask a live bridge for its real state and reconcile the channel.

        Read-only with respect to processes: nothing is spawned, reaped or
        joined. Only a genuine ``connected`` answer clears the error state; a
        timeout or an unknown answer leaves it in place.
        """
        request_id = uuid.uuid4().hex
        reply = self._exchange(
            {"type": "status", "request_id": request_id},
            request_id,
            frozenset({"status_result"}),
            STATUS_TIMEOUT,
            process,
        )
        if reply.kind != "reply":
            logger.debug(
                "The live WhatsApp bridge did not answer a status query (%s)",
                reply.kind,
            )
            return False
        state = str(reply.event.get("state") or "").strip().lower()
        logged_out = bool(reply.event.get("logged_out"))
        if state == STATE_CONNECTED:
            self._apply_connected()
            logger.info("WhatsApp Baileys bridge reported a live session")
            return True
        if state == STATE_CONNECTING:
            with self._lock:
                self._status = ChannelStatus.CONNECTING
                self._bridge_error = False
            return True
        if state == STATE_DISCONNECTED:
            with self._lock:
                self._status = ChannelStatus.DISCONNECTED
                self._bridge_error = False
                if logged_out:
                    self._logged_out = True
            self._publish_shared_status()
            return True
        logger.debug("The live WhatsApp bridge reported state %s", sanitize(state))
        return False

    def disconnect(self) -> None:
        """Send disconnect command to the bridge and terminate the subprocess."""
        with self._lifecycle_lock:
            self._stop_event.set()
            # Stop the heartbeat before the shutdown transition: a beat that
            # landed after the final state was published would rewrite the
            # status file with stale state.
            with self._lock:
                process = self._process
                thread = self._reader_thread
                # Invalidate the generation first: any line the old reader
                # drains from here on is stale by definition and cannot touch
                # the state a fresh generation will own.
                self._generation += 1
                self._fail_pending_locked("disconnect")

            self._stop_heartbeat()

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
                self._last_qr = ""
                self._qr_deadline = None
                self._last_bridge_exit = False
                self._status = ChannelStatus.DISCONNECTED
            self._release_ownership()

    def _start_heartbeat(self, generation: int) -> None:
        """Start periodic status publishing for one live bridge generation.

        Event-only publishing leaves a healthy idle bridge invisible after
        ``STATUS_TTL_SECONDS``. The heartbeat keeps a live session visible and
        stops the moment its process is gone, so it can never make a dead
        bridge look healthy.
        """
        self._stop_heartbeat()
        with self._lock:
            process = self._process
            stop = threading.Event()
            thread = threading.Thread(
                target=self._heartbeat_loop,
                args=(generation, stop),
                name="whatsapp-baileys-heartbeat",
                daemon=True,
            )
            self._heartbeat_stop = stop
            self._heartbeat_thread = thread
        if process is None:
            return
        thread.start()

    def _stop_heartbeat(self) -> None:
        """Stop the heartbeat thread and wait briefly for it to finish."""
        with self._lock:
            stop = self._heartbeat_stop
            thread = self._heartbeat_thread
            # Replace both fields under the lock so a concurrent start cannot
            # attach the new generation's thread to the old stop event.
            self._heartbeat_stop = threading.Event()
            self._heartbeat_thread = None
        stop.set()
        self._join_reader(thread)

    def _heartbeat_loop(self, generation: int, stop: threading.Event) -> None:
        """Republish the shared status while this generation's process lives."""
        while not stop.wait(HEARTBEAT_INTERVAL_SECONDS):
            with self._lock:
                if generation != self._generation:
                    return
                process = self._process
            if process is None:
                return
            if self._exit_code(process) is not None:
                # Publish the demotion now: leaving the last beat in place
                # would keep a crashed bridge looking healthy for a full TTL.
                self._mark_bridge_exited(process)
                return
            self._publish_shared_status()

    def _release_ownership(self) -> None:
        """Drop the auth-directory lock and the shared status file."""
        auth = self._auth_path()
        owner = self._owner
        self._owner = None
        if owner is not None:
            owner.release()
        clear_bridge_status(auth)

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
            self._last_qr = ""
            self._qr_deadline = None
            thread = self._reader_thread
            if thread is not None and not thread.is_alive():
                # Still running? Keep the reference so the lifecycle path can
                # join it; dropping a live thread would lose track of it.
                self._reader_thread = None
            if self._status in (ChannelStatus.CONNECTED, ChannelStatus.CONNECTING):
                self._status = ChannelStatus.DISCONNECTED
        self._publish_shared_status()
        # No process means no heartbeat: stop it here so a exited bridge does
        # not keep a daemon thread alive until the next interval.
        self._stop_heartbeat()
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

    # -- sending ----------------------------------------------------------------

    def send(
        self,
        channel: str,
        content: str,
        *,
        conversation_id: str = "",
        metadata: Dict[str, Any] | None = None,
    ) -> bool:
        """Send a message to a WhatsApp JID and report the acknowledged result."""
        return self.send_detailed(
            channel, content, conversation_id=conversation_id, metadata=metadata
        ).ok

    def send_detailed(
        self,
        channel: str,
        content: str,
        *,
        conversation_id: str = "",
        metadata: Dict[str, Any] | None = None,
    ) -> SendResult:
        """Send one message and wait for the bridge's correlated answer.

        Success is only reported for a positive acknowledgement. A missing
        acknowledgement is *uncertain*: the bridge may have delivered the
        message and lost the reply, so the caller must not retry it blindly.
        """
        with self._lock:
            process = self._process
            status = self._status
        if process is None or status != ChannelStatus.CONNECTED:
            logger.warning("Cannot send: bridge not connected")
            return SendResult(
                False,
                SEND_NOT_CONNECTED,
                code="not-connected",
                detail="the WhatsApp bridge is not connected",
            )

        meta = dict(metadata or {})
        client_id = str(meta.get("client_id") or "").strip() or uuid.uuid4().hex
        reply = self._exchange(
            {
                "type": "send",
                "client_id": client_id,
                "jid": channel,
                "text": content,
            },
            client_id,
            frozenset({"send_ack", "send_nack"}),
            SEND_ACK_TIMEOUT,
            process,
        )
        if reply.kind == "write":
            logger.warning("WhatsApp send could not be written to the bridge")
            return SendResult(
                False,
                SEND_FAILED,
                code="write-failed",
                detail="the command could not be written to the bridge",
            )
        if reply.kind in {"timeout", "closed"}:
            # Do not claim failure: the message may already be on its way.
            code = "ack-timeout" if reply.kind == "timeout" else "bridge-exited"
            logger.warning("WhatsApp send outcome is uncertain (%s)", code)
            return SendResult(
                False,
                SEND_UNCERTAIN,
                code=code,
                detail="the bridge did not acknowledge the send",
            )

        event_type = str(reply.event.get("type") or "")
        if event_type == "send_ack":
            message_id = str(reply.event.get("message_id") or "")
            self._publish_sent(channel, content, conversation_id)
            return SendResult(True, SEND_SENT, message_id=message_id)
        code = sanitize_error_code(reply.event.get("code") or "send-failed")
        detail = sanitize(reply.event.get("message") or "")
        if code == "not-connected":
            # The bridge is telling us its socket is gone. Recording that is
            # accurate, and a later connect() asks the bridge rather than
            # guessing, so this state is recoverable.
            with self._lock:
                if self._status == ChannelStatus.CONNECTED:
                    self._status = ChannelStatus.DISCONNECTED
            self._publish_shared_status()
        logger.warning(
            "WhatsApp bridge rejected a send (%s): %s", code, detail or "no detail"
        )
        return SendResult(False, SEND_FAILED, code=code, detail=detail)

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
        (no bridge was started in this process). No message text, JID, QR data
        or credential is ever returned.
        """
        self._reconcile_status()
        # One lock acquisition: a status read separately from its flags could
        # report a combination the bridge never entered (say ``connected`` with
        # the error flag still set from the previous event).
        with self._lock:
            self._qr_still_pending_locked()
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

    def _qr_still_pending_locked(self) -> bool:
        """Expire a QR payload whose scan window closed. Call under ``_lock``."""
        if not self._qr_pending:
            return False
        deadline = self._qr_deadline
        if deadline is None:
            return True
        if time.monotonic() >= deadline:
            self._qr_pending = False
            self._last_qr = ""
            self._qr_deadline = None
            return False
        return True

    def list_channels(self) -> List[str]:
        """Return available channel identifiers."""
        return ["whatsapp_baileys"]

    def on_message(self, handler: ChannelHandler) -> None:
        """Register a callback for incoming messages."""
        self._handlers.append(handler)

    # -- protocol internals -----------------------------------------------------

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

    def _exchange(
        self,
        cmd: Dict[str, Any],
        request_id: str,
        expected: frozenset[str],
        timeout: float,
        process: subprocess.Popen,
    ) -> _Reply:
        """Write one command and wait for its correlated reply.

        The waiter owns a private ``threading.Event`` and is resolved by the
        reader thread, so waiting never blocks the reader and two concurrent
        commands can never consume each other's reply: the reply is routed by
        its correlation id, not by arrival order.
        """
        with self._lock:
            pending = _PendingRequest(
                types=expected,
                generation=self._generation,
                event=threading.Event(),
            )
            self._pending[request_id] = pending
        try:
            self._write_command(cmd, process)
        except Exception:
            with self._lock:
                self._pending.pop(request_id, None)
            logger.debug("Could not write a bridge command", exc_info=True)
            return _Reply("write", {})
        try:
            answered = pending.event.wait(timeout=max(float(timeout), 0.0))
        finally:
            with self._lock:
                self._pending.pop(request_id, None)
        if not answered:
            return _Reply("timeout", {})
        payload = pending.payload or {}
        if not payload:
            return _Reply("closed", {})
        return _Reply("reply", payload)

    def _resolve_pending(self, event: Dict[str, Any]) -> bool:
        """Route a correlated reply to its waiter. Returns whether it was one."""
        event_type = str(event.get("type") or "")
        if event_type not in _REPLY_TYPES:
            return False
        correlation = str(event.get("client_id") or event.get("request_id") or "")
        if not correlation:
            return False
        with self._lock:
            pending = self._pending.get(correlation)
            if pending is None:
                # An unknown or duplicated reply is dropped, never applied to
                # a different request.
                return True
            if event_type not in pending.types:
                return True
            pending.payload = event
            pending.event.set()
        return True

    def _fail_pending(self, generation: int) -> None:
        """Resolve this generation's waiters after its reader ends.

        An empty payload is how ``_exchange`` recognises that the bridge went
        away before answering, so no waiter is left to time out on its own.
        """
        with self._lock:
            stale = [
                request_id
                for request_id, pending in self._pending.items()
                if pending.generation == generation
            ]
            abandoned = [self._pending.pop(request_id) for request_id in stale]
        for pending in abandoned:
            pending.event.set()

    def _fail_pending_locked(self, reason: str) -> None:
        """Wake every waiter; call with ``_lock`` held during shutdown."""
        for pending in self._pending.values():
            pending.payload = {}
            pending.event.set()
        self._pending.clear()
        logger.debug("Abandoned pending bridge requests: %s", reason)

    def _reader_loop(self, generation: int = 0) -> None:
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
                    logger.debug("Non-JSON line from bridge: %s", sanitize(line))
                    continue

                self._handle_bridge_event(event, generation)
        except Exception:
            if not self._stop_event.is_set():
                logger.debug("Reader loop error", exc_info=True)
                self._set_error(generation)
        finally:
            self._fail_pending(generation)

    def _set_error(self, generation: Optional[int] = None) -> None:
        """Enter the error state as one atomic transition.

        The invariant this protects is ``status == ERROR`` implies
        ``error == true``: a reader fault, a malformed command reply and a
        bridge-reported error all land here, so no path can report an error
        status without the flag that says why.
        """
        with self._lock:
            if generation is not None and generation != self._generation:
                return
            self._bridge_error = True
            self._qr_pending = False
            self._last_qr = ""
            self._qr_deadline = None
            self._status = ChannelStatus.ERROR
        self._publish_shared_status()

    def _apply_connected(self) -> None:
        """Apply a genuine connected signal and clear transient state."""
        with self._lock:
            self._logged_out = False
            self._bridge_error = False
            self._qr_pending = False
            self._last_qr = ""
            self._qr_deadline = None
            self._status = ChannelStatus.CONNECTED
            self._last_connected_at = time.time()
        self._publish_shared_status()

    def _publish_shared_status(self) -> None:
        """Publish coarse state for other processes; best effort, never fatal."""
        owner = self._owner
        if owner is None or not owner.held:
            return
        with self._lock:
            status = self._status
            logged_out = self._logged_out
            error = self._bridge_error
            process = self._process
            connected_at = self._last_connected_at
        state = {
            ChannelStatus.CONNECTED: STATE_CONNECTED,
            ChannelStatus.CONNECTING: STATE_CONNECTING,
            ChannelStatus.ERROR: STATE_ERROR,
        }.get(status, STATE_DISCONNECTED)
        write_bridge_status(
            self._auth_path(),
            state=state,
            logged_out=logged_out,
            error=error,
            bridge_pid=getattr(process, "pid", None),
            last_connected_at=connected_at,
            role=self._role,
        )

    def _handle_bridge_event(
        self,
        event: Dict[str, Any],
        generation: Optional[int] = None,
    ) -> None:
        """Dispatch a single JSON event from the bridge."""
        with self._lock:
            if generation is not None and generation != self._generation:
                # A reader from a previous generation cannot change this one.
                logger.debug("Ignoring an event from a stale bridge generation")
                return

        event_type = event.get("type", "")

        if self._resolve_pending(event):
            return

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
                self._apply_connected()
                logger.info("WhatsApp Baileys bridge connected")
            elif new_status == "disconnected":
                with self._lock:
                    self._status = ChannelStatus.DISCONNECTED
                self._publish_shared_status()

        elif event_type == "qr":
            with self._lock:
                if self._process is None and self._last_bridge_exit:
                    # A QR code from a dead generation cannot be scanned, and an
                    # exited bridge clears ``qr_pending`` for the same reason.
                    logger.debug("Ignoring a QR event from an exited bridge")
                    return
                self._last_qr = event.get("data", "")
                self._qr_deadline = time.monotonic() + QR_TTL_SECONDS
                self._qr_pending = True
                if self._status == ChannelStatus.CONNECTED:
                    # A QR code is only emitted while authenticating, so the
                    # socket that was connected is gone. Reporting CONNECTED
                    # alongside a pending login would be a state that cannot be
                    # true, and the bridge's own login flow owns the transition.
                    self._status = ChannelStatus.CONNECTING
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
            self._set_error(generation)
            with self._lock:
                # The bridge emits this exact reason when WhatsApp invalidated
                # the login; that is an expired session, not a transient
                # outage. Only the boolean is kept, never the message.
                if "logged out" in message.lower():
                    self._logged_out = True
            logger.error("Bridge error: %s", sanitize(message) or "unknown")
            self._publish_shared_status()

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


__all__ = [
    "BridgeSetupError",
    "HEARTBEAT_INTERVAL_SECONDS",
    "QR_TTL_SECONDS",
    "SEND_ACK_TIMEOUT",
    "SEND_FAILED",
    "SEND_NOT_CONNECTED",
    "SEND_SENT",
    "SEND_UNCERTAIN",
    "STATUS_TIMEOUT",
    "SendResult",
    "WhatsAppBaileysChannel",
]
