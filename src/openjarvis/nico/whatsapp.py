"""NICO WhatsApp policy — dual accounts, contact allow-lists and gated sends.

The foundation already ships a bidirectional Baileys channel
(:class:`openjarvis.channels.whatsapp_baileys.WhatsAppBaileysChannel`) that
speaks a JSON-line protocol to a Node bridge. This module does not replace it;
it adds the policy NICO needs on top:

* several WhatsApp sessions (accounts), each with its own auth directory, so
  the user's number and a dedicated assistant number never share credentials;
* a contact allow-list consulted for both outbound sends and inbound messages;
* bounded message text and explicit refusals instead of best-effort behaviour;
* group messages denied by default.

An empty allow-list denies every contact in both directions. Silence is never
treated as permission, and the permission gateway remains the authority for
whether an outbound send runs at all.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from openjarvis.channels._stubs import ChannelStatus
from openjarvis.channels.bridge_ownership import describe_owner, read_bridge_status
from openjarvis.channels.whatsapp_safety import mask_contact, sanitize
from openjarvis.core.paths import get_config_dir

logger = logging.getLogger("openjarvis.nico.whatsapp")

MAX_MESSAGE_CHARS = 4096
_CONTACT_DIGITS = re.compile(r"^\d{7,15}$")
_ACCOUNT_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class NicoWhatsAppError(RuntimeError):
    """Raised when a WhatsApp operation is invalid or cannot run."""


class WhatsAppNotConfiguredError(NicoWhatsAppError):
    """Raised when WhatsApp is disabled or has no usable account."""


class WhatsAppNotAllowedError(NicoWhatsAppError):
    """Raised when a contact is not in the allow-list."""


class WhatsAppUnavailableError(NicoWhatsAppError):
    """Raised when the bridge is not connected or refuses a send."""


class WhatsAppUncertainError(WhatsAppUnavailableError):
    """Raised when a send may or may not have reached the recipient.

    The bridge accepted the command but its acknowledgement never arrived. The
    message may already be delivered, so this is *not* a plain failure: retrying
    it blindly can duplicate a notification, and treating it as success claims
    delivery nobody observed. Callers must record it as uncertain.
    """


def _field(item: Any, name: str, default: Any = None) -> Any:
    """Read one account field from either a config object or a mapping."""
    if isinstance(item, Mapping):
        return item.get(name, default)
    return getattr(item, name, default)


def normalize_contact(value: Any) -> str:
    """Return the E.164 digits for a phone number or WhatsApp JID.

    Accepts ``+1 (555) 123-4567``, ``15551234567`` and
    ``15551234567@s.whatsapp.net``. Anything that is not a plausible phone
    number is refused rather than guessed at.
    """
    text = str(value or "").strip()
    if not text:
        raise NicoWhatsAppError("A WhatsApp contact is required.")
    if "@" in text:
        text = text.split("@", 1)[0]
    if ":" in text:
        text = text.split(":", 1)[0]
    digits = re.sub(r"[\s+\-().]", "", text)
    if not _CONTACT_DIGITS.fullmatch(digits):
        raise NicoWhatsAppError(
            "A WhatsApp contact must be a phone number with 7-15 digits."
        )
    return digits


def contact_jid(value: Any) -> str:
    """Return the individual WhatsApp JID for *value*."""
    return f"{normalize_contact(value)}@s.whatsapp.net"


def is_group_jid(value: Any) -> bool:
    """Return whether *value* is a WhatsApp group JID."""
    return str(value or "").strip().lower().endswith("@g.us")


def parse_allowlist(value: Any) -> List[str]:
    """Normalize a config allow-list (comma string or iterable) to digits."""
    if value is None:
        return []
    if isinstance(value, str):
        candidates: Iterable[Any] = value.split(",")
    elif isinstance(value, (list, tuple, set)):
        candidates = value
    else:
        raise NicoWhatsAppError(
            "The WhatsApp allow-list must be a comma-separated string or a list."
        )
    contacts: List[str] = []
    for candidate in candidates:
        text = str(candidate or "").strip()
        if not text:
            continue
        try:
            digits = normalize_contact(text)
        except NicoWhatsAppError as exc:
            raise NicoWhatsAppError(
                f"Invalid WhatsApp allow-list entry {text!r}: {exc}"
            ) from exc
        if digits not in contacts:
            contacts.append(digits)
    return contacts


def _clean_message(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise NicoWhatsAppError("A WhatsApp message is required.")
    if len(text) > MAX_MESSAGE_CHARS:
        raise NicoWhatsAppError(
            f"The WhatsApp message is too long "
            f"({len(text)} > {MAX_MESSAGE_CHARS} characters)."
        )
    if _CONTROL_CHARS.search(text):
        raise NicoWhatsAppError("The WhatsApp message contains control characters.")
    return text


def _bounded_inbound(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) <= MAX_MESSAGE_CHARS:
        return text
    return text[:MAX_MESSAGE_CHARS].rstrip() + "\n[truncated]"


@dataclass(frozen=True, slots=True)
class WhatsAppAccount:
    """One configured WhatsApp session."""

    id: str
    auth_dir: str
    display_name: str
    role: str
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class InboundWhatsAppMessage:
    """An allow-listed inbound message ready for the assistant."""

    account_id: str
    sender: str
    sender_jid: str
    text: str
    conversation_id: str = ""
    message_id: str = ""
    is_group: bool = False
    media_kind: str = ""
    media_path: str = ""


class NicoWhatsApp:
    """Dual-account WhatsApp routing with allow-list enforcement."""

    #: ``send`` accepts the caller's idempotency key for one logical message.
    supports_client_id = True

    def __init__(
        self,
        nico: Any = None,
        baileys: Any = None,
        *,
        channel_factory: Any = None,
    ) -> None:
        if nico is None or baileys is None:
            from openjarvis.core.config import load_config

            config = load_config()
            if nico is None:
                nico = config.nico
            if baileys is None:
                baileys = getattr(config.channel, "whatsapp_baileys", None)
        self._enabled = bool(getattr(nico, "whatsapp_enabled", False))
        self._allow_groups = bool(getattr(nico, "whatsapp_allow_groups", False))
        self._allowlist = parse_allowlist(getattr(nico, "whatsapp_allowlist", ""))
        self._accounts = self._build_accounts(
            getattr(nico, "whatsapp_accounts", None),
            baileys,
        )
        self._channels: Dict[str, Any] = {}
        self._factory = channel_factory or self._default_factory

    # -- configuration -----------------------------------------------------

    @staticmethod
    def _build_accounts(raw_accounts: Any, baileys: Any) -> List[WhatsAppAccount]:
        raw = list(raw_accounts or [])
        if not raw:
            auth_dir = str(getattr(baileys, "auth_dir", "") or "").strip()
            if not auth_dir:
                auth_dir = str(get_config_dir() / "whatsapp_baileys_bridge" / "auth")
            name = str(getattr(baileys, "assistant_name", "") or "NICO").strip()
            own_number = bool(getattr(baileys, "assistant_has_own_number", False))
            raw = [
                {
                    "id": "default",
                    "auth_dir": auth_dir,
                    "display_name": name,
                    "role": "assistant" if own_number else "user",
                    "enabled": True,
                }
            ]

        accounts: List[WhatsAppAccount] = []
        seen: set[str] = set()
        for item in raw:
            account_id = str(_field(item, "id", "") or "").strip().lower()
            auth_dir = str(_field(item, "auth_dir", "") or "").strip()
            display_name = str(_field(item, "display_name", "") or account_id).strip()
            role = str(_field(item, "role", "user") or "user").strip().lower()
            enabled = bool(_field(item, "enabled", True))

            if not _ACCOUNT_ID.fullmatch(account_id):
                raise NicoWhatsAppError(
                    "Each WhatsApp account needs an id of 1-32 lowercase "
                    "letters, digits, '-' or '_'."
                )
            if account_id in seen:
                raise NicoWhatsAppError(f"Duplicate WhatsApp account id: {account_id}")
            if not auth_dir:
                raise NicoWhatsAppError(
                    f"WhatsApp account {account_id!r} needs its own auth_dir "
                    "so two sessions never share credentials."
                )
            if role not in {"user", "assistant"}:
                raise NicoWhatsAppError(
                    f"WhatsApp account {account_id!r} role must be 'user' or "
                    "'assistant'."
                )
            seen.add(account_id)
            accounts.append(
                WhatsAppAccount(
                    id=account_id,
                    auth_dir=auth_dir,
                    display_name=display_name or account_id,
                    role=role,
                    enabled=enabled,
                )
            )
        return accounts

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def allow_groups(self) -> bool:
        return self._allow_groups

    @property
    def allowlist(self) -> List[str]:
        return list(self._allowlist)

    @property
    def accounts(self) -> List[WhatsAppAccount]:
        return list(self._accounts)

    def is_allowed(self, contact: Any) -> bool:
        try:
            return normalize_contact(contact) in self._allowlist
        except NicoWhatsAppError:
            return False

    # -- lifecycle ---------------------------------------------------------

    def _default_factory(self, account: WhatsAppAccount) -> Any:
        from openjarvis.channels.whatsapp_baileys import WhatsAppBaileysChannel

        return WhatsAppBaileysChannel(
            auth_dir=account.auth_dir,
            assistant_name=account.display_name,
            assistant_has_own_number=account.role == "assistant",
        )

    def _ensure_enabled(self) -> None:
        if not self._enabled:
            raise WhatsAppNotConfiguredError(
                "WhatsApp is not enabled. Set nico.whatsapp_enabled = true and "
                "list allowed contacts in nico.whatsapp_allowlist."
            )

    def _account(self, account_id: Any) -> WhatsAppAccount:
        wanted = str(account_id or "default").strip().lower()
        for account in self._accounts:
            if account.id == wanted:
                if not account.enabled:
                    raise WhatsAppNotConfiguredError(
                        f"WhatsApp account {wanted!r} is disabled."
                    )
                return account
        raise NicoWhatsAppError(f"Unknown WhatsApp account: {wanted}")

    def channel_for(self, account_id: Any = "default") -> Any:
        """Return (and lazily create) the channel for one account."""
        account = self._account(account_id)
        channel = self._channels.get(account.id)
        if channel is None:
            channel = self._factory(account)
            self._channels[account.id] = channel
        return channel

    def connect(self, account_id: Any = "default") -> str:
        """Connect one account's bridge and return its status."""
        self._ensure_enabled()
        channel = self.channel_for(account_id)
        channel.connect()
        status = channel.status()
        return getattr(status, "value", str(status))

    def disconnect_all(self) -> None:
        for channel in self._channels.values():
            try:
                channel.disconnect()
            except Exception:  # pragma: no cover - best-effort cleanup
                logger.debug("WhatsApp disconnect failed", exc_info=True)
        self._channels.clear()

    def status(self) -> Dict[str, Any]:
        """Report configuration and connection state without connecting."""
        accounts = []
        for account in self._accounts:
            channel = self._channels.get(account.id)
            status = channel.status() if channel is not None else None
            # Read-only session facts, including a bridge owned by another
            # process (normally `jarvis serve`). Nothing here starts a bridge.
            session = self.account_session(account.id)
            accounts.append(
                {
                    "id": account.id,
                    "role": account.role,
                    "display_name": account.display_name,
                    "enabled": account.enabled,
                    "connected": status == ChannelStatus.CONNECTED,
                    "session": session.get("status", ""),
                    "process": session.get("process", "unknown"),
                    "bridge_owner": session.get("owner", {}),
                    "shared_state": session.get("shared_state", ""),
                }
            )
        return {
            "enabled": self._enabled,
            "allow_groups": self._allow_groups,
            "allowlist": list(self._allowlist),
            "accounts": accounts,
        }

    @staticmethod
    def _credentials_state(account: Any) -> str:
        """Return whether an account ever stored a login, without reading it.

        Only the presence of the Baileys auth file is inspected: its contents
        are never opened, parsed or logged, so nothing secret can reach a
        status view. Presence is *not* treated as an authenticated connection.
        """
        auth_dir = str(getattr(account, "auth_dir", "") or "").strip()
        if not auth_dir:
            return "unknown"
        try:
            if (Path(auth_dir).expanduser() / "creds.json").is_file():
                return "present"
        except OSError:
            return "unknown"
        return "missing"

    def account_session(self, account_id: Any) -> Dict[str, Any]:
        """Report one account's session state without opening anything.

        Read-only and side-effect free: it consults the channel already
        created in this process, whose status comes from the Baileys bridge's
        own ``status``/``error`` events, and whether a QR login has ever stored
        credentials. It never connects, never starts the bridge, never triggers
        a login, and returns no credential contents or QR data — only coarse
        state, so the result is safe for health output and logs.
        """
        try:
            account = self._account(account_id)
        except NicoWhatsAppError:
            return {
                "account": str(account_id or ""),
                "known": False,
                "role": "",
                "channel": False,
                "status": "",
                "logged_out": False,
                "error": False,
                "qr_pending": False,
                "process": "unknown",
                "credentials": "unknown",
            }

        channel = self._channels.get(account.id)

        detail: Dict[str, Any] = {}
        describe = getattr(channel, "status_detail", None)
        if callable(describe):
            try:
                detail = dict(describe() or {})
            except Exception:  # noqa: BLE001 - diagnostics never raise
                detail = {}

        # The channel reads its status and its flags in one locked snapshot, so
        # prefer the status carried inside that snapshot. A separate
        # ``status()`` call could pair a newer status with older flags and
        # describe a state the bridge never reported. ``status_detail()``
        # reports ``ChannelStatus.value``; the fallback below only serves a
        # channel that has no snapshot support at all.
        status = str(detail.get("status") or "")
        if not status and channel is not None:
            try:
                value = channel.status()
            except Exception:  # noqa: BLE001 - unreadable is simply unknown
                value = None
            status = str(getattr(value, "value", value) or "")

        # A bridge owned by a *different* process (normally `jarvis serve`)
        # publishes coarse state next to the auth directory. Reading it is what
        # lets a health check answer for the serving process without starting a
        # bridge of its own. It is fail-closed: a stale, corrupt or dead-owner
        # file reads as nothing at all.
        shared = read_bridge_status(account.auth_dir)
        owner = describe_owner(account.auth_dir)

        return {
            "account": account.id,
            "known": True,
            "role": account.role,
            "channel": channel is not None,
            "status": status,
            "logged_out": bool(detail.get("logged_out", False)),
            "error": bool(detail.get("error", False)),
            "qr_pending": bool(detail.get("qr_pending", False)),
            # "running" | "exited" | "none" | "unknown": a channel that cannot
            # report process state is unknown, never assumed to be running.
            "process": str(detail.get("process") or "unknown"),
            "credentials": self._credentials_state(account),
            "owner": owner,
            "shared_state": str(shared.get("state") or ""),
            "shared_age_seconds": shared.get("age_seconds"),
            "shared_logged_out": bool(shared.get("logged_out")),
        }

    # -- outbound ----------------------------------------------------------

    def send(
        self,
        account_id: Any,
        contact: Any,
        message: Any,
        *,
        client_id: str = "",
    ) -> Dict[str, Any]:
        """Send one message to an allow-listed contact through one account.

        Success means the bridge *acknowledged* the send. An unanswered send
        raises :class:`WhatsAppUncertainError` instead of either claiming
        success nobody observed or asserting a failure that may not have
        happened. ``client_id`` is the caller's idempotency key for this logical
        message; the bridge deduplicates a repeated id within its lifetime.
        """
        self._ensure_enabled()
        account = self._account(account_id)
        digits = normalize_contact(contact)
        if digits not in self._allowlist:
            raise WhatsAppNotAllowedError(
                f"WhatsApp contact {mask_contact(digits)} is not in"
                " nico.whatsapp_allowlist."
            )
        text = _clean_message(message)

        channel = self.channel_for(account.id)
        try:
            if channel.status() != ChannelStatus.CONNECTED:
                channel.connect()
        except Exception as exc:
            raise WhatsAppUnavailableError(
                f"WhatsApp account {account.id!r} could not connect: "
                f"{type(exc).__name__}"
            ) from exc
        if channel.status() != ChannelStatus.CONNECTED:
            raise WhatsAppUnavailableError(
                f"WhatsApp account {account.id!r} is not connected. Complete the "
                "WhatsApp bridge login for that account first."
            )

        metadata: Dict[str, Any] = {"account": account.id, "source": "nico"}
        if client_id:
            metadata["client_id"] = str(client_id)

        message_id = ""
        detailed = getattr(channel, "send_detailed", None)
        if callable(detailed):
            outcome = detailed(
                contact_jid(digits),
                text,
                conversation_id="",
                metadata=metadata,
            )
            if not outcome.ok:
                code = str(outcome.code or "send-failed")
                if str(outcome.status) == "uncertain":
                    raise WhatsAppUncertainError(
                        f"WhatsApp account {account.id!r} did not acknowledge"
                        f" the message ({code}); it may or may not have been"
                        " delivered, so it is not retried automatically."
                    )
                raise WhatsAppUnavailableError(
                    f"WhatsApp account {account.id!r} refused the message"
                    f" ({code}: {sanitize(outcome.detail) or 'no detail'})."
                )
            message_id = str(outcome.message_id or "")
        elif not channel.send(
            contact_jid(digits),
            text,
            conversation_id="",
            metadata=metadata,
        ):
            raise WhatsAppUnavailableError(
                f"WhatsApp account {account.id!r} refused the message."
            )

        logger.info(
            "WhatsApp message sent from %s to %s",
            account.id,
            mask_contact(digits),
        )
        return {
            "account": account.id,
            "contact": digits,
            "jid": contact_jid(digits),
            "chars": len(text),
            "status": "sent",
            "message_id": message_id,
        }

    # -- inbound -----------------------------------------------------------

    def filter_inbound(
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
    ) -> Optional[InboundWhatsAppMessage]:
        """Return an inbound message only when it passes every gate.

        Blocked senders, group messages (unless explicitly allowed), empty
        text and messages from the linked account itself are dropped.
        """
        if not self._enabled:
            return None
        try:
            account = self._account(account_id)
        except NicoWhatsAppError:
            return None
        if from_me:
            return None

        group = bool(is_group) or is_group_jid(conversation_id)
        if group and not self._allow_groups:
            logger.info("Ignoring WhatsApp group message for account %s", account.id)
            return None
        try:
            digits = normalize_contact(sender)
        except NicoWhatsAppError:
            logger.info(
                "Ignoring WhatsApp message with an invalid sender on account %s",
                account.id,
            )
            return None
        if digits not in self._allowlist:
            logger.info(
                "Ignoring WhatsApp message from a contact outside the allow-list"
                " on account %s",
                account.id,
            )
            return None
        body = _bounded_inbound(text)
        kind = str(media_kind or "").strip().lower()
        media = str(media_path or "").strip()
        if kind not in {"", "audio", "voice", "image", "document"}:
            logger.info("Ignoring WhatsApp message with unsupported media %s", kind)
            return None
        if not body and not (kind in {"audio", "voice"} and media):
            return None
        return InboundWhatsAppMessage(
            account_id=account.id,
            sender=digits,
            sender_jid=contact_jid(digits),
            text=body,
            conversation_id=str(conversation_id or ""),
            message_id=str(message_id or ""),
            is_group=group,
            media_kind=kind,
            media_path=media,
        )


