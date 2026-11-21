"""NICO notification delivery — a real WhatsApp notifier for the scheduler.

The scheduler used to record every notification as delivered while merely
logging it. This adapter is the actual delivery path:

* it routes only through an enabled ``assistant`` role WhatsApp account, so
  the user's own number is never used — not even as a fallback;
* it only sends to contacts in ``nico.whatsapp_allowlist``;
* it refuses to send at all when no permission gateway is installed, so
  delivery cannot exist outside the Phase 1 security boundary;
* it distinguishes *accepted by the bridge* from *delivered by the provider*.
  The Baileys channel reports whether the bridge took the message, not a
  delivery receipt, so ``supports_receipts`` is false and a successful send is
  recorded as ``sent`` — never as ``delivered``;
* a missing session, a disconnected bridge and a transient send error are
  reported as retryable so the scheduler keeps the notification and retries
  with backoff instead of losing it.

It never authenticates, invents credentials or bypasses the WhatsApp login:
an authenticated session comes from ``jarvis whatsapp`` (QR login) only.
"""

from __future__ import annotations

import hashlib
import logging
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Optional, Tuple

from openjarvis.channels.whatsapp_safety import mask_contact, sanitize

logger = logging.getLogger("openjarvis.nico.notifier")

#: One WhatsApp message; the scheduler body is already bounded, this is the
#: final guard so a long title plus body cannot exceed the channel limit.
MAX_NOTIFICATION_CHARS = 2000

#: A send the bridge acknowledged. It is not proof that the recipient read it.
SENT = "sent"
#: Delivery the provider explicitly confirmed (only when a receipt is exposed).
DELIVERED = "delivered"
#: No usable session or a transient failure: keep the notification and retry.
UNAVAILABLE = "unavailable"
#: A permanent refusal (contact not allow-listed, invalid content): do not retry.
FAILED = "failed"
#: The message may or may not have been delivered: the bridge never answered.
#: Retrying blindly can duplicate it, so it is held for a human decision.
UNCERTAIN = "uncertain"
#: The permission gateway requires an operator decision before this is sent.
APPROVAL_REQUIRED = "approval-required"

# Authorization verdicts persisted with a notification. They are the gateway's
# vocabulary, not a delivery state: a notification can be authorized and still
# fail to send, and that distinction must survive a restart.
DECISION_ALLOWED = "allowed"
DECISION_DENIED = "denied"
DECISION_APPROVAL_REQUIRED = "approval-required"
DECISION_EXPIRED = "expired"
DECISION_REVOKED = "revoked"

#: The gateway agent id used for scheduled outbound notifications. It is part
#: of the approval fingerprint, so it must be stable across retries.
NICO_NOTIFIER_AGENT = "nico.notifier"

#: The capability the scheduled path declares to the gateway. It is the same
#: capability the manual `whatsapp_send` tool declares, so both paths classify
#: identically (`channel:send` is high risk) instead of one silently running
#: under a weaker tier.
_WHATSAPP_SEND_SPEC = SimpleNamespace(required_capabilities=["channel:send"])

_OK_STATUSES = frozenset({SENT, DELIVERED})

# Session states. Every one of them is derived from a read-only signal: the
# Baileys bridge's own status events (through the channel created in this
# process), whether Node.js exists, and whether a QR login ever stored
# credentials. Credential *presence* is never treated as authentication.
SESSION_CONNECTED = "connected"
SESSION_CONNECTING = "connecting"
SESSION_DISCONNECTED = "disconnected"
SESSION_AUTH_INVALID = "auth-invalid"
SESSION_BRIDGE_ERROR = "bridge-error"
SESSION_BRIDGE_UNAVAILABLE = "bridge-unavailable"
SESSION_NO_CREDENTIALS = "missing"
SESSION_UNVERIFIED = "unverified"
SESSION_UNKNOWN = "unknown"

_CHANNEL_CONNECTED = "connected"
_CHANNEL_DISCONNECTED = "disconnected"
_CHANNEL_CONNECTING = "connecting"
_CHANNEL_ERROR = "error"


@dataclass(frozen=True, slots=True)
class DeliveryOutcome:
    """The result of one delivery attempt."""

    status: str
    detail: str = ""
    message_id: str = ""
    retryable: bool = False
    #: Set when the action needs an operator decision before it can run.
    approval_id: str = ""
    #: No channel exists yet (not enabled, no account, no allow-listed
    #: contact, no gateway): the notification stays pending without consuming
    #: a delivery attempt, so configuring the channel later still delivers it.
    deferred: bool = False
    #: The gateway's verdict and the context needed to audit it. Empty when
    #: authorization was never reached (for example, no channel configured).
    auth_decision: str = ""
    auth_actor: str = ""
    auth_reason: str = ""
    correlation_id: str = ""

    @property
    def ok(self) -> bool:
        """True when the message left NICO (accepted or confirmed)."""
        return self.status in _OK_STATUSES

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "detail": self.detail,
            "message_id": self.message_id,
            "retryable": self.retryable,
            "deferred": self.deferred,
            "approval_id": self.approval_id,
            "auth_decision": self.auth_decision,
            "auth_actor": self.auth_actor,
            "auth_reason": self.auth_reason,
            "correlation_id": self.correlation_id,
        }


