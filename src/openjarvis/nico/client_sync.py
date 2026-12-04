"""Client-side delivery for NICO devices (phone and desktop client).

A client holds no central memory: it talks to the one server. When that server
cannot be reached, an outgoing message is held in a local SQLite outbox and
replayed in order once the connection returns. Every message carries a client
message id, so a replay (or a retry after a lost acknowledgement) can never
create a duplicate on the server, which deduplicates on the same id.

The distinction between central NICO and the local fallback is explicit:
:attr:`CentralClient.mode` is ``"central"`` after the server answered and
``"local-fallback"`` while it did not, so a client can say plainly that only
local capabilities are available instead of presenting a fallback as central
intelligence.
"""

from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Union

MODE_CENTRAL = "central"
MODE_LOCAL_FALLBACK = "local-fallback"

_MAX_CONTENT = 64_000


class ClientSyncError(RuntimeError):
    """Raised when a client's outbox is used incorrectly."""


class TransportUnavailable(ClientSyncError):
    """Raised by a transport when the central server cannot be reached."""


@dataclass(slots=True)
class OutgoingMessage:
    """One message held until the central server can accept it."""

    client_message_id: str
    conversation_id: str
    content: str
    created_at: float = 0.0
    attempts: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "client_message_id": self.client_message_id,
            "conversation_id": self.conversation_id,
            "content": self.content,
            "created_at": self.created_at,
            "attempts": self.attempts,
        }


def default_outbox_path() -> Path:
    """Resolve where a client keeps the messages it has not sent yet.

    Under NICO's configured data directory, next to the server's database:
    the outbox must survive a restart, and it must not be created beside
    whatever directory a launcher happened to start the client in.
    """
    from openjarvis.core.paths import get_data_dir

    return get_data_dir() / "nico_outbox.db"


class Outbox:
    """An ordered, durable queue of messages not yet accepted by the server."""

    def __init__(
        self,
        db_path: Union[str, Path] = "",
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if str(db_path).strip():
            self._db_path = Path(db_path)
        else:
            self._db_path = default_outbox_path()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self._db_path), check_same_thread=False, timeout=30.0
        )
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout = 30000")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS client_outbox (
                position          INTEGER PRIMARY KEY AUTOINCREMENT,
                client_message_id TEXT NOT NULL UNIQUE,
                conversation_id   TEXT NOT NULL,
                content           TEXT NOT NULL,
                attempts          INTEGER NOT NULL DEFAULT 0,
                created_at        REAL NOT NULL
            );
            """
        )
        self._conn.commit()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def queue(
        self,
        conversation_id: Any,
        content: Any,
        *,
        client_message_id: Any = "",
    ) -> OutgoingMessage:
        """Hold one message for replay; a repeat id returns the first one."""
        ident = str(conversation_id or "").strip()
        if not ident:
            raise ClientSyncError("A conversation id is required.")
        body = str(content if content is not None else "")
        if len(body) > _MAX_CONTENT:
            raise ClientSyncError(
                f"A message is limited to {_MAX_CONTENT} characters."
            )
        client_id = str(client_message_id or "").strip()
        with self._lock:
            if client_id:
                row = self._conn.execute(
                    "SELECT client_message_id, conversation_id, content,"
                    " created_at, attempts FROM client_outbox"
                    " WHERE client_message_id = ?",
                    (client_id,),
                ).fetchone()
                if row is not None:
                    return _message(row)
            client_id = client_id or uuid.uuid4().hex
            now = self._clock()
            self._conn.execute(
                "INSERT INTO client_outbox (client_message_id,"
                " conversation_id, content, created_at) VALUES (?, ?, ?, ?)",
                (client_id, ident, body, now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT client_message_id, conversation_id, content,"
                " created_at, attempts FROM client_outbox"
                " WHERE client_message_id = ?",
                (client_id,),
            ).fetchone()
        return _message(row)

    def pending(self, *, limit: int = 200) -> List[OutgoingMessage]:
        """Return queued messages in the order they were queued."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT client_message_id, conversation_id, content,"
                " created_at, attempts FROM client_outbox"
                " ORDER BY position LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [_message(row) for row in rows]

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM client_outbox"
            ).fetchone()
        return int(row[0] or 0)

    def _attempt(self, client_message_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE client_outbox SET attempts = attempts + 1"
                " WHERE client_message_id = ?",
                (client_message_id,),
            )
            self._conn.commit()

    def ack(self, client_message_id: Any) -> bool:
        """Remove a message the server accepted; ``False`` if it was gone."""
        ident = str(client_message_id or "").strip()
        if not ident:
            return False
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM client_outbox WHERE client_message_id = ?",
                (ident,),
            )
            self._conn.commit()
        return bool(cursor.rowcount)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _message(row: Any) -> OutgoingMessage:
    return OutgoingMessage(
        client_message_id=row[0],
        conversation_id=row[1],
        content=row[2],
        created_at=float(row[3] or 0.0),
        attempts=int(row[4] or 0),
    )


