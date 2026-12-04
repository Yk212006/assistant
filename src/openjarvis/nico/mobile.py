"""NICO mobile access — paired device chats and a WhatsApp conversation bridge.

NICO has no native mobile client. Instead this module makes the assistant
reachable from a phone through two surfaces that share one implementation:

* a mobile web app served by :mod:`openjarvis.nico.mobile_web`, protected by a
  pairing code stored only as a SHA-256 digest; and
* a WhatsApp chat bridge that turns allow-listed inbound messages into NICO
  turns and sends the reply back to the same conversation.

Both surfaces use :class:`NicoMobileChat`, so a conversation started on
WhatsApp continues on the web and vice versa. Continuity lives in a small
SQLite store next to the rest of the NICO state.

Security rules kept from the rest of NICO:

* the WhatsApp contact allow-list still gates every inbound and outbound
  message; an empty allow-list denies everything;
* the permission gateway remains the authority for every tool call, and an
  action that needs approval is reported with its id instead of being run;
* critical approvals still require the confirmation code shown where the
  action was requested — this module never exposes that code;
* a message is never treated as approval unless it is an explicit
  ``/approve <id>`` from an allow-listed contact;
* everything fails closed: a missing pairing file denies access, an unknown
  sender is ignored rather than answered.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Tuple

from openjarvis.core.paths import get_config_dir

logger = logging.getLogger("openjarvis.nico.mobile")

#: Longest chat message either surface accepts.
MAX_CHAT_CHARS = 4096
#: WhatsApp refuses messages over 4096 characters; leave room for the boundary.
MAX_REPLY_CHARS = 3800
#: Paired-device code alphabet: no I/O/0/1 so codes survive being read aloud.
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CODE_GROUPS = 3
_CODE_GROUP_CHARS = 4
_CODE_DIGITS = _CODE_GROUPS * _CODE_GROUP_CHARS
#: Failed pairing attempts before the code is temporarily refused.
MAX_PAIRING_FAILURES = 8
PAIRING_LOCKOUT_SECONDS = 300.0
#: Default lifetime of the owner's pairing code. A code is one step of an
#: enrollment, not a standing secret, so it stops enrolling after an hour and
#: the owner replaces it with ``nico mobile pair --rotate``. Override with
#: ``nico.mobile_pairing_ttl_minutes``.
PAIRING_TTL_SECONDS = 60 * 60.0
#: How many inbound message ids the WhatsApp bridge remembers for de-duplication.
_SEEN_MESSAGE_LIMIT = 512

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_CONVERSATION_ID = re.compile(r"^[A-Za-z0-9_.:@\-]{1,128}$")


class NicoMobileError(RuntimeError):
    """Raised when a mobile operation is invalid or cannot run."""


class MobileNotPairedError(NicoMobileError):
    """Raised when no pairing code exists, so every device is refused."""


class MobilePairingLockedError(NicoMobileError):
    """Raised after too many incorrect pairing attempts."""


class MobilePairingExpiredError(NicoMobileError):
    """Raised when the stored pairing code is past its lifetime."""


def _now_iso(moment: Optional[float] = None) -> str:
    stamp = time.time() if moment is None else moment
    return datetime.fromtimestamp(stamp, tz=timezone.utc).isoformat()


def _parse_iso(value: Any) -> Optional[float]:
    """Return *value* as a POSIX timestamp, or ``None`` when unreadable."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def pairing_ttl_seconds(config: Any = None) -> float:
    """Return the configured pairing-code lifetime in seconds.

    ``nico.mobile_pairing_ttl_minutes`` is the owner-facing knob. An unreadable
    or non-positive value falls back to the default instead of creating a code
    that never expires.
    """
    nico = getattr(config, "nico", None) if config is not None else None
    try:
        minutes = float(getattr(nico, "mobile_pairing_ttl_minutes", 0) or 0)
    except (TypeError, ValueError):
        minutes = 0.0
    if minutes <= 0:
        return PAIRING_TTL_SECONDS
    return max(minutes * 60.0, 60.0)


# ---------------------------------------------------------------------------
# Pairing
# ---------------------------------------------------------------------------


def generate_pair_code(rng: Optional[Callable[[int], str]] = None) -> str:
    """Return a new ``XXXX-XXXX-XXXX`` pairing code."""
    pick = rng or secrets.choice
    groups = [
        "".join(pick(CODE_ALPHABET) for _ in range(_CODE_GROUP_CHARS))
        for _ in range(_CODE_GROUPS)
    ]
    return "-".join(groups)