def _mask(digits: str) -> str:
    """Return a log-safe hint of a contact number."""
    text = str(digits or "")
    if len(text) < 4:
        return "***"
    return f"***{text[-2:]}"


def compose(title: Any, body: Any, *, limit: int = MAX_NOTIFICATION_CHARS) -> str:
    """Render one notification as a single bounded message."""
    head = str(title or "").strip()
    text = str(body or "").strip()
    if head and text:
        message = f"{head}\n\n{text}"
    else:
        message = head or text
    return message[:limit]


def _authorization_verdict(decision: Any, *, allowed: bool) -> Dict[str, str]:
    """Translate a gateway decision into the persisted authorization context.

    The gateway distinguishes an approval request from a denial by
    ``requires_approval``, and names an expired or revoked standing rule in its
    reason. Mapping that explicitly keeps the stored verdict auditable instead
    of collapsing every refusal into ``denied``.
    """
    requires_approval = bool(getattr(decision, "requires_approval", False))
    reason = str(getattr(decision, "reason", "") or "")
    lowered = reason.lower()
    if allowed:
        verdict = DECISION_ALLOWED
    elif requires_approval:
        verdict = DECISION_APPROVAL_REQUIRED
    elif "revoked" in lowered:
        verdict = DECISION_REVOKED
    elif "expire" in lowered:
        verdict = DECISION_EXPIRED
    else:
        verdict = DECISION_DENIED
    return {
        "auth_decision": verdict,
        "auth_actor": NICO_NOTIFIER_AGENT,
        "auth_reason": sanitize(reason)[:200],
        "correlation_id": str(getattr(decision, "approval_id", "") or ""),
    }


def _as_outcome(result: Any) -> DeliveryOutcome:
    """Normalize a notifier return value.

    A plain callable (the interface the scheduler already accepted) returns
    ``None``/``True`` on success, ``False`` on refusal. Anything richer is a
    :class:`DeliveryOutcome`.
    """
    if isinstance(result, DeliveryOutcome):
        return result
    if result is None or result is True:
        return DeliveryOutcome(SENT, "accepted by the notifier")
    if result is False:
        return DeliveryOutcome(
            UNAVAILABLE, "the notifier refused the message", retryable=True
        )
    return DeliveryOutcome(SENT, "accepted by the notifier")


def _bridge_installed() -> bool:
    """Return whether the WhatsApp bridge could run at all (Node.js exists).

    A missing ``node`` is the one bridge-availability fact that can be
    established without side effects. Anything weaker (an uninstalled npm
    package, a bridge that would need to build itself) is deliberately *not*
    guessed at: those stay ``unverified`` instead of being invented.
    """
    return shutil.which("node") is not None