class CentralClient:
    """Send messages to the one central server, queueing while it is away."""

    def __init__(
        self,
        outbox: Outbox,
        send: Callable[[OutgoingMessage], Any],
        *,
        max_attempts: int = 10,
    ) -> None:
        self._outbox = outbox
        self._send = send
        self._max_attempts = max(1, int(max_attempts))
        self._lock = threading.Lock()
        self._mode = MODE_LOCAL_FALLBACK

    @property
    def mode(self) -> str:
        """``central`` once the server answered, ``local-fallback`` otherwise."""
        return self._mode

    def _set_mode(self, mode: str) -> None:
        with self._lock:
            self._mode = mode

    def send_message(
        self,
        conversation_id: Any,
        content: Any,
        *,
        client_message_id: Any = "",
    ) -> Dict[str, Any]:
        """Deliver now, or queue for replay and report the local fallback.

        Delivery uses the same client message id that a replay would, so a lost
        acknowledgement cannot produce a second message on the server.
        """
        message = self._outbox.queue(
            conversation_id, content, client_message_id=client_message_id
        )
        try:
            result = self._send(message)
        except (TransportUnavailable, OSError) as exc:
            self._set_mode(MODE_LOCAL_FALLBACK)
            return {
                "delivered": False,
                "mode": MODE_LOCAL_FALLBACK,
                "client_message_id": message.client_message_id,
                "queued": True,
                "error": str(exc),
            }
        self._outbox.ack(message.client_message_id)
        self._set_mode(MODE_CENTRAL)
        return {
            "delivered": True,
            "mode": MODE_CENTRAL,
            "client_message_id": message.client_message_id,
            "queued": False,
            "response": result,
        }

    def sync(self) -> Dict[str, Any]:
        """Replay queued messages in order; stop at the first failure.

        Each replayed message is acknowledged only after the server accepted
        it, so a failure part-way leaves the rest queued in order rather than
        skipping or reordering them.
        """
        delivered = 0
        for message in self._outbox.pending():
            if message.attempts >= self._max_attempts:
                # This message has used every attempt it is given. Skipping
                # ahead would deliver a later message first and reorder the
                # conversation, so replay stops here, keeps the message
                # (nothing the user wrote is thrown away) and reports it.
                self._set_mode(MODE_LOCAL_FALLBACK)
                return {
                    "delivered": delivered,
                    "remaining": self._outbox.count(),
                    "mode": MODE_LOCAL_FALLBACK,
                    "error": (
                        "A queued message used all of its delivery "
                        "attempts; it is kept so nothing is lost."
                    ),
                }
            self._outbox._attempt(message.client_message_id)
            try:
                self._send(message)
            except (TransportUnavailable, OSError) as exc:
                self._set_mode(MODE_LOCAL_FALLBACK)
                return {
                    "delivered": delivered,
                    "remaining": self._outbox.count(),
                    "mode": MODE_LOCAL_FALLBACK,
                    "error": str(exc),
                }
            self._outbox.ack(message.client_message_id)
            delivered += 1
        self._set_mode(MODE_CENTRAL)
        return {
            "delivered": delivered,
            "remaining": self._outbox.count(),
            "mode": MODE_CENTRAL,
            "error": "",
        }


__all__ = [
    "CentralClient",
    "ClientSyncError",
    "MODE_CENTRAL",
    "MODE_LOCAL_FALLBACK",
    "Outbox",
    "OutgoingMessage",
    "TransportUnavailable",
    "default_outbox_path",
]