def normalize_pair_code(value: Any) -> str:
    """Return *value* as a canonical pairing code or raise.

    Case, spaces and dashes are ignored so a code typed from a phone keyboard
    still matches, but the alphabet is strict: a correction is never guessed.
    """
    text = re.sub(r"[^A-Za-z0-9]", "", str(value or "")).upper()
    if len(text) != _CODE_DIGITS:
        raise NicoMobileError(
            f"A pairing code has {_CODE_DIGITS} characters; got {len(text)}."
        )
    if any(char not in CODE_ALPHABET for char in text):
        raise NicoMobileError("That pairing code contains an invalid character.")
    return "-".join(
        text[index : index + _CODE_GROUP_CHARS]
        for index in range(0, _CODE_DIGITS, _CODE_GROUP_CHARS)
    )


def _hash_code(code: str) -> str:
    return hashlib.sha256(normalize_pair_code(code).encode("ascii")).hexdigest()


def pairing_path(config: Any = None) -> Path:
    """Return the pairing file path for *config* (or the default config dir)."""
    nico = getattr(config, "nico", None) if config is not None else None
    configured = str(getattr(nico, "mobile_pairing_file", "") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return get_config_dir() / "nico_pairing.json"


class PairingStore:
    """Persist a pairing code digest and verify device requests against it.

    Only the SHA-256 digest is written, so reading the file does not reveal
    the code a phone needs. Verification compares digests in constant time and
    locks out repeated failures instead of allowing unlimited guesses.
    """

    def __init__(
        self,
        path: Optional[Any] = None,
        *,
        config: Any = None,
        clock: Callable[[], float] = time.time,
        ttl_seconds: Optional[float] = None,
    ) -> None:
        self._path = Path(path) if path is not None else pairing_path(config)
        self._clock = clock
        resolved = ttl_seconds if ttl_seconds else pairing_ttl_seconds(config)
        self._ttl_seconds = (
            float(resolved) if float(resolved) > 0 else PAIRING_TTL_SECONDS
        )
        self._failures: Deque[float] = deque()
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    def exists(self) -> bool:
        return self._path.exists()

    def _load(self) -> Optional[Dict[str, Any]]:
        if not self._path.exists():
            return None
        # Tighten (or refuse) a world-readable file before its digest is read.
        self._check_permissions()
        try:
            import json

            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise NicoMobileError(
                f"The NICO pairing file at {self._path} is unreadable: {exc}"
            ) from exc
        if not isinstance(payload, dict) or not payload.get("code_hash"):
            raise NicoMobileError(
                f"The NICO pairing file at {self._path} has no usable code hash."
            )
        return payload

    def _check_permissions(self) -> None:
        """Tighten, then refuse, a pairing file other users can read.

        A file written before the 0600 rule (or copied without its mode) is
        corrected *before* its digest is trusted. If it cannot be corrected —
        a read-only mount, or a file owned by another user — refusing is the
        only safe outcome, because the alternative is reading a secret other
        accounts may already see. Windows has no POSIX mode bits, so there is
        nothing to correct or refuse there.
        """
        if os.name == "nt":
            return
        try:
            mode = self._path.stat().st_mode & 0o777
        except OSError:  # pragma: no cover - raced away
            return
        if not mode & 0o077:
            return
        try:
            os.chmod(self._path, 0o600)
            corrected = self._path.stat().st_mode & 0o777
        except OSError as exc:
            raise NicoMobileError(
                f"The NICO pairing file {self._path} is readable by other users "
                f"(mode {mode:o}) and could not be tightened: {exc}. Run "
                "`chmod 600` on it or pair again."
            ) from exc
        if corrected & 0o077:
            raise NicoMobileError(
                f"The NICO pairing file {self._path} is readable by other users "
                f"(mode {corrected:o}). Run `chmod 600` on it or pair again."
            )

    def pair(
        self,
        code: Optional[str] = None,
        *,
        rotate: bool = False,
        now: Optional[float] = None,
    ) -> str:
        """Create (or rotate) the pairing code and return it once."""
        if self.exists() and not rotate:
            raise NicoMobileError(
                "NICO is already paired to a device. Re-run with --rotate to "
                "replace the code; existing devices will need it again."
            )
        canonical = normalize_pair_code(code) if code else generate_pair_code()
        issued = self._clock() if now is None else now
        payload = {
            "version": 2,
            "code_hash": _hash_code(canonical),
            "created_at": _now_iso(issued),
            "expires_at": _now_iso(issued + self._ttl_seconds),
            "label": "nico-mobile",
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        import json

        text = json.dumps(payload, indent=2) + "\n"
        # Write 0600 from the start so the digest is never briefly world-readable.
        descriptor = os.open(
            self._path,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            0o600,
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(text)
        finally:
            try:
                os.chmod(self._path, 0o600)
            except OSError:  # pragma: no cover - Windows best effort
                pass
        with self._lock:
            self._failures.clear()
        return canonical

    def verify(self, code: Any) -> bool:
        """Return whether *code* matches the stored pairing digest.

        Raises :class:`MobileNotPairedError` when nothing is paired and
        :class:`MobilePairingLockedError` during a lockout, so callers can tell
        "wrong code" apart from "no access configured".
        """
        payload = self._load()
        if payload is None:
            raise MobileNotPairedError(
                "NICO mobile access is not paired. Run `nico mobile pair` first."
            )
        # The lockout is checked before expiry so an expired code cannot become
        # a way around it, and expiry never clears the failure window below.
        self._check_lockout()
        if self.is_expired(payload):
            raise MobilePairingExpiredError(
                "The pairing code has expired. Run `nico mobile pair --rotate` "
                "on the computer running NICO to create a new one."
            )
        try:
            candidate = _hash_code(str(code or ""))
        except NicoMobileError:
            self._record_failure()
            return False
        if hmac.compare_digest(candidate, str(payload["code_hash"])):
            with self._lock:
                self._failures.clear()
            return True
        self._record_failure()
        return False

    def _check_lockout(self) -> None:
        now = self._clock()
        with self._lock:
            while self._failures and now - self._failures[0] > PAIRING_LOCKOUT_SECONDS:
                self._failures.popleft()
            if len(self._failures) >= MAX_PAIRING_FAILURES:
                wait = int(PAIRING_LOCKOUT_SECONDS - (now - self._failures[0]))
                raise MobilePairingLockedError(
                    "Too many incorrect pairing attempts; try again in "
                    f"{max(wait, 1)} seconds."
                )

    def _record_failure(self) -> None:
        with self._lock:
            self._failures.append(self._clock())

    def forget(self) -> bool:
        """Delete the pairing file. Returns whether one existed."""
        try:
            self._path.unlink()
            return True
        except FileNotFoundError:
            return False

    def is_expired(self, payload: Optional[Dict[str, Any]] = None) -> bool:
        """Return whether the stored code is past its lifetime.

        A file without an ``expires_at`` (written before P0-2) counts as
        expired: fail closed and make the owner rotate rather than leaving an
        unbounded code behind.
        """
        data = self._load() if payload is None else payload
        if data is None:
            return False
        deadline = _parse_iso(data.get("expires_at"))
        if deadline is None:
            return True
        return self._clock() >= deadline

    def status(self) -> Dict[str, Any]:
        payload = self._load()
        return {
            "paired": payload is not None,
            "path": str(self._path),
            "created_at": (payload or {}).get("created_at", ""),
            "expires_at": (payload or {}).get("expires_at", ""),
            "expired": bool(payload) and self.is_expired(payload),
            "ttl_minutes": int(round(self._ttl_seconds / 60.0)),
        }


# ---------------------------------------------------------------------------
# Conversation store
# ---------------------------------------------------------------------------


def mobile_db_path(config: Any = None) -> Path:
    """Return the conversation database path for *config*."""
    nico = getattr(config, "nico", None) if config is not None else None
    configured = str(getattr(nico, "mobile_db_path", "") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return get_config_dir() / "nico_mobile.db"


class MobileConversationStore:
    """SQLite history shared by the web app and the WhatsApp bridge."""

    def __init__(self, db_path: Optional[Any] = None, *, config: Any = None) -> None:
        self._db_path = Path(db_path) if db_path is not None else mobile_db_path(config)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self._db_path), check_same_thread=False, timeout=30.0
        )
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout = 30000")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_mobile_messages
                ON messages(conversation_id, id);
            """
        )
        self._conn.commit()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def append(
        self,
        conversation_id: str,
        role: str,
        content: str,
        *,
        source: str = "",
        now: Optional[float] = None,
    ) -> None:
        stamp = _now_iso(now)
        with self._lock:
            self._conn.execute(
                "INSERT INTO conversations(id, source, created_at, updated_at)"
                " VALUES(?, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET updated_at = excluded.updated_at",
                (conversation_id, source, stamp, stamp),
            )
            self._conn.execute(
                "INSERT INTO messages(conversation_id, role, content, created_at,"
                " source) VALUES(?, ?, ?, ?, ?)",
                (conversation_id, role, content, stamp, source),
            )
            self._conn.commit()

    def history(
        self, conversation_id: str, limit: Optional[int] = None
    ) -> List[Dict[str, str]]:
        query = (
            "SELECT role, content, created_at FROM messages"
            " WHERE conversation_id = ? ORDER BY id DESC"
        )
        params: Tuple[Any, ...] = (conversation_id,)
        if limit is not None:
            query += " LIMIT ?"
            params += (int(limit),)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [
            {"role": row[0], "content": row[1], "created_at": row[2]}
            for row in reversed(rows)
        ]

    def reset(self, conversation_id: str) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM messages WHERE conversation_id = ?",
                (conversation_id,),
            )
            self._conn.execute(
                "DELETE FROM conversations WHERE id = ?", (conversation_id,)
            )
            self._conn.commit()
        return int(cursor.rowcount or 0)

    def conversations(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT c.id, c.source, c.updated_at,"
                " (SELECT COUNT(*) FROM messages m"
                "  WHERE m.conversation_id = c.id) AS message_count"
                " FROM conversations c ORDER BY c.updated_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [
            {
                "id": row[0],
                "source": row[1],
                "updated_at": row[2],
                "messages": row[3],
            }
            for row in rows
        ]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


# ---------------------------------------------------------------------------
# Chat
# ---------------------------------------------------------------------------


def _clean_chat_text(value: Any, *, limit: int = MAX_CHAT_CHARS) -> str:
    text = str(value or "").strip()
    if not text:
        raise NicoMobileError("A message is required.")
    if len(text) > limit:
        raise NicoMobileError(
            f"That message is too long ({len(text)} > {limit} characters)."
        )
    if _CONTROL_CHARS.search(text):
        raise NicoMobileError("That message contains control characters.")
    return text


def normalize_conversation_id(value: Any, *, source: str = "web") -> str:
    """Return a safe conversation id, defaulting to ``<source>:default``."""
    text = str(value or "").strip()
    if not text:
        return f"{source}:default"
    if not _CONVERSATION_ID.fullmatch(text):
        raise NicoMobileError(
            "A conversation id may use letters, digits and '. _ : @ -' only."
        )
    return text


def chunk_reply(text: str, limit: int = MAX_REPLY_CHARS) -> List[str]:
    """Split a reply into channel-sized chunks without cutting words."""
    body = str(text or "")
    if not body:
        return []
    if len(body) <= limit:
        return [body]
    chunks: List[str] = []
    remaining = body
    while len(remaining) > limit:
        window = remaining[:limit]
        split = window.rfind("\n\n")
        if split < limit // 2:
            split = window.rfind("\n")
        if split < limit // 2:
            split = window.rfind(" ")
        if split <= 0:
            split = limit
        chunks.append(remaining[:split].rstrip())
        remaining = remaining[split:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    return [chunk for chunk in chunks if chunk]


@dataclass(frozen=True, slots=True)
class MobileReply:
    """One completed assistant turn."""

    conversation_id: str
    prompt: str
    reply: str
    created_at: str

    def to_dict(self) -> Dict[str, str]:
        return {
            "conversation_id": self.conversation_id,
            "prompt": self.prompt,
            "reply": self.reply,
            "created_at": self.created_at,
        }


class NicoMobileChat:
    """Run NICO turns for mobile surfaces and keep their history.

    ``ask`` can be injected for tests or for a caller that already owns a
    built system. Otherwise the first turn builds the normal
    :class:`~openjarvis.system.SystemBuilder` system, so mobile access uses the
    same engine, agent, tools and gateway as the CLI.
    """

    def __init__(
        self,
        config: Any = None,
        *,
        system: Any = None,
        ask: Optional[Callable[[str, Sequence[Any]], Any]] = None,
        store: Optional[MobileConversationStore] = None,
        gateway: Any = None,
        history_limit: Optional[int] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if config is None:
            from openjarvis.core.config import load_config

            config = load_config()
        self._config = config
        self._system = system
        self._ask = ask
        self._store = store or MobileConversationStore(config=config)
        self._owns_store = store is None
        self._gateway = gateway
        self._clock = clock
        nico = getattr(config, "nico", None)
        configured_limit = int(getattr(nico, "mobile_max_history", 20) or 20)
        requested = configured_limit if history_limit is None else int(history_limit)
        self._history_limit = max(0, min(requested, 200))
        self._allow_approvals = bool(getattr(nico, "mobile_allow_approvals", True))
        self._build_lock = threading.Lock()

    # -- shared state ------------------------------------------------------

    @property
    def config(self) -> Any:
        return self._config

    @property
    def store(self) -> MobileConversationStore:
        return self._store

    @property
    def allow_approvals(self) -> bool:
        return self._allow_approvals

    def tier(self) -> Tuple[str, Any]:
        """Return the installed gateway's autonomy tier (label, ceiling)."""
        from openjarvis.nico.autonomy import TIER_LABELS
        from openjarvis.security.permission_gateway import RiskLevel

        gateway = self._resolve_gateway()
        if gateway is not None:
            ceiling = getattr(gateway, "auto_approve_max_risk", RiskLevel.LOW)
        else:
            nico = getattr(self._config, "nico", None)
            ceiling = RiskLevel.parse(
                getattr(nico, "auto_approve_max_risk", "low"), RiskLevel.LOW
            )
        return TIER_LABELS.get(ceiling, "assist"), ceiling

    def _resolve_gateway(self) -> Any:
        if self._gateway is None:
            from openjarvis.nico.scheduler import resolve_gateway

            try:
                self._gateway = resolve_gateway(self._config)
            except Exception as exc:  # noqa: BLE001 - reported, never guessed
                logger.error("No permission gateway for mobile access: %s", exc)
                return None
        return self._gateway

    def _ensure_system(self) -> Any:
        if self._system is not None:
            return self._system
        with self._build_lock:
            if self._system is None:
                from openjarvis.system import SystemBuilder

                try:
                    self._system = SystemBuilder(self._config).build()
                except Exception as exc:  # noqa: BLE001 - surfaced to the caller
                    raise NicoMobileError(
                        f"NICO could not start its local inference engine: {exc}"
                    ) from exc
        return self._system

    def _run_ask(self, prompt: str, prior: Sequence[Any]) -> str:
        try:
            if self._ask is not None:
                result = self._ask(prompt, prior)
            else:
                system = self._ensure_system()
                result = system.ask(
                    prompt,
                    context=False,
                    prior_messages=list(prior) if prior else None,
                )
        except NicoMobileError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported as a chat error
            raise NicoMobileError(f"NICO could not answer that: {exc}") from exc
        if isinstance(result, dict):
            result = result.get("content", "")
        text = "" if result is None else str(result)
        if not text.strip():
            raise NicoMobileError("NICO returned an empty reply.")
        return text.strip()

    def _prior_messages(self, conversation_id: str) -> List[Any]:
        if self._history_limit <= 0:
            return []
        from openjarvis.core.types import Message, Role

        prior: List[Any] = []
        for row in self._store.history(conversation_id, limit=self._history_limit):
            try:
                role = Role(row["role"])
            except ValueError:
                role = Role.USER
            prior.append(Message(role=role, content=row["content"]))
        return prior

    # -- chat --------------------------------------------------------------

    def respond(
        self,
        conversation_id: Any,
        text: Any,
        *,
        source: str = "web",
    ) -> MobileReply:
        """Run one turn and persist both sides of it."""
        conversation = normalize_conversation_id(conversation_id, source=source)
        prompt = _clean_chat_text(text)
        prior = self._prior_messages(conversation)
        stamp = self._clock()
        self._store.append(conversation, "user", prompt, source=source, now=stamp)
        reply = self._run_ask(prompt, prior)
        self._store.append(
            conversation, "assistant", reply, source=source, now=self._clock()
        )
        return MobileReply(
            conversation_id=conversation,
            prompt=prompt,
            reply=reply,
            created_at=_now_iso(self._clock()),
        )

    def history(self, conversation_id: Any, limit: int = 50) -> List[Dict[str, str]]:
        conversation = normalize_conversation_id(conversation_id)
        return self._store.history(conversation, limit=max(1, min(int(limit), 200)))

    def reset(self, conversation_id: Any) -> int:
        conversation = normalize_conversation_id(conversation_id)
        return self._store.reset(conversation)

    def conversations(self, limit: int = 50) -> List[Dict[str, Any]]:
        return self._store.conversations(limit=limit)

    # -- approvals ---------------------------------------------------------

    def pending_approvals(self) -> List[Dict[str, Any]]:
        """Return pending gateway approvals without their confirmation codes."""
        from openjarvis.security.permission_gateway import RiskLevel

        gateway = self._resolve_gateway()
        if gateway is None:
            return []
        try:
            records = gateway.pending()
        except Exception as exc:  # noqa: BLE001 - an inbox that cannot read is empty
            logger.error("Could not read pending approvals: %s", exc)
            return []
        pending = []
        for record in records:
            risk = record.risk
            pending.append(
                {
                    "id": record.id,
                    "tool": record.tool,
                    "agent_id": record.agent_id,
                    "risk": getattr(risk, "label", str(risk)),
                    "preview": record.params_preview,
                    "created_at": record.created_at,
                    "expires_at": record.expires_at,
                    "confirmation_required": risk >= RiskLevel.CRITICAL,
                }
            )
        return pending

    def decide_approval(
        self,
        approval_id: Any,
        *,
        approve: bool,
        confirmation: str = "",
        decided_by: str = "mobile",
    ) -> Dict[str, Any]:
        """Record an approval decision from a paired mobile surface."""
        if not self._allow_approvals:
            raise NicoMobileError(
                "Mobile approvals are disabled. Set nico.mobile_allow_approvals "
                "= true to decide approvals from a phone."
            )
        ident = str(approval_id or "").strip()
        if not ident:
            raise NicoMobileError("An approval id is required.")
        gateway = self._resolve_gateway()
        if gateway is None:
            raise NicoMobileError(
                "No permission gateway is installed, so there is nothing to approve."
            )
        try:
            if approve:
                record = gateway.approve(
                    ident,
                    decided_by=decided_by,
                    confirmation=str(confirmation or "").strip(),
                )
            else:
                record = gateway.deny(ident, decided_by=decided_by)
        except ValueError as exc:
            raise NicoMobileError(str(exc)) from exc
        return {
            "id": record.id,
            "tool": record.tool,
            "status": record.status,
            "risk": getattr(record.risk, "label", str(record.risk)),
        }

    # -- lifecycle ---------------------------------------------------------

    def status(self) -> Dict[str, Any]:
        nico = getattr(self._config, "nico", None)
        tier_label, tier_risk = self.tier()
        try:
            conversations = len(self._store.conversations(limit=200))
        except Exception:  # pragma: no cover - defensive
            conversations = 0
        return {
            "assistant": getattr(nico, "assistant_name", "NICO"),
            "tier": tier_label,
            "auto_approve_max_risk": getattr(tier_risk, "label", str(tier_risk)),
            "history_limit": self._history_limit,
            "approvals_allowed": self._allow_approvals,
            "pending_approvals": len(self.pending_approvals()),
            "conversations": conversations,
            "whatsapp_enabled": bool(getattr(nico, "whatsapp_enabled", False)),
        }

    def close(self) -> None:
        if self._owns_store:
            self._store.close()
        system = self._system
        self._system = None
        if system is not None and hasattr(system, "close"):
            try:
                system.close()
            except Exception:  # pragma: no cover - best effort teardown
                logger.debug("System close failed", exc_info=True)


# ---------------------------------------------------------------------------
# WhatsApp chat bridge
# ---------------------------------------------------------------------------

_HELP_TEXT = (
    "NICO on WhatsApp. Send any message to chat.\n\n"
    "Commands:\n"
    "/status — tier, pending approvals and connection state\n"
    "/approvals — list actions waiting for approval\n"
    "/approve <id> [code] — approve one action\n"
    "/deny <id> — deny one action\n"
    "/reset — clear this conversation's history\n"
    "/help — show this message"
)


class WhatsAppChatBridge:
    """Turn allow-listed WhatsApp messages into NICO turns.

    The bridge never answers a sender outside ``nico.whatsapp_allowlist`` and
    never runs a tool itself: it only asks :class:`NicoMobileChat`, which goes
    through the ordinary agent and permission gateway.
    """

    def __init__(
        self,
        chat: NicoMobileChat,
        whatsapp: Any = None,
        *,
        account: str = "default",
        clock: Callable[[], float] = time.time,
        dedupe_path: Optional[str] = None,
    ) -> None:
        self._chat = chat
        self._whatsapp = whatsapp
        self._account = str(account or "default").strip().lower()
        self._clock = clock
        self._seen: Deque[str] = deque(maxlen=_SEEN_MESSAGE_LIMIT)
        self._seen_lock = threading.Lock()
        self._dedupe_path = self._resolve_dedupe_path(dedupe_path)
        self._load_seen()

    def _resolve_dedupe_path(self, explicit: Optional[str]) -> Optional[Path]:
        if explicit:
            return Path(explicit).expanduser()
        try:
            from openjarvis.core.config import load_config
            from openjarvis.core.paths import get_config_dir

            config = getattr(self._chat, "config", None) or load_config()
            configured = str(getattr(config.nico, "whatsapp_seen_file", "") or "")
            return (
                Path(configured).expanduser()
                if configured
                else (get_config_dir() / "nico_whatsapp_seen.json")
            )
        except Exception:  # pragma: no cover - config is optional for the bridge
            return None

    def _load_seen(self) -> None:
        if self._dedupe_path is None or not self._dedupe_path.exists():
            return
        try:
            import json as _json

            values = _json.loads(self._dedupe_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(values, list):
            with self._seen_lock:
                self._seen.extend(str(item) for item in values[-_SEEN_MESSAGE_LIMIT:])

    def _save_seen(self) -> None:
        if self._dedupe_path is None:
            return
        import json as _json

        try:
            self._dedupe_path.parent.mkdir(parents=True, exist_ok=True)
            with self._seen_lock:
                values = list(self._seen)
            self._dedupe_path.write_text(
                _json.dumps(values[-_SEEN_MESSAGE_LIMIT:]), encoding="utf-8"
            )
        except OSError:  # pragma: no cover - disk failure must not break chat
            logger.debug("Could not persist WhatsApp message ids", exc_info=True)

    @property
    def chat(self) -> NicoMobileChat:
        return self._chat

    @property
    def whatsapp(self) -> Any:
        if self._whatsapp is None:
            from openjarvis.nico.whatsapp import NicoWhatsApp

            self._whatsapp = NicoWhatsApp()
        return self._whatsapp

    def _is_duplicate(self, message_id: str) -> bool:
        if not message_id:
            return False
        with self._seen_lock:
            if message_id in self._seen:
                return True
            self._seen.append(message_id)
        self._save_seen()
        return False

    def handle_inbound(
        self,
        account_id: Any,
        sender: Any,
        text: Any,
        *,
        conversation_id: str = "",
        message_id: str = "",
        is_group: bool = False,
        from_me: bool = False,
        media_path: str = "",
        media_kind: str = "",
    ) -> Optional[str]:
        """Return the reply for one inbound message, or ``None`` to stay silent."""
        from openjarvis.nico.whatsapp import NicoWhatsAppError

        try:
            message = self.whatsapp.filter_inbound(
                account_id,
                sender,
                text,
                conversation_id=conversation_id,
                message_id=message_id,
                is_group=is_group,
                from_me=from_me,
                media_path=media_path,
                media_kind=media_kind,
            )
        except NicoWhatsAppError:
            logger.info("Ignoring WhatsApp message that failed the allow-list")
            return None
        if message is None:
            return None
        if self._is_duplicate(message.message_id):
            logger.info("Ignoring duplicate WhatsApp message %s", message.message_id)
            return None

        text = message.text
        if message.media_kind in {"audio", "voice"} and message.media_path:
            from openjarvis.nico.whatsapp import transcribe_voice_note

            try:
                transcript = transcribe_voice_note(message.media_path)
            except Exception as exc:  # noqa: BLE001 - report, never crash
                logger.warning("Voice-note transcription failed: %s", exc)
                return (
                    "NICO could not transcribe that voice note. Check that a "
                    "local speech backend is installed."
                )
            heard = str(transcript.get("text", "") or "").strip()
            if not heard:
                return "NICO did not hear any speech in that voice note."
            text = heard

        conversation = f"wa:{message.account_id}:{message.sender}"

        # Identity is established only now: the allow-list has accepted this
        # message, and the actor is the contact, never a device or the owner.
        # An unlisted contact was refused above and never reaches this point.
        from openjarvis.security.actor import use_actor, whatsapp_actor

        actor = whatsapp_actor(message.sender, account=message.account_id)
        try:
            with use_actor(actor):
                return self._dispatch(conversation, text)
        except NicoMobileError as exc:
            text = str(exc)
            # ``NicoMobileChat`` already prefixes its own failures.
            if text.startswith("NICO"):
                return text
            return f"NICO could not complete that: {text}"
        except Exception as exc:  # noqa: BLE001 - a bridge must never die
            logger.exception("WhatsApp chat turn failed")
            return f"NICO hit an unexpected error: {type(exc).__name__}"

    def _dispatch(self, conversation: str, text: str) -> str:
        stripped = text.strip()
        if not stripped.startswith("/"):
            return self._chat.respond(conversation, stripped, source="whatsapp").reply
        name, _, argument = stripped[1:].partition(" ")
        command = name.strip().lower()
        argument = argument.strip()

        if command in {"help", "start"}:
            return _HELP_TEXT
        if command == "reset":
            removed = self._chat.reset(conversation)
            return f"Conversation cleared ({removed} message(s) removed)."
        if command == "status":
            return self._status_text()
        if command == "approvals":
            return self._approvals_text()
        if command in {"approve", "deny"}:
            return self._decide_text(command == "approve", argument)
        return f"Unknown command '/{command}'.\n\n{_HELP_TEXT}"

    def _status_text(self) -> str:
        status = self._chat.status()
        _, tier_risk = self._chat.tier()
        pending = status.get("pending_approvals", 0)
        return (
            f"NICO is up as {status.get('assistant')}.\n"
            f"Autonomy: {status.get('tier')} (auto-approve through "
            f"{getattr(tier_risk, 'label', tier_risk)} risk)\n"
            f"Pending approvals: {pending}\n"
            f"Conversation history: {status.get('history_limit')} messages"
        )

    def _approvals_text(self) -> str:
        if not self._chat.allow_approvals:
            return "Mobile approvals are disabled in this NICO configuration."
        pending = self._chat.pending_approvals()
        if not pending:
            return "No actions are waiting for approval."
        lines = ["Actions waiting for approval:"]
        for item in pending:
            flag = (
                " (critical: confirmation code required)"
                if item.get("confirmation_required")
                else ""
            )
            lines.append(
                f"- {item['id']} {item['tool']} [{item['risk']}]{flag}\n"
                f"  {item.get('preview') or '{}'}"
            )
        lines.append("Approve with /approve <id> [code], deny with /deny <id>.")
        return "\n".join(lines)

    def _decide_text(self, approve: bool, argument: str) -> str:
        parts = argument.split()
        if not parts:
            verb = "approve" if approve else "deny"
            return f"Usage: /{verb} <approval-id> [confirmation-code]"
        approval_id, confirmation = parts[0], " ".join(parts[1:])
        try:
            result = self._chat.decide_approval(
                approval_id,
                approve=approve,
                confirmation=confirmation,
                decided_by="whatsapp",
            )
        except NicoMobileError as exc:
            return f"Could not record that decision: {exc}"
        verb = "Approved" if approve else "Denied"
        return f"{verb} {result['id']} ({result['tool']}, {result['risk']})."

    # -- runtime -----------------------------------------------------------

    def _reply_target(self, message: Any) -> str:
        if message.conversation_id:
            return message.conversation_id
        from openjarvis.nico.whatsapp import contact_jid

        return contact_jid(message.sender)

    def _on_channel_message(self, cm: Any) -> None:
        """Handle one channel callback: answer it on the same conversation."""
        conversation_id = str(getattr(cm, "conversation_id", "") or "")
        reply = self.handle_inbound(
            self._account,
            getattr(cm, "sender", ""),
            getattr(cm, "content", ""),
            conversation_id=conversation_id,
            message_id=str(getattr(cm, "message_id", "") or ""),
            is_group=bool(getattr(cm, "metadata", {}).get("is_group", False)),
        )
        if not reply:
            return
        channel = self.whatsapp.channel_for(self._account)
        target = conversation_id
        if not target:
            from openjarvis.nico.whatsapp import contact_jid

            target = contact_jid(getattr(cm, "sender", ""))
        for chunk in chunk_reply(reply):
            try:
                if not channel.send(target, chunk):
                    logger.warning("WhatsApp bridge refused a reply chunk")
                    return
            except Exception:  # noqa: BLE001 - keep the bridge alive
                logger.exception("WhatsApp reply failed")
                return

    def connect(self) -> str:
        return self.whatsapp.connect(self._account)

    def run(self, stop_event: Optional[threading.Event] = None) -> None:
        """Connect the bridge and answer messages until interrupted."""
        channel = self.whatsapp.channel_for(self._account)
        status = self.connect()
        channel.on_message(self._on_channel_message)
        logger.info("NICO WhatsApp chat bridge connected (%s)", status)
        event = stop_event or threading.Event()
        while not event.wait(0.5):
            continue


__all__ = [
    "MAX_CHAT_CHARS",
    "MAX_REPLY_CHARS",
    "MobileConversationStore",
    "MobileNotPairedError",
    "MobilePairingExpiredError",
    "MobilePairingLockedError",
    "PAIRING_TTL_SECONDS",
    "MobileReply",
    "NicoMobileChat",
    "NicoMobileError",
    "PairingStore",
    "WhatsAppChatBridge",
    "chunk_reply",
    "generate_pair_code",
    "mobile_db_path",
    "normalize_conversation_id",
    "normalize_pair_code",
    "pairing_path",
]