def _session_state(service: Any, account: Any) -> Tuple[str, str, str]:
    """Return ``(state, detail)`` for one account's WhatsApp session.

    Only read-only evidence is used, in order of strength:

    * the live bridge's own status events for the channel already created in
      this process (``connected``, ``disconnected``, a logged-out login, an
      error) — the only trustworthy connection signal;
    * whether Node.js exists at all (``bridge-unavailable``);
    * whether a QR login ever stored credentials (``creds.json`` presence).
      That is reported as ``unverified`` — never as authenticated, because a
      file on disk proves nothing about a live session.

    ``detail`` is a short, log-safe sentence. The third value is the bridge
    process fact (``running``, ``exited``, ``none`` or empty when the channel
    cannot report it), which separates a live bridge that reported an error
    from a bridge whose process is gone. No credential content, QR data or
    phone number is ever included.
    """
    account_id = str(getattr(account, "id", "") or "")
    inspect = getattr(service, "account_session", None)
    if not callable(inspect):
        return SESSION_UNKNOWN, "the WhatsApp service exposes no session state", ""
    try:
        info = dict(inspect(account_id) or {})
    except Exception:  # noqa: BLE001 - unreadable is unknown, never "working"
        info = {}
    if not info.get("known"):
        return SESSION_UNKNOWN, "that WhatsApp account could not be inspected", ""

    process = str(info.get("process") or "")
    if not _bridge_installed():
        return (
            SESSION_BRIDGE_UNAVAILABLE,
            "the WhatsApp bridge is not installed (Node.js was not found)",
            process,
        )

    if info.get("logged_out"):
        return (
            SESSION_AUTH_INVALID,
            "that account's WhatsApp login was invalidated or has expired",
            process,
        )

    status = str(info.get("status") or "")
    if status == _CHANNEL_CONNECTED:
        return (
            SESSION_CONNECTED,
            "the WhatsApp bridge reports an open session",
            process,
        )
    if info.get("shared_state") == _CHANNEL_CONNECTED and not info.get(
        "shared_logged_out"
    ):
        # A bridge owned by *another* process (normally `jarvis serve`)
        # publishes its coarse state next to the auth directory. That file is
        # only readable while its owner is alive and heart-beating, so trusting
        # it is what lets a separate `jarvis health` answer honestly about a
        # server it does not own without starting a bridge of its own.
        return (
            SESSION_CONNECTED,
            "the serving process's WhatsApp bridge reports an open session",
            process or "external",
        )
    if info.get("error") or status == _CHANNEL_ERROR:
        # A reported error says the WhatsApp connection failed. Whether the
        # bridge process is still alive is a separate fact: one is retrying on
        # its own, the other has to be started again.
        if process == "exited":
            return (
                SESSION_BRIDGE_ERROR,
                "the WhatsApp bridge reported an error and its process has exited",
                process,
            )
        return (
            SESSION_BRIDGE_ERROR,
            "the bridge process is running but WhatsApp reported an error",
            process,
        )
    if status == _CHANNEL_CONNECTING:
        return SESSION_CONNECTING, "the WhatsApp bridge is still starting", process

    credentials = str(info.get("credentials") or "unknown")
    if credentials == "missing":
        # A channel object exists as soon as one is requested, and it starts
        # disconnected: an account that never stored a login is "missing",
        # not a dropped connection, so the QR step is the actionable one.
        return (
            SESSION_NO_CREDENTIALS,
            "that account has no stored WhatsApp login",
            process,
        )
    if status == _CHANNEL_DISCONNECTED:
        if process == "exited":
            # A crash, not a pending login: the stored login is still valid and
            # starting the bridge again is what recovers it.
            return (
                SESSION_DISCONNECTED,
                "the WhatsApp bridge process exited without a verified connection",
                process,
            )
        return SESSION_DISCONNECTED, "the WhatsApp bridge is not connected", process
    if credentials == "present":
        return (
            SESSION_UNVERIFIED,
            "credentials are present but the connection is unverified",
            process,
        )
    return (
        SESSION_UNKNOWN,
        "the WhatsApp session state could not be determined",
        process,
    )


