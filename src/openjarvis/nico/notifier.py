"""NICO notification delivery — a real WhatsApp notifier for the scheduler.

The scheduler used to record every notification as delivered while merely
logging it. This adapter is the actual delivery path:

* it routes through the configured NICO WhatsApp account (the ``assistant``
  role account when none is named), so the user's own number is never used;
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

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("openjarvis.nico.notifier")

#: One WhatsApp message; the scheduler body is already bounded, this is the
#: final guard so a long title plus body cannot exceed the channel limit.
MAX_NOTIFICATION_CHARS = 2000

#: A send the bridge accepted. It is not proof that the recipient received it.
SENT = "sent"
#: Delivery the provider explicitly confirmed (only when a receipt is exposed).
DELIVERED = "delivered"
#: No usable session or a transient failure: keep the notification and retry.
UNAVAILABLE = "unavailable"
#: A permanent refusal (contact not allow-listed, invalid content): do not retry.
FAILED = "failed"

_OK_STATUSES = frozenset({SENT, DELIVERED})


@dataclass(frozen=True, slots=True)
class DeliveryOutcome:
    """The result of one delivery attempt."""

    status: str
    detail: str = ""
    message_id: str = ""
    retryable: bool = False
    #: No channel exists yet (not enabled, no account, no allow-listed
    #: contact, no gateway): the notification stays pending without consuming
    #: a delivery attempt, so configuring the channel later still delivers it.
    deferred: bool = False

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


def _session_state(service: Any, account: Any) -> str:
    """Return what is actually known about one account's WhatsApp session.

    ``connected`` means the live bridge for that account reports CONNECTED in
    this process. ``authenticated`` means a QR login has already stored
    credentials (the Baileys bridge keeps them in ``creds.json`` under the
    account's ``auth_dir``) and the bridge connects on demand. ``missing``
    means the account has never completed a login, so a send cannot work yet.
    ``unknown`` means there is nothing to inspect; it is never reported as a
    working session.
    """
    account_id = str(getattr(account, "id", "") or "")
    try:
        status = service.status() or {}
    except Exception:  # noqa: BLE001 - an unreadable service is simply unknown
        status = {}
    for item in list(status.get("accounts") or []):
        if str(item.get("id", "")) == account_id and item.get("connected"):
            return "connected"
    auth_dir = str(getattr(account, "auth_dir", "") or "").strip()
    if not auth_dir:
        return "unknown"
    try:
        if (Path(auth_dir).expanduser() / "creds.json").is_file():
            return "authenticated"
    except OSError:
        return "unknown"
    return "missing"


class WhatsAppNotifier:
    """Deliver NICO notifications through one configured WhatsApp account."""

    channel = "whatsapp"
    #: The Baileys bridge acknowledges a send; it does not expose receipts.
    supports_receipts = False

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
        if not account_id:
            # The assistant-role account is the assistant's own number; a
            # user-role account is the operator's personal number. Prefer the
            # former, and fall back to the first enabled account only when no
            # assistant account exists at all.
            chosen = next(
                (
                    account
                    for account in accounts
                    if account.role == "assistant" and account.enabled
                ),
                None,
            )
            if chosen is None:
                chosen = next(
                    (account for account in accounts if account.enabled), None
                )
            if chosen is None:
                raise WhatsAppNotConfiguredError(
                    "Every configured WhatsApp account is disabled."
                )
            account_id = chosen.id
        account = next((item for item in accounts if item.id == account_id), None)
        if account is None or not account.enabled:
            # Never send through an account id that is not configured: an
            # unknown id used to surface as a permanent provider failure.
            raise WhatsAppNotConfiguredError(
                f"WhatsApp account {account_id!r} is not an enabled account."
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
            "session": "unknown",
            "reason": "",
            "supports_receipts": self.supports_receipts,
        }
        try:
            account_id, digits, account = self._route()
        except Exception as exc:
            description["reason"] = str(exc) or type(exc).__name__
            return description
        description.update(
            {
                "configured": True,
                "account": account_id,
                "account_role": str(getattr(account, "role", "") or ""),
                "recipient": _mask(digits),
                "session": _session_state(self.service, account),
            }
        )
        return description

    # -- delivery ------------------------------------------------------------

    def __call__(self, title: Any, body: Any) -> DeliveryOutcome:
        """Deliver one scheduler notification (the scheduler interface)."""
        return self.send_text(compose(title, body))

    def send_text(self, text: str) -> DeliveryOutcome:
        """Send one message to the routed contact; never raises."""
        from openjarvis.nico.whatsapp import (
            NicoWhatsAppError,
            WhatsAppNotAllowedError,
            WhatsAppNotConfiguredError,
            WhatsAppUnavailableError,
        )

        try:
            account_id, digits, _account = self._route()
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

        try:
            result = self.service.send(account_id, digits, text)
        except WhatsAppUnavailableError as exc:
            return DeliveryOutcome(UNAVAILABLE, str(exc), retryable=True)
        except WhatsAppNotAllowedError as exc:
            return DeliveryOutcome(FAILED, str(exc), retryable=False)
        except NicoWhatsAppError as exc:
            return DeliveryOutcome(FAILED, str(exc), retryable=False)
        except Exception as exc:  # noqa: BLE001 - a provider fault is retryable
            logger.warning(
                "WhatsApp delivery raised %s for account %s",
                type(exc).__name__,
                account_id,
            )
            return DeliveryOutcome(
                UNAVAILABLE, f"unexpected {type(exc).__name__}", retryable=True
            )

        message_id = ""
        confirmed = False
        if isinstance(result, dict):
            message_id = str(result.get("message_id") or result.get("id") or "")
            confirmed = bool(result.get("delivered"))
        if confirmed:
            logger.info(
                "WhatsApp notification confirmed delivered to %s via %s",
                _mask(digits),
                account_id,
            )
            return DeliveryOutcome(DELIVERED, "provider confirmed delivery", message_id)
        logger.info(
            "WhatsApp notification accepted by the bridge for %s via %s",
            _mask(digits),
            account_id,
        )
        return DeliveryOutcome(SENT, "accepted by the WhatsApp bridge", message_id)


def build_notifier(config: Any) -> Optional[Any]:
    """Return the notifier the scheduler should use for *config*.

    ``None`` means "no delivery channel is configured"; the scheduler then
    keeps every notification pending instead of pretending it was delivered.
    """
    if config is None:
        return None
    return WhatsAppNotifier(config)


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
    view: Dict[str, Any] = {
        "state": "",
        "level": "warn",
        "message": "",
        "details": "",
        "notifier": info,
        "runtime": live,
    }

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

    if not info.get("configured"):
        reason = str(
            info.get("reason") or "no WhatsApp account or allow-listed contact"
        ).rstrip(".")
        view.update(
            state=DELIVERY_UNCONFIGURED,
            level="warn",
            message=f"Unavailable: {reason}",
            details=(
                "Set nico.whatsapp_enabled = true and list an allow-listed"
                " contact; notifications are kept and retried, never reported"
                " as delivered."
            ),
        )
        return view

    route = f"WhatsApp account {info.get('account')} to {info.get('recipient')}"
    if str(info.get("session") or "unknown") == "missing":
        view.update(
            state=DELIVERY_NO_SESSION,
            level="warn",
            message=f"Unavailable: {route} has no authenticated WhatsApp session",
            details=(
                "Complete that account's WhatsApp QR login; notifications stay"
                " queued until the session exists."
            ),
        )
        return view

    if live.get("scheduler_running"):
        view.update(
            state=DELIVERY_RUNNING,
            level="ok",
            message=(
                f"{route}; scheduler running; accepted sends are recorded as"
                " sent (this bridge exposes no delivery receipts)"
            ),
            details=(
                "`sent` means the WhatsApp bridge accepted the message. Only a"
                " provider receipt is recorded as `delivered`."
            ),
        )
        return view

    error = str(live.get("error") or "")
    if error:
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
    "DELIVERED",
    "DELIVERY_NO_SESSION",
    "DELIVERY_NOT_REQUIRED",
    "DELIVERY_RUNNING",
    "DELIVERY_SCHEDULER_FAILED",
    "DELIVERY_SCHEDULER_STOPPED",
    "DELIVERY_UNCONFIGURED",
    "DeliveryOutcome",
    "FAILED",
    "MAX_NOTIFICATION_CHARS",
    "SENT",
    "UNAVAILABLE",
    "WhatsAppNotifier",
    "_as_outcome",
    "build_notifier",
    "compose",
    "evaluate_delivery",
    "notifier_status",
]