MAX_VOICE_BYTES = 25 * 1024 * 1024


def transcribe_voice_note(
    source: Any,
    *,
    config: Any = None,
    language: Optional[str] = None,
) -> Dict[str, Any]:
    """Transcribe a WhatsApp voice note with the configured local STT backend.

    The file is read as bytes (never executed), bounded to 25 MB, and handed
    to the same speech backend the voice CLI uses. No cloud backend is used
    while NICO is local-only.
    """
    from pathlib import Path

    if isinstance(source, (bytes, bytearray)):
        data = bytes(source)
        suffix = "ogg"
    else:
        path = Path(str(source or ""))
        if not path.is_file():
            raise NicoWhatsAppError(f"Voice note not found: {path}")
        if path.stat().st_size > MAX_VOICE_BYTES:
            raise NicoWhatsAppError("Voice notes are limited to 25 MB.")
        data = path.read_bytes()
        suffix = path.suffix.lstrip(".") or "ogg"
    if not data:
        raise NicoWhatsAppError("The voice note is empty.")
    if len(data) > MAX_VOICE_BYTES:
        raise NicoWhatsAppError("Voice notes are limited to 25 MB.")

    if config is None:
        from openjarvis.core.config import load_config

        config = load_config()
    nico = getattr(config, "nico", None)
    speech = getattr(config, "speech", None)
    backend_name = str(getattr(speech, "backend", "auto") or "auto").lower()
    if bool(getattr(nico, "local_only", True)) and backend_name in {
        "openai",
        "openai_whisper",
        "deepgram",
    }:
        raise NicoWhatsAppError(
            "NICO is local-only but speech.backend is a cloud recognizer; "
            "voice notes need a local backend such as faster-whisper."
        )
    from openjarvis.speech._discovery import get_speech_backend

    backend = get_speech_backend(config)
    if backend is None:
        raise WhatsAppUnavailableError(
            "No speech-to-text backend is available. Install the speech extra "
            "(faster-whisper) so NICO can hear voice notes."
        )
    result = backend.transcribe(data, format=suffix, language=language or None)
    return {
        "text": str(getattr(result, "text", "") or "").strip(),
        "language": getattr(result, "language", None),
        "duration_seconds": float(getattr(result, "duration_seconds", 0) or 0),
    }


__all__ = [
    "InboundWhatsAppMessage",
    "MAX_MESSAGE_CHARS",
    "NicoWhatsApp",
    "NicoWhatsAppError",
    "WhatsAppAccount",
    "WhatsAppNotAllowedError",
    "WhatsAppNotConfiguredError",
    "WhatsAppUncertainError",
    "WhatsAppUnavailableError",
    "contact_jid",
    "is_group_jid",
    "normalize_contact",
    "parse_allowlist",
    "transcribe_voice_note",
]