class WhatsAppNotifier:
    """Deliver NICO notifications through one configured WhatsApp account."""

    channel = "whatsapp"
    #: The Baileys bridge acknowledges a send; it does not expose receipts.
    supports_receipts = False
    #: The scheduler passes the notification's idempotency key through.
    supports_client_id = True

    def __init__(
        self,
        config: Any,
        *,
        service: Any = None,
        account_id: str = "",
        recipient: str = "",
    ) -> None:
        nico = getattr(config, "nico", None)
        self._config = config
        self._nico = nico
        self._service = service
        self._account_override = str(
            account_id or getattr(nico, "whatsapp_notify_account", "") or ""
        ).strip()
        self._recipient_override = str(
            recipient or getattr(nico, "whatsapp_notify_contact", "") or ""
        ).strip()

    # -- configuration -------------------------------------------------------

    @property
    def service(self) -> Any:
        """Return (and lazily build) the dual-account WhatsApp service."""
        if self._service is None:
            from openjarvis.nico.whatsapp import NicoWhatsApp

            baileys = getattr(
                getattr(self._config, "channel", None), "whatsapp_baileys", None
            )
            self._service = NicoWhatsApp(self._nico, baileys)
        return self._service

    def _route(self) -> Tuple[str, str, Any]:
        """Return ``(account_id, contact_digits, account)`` for the next send."""
        from openjarvis.nico.whatsapp import (
            WhatsAppNotAllowedError,
            WhatsAppNotConfiguredError,
            normalize_contact,
        )

        service = self.service
        if not bool(getattr(service, "enabled", True)):
            raise WhatsAppNotConfiguredError(
                "WhatsApp is not enabled for NICO notifications."
            )
        account_id = self._account_override.strip().lower()
        accounts = list(getattr(service, "accounts", []) or [])
        if not accounts:
            raise WhatsAppNotConfiguredError(
                "No WhatsApp account is configured for NICO notifications."
            )
        if account_id:
            # An explicit selection may narrow the choice, never widen it: it
            # cannot turn the operator's personal account into a delivery
            # channel for unattended NICO notifications.
            account = next((item for item in accounts if item.id == account_id), None)
            if account is None or not account.enabled:
                # Never send through an account id that is not configured: an
                # unknown id used to surface as a permanent provider failure.
                raise WhatsAppNotConfiguredError(
                    f"WhatsApp account {account_id!r} is not an enabled account."
                )
            if account.role != "assistant":
                raise WhatsAppNotConfiguredError(
                    f"WhatsApp account {account_id!r} is a personal (role='user')"
                    " account; NICO notifications need a dedicated"
                    " role='assistant' account and never use a personal number."
                )
        else:
            # Deterministic: the first enabled assistant account in config
            # order. A user-role account is the operator's personal number and
            # is never a fallback, because automated notifications would then
            # appear to come from the operator.
            chosen = next(
                (
                    account
                    for account in accounts
                    if account.role == "assistant" and account.enabled
                ),
                None,
            )
            if chosen is None:
                if any(account.role == "assistant" for account in accounts):
                    raise WhatsAppNotConfiguredError(
                        "Every configured assistant WhatsApp account is disabled."
                    )
                raise WhatsAppNotConfiguredError(
                    "No WhatsApp account is configured with role='assistant', so"
                    " NICO has no channel of its own; it never sends"
                    " notifications from a personal (role='user') account."
                )
            account_id = chosen.id
        account = next((item for item in accounts if item.id == account_id), None)
        if account is None or account.role != "assistant":
            # Unreachable today (both branches above resolve an assistant
            # account); it stays a refusal rather than an assertion so the
            # guarantee survives ``python -O``.
            raise WhatsAppNotConfiguredError(
                "NICO notifications need an enabled role='assistant' account."
            )

        allowlist = list(getattr(service, "allowlist", []) or [])
        if self._recipient_override:
            digits = normalize_contact(self._recipient_override)
            if digits not in allowlist:
                raise WhatsAppNotAllowedError(
                    "the configured notification contact is not in"
                    " nico.whatsapp_allowlist"
                )
        else:
            if not allowlist:
                raise WhatsAppNotConfiguredError(
                    "No WhatsApp contact is allow-listed, so NICO notifications"
                    " have nowhere to go."
                )
            digits = allowlist[0]
        return account_id, digits, account

    @property
    def configured(self) -> bool:
        """True when a send has a usable account and contact."""
        try:
            self._route()
        except Exception:
            return False
        return True

    def describe(self) -> Dict[str, Any]:
        """Report delivery configuration without connecting to WhatsApp."""
        description: Dict[str, Any] = {
            "channel": self.channel,
            "configured": False,
            "account": "",
            "account_role": "",
            "recipient": "",
            "session": SESSION_UNKNOWN,
            "session_detail": "",
            "bridge_process": "",
            "reason": "",
            "supports_receipts": self.supports_receipts,
        }
        try:
            account_id, digits, account = self._route()
        except Exception as exc:
            description["reason"] = str(exc) or type(exc).__name__
            return description
        session, session_detail, bridge_process = _session_state(self.service, account)
        description.update(
            {
                "configured": True,
                "account": account_id,
                "account_role": str(getattr(account, "role", "") or ""),
                "recipient": _mask(digits),
                "session": session,
                "session_detail": session_detail,
                "bridge_process": bridge_process,
            }
        )
        return description

    # -- delivery ------------------------------------------------------------

    def __call__(
        self,
        title: Any,
        body: Any,
        *,
        client_id: str = "",
    ) -> DeliveryOutcome:
        """Deliver one scheduler notification (the scheduler interface)."""
        return self.send_text(compose(title, body), client_id=client_id)

    @staticmethod
    def _authorization_params(
        account_id: str, digits: str, text: str
    ) -> Dict[str, Any]:
        """Return the audited, identifier-free view of one outbound action.

        The gateway persists this preview in its approval request and in the
        audit log, so it must contain neither the recipient's number nor the
        message body. A digest keeps the approval fingerprint bound to the
        exact message without copying the message into either record.
        """
        return {
            "account": account_id,
            "recipient": mask_contact(digits),
            "message_digest": hashlib.sha256(text.encode("utf-8")).hexdigest()[:32],
            "chars": len(text),
        }

    def _service_send(
        self, account_id: str, digits: str, text: str, client_id: str
    ) -> Any:
        """Call the WhatsApp service, passing the idempotency key when supported."""
        if client_id and getattr(self.service, "supports_client_id", False):
            return self.service.send(account_id, digits, text, client_id=client_id)
        return self.service.send(account_id, digits, text)

    @staticmethod
    def _record(
        gateway: Any,
        params: Dict[str, Any],
        *,
        success: bool,
        detail: str,
    ) -> None:
        """Audit what the authorized send actually did. Never raises."""
        record = getattr(gateway, "record_outcome", None)
        if not callable(record):
            return
        try:
            record(
                "whatsapp_send",
                params,
                agent_id=NICO_NOTIFIER_AGENT,
                success=success,
                detail=detail,
            )
        except Exception:  # noqa: BLE001 - audit failure must not lose a send
            logger.debug("Could not record the delivery outcome", exc_info=True)

    def send_text(self, text: str, *, client_id: str = "") -> DeliveryOutcome:
        """Send one message to the routed contact; never raises."""
        from openjarvis.nico.whatsapp import (
            NicoWhatsAppError,
            WhatsAppNotAllowedError,
            WhatsAppNotConfiguredError,
            WhatsAppUnavailableError,
            WhatsAppUncertainError,
        )

        try:
            account_id, digits, account = self._route()
        except WhatsAppNotConfiguredError as exc:
            return DeliveryOutcome(UNAVAILABLE, str(exc), retryable=True, deferred=True)
        except WhatsAppNotAllowedError as exc:
            return DeliveryOutcome(FAILED, str(exc), retryable=False)
        except NicoWhatsAppError as exc:
            return DeliveryOutcome(FAILED, str(exc), retryable=False)
        except Exception as exc:  # noqa: BLE001 - reported, never raised
            return DeliveryOutcome(
                UNAVAILABLE, f"unexpected {type(exc).__name__}", retryable=True
            )

        # Delivery is an unattended NICO action; it must not exist outside the
        # permission boundary that Phase 1 installed for every other action.
        try:
            from openjarvis.security.permission_gateway import get_default_gateway

            gateway = get_default_gateway()
        except Exception:  # noqa: BLE001 - an unreadable gateway is not usable
            gateway = None
        if gateway is None:
            return DeliveryOutcome(
                UNAVAILABLE,
                "no permission gateway is installed; delivery is refused",
                retryable=True,
                deferred=True,
            )

        # A session that is *known* broken cannot deliver, so asking the
        # operator to approve it would be pointless noise. Only observed
        # negative signals short-circuit here; an unverified session still goes
        # through authorization and the send attempt, where the bridge decides.
        session, session_detail, _bridge_process = _session_state(self.service, account)
        if session in {SESSION_AUTH_INVALID, SESSION_BRIDGE_ERROR}:
            return DeliveryOutcome(
                UNAVAILABLE,
                f"WhatsApp is not connected: {session_detail or session}",
                retryable=True,
            )

        # An unattended scheduled send is a real outbound action, so it goes
        # through the same per-action authorization as the manual
        # `whatsapp_send` tool. A gateway object merely existing is not enough:
        # without this call the scheduled path would bypass capability risk,
        # RBAC, approval and audit entirely.
        params = self._authorization_params(account_id, digits, text)
        decision = None
        try:
            decision = gateway.authorize_tool_call(
                "whatsapp_send",
                params,
                agent_id=NICO_NOTIFIER_AGENT,
                spec=_WHATSAPP_SEND_SPEC,
            )
        except Exception as exc:  # noqa: BLE001 - an unreadable decision is a denial
            logger.error("Notification authorization failed: %s", type(exc).__name__)
        if decision is None or not bool(getattr(decision, "allowed", False)):
            approval_id = str(getattr(decision, "approval_id", "") or "")
            if bool(getattr(decision, "requires_approval", False)):
                logger.info(
                    "WhatsApp notification to %s is waiting for approval %s",
                    mask_contact(digits),
                    approval_id or "?",
                )
                return DeliveryOutcome(
                    APPROVAL_REQUIRED,
                    "the permission gateway requires an operator decision",
                    retryable=True,
                    approval_id=approval_id,
                    **_authorization_verdict(decision, allowed=False),
                )
            reason = str(getattr(decision, "reason", "") or "authorization denied")
            logger.warning(
                "WhatsApp notification to %s was not authorized: %s",
                mask_contact(digits),
                sanitize(reason),
            )
            return DeliveryOutcome(
                FAILED,
                f"the permission gateway denied the notification: {sanitize(reason)}",
                retryable=False,
                **_authorization_verdict(decision, allowed=False),
            )

        # The verdict is carried with every outcome from here on: the send may
        # fail, time out or be uncertain, but the decision that allowed it to be
        # attempted is still an auditable fact and must be persisted.
        verdict = _authorization_verdict(decision, allowed=True)

        try:
            result = self._service_send(account_id, digits, text, client_id)
        except WhatsAppUncertainError as exc:
            # The bridge never answered. The message may already have been
            # delivered, so this is not a failure to retry blindly.
            self._record(gateway, params, success=False, detail="uncertain")
            return DeliveryOutcome(UNCERTAIN, sanitize(exc), retryable=False, **verdict)
        except WhatsAppUnavailableError as exc:
            self._record(gateway, params, success=False, detail="unavailable")
            return DeliveryOutcome(
                UNAVAILABLE, sanitize(exc), retryable=True, **verdict
            )
        except WhatsAppNotAllowedError as exc:
            self._record(gateway, params, success=False, detail="not-allowed")
            return DeliveryOutcome(FAILED, str(exc), retryable=False, **verdict)
        except NicoWhatsAppError as exc:
            self._record(gateway, params, success=False, detail="refused")
            return DeliveryOutcome(FAILED, str(exc), retryable=False, **verdict)
        except Exception as exc:  # noqa: BLE001 - a provider fault is retryable
            logger.warning(
                "WhatsApp delivery raised %s for account %s",
                type(exc).__name__,
                account_id,
            )
            self._record(gateway, params, success=False, detail="provider-fault")
            return DeliveryOutcome(
                UNAVAILABLE,
                f"unexpected {type(exc).__name__}",
                retryable=True,
                **verdict,
            )

        message_id = ""
        confirmed = False
        if isinstance(result, dict):
            message_id = str(result.get("message_id") or result.get("id") or "")
            confirmed = bool(result.get("delivered"))
            if str(result.get("status") or "") == UNCERTAIN:
                self._record(gateway, params, success=False, detail="uncertain")
                return DeliveryOutcome(
                    UNCERTAIN,
                    "the WhatsApp bridge did not acknowledge the message",
                    retryable=False,
                    **verdict,
                )
        if confirmed:
            logger.info(
                "WhatsApp notification confirmed delivered to %s via %s",
                _mask(digits),
                account_id,
            )
            self._record(gateway, params, success=True, detail="delivered")
            return DeliveryOutcome(
                DELIVERED, "provider confirmed delivery", message_id, **verdict
            )
        logger.info(
            "WhatsApp notification acknowledged by the bridge for %s via %s",
            _mask(digits),
            account_id,
        )
        self._record(gateway, params, success=True, detail="sent")
        return DeliveryOutcome(
            SENT, "acknowledged by the WhatsApp bridge", message_id, **verdict
        )


