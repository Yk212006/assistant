"""Shared multi-device state for the one central NICO server.

A phone, the secondary Windows laptop and every future client talk to the same
running server; none of them keeps its own copy of a conversation or of a
background task. This module is the single writer for that shared state:

* :class:`ConversationStore` stores conversations and messages once, with a
  monotonic per-conversation sequence so every device reads the same order,
  and with a client-supplied message id so a retried upload is not duplicated.
* :class:`TaskRegistry` records a background task once, keyed by an idempotency
  key, so a client retry cannot create the same task twice.
* :class:`TaskRunner` runs those tasks on the server, independent of the HTTP
  request that asked for them, so a client disconnect neither cancels the work
  nor loses the result.
* :class:`MultiDeviceState` bundles the three over one SQLite database.

Nothing here trusts a client with the ordering: the server assigns the
sequence and the identifiers. Concurrency is serialized on one connection
with ``BEGIN IMMEDIATE`` so simultaneous devices cannot corrupt shared state.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

logger = logging.getLogger(__name__)

ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"
ROLE_SYSTEM = "system"
ROLE_TOOL = "tool"
_ROLES = frozenset({ROLE_USER, ROLE_ASSISTANT, ROLE_SYSTEM, ROLE_TOOL})

TASK_PENDING = "pending"
TASK_RUNNING = "running"
TASK_COMPLETED = "completed"
TASK_FAILED = "failed"
_TASK_STATUSES = frozenset({TASK_PENDING, TASK_RUNNING, TASK_COMPLETED, TASK_FAILED})

_MAX_CONTENT = 64_000
_MAX_TITLE = 200
_MAX_KEY = 200

# One chat request may own at most one generation. A client that retries the
# same request id gets the recorded reply instead of a second answer (and a
# second round of tool calls). This is a *reservation*, not exactly-once
# execution: see ``ConversationStore.reserve_reply``.
REPLY_NEW = "new"
REPLY_PENDING = "pending"
REPLY_COMPLETED = "completed"

#: How long one in-flight reply stays reserved before a later request may
#: take it over. A server that dies mid-generation leaves its reservation
#: behind and no client would ever be answered again; after this window a
#: retry generates afresh, which may repeat work the dead process had
#: already done. Recovery is deliberately at-least-once.
REPLY_STALE_SECONDS = 600.0


def _resolve_shared_db_path(db_path: Union[str, Path, None]) -> Path:
    """Resolve the shared database path to a durable, absolute location.

    An explicit path is used as given (expanded). Otherwise the database
    lives next to the rest of NICO's runtime state, resolved at call time so
    ``OPENJARVIS_HOME``/``XDG_DATA_HOME`` apply to every launcher (CLI,
    Windows startup script, systemd) and the file never lands in whatever
    directory the process happened to start in.
    """
    from openjarvis.core.paths import get_config_dir

    if db_path is None or not str(db_path).strip():
        return get_config_dir() / "nico_shared.db"
    return Path(db_path).expanduser()


class MultiDeviceError(RuntimeError):
    """Raised when shared multi-device state is used incorrectly."""


class ConversationNotFound(MultiDeviceError):
    """Raised when a conversation id does not exist on this server."""


class TaskNotFound(MultiDeviceError):
    """Raised when a background task id does not exist on this server."""


def _serialized(func):
    """Serialize access to a connection shared by worker threads."""

    @wraps(func)
    def wrapped(self, *args, **kwargs):
        with self._lock:
            return func(self, *args, **kwargs)

    return wrapped


def _clean(value: Any, *, limit: int, what: str) -> str:
    text = str(value or "").strip()
    if len(text) > limit:
        raise MultiDeviceError(f"{what} is longer than {limit} characters.")
    return text


def _json_dict(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    return {}


@dataclass(slots=True)
class Conversation:
    """One conversation shared by every authorized device."""

    conversation_id: str
    title: str = ""
    created_by: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    last_seq: int = 0
    message_count: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "title": self.title,
            "created_by": self.created_by,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_seq": self.last_seq,
            "message_count": self.message_count,
        }


@dataclass(slots=True)
class ConversationMessage:
    """One ordered message in a conversation."""

    seq: int
    message_id: str
    conversation_id: str
    role: str
    content: str
    device_id: str = ""
    client_message_id: str = ""
    created_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "message_id": self.message_id,
            "conversation_id": self.conversation_id,
            "role": self.role,
            "content": self.content,
            "device_id": self.device_id,
            "client_message_id": self.client_message_id,
            "created_at": self.created_at,
        }


@dataclass(slots=True)
class SharedTask:
    """One background task owned and executed by the server."""

    task_id: str
    kind: str
    idempotency_key: str
    device_id: str = ""
    status: str = TASK_PENDING
    progress: Dict[str, Any] = None  # type: ignore[assignment]
    result: Any = None
    error: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    #: NICO priority (P0 highest). Persisted so a restart resumes queued work
    #: in the same order the user would have seen it run.
    priority: int = 3

    def __post_init__(self) -> None:
        if self.progress is None:
            self.progress = {}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "kind": self.kind,
            "idempotency_key": self.idempotency_key,
            "device_id": self.device_id,
            "status": self.status,
            "progress": dict(self.progress or {}),
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "priority": self.priority,
        }


def _conversation(row: Any) -> Conversation:
    return Conversation(
        conversation_id=row[0],
        title=row[1] or "",
        created_by=row[2] or "",
        created_at=float(row[3] or 0.0),
        updated_at=float(row[4] or 0.0),
        last_seq=int(row[5] or 0),
        message_count=int(row[6] or 0),
    )


def _message(row: Any) -> ConversationMessage:
    return ConversationMessage(
        seq=int(row[0]),
        message_id=row[1],
        conversation_id=row[2],
        role=row[3],
        content=row[4],
        device_id=row[5] or "",
        client_message_id=row[6] or "",
        created_at=float(row[7] or 0.0),
    )


def _task(row: Any) -> SharedTask:
    try:
        progress = json.loads(row[6]) if row[6] else {}
    except ValueError:
        progress = {}
    try:
        result = json.loads(row[7]) if row[7] else None
    except ValueError:
        result = None
    return SharedTask(
        task_id=row[0],
        kind=row[1],
        idempotency_key=row[2],
        device_id=row[3] or "",
        status=row[4] or TASK_PENDING,
        progress=progress if isinstance(progress, dict) else {},
        result=result,
        error=row[8] or "",
        created_at=float(row[9] or 0.0),
        updated_at=float(row[10] or 0.0),
        priority=int(row[11]) if len(row) > 11 and row[11] is not None else 3,
    )


class ConversationStore:
    """The single copy of every conversation, shared by all devices.

    ``client_key`` is the idempotency key for conversation creation, so a
    client that retries ``create`` after a dropped response gets the existing
    conversation back instead of a duplicate one.
    """

    _CONVERSATION_COLUMNS = (
        "conversation_id, title, created_by, created_at, updated_at,"
        " (SELECT COALESCE(MAX(seq), 0) FROM conversation_messages m"
        " WHERE m.conversation_id = c.conversation_id),"
        " (SELECT COUNT(*) FROM conversation_messages m"
        " WHERE m.conversation_id = c.conversation_id)"
    )

    def __init__(
        self,
        db_path: Union[str, Path, None] = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._db_path = _resolve_shared_db_path(db_path)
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
            CREATE TABLE IF NOT EXISTS conversations (
                conversation_id TEXT PRIMARY KEY,
                client_key      TEXT NOT NULL UNIQUE,
                title           TEXT NOT NULL DEFAULT '',
                created_by      TEXT NOT NULL DEFAULT '',
                created_at      REAL NOT NULL,
                updated_at      REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS conversation_messages (
                seq               INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id        TEXT NOT NULL UNIQUE,
                conversation_id   TEXT NOT NULL,
                role              TEXT NOT NULL,
                content           TEXT NOT NULL,
                device_id         TEXT NOT NULL DEFAULT '',
                client_message_id TEXT NOT NULL DEFAULT '',
                created_at        REAL NOT NULL,
                FOREIGN KEY (conversation_id)
                    REFERENCES conversations(conversation_id)
            );
            CREATE INDEX IF NOT EXISTS idx_shared_messages_conversation
                ON conversation_messages (conversation_id, seq);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_shared_messages_client_id
                ON conversation_messages (conversation_id, client_message_id)
                WHERE client_message_id <> '';
            CREATE TABLE IF NOT EXISTS chat_calls (
                conversation_id   TEXT NOT NULL,
                client_message_id TEXT NOT NULL,
                status            TEXT NOT NULL,
                response          TEXT NOT NULL DEFAULT '',
                updated_at        REAL NOT NULL,
                PRIMARY KEY (conversation_id, client_message_id)
            );
            """
        )
        self._conn.commit()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _require(self, conversation_id: Any) -> str:
        ident = str(conversation_id or "").strip()
        if not ident:
            raise MultiDeviceError("A conversation id is required.")
        return ident

    @_serialized
    def ensure_conversation(
        self,
        client_key: Any,
        *,
        title: Any = "",
        device_id: Any = "",
    ) -> Tuple[Conversation, bool]:
        """Return the conversation for *client_key*, creating it once."""
        key = _clean(client_key, limit=_MAX_KEY, what="A conversation key")
        if not key:
            raise MultiDeviceError(
                "A client conversation key is required so a retry cannot "
                "create a second conversation."
            )
        heading = _clean(title, limit=_MAX_TITLE, what="A conversation title")
        device = str(device_id or "").strip()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                f"SELECT {self._CONVERSATION_COLUMNS} FROM conversations c"
                " WHERE client_key = ?",
                (key,),
            ).fetchone()
            if row is not None:
                self._conn.commit()
                return _conversation(row), False
            now = self._clock()
            ident = uuid.uuid4().hex
            self._conn.execute(
                "INSERT INTO conversations (conversation_id, client_key, title,"
                " created_by, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (ident, key, heading, device, now, now),
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return self.get(ident), True

    @_serialized
    def get(self, conversation_id: Any) -> Conversation:
        ident = self._require(conversation_id)
        row = self._conn.execute(
            f"SELECT {self._CONVERSATION_COLUMNS} FROM conversations c"
            " WHERE conversation_id = ?",
            (ident,),
        ).fetchone()
        if row is None:
            raise ConversationNotFound(f"Unknown conversation {ident}.")
        return _conversation(row)

    @_serialized
    def list_conversations(self, *, limit: int = 50) -> List[Conversation]:
        rows = self._conn.execute(
            f"SELECT {self._CONVERSATION_COLUMNS} FROM conversations c"
            " ORDER BY updated_at DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        return [_conversation(row) for row in rows]

    @_serialized
    def append_message(
        self,
        conversation_id: Any,
        role: Any,
        content: Any,
        *,
        message_id: Any = "",
        client_message_id: Any = "",
        device_id: Any = "",
    ) -> Tuple[ConversationMessage, bool]:
        """Append one message and return it with the sequence the server chose.

        The second element is ``False`` when *client_message_id* was already
        stored: a retried upload is acknowledged instead of duplicated.
        """
        ident = self._require(conversation_id)
        normalized = str(role or ROLE_USER).strip().lower()
        if normalized not in _ROLES:
            raise MultiDeviceError(
                f"Unknown role {role!r}; use user, assistant, system or tool."
            )
        body = str(content if content is not None else "")
        if len(body) > _MAX_CONTENT:
            raise MultiDeviceError(
                f"A message is limited to {_MAX_CONTENT} characters."
            )
        client_id = _clean(
            client_message_id, limit=_MAX_KEY, what="A client message id"
        )
        supplied = _clean(message_id, limit=_MAX_KEY, what="A message id")
        device = str(device_id or "").strip()

        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if client_id:
                existing = self._conn.execute(
                    "SELECT seq, message_id, conversation_id, role, content,"
                    " device_id, client_message_id, created_at"
                    " FROM conversation_messages"
                    " WHERE conversation_id = ? AND client_message_id = ?",
                    (ident, client_id),
                ).fetchone()
                if existing is not None:
                    self._conn.commit()
                    return _message(existing), False
            if (
                self._conn.execute(
                    "SELECT 1 FROM conversations WHERE conversation_id = ?",
                    (ident,),
                ).fetchone()
                is None
            ):
                raise ConversationNotFound(f"Unknown conversation {ident}.")
            now = self._clock()
            cursor = self._conn.execute(
                "INSERT INTO conversation_messages (message_id,"
                " conversation_id, role, content, device_id,"
                " client_message_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    supplied or uuid.uuid4().hex,
                    ident,
                    normalized,
                    body,
                    device,
                    client_id,
                    now,
                ),
            )
            self._conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE conversation_id = ?",
                (now, ident),
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        row = self._conn.execute(
            "SELECT seq, message_id, conversation_id, role, content, device_id,"
            " client_message_id, created_at FROM conversation_messages"
            " WHERE seq = ?",
            (cursor.lastrowid,),
        ).fetchone()
        return _message(row), True

    @_serialized
    def messages(
        self,
        conversation_id: Any,
        *,
        since: int = 0,
        limit: int = 200,
    ) -> List[ConversationMessage]:
        """Return messages after *since*, in the server's sequence order.

        This is the catch-up path a client uses after a dropped connection: it
        asks for everything after the last sequence it already holds.
        """
        ident = self._require(conversation_id)
        start = max(0, int(since))
        rows = self._conn.execute(
            "SELECT seq, message_id, conversation_id, role, content, device_id,"
            " client_message_id, created_at FROM conversation_messages"
            " WHERE conversation_id = ? AND seq > ?"
            " ORDER BY seq LIMIT ?",
            (ident, start, max(1, int(limit))),
        ).fetchall()
        return [_message(row) for row in rows]

    @_serialized
    def latest_seq(self, conversation_id: Any) -> int:
        ident = self._require(conversation_id)
        row = self._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM conversation_messages"
            " WHERE conversation_id = ?",
            (ident,),
        ).fetchone()
        return int(row[0] or 0)

    @_serialized
    def reserve_reply(
        self,
        conversation_id: Any,
        client_message_id: Any,
        *,
        stale_after: float = REPLY_STALE_SECONDS,
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Reserve the single generation slot for one client request.

        Returns ``(REPLY_NEW, None)`` to the caller that must generate,
        ``(REPLY_PENDING, None)`` while another caller is still generating
        the same request, and ``(REPLY_COMPLETED, response)`` once the reply
        is recorded, so a retry returns it instead of answering twice.

        This is one execution *claim*, not an exactly-once guarantee: a
        process that dies after generating but before recording leaves the
        claim ``pending`` until *stale_after*, after which a retry takes it
        over and may repeat that work (including its tool calls).
        """
        ident = self._require(conversation_id)
        key = _clean(client_message_id, limit=_MAX_KEY, what="A client message id")
        if not key:
            raise MultiDeviceError(
                "A client message id is required so a retry cannot "
                "generate a second answer."
            )
        now = self._clock()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                "SELECT status, response, updated_at FROM chat_calls"
                " WHERE conversation_id = ? AND client_message_id = ?",
                (ident, key),
            ).fetchone()
            if row is not None:
                status = str(row[0] or "")
                if status == REPLY_COMPLETED:
                    self._conn.commit()
                    try:
                        stored = json.loads(row[1]) if row[1] else None
                    except ValueError:
                        stored = None
                    return (
                        REPLY_COMPLETED,
                        stored if isinstance(stored, dict) else None,
                    )
                age = now - float(row[2] or 0.0)
                if status == REPLY_PENDING and age < float(stale_after):
                    self._conn.commit()
                    return REPLY_PENDING, None
                # A claim this old belongs to a process that died before it
                # recorded anything: take it over rather than refusing a
                # client forever.
                self._conn.execute(
                    "UPDATE chat_calls SET status = ?, response = '',"
                    " updated_at = ? WHERE conversation_id = ?"
                    " AND client_message_id = ?",
                    (REPLY_PENDING, now, ident, key),
                )
                self._conn.commit()
                return REPLY_NEW, None
            self._conn.execute(
                "INSERT INTO chat_calls (conversation_id, client_message_id,"
                " status, response, updated_at) VALUES (?, ?, ?, '', ?)",
                (ident, key, REPLY_PENDING, now),
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return REPLY_NEW, None

    @_serialized
    def complete_reply(
        self,
        conversation_id: Any,
        client_message_id: Any,
        response: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Record the reply for a reserved request, so a retry returns it."""
        ident = self._require(conversation_id)
        key = _clean(client_message_id, limit=_MAX_KEY, what="A client message id")
        if not key:
            return
        body = json.dumps(_json_dict(response)) if response is not None else ""
        now = self._clock()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                "UPDATE chat_calls SET status = ?, response = ?,"
                " updated_at = ? WHERE conversation_id = ?"
                " AND client_message_id = ?",
                (REPLY_COMPLETED, body, now, ident, key),
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    @_serialized
    def release_reply(self, conversation_id: Any, client_message_id: Any) -> bool:
        """Drop a reservation whose generation produced nothing.

        Only a ``pending`` claim is removed; a recorded reply is kept so a
        retry still returns it rather than generating again.
        """
        ident = self._require(conversation_id)
        key = str(client_message_id or "").strip()
        if not key:
            return False
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = self._conn.execute(
                "DELETE FROM chat_calls WHERE conversation_id = ?"
                " AND client_message_id = ? AND status = ?",
                (ident, key, REPLY_PENDING),
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return bool(cursor.rowcount)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class TaskRegistry:
    """Central record of background tasks, their owner and their result."""

    def __init__(
        self,
        db_path: Union[str, Path, None] = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._db_path = _resolve_shared_db_path(db_path)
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
            CREATE TABLE IF NOT EXISTS shared_tasks (
                task_id         TEXT PRIMARY KEY,
                kind            TEXT NOT NULL,
                idempotency_key TEXT NOT NULL UNIQUE,
                device_id       TEXT NOT NULL DEFAULT '',
                status          TEXT NOT NULL DEFAULT 'pending',
                payload         TEXT NOT NULL DEFAULT '{}',
                progress        TEXT NOT NULL DEFAULT '{}',
                result          TEXT NOT NULL DEFAULT '',
                error           TEXT NOT NULL DEFAULT '',
                created_at      REAL NOT NULL,
                updated_at      REAL NOT NULL,
                priority        INTEGER NOT NULL DEFAULT 3
            );
            CREATE INDEX IF NOT EXISTS idx_shared_tasks_status
                ON shared_tasks (status, created_at);
            CREATE INDEX IF NOT EXISTS idx_shared_tasks_device
                ON shared_tasks (device_id, created_at);
            """
        )
        self._conn.commit()
        self._migrate()

    def _migrate(self) -> None:
        """Add columns introduced after a database was first created.

        ``ALTER TABLE ... ADD COLUMN`` keeps every existing row: a task queued
        before the upgrade keeps its ``pending`` status and gets the routine
        default priority instead of being lost.
        """
        columns = {
            str(row[1]) for row in self._conn.execute("PRAGMA table_info(shared_tasks)")
        }
        if "priority" not in columns:
            self._conn.execute(
                "ALTER TABLE shared_tasks"
                " ADD COLUMN priority INTEGER NOT NULL DEFAULT 3"
            )
            self._conn.commit()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _row(self, task_id: str) -> Any:
        return self._conn.execute(
            "SELECT task_id, kind, idempotency_key, device_id, status,"
            " payload, progress, result, error, created_at, updated_at,"
            " priority"
            " FROM shared_tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()

    @_serialized
    def submit(
        self,
        kind: Any,
        *,
        idempotency_key: Any,
        device_id: Any = "",
        payload: Optional[Dict[str, Any]] = None,
        priority: Any = None,
    ) -> Tuple[SharedTask, bool]:
        """Record a task once per idempotency key.

        A retried submission returns the existing task and ``False``, so the
        caller can tell that it did not create new work.
        """
        task_kind = _clean(kind, limit=_MAX_KEY, what="A task kind")
        if not task_kind:
            raise MultiDeviceError("A task kind is required.")
        key = _clean(idempotency_key, limit=_MAX_KEY, what="A task idempotency key")
        if not key:
            raise MultiDeviceError(
                "A task idempotency key is required so a retried request "
                "cannot run the same task twice."
            )
        device = str(device_id or "").strip()
        body = json.dumps(_json_dict(payload))
        # P0..P5, P0 highest; anything unrecognised is routine work rather
        # than a reason to reject the submission.
        try:
            rank = 3 if priority is None else int(priority)
        except (TypeError, ValueError):
            rank = 3
        rank = max(0, min(5, rank))

        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                "SELECT task_id FROM shared_tasks WHERE idempotency_key = ?",
                (key,),
            ).fetchone()
            if row is not None:
                self._conn.commit()
                return self.get(row[0]), False
            now = self._clock()
            ident = uuid.uuid4().hex
            self._conn.execute(
                "INSERT INTO shared_tasks (task_id, kind, idempotency_key,"
                " device_id, status, payload, created_at, updated_at, priority)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    ident,
                    task_kind,
                    key,
                    device,
                    TASK_PENDING,
                    body,
                    now,
                    now,
                    rank,
                ),
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return self.get(ident), True

    @_serialized
    def get(self, task_id: Any) -> SharedTask:
        ident = str(task_id or "").strip()
        if not ident:
            raise MultiDeviceError("A task id is required.")
        row = self._row(ident)
        if row is None:
            raise TaskNotFound(f"Unknown task {ident}.")
        return _task(row)

    @_serialized
    def payload(self, task_id: Any) -> Dict[str, Any]:
        ident = str(task_id or "").strip()
        row = self._row(ident)
        if row is None:
            raise TaskNotFound(f"Unknown task {ident}.")
        try:
            parsed = json.loads(row[5]) if row[5] else {}
        except ValueError:
            parsed = {}
        return parsed if isinstance(parsed, dict) else {}

    @_serialized
    def mark_running(self, task_id: Any) -> bool:
        """Claim a pending task for execution; ``False`` if already claimed.

        This is the server-side run-once guard: only the caller that wins the
        pending→running transition executes the task.
        """
        ident = str(task_id or "").strip()
        now = self._clock()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = self._conn.execute(
                "UPDATE shared_tasks SET status = ?, updated_at = ?"
                " WHERE task_id = ? AND status = ?",
                (TASK_RUNNING, now, ident, TASK_PENDING),
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return bool(cursor.rowcount)

    @_serialized
    def update(
        self,
        task_id: Any,
        *,
        progress: Optional[Dict[str, Any]] = None,
        result: Any = None,
        error: Any = "",
    ) -> SharedTask:
        ident = str(task_id or "").strip()
        sets: List[str] = ["updated_at = ?"]
        values: List[Any] = [self._clock()]
        if progress is not None:
            sets.append("progress = ?")
            values.append(json.dumps(_json_dict(progress)))
        if result is not None:
            sets.append("result = ?")
            values.append(json.dumps(result))
        if error:
            sets.append("error = ?")
            values.append(str(error))
        values.append(ident)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = self._conn.execute(
                f"UPDATE shared_tasks SET {', '.join(sets)} WHERE task_id = ?",
                values,
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        if not cursor.rowcount:
            raise TaskNotFound(f"Unknown task {ident}.")
        return self.get(ident)

    @_serialized
    def finish(
        self,
        task_id: Any,
        *,
        status: str = TASK_COMPLETED,
        result: Any = None,
        error: Any = "",
    ) -> SharedTask:
        if status not in (TASK_COMPLETED, TASK_FAILED):
            raise MultiDeviceError("A finished task is either completed or failed.")
        ident = str(task_id or "").strip()
        now = self._clock()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                "UPDATE shared_tasks SET status = ?, result = ?, error = ?,"
                " updated_at = ? WHERE task_id = ?",
                (
                    status,
                    json.dumps(result) if result is not None else "",
                    str(error or ""),
                    now,
                    ident,
                ),
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return self.get(ident)

    @_serialized
    def list_tasks(
        self,
        *,
        device_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> List[SharedTask]:
        query = (
            "SELECT task_id, kind, idempotency_key, device_id, status,"
            " payload, progress, result, error, created_at, updated_at,"
            " priority"
            " FROM shared_tasks"
        )
        clauses: List[str] = []
        params: List[Any] = []
        device = str(device_id or "").strip()
        if device:
            clauses.append("device_id = ?")
            params.append(device)
        if status:
            clauses.append("status = ?")
            params.append(str(status))
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        rows = self._conn.execute(query, params).fetchall()
        return [_task(row) for row in rows]

    @_serialized
    def pending_ids(self) -> List[str]:
        """Return tasks that were accepted but never started (e.g. a restart).

        Ordered by priority then submission time, so a restart resumes urgent
        work first and equal-priority work in the order it arrived.
        """
        rows = self._conn.execute(
            "SELECT task_id FROM shared_tasks WHERE status = ?"
            " ORDER BY priority ASC, created_at ASC",
            (TASK_PENDING,),
        ).fetchall()
        return [str(row[0]) for row in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class TaskRunner:
    """Execute background tasks on the server, once each.

    The work runs in a server thread, not in the HTTP request, so a client
    that disconnects (or closes its laptop) neither cancels the task nor loses
    its result. ``wait`` blocks on an event, never on a fixed delay, and is the
    deterministic way for a caller or a test to observe completion.
    """

    def __init__(
        self,
        registry: TaskRegistry,
        execute: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
    ) -> None:
        self._registry = registry
        self._execute = execute
        self._lock = threading.Lock()
        self._threads: Dict[str, threading.Thread] = {}
        self._done: Dict[str, threading.Event] = {}

    def submit(
        self,
        kind: Any,
        *,
        idempotency_key: Any,
        device_id: Any = "",
        payload: Optional[Dict[str, Any]] = None,
        priority: Any = None,
    ) -> Tuple[SharedTask, bool]:
        """Accept a task and start it only for the submission that created it.

        A retry with the same idempotency key returns the existing task and
        never starts a second execution. A task left ``pending`` by a server
        restart is safely started: it had not begun.
        """
        task, created = self._registry.submit(
            kind,
            idempotency_key=idempotency_key,
            device_id=device_id,
            payload=payload,
            priority=priority,
        )
        if created or task.status == TASK_PENDING:
            self._start(task.task_id)
        return task, created

    def _start(self, task_id: str) -> None:
        with self._lock:
            if task_id in self._threads:
                return
            finished = threading.Event()
            thread = threading.Thread(
                target=self._run,
                args=(task_id, finished),
                name=f"nico-task-{task_id[:8]}",
                daemon=True,
            )
            self._threads[task_id] = thread
            self._done[task_id] = finished
            thread.start()

    def _run(self, task_id: str, finished: threading.Event) -> None:
        try:
            if not self._registry.mark_running(task_id):
                # Another runner already claimed it: never run it twice.
                return
            if self._execute is None:
                self._registry.finish(
                    task_id,
                    status=TASK_FAILED,
                    error="No task executor is configured on this server.",
                )
                return
            try:
                result = self._execute(
                    self._registry.get(task_id).kind,
                    self._registry.payload(task_id),
                )
            except Exception as exc:  # noqa: BLE001 - recorded, not raised
                logger.warning("Shared task %s failed: %s", task_id, exc)
                self._registry.finish(task_id, status=TASK_FAILED, error=str(exc))
                return
            self._registry.finish(
                task_id,
                status=TASK_COMPLETED,
                result=result if result is not None else {},
            )
        finally:
            finished.set()

    def wait(self, task_id: str, timeout: Optional[float] = None) -> SharedTask:
        """Wait for *task_id* to finish, then return its central record."""
        with self._lock:
            finished = self._done.get(str(task_id or "").strip())
        if finished is not None:
            finished.wait(timeout)
        return self._registry.get(task_id)

    def is_running(self, task_id: str) -> bool:
        with self._lock:
            thread = self._threads.get(str(task_id or "").strip())
        return bool(thread is not None and thread.is_alive())

    def resume_pending(self) -> int:
        """Start tasks a previous process accepted but never ran.

        Only ``pending`` tasks are resumed: a task recorded as ``running``
        may already have produced its side effects, so it is never retried
        automatically and its owner can see it still running instead. This
        is what keeps a task accepted just before a restart from waiting
        forever.
        """
        started = 0
        for task_id in self._registry.pending_ids():
            self._start(task_id)
            started += 1
        return started

    def close(self, timeout: float = 5.0) -> None:
        """Join the tasks this process started, bounded by *timeout*."""
        with self._lock:
            threads = list(self._threads.values())
        for thread in threads:
            thread.join(timeout=timeout)


class MultiDeviceState:
    """Conversations, tasks and their runner over one shared database."""

    def __init__(
        self,
        db_path: Union[str, Path, None] = None,
        *,
        execute: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        path = _resolve_shared_db_path(db_path)
        self.conversations = ConversationStore(path, clock=clock)
        self.tasks = TaskRegistry(path, clock=clock)
        self.runner = TaskRunner(self.tasks, execute=execute)
        self.db_path = path

    @classmethod
    def for_config(cls, config: Any, **kwargs: Any) -> "MultiDeviceState":
        """Build shared state at the path configured for *config*.

        A relative ``multi_device_db_file`` is resolved against NICO's
        configured data directory rather than the process' current working
        directory, so the CLI, a Windows startup script and systemd all open
        the same database. The default lives in that directory too, so no
        database is ever created beside whatever directory a launcher used.
        """
        from openjarvis.core.paths import get_config_dir

        nico = getattr(config, "nico", None)
        configured = str(getattr(nico, "multi_device_db_file", "") or "").strip()
        path: Union[str, Path, None] = None
        if configured:
            candidate = Path(configured).expanduser()
            path = (
                candidate if candidate.is_absolute() else get_config_dir() / candidate
            )
        return cls(path, **kwargs)

    def close(self) -> None:
        self.runner.close()
        self.conversations.close()
        self.tasks.close()


__all__ = [
    "Conversation",
    "ConversationMessage",
    "ConversationNotFound",
    "ConversationStore",
    "MultiDeviceError",
    "MultiDeviceState",
    "REPLY_COMPLETED",
    "REPLY_NEW",
    "REPLY_PENDING",
    "REPLY_STALE_SECONDS",
    "SharedTask",
    "TASK_COMPLETED",
    "TASK_FAILED",
    "TASK_PENDING",
    "TASK_RUNNING",
    "TaskNotFound",
    "TaskRegistry",
    "TaskRunner",
]