def build_notifier(config: Any) -> Optional[Any]:
    """Return the notifier the scheduler should use for *config*.

    ``None`` means "no delivery channel is configured"; the scheduler then
    keeps every notification pending instead of pretending it was delivered.
    """
    if config is None:
        return None
    return WhatsAppNotifier(config)


def notification_queue_summary(
    config: Any,
    *,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Return a read-only summary of the notification queue.

    Coefficients only: counts per state, the earliest next retry and a
    sanitized error classification. Message text, recipients and JIDs are never
    read, so this is safe for ``jarvis health --json`` and ``jarvis doctor``.

    The database is opened with ``mode=ro`` and only when the file already
    exists: a diagnostic must not create state, and an installation that never
    scheduled anything has no queue to report.
    """
    path = db_path
    if not path:
        try:
            from openjarvis.nico.scheduler import scheduler_db_path

            path = scheduler_db_path(config)
        except Exception:  # noqa: BLE001 - diagnostics never raise
            return {}
    candidate = Path(str(path)).expanduser()
    if not candidate.is_file():
        return {}
    query = (
        "SELECT status, COUNT(*) AS total, MIN(next_attempt_at) AS next_retry"
        " FROM deferred_notifications GROUP BY status"
    )
    connection = None
    try:
        connection = sqlite3.connect(
            f"file:{candidate.as_posix()}?mode=ro", uri=True, timeout=1.0
        )
        rows = connection.execute(query).fetchall()
        last = connection.execute(
            "SELECT last_error FROM deferred_notifications"
            " WHERE last_error != '' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    except Exception:  # noqa: BLE001 - an unreadable queue is simply unreported
        return {}
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:  # pragma: no cover - closing is best effort
                pass

    counts: Dict[str, int] = {}
    next_retry: Optional[str] = None
    for status, total, retry in rows:
        counts[str(status)] = int(total)
        if status in {"pending", "retrying", "pending_approval"} and retry:
            text = str(retry)
            if next_retry is None or text < next_retry:
                next_retry = text
    attention = sum(counts.get(key, 0) for key in ("uncertain", "failed"))
    return {
        "counts": counts,
        "pending": counts.get("pending", 0),
        "awaiting_approval": counts.get("pending_approval", 0),
        "retrying": counts.get("retrying", 0),
        "uncertain": counts.get("uncertain", 0),
        "failed": counts.get("failed", 0),
        "sent": counts.get("sent", 0),
        "delivered": counts.get("delivered", 0),
        "needs_attention": attention,
        "next_retry_at": next_retry,
        "last_error": sanitize(last[0]) if last and last[0] else "",
    }


def notifier_status(config: Any) -> Dict[str, Any]:
    """Return a configuration-only delivery summary for health and doctor."""
    if config is None:
        return {"channel": "", "configured": False, "reason": "no configuration"}
    try:
        return WhatsAppNotifier(config).describe()
    except Exception as exc:  # noqa: BLE001 - diagnostics never raise
        return {
            "channel": "whatsapp",
            "configured": False,
            "reason": type(exc).__name__,
        }


# Delivery states reported by :func:`evaluate_delivery`.
DELIVERY_NOT_REQUIRED = "not-required"
DELIVERY_UNCONFIGURED = "unconfigured"
DELIVERY_NO_SESSION = "no-session"
DELIVERY_SCHEDULER_FAILED = "scheduler-failed"
DELIVERY_SCHEDULER_STOPPED = "scheduler-stopped"
DELIVERY_RUNNING = "running"
DELIVERY_SESSION_UNVERIFIED = "session-unverified"
DELIVERY_SESSION_DISCONNECTED = "session-disconnected"
DELIVERY_SESSION_UNKNOWN = "session-unknown"
DELIVERY_AUTH_INVALID = "auth-invalid"
DELIVERY_BRIDGE_UNAVAILABLE = "bridge-unavailable"
DELIVERY_BRIDGE_ERROR = "bridge-error"

#: What the operator can do about a session that cannot deliver. NICO never
#: starts a login itself, so the remedy always names the human step.
_REMEDY_LOGIN = (
    "NICO never starts a WhatsApp login on its own. Run a send through that"
    " account (or start the bridge) and scan the QR code it prints; held"
    " notifications stay queued and are retried, never reported as delivered."
)
_REMEDY_BRIDGE = (
    "Install Node.js 22+ so the WhatsApp bridge can run; notifications stay"
    " queued until a session exists."
)
#: A live bridge that reported an error is not a missing runtime, so it gets
#: its own remedy instead of "install Node.js".
_REMEDY_BRIDGE_ERROR = (
    "The bridge process is running but its WhatsApp connection failed; the"
    " bridge retries on its own with bounded backoff. If it logged the account"
    " out, re-link that account by running a send through it and scanning the"
    " QR code it prints; held notifications stay queued."
)
#: A bridge whose process exited is not a pending login: the stored login is
#: still valid, and NICO never restarts a bridge from a health check.
_REMEDY_BRIDGE_EXITED = (
    "The bridge process exited. NICO never restarts a bridge from a health or"
    " status check; the next send (or an explicit bridge start) starts a new"
    " process and reuses the account's stored login. Held notifications stay"
    " queued."
)


def _unusable_session(
    session: str, route: str, info: Dict[str, Any]
) -> Tuple[str, str, str]:
    """Return ``(state, message, details)`` for a session that cannot deliver.

    Every branch is a warning with no delivery: an unverified or broken
    session never becomes ``ok``, and the wording never claims authentication
    that was not observed.
    """
    detail = str(info.get("session_detail") or "").rstrip(".")
    if session == SESSION_AUTH_INVALID:
        return (
            DELIVERY_AUTH_INVALID,
            f"Unavailable: {route} has an invalid or expired WhatsApp login",
            _REMEDY_LOGIN,
        )
    if session == SESSION_BRIDGE_ERROR:
        reason = detail or "the WhatsApp bridge reported an error"
        return (
            DELIVERY_BRIDGE_ERROR,
            f"Unavailable: {route}; {reason}",
            _REMEDY_BRIDGE_ERROR,
        )
    if session == SESSION_BRIDGE_UNAVAILABLE:
        return (
            DELIVERY_BRIDGE_UNAVAILABLE,
            f"Unavailable: {route}; {detail or 'the WhatsApp bridge is unavailable'}",
            _REMEDY_BRIDGE,
        )
    if session in {SESSION_DISCONNECTED, SESSION_CONNECTING}:
        exited = str(info.get("bridge_process") or "") == "exited"
        return (
            DELIVERY_SESSION_DISCONNECTED,
            f"Unavailable: {route}; {detail or 'the WhatsApp bridge is not connected'}",
            _REMEDY_BRIDGE_EXITED if exited else _REMEDY_LOGIN,
        )
    if session == SESSION_NO_CREDENTIALS:
        return (
            DELIVERY_NO_SESSION,
            f"Unavailable: {route} has no authenticated WhatsApp session",
            _REMEDY_LOGIN,
        )
    if session == SESSION_UNVERIFIED:
        return (
            DELIVERY_SESSION_UNVERIFIED,
            f"Unverified: {route} has stored credentials but no verified"
            " WhatsApp connection",
            _REMEDY_LOGIN,
        )
    return (
        DELIVERY_SESSION_UNKNOWN,
        f"Unverified: the WhatsApp session for {route} could not be determined",
        _REMEDY_LOGIN,
    )


def evaluate_delivery(
    config: Any,
    *,
    facts: Any = None,
    runtime: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Return one honest description of NICO notification delivery.

    ``jarvis health`` and ``jarvis doctor`` both report from here, so the two
    cannot disagree about whether delivery is required, unavailable or
    running.

    Delivery is only *required* when NICO is active. On a plain installation
    nothing loads a scheduler, so there is no WhatsApp account, contact or
    session to check and the state is ``not-required`` — the warning the
    audit-style review found was being raised for a capability nobody had
    asked for.

    The returned ``level`` is ``ok``, ``warn``, ``fail`` or ``info`` (the last
    meaning "not applicable here"); ``message`` is the one-line statement both
    surfaces print and ``details`` is the longer remedy, when there is one.
    """
    from openjarvis.nico.status import evaluate_status, facts_for_config

    if facts is None:
        facts = facts_for_config(config)
    if runtime is None:
        from openjarvis.nico.runtime import runtime_status

        runtime = runtime_status()
    live = dict(runtime or {})
    info = notifier_status(config)
    # A runtime in this process owns a notifier that sees the bridge channels
    # actually created, so its report is the live truth. A notifier without
    # session information (a stand-in, an older object) is ignored rather than
    # allowed to blank out the real one.
    live_notifier = dict(live.get("notifier") or {})
    if live_notifier.get("configured") and "session" in live_notifier:
        info = live_notifier
    view: Dict[str, Any] = {
        "state": "",
        "level": "warn",
        "message": "",
        "details": "",
        "notifier": info,
        "runtime": live,
        "queue": {},
    }
    if facts.effective_enabled:
        # Only read the queue when delivery is actually required: a plain
        # installation has no scheduler and nothing to report.
        view["queue"] = notification_queue_summary(config)

    if not facts.effective_enabled:
        state = evaluate_status(facts).state
        view.update(
            state=DELIVERY_NOT_REQUIRED,
            level="info",
            message=(
                f"Skipped: NICO is not active (state: {state}), so no"
                " notification delivery is required"
            ),
        )
        return view

    configured = bool(info.get("configured"))
    route = (
        f"WhatsApp account {info.get('account')} to {info.get('recipient')}"
        if configured
        else "Notification delivery"
    )

    # A scheduler that failed to start is a genuine failure whether or not a
    # channel is configured: nothing is delivered while it is down.
    error = str(live.get("error") or "")
    if error and not live.get("scheduler_running"):
        view.update(
            state=DELIVERY_SCHEDULER_FAILED,
            level="fail",
            message=(
                f"{route}, but the notification scheduler failed to start: {error}"
            ),
            details=(
                "Scheduled runs and held notifications are not delivered while"
                " the scheduler is down."
            ),
        )
        return view

    if not configured:
        reason = str(
            info.get("reason") or "no WhatsApp account or allow-listed contact"
        ).rstrip(".")
        view.update(
            state=DELIVERY_UNCONFIGURED,
            level="warn",
            message=f"Unavailable: {reason}",
            details=(
                "Give NICO a dedicated assistant WhatsApp account"
                " (role='assistant'), set nico.whatsapp_enabled = true and list"
                " an allow-listed contact; notifications are kept and retried,"
                " never reported as delivered."
            ),
        )
        return view

    session = str(info.get("session") or SESSION_UNKNOWN)
    if session != SESSION_CONNECTED:
        state, message, details = _unusable_session(session, route, info)
        view.update(state=state, level="warn", message=message, details=details)
        return view

    if live.get("scheduler_running"):
        view.update(
            state=DELIVERY_RUNNING,
            level="ok",
            message=(
                f"{route}; session verified by the WhatsApp bridge; scheduler"
                " running; accepted sends are recorded as sent (this bridge"
                " exposes no delivery receipts)"
            ),
            details=(
                "`sent` means the WhatsApp bridge accepted the message. Only a"
                " provider receipt is recorded as `delivered`, and this bridge"
                " exposes none."
            ),
        )
        return view

    view.update(
        state=DELIVERY_SCHEDULER_STOPPED,
        level="warn",
        message=f"{route}; the scheduler is not running in this process",
        details=(
            "`jarvis serve` starts it when the NICO profile is enabled; held"
            " notifications are kept until then."
        ),
    )
    return view


__all__ = [
    "APPROVAL_REQUIRED",
    "DELIVERED",
    "DELIVERY_AUTH_INVALID",
    "DELIVERY_BRIDGE_ERROR",
    "DELIVERY_BRIDGE_UNAVAILABLE",
    "DELIVERY_NO_SESSION",
    "DELIVERY_SESSION_DISCONNECTED",
    "DELIVERY_SESSION_UNKNOWN",
    "DELIVERY_SESSION_UNVERIFIED",
    "DELIVERY_NOT_REQUIRED",
    "DELIVERY_RUNNING",
    "DELIVERY_SCHEDULER_FAILED",
    "DELIVERY_SCHEDULER_STOPPED",
    "DELIVERY_UNCONFIGURED",
    "DeliveryOutcome",
    "FAILED",
    "MAX_NOTIFICATION_CHARS",
    "NICO_NOTIFIER_AGENT",
    "SENT",
    "SESSION_AUTH_INVALID",
    "SESSION_BRIDGE_ERROR",
    "SESSION_BRIDGE_UNAVAILABLE",
    "SESSION_CONNECTED",
    "SESSION_CONNECTING",
    "SESSION_DISCONNECTED",
    "SESSION_NO_CREDENTIALS",
    "SESSION_UNKNOWN",
    "SESSION_UNVERIFIED",
    "UNAVAILABLE",
    "UNCERTAIN",
    "WhatsAppNotifier",
    "_as_outcome",
    "build_notifier",
    "compose",
    "evaluate_delivery",
    "notification_queue_summary",
    "notifier_status",
]
