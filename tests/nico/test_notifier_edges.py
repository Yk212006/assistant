"""Notifier facts and outcome edges.

These are the small, decision-bearing helpers behind ``evaluate_delivery`` and
``send_text``: how a session fact becomes a reportable state, how a plain
notifier return value becomes an outcome, and how each service failure maps to
a delivery status. Nothing here sends anything; the service is a stub.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from openjarvis.nico import notifier
from openjarvis.nico.whatsapp import (
    NicoWhatsAppError,
    WhatsAppNotAllowedError,
    WhatsAppUnavailableError,
    WhatsAppUncertainError,
)


def _notifier() -> Any:
    config = SimpleNamespace(nico=SimpleNamespace())
    return notifier.WhatsAppNotifier(config, service=object())


# ---------------------------------------------------------------------------
# Value normalization
# ---------------------------------------------------------------------------


def test_a_plain_notifier_return_value_becomes_an_outcome():
    assert notifier._as_outcome(None).status == notifier.SENT
    assert notifier._as_outcome(True).status == notifier.SENT

    refused = notifier._as_outcome(False)
    assert refused.status == notifier.UNAVAILABLE
    assert refused.retryable is True

    outcome = notifier.DeliveryOutcome(notifier.SENT, "already normalized")
    assert notifier._as_outcome(outcome) is outcome


def test_an_accepted_or_confirmed_outcome_is_ok():
    assert notifier.DeliveryOutcome(notifier.SENT, "").ok is True
    assert notifier.DeliveryOutcome(notifier.DELIVERED, "").ok is True
    # Ambiguity is not success.
    assert notifier.DeliveryOutcome(notifier.UNCERTAIN, "").ok is False
    assert notifier.DeliveryOutcome(notifier.FAILED, "").ok is False


def test_a_contact_hint_never_contains_the_number():
    assert notifier._mask("123") == "***"
    assert notifier._mask("15551234567") == "***67"
    assert "15551234567" not in notifier._mask("15551234567")


def test_a_notification_without_a_title_is_just_its_body():
    assert notifier.compose("", "the body") == "the body"
    assert notifier.compose("Title", "") == "Title"
    assert notifier.compose("Title", "body") == "Title\n\nbody"
    assert len(notifier.compose("", "x" * 10, limit=4)) == 4


# ---------------------------------------------------------------------------
# Session facts
# ---------------------------------------------------------------------------


def _session(service: Any) -> Any:
    return notifier._session_state(service, SimpleNamespace(id="nico"))


def test_a_service_without_session_state_is_unknown_not_connected():
    state, detail, process = _session(object())

    assert state == notifier.SESSION_UNKNOWN
    assert "no session state" in detail
    assert process == ""


def test_an_unreadable_session_is_unknown_not_connected():
    class _Broken:
        def account_session(self, account_id: str) -> Dict[str, Any]:
            raise RuntimeError("bridge is wedged")

    state, detail, _ = _session(_Broken())

    assert state == notifier.SESSION_UNKNOWN
    assert "could not be inspected" in detail


def test_a_session_that_reports_nothing_known_is_unknown():
    class _Empty:
        def account_session(self, account_id: str) -> Dict[str, Any]:
            return {"known": False, "status": "connected"}

    state, _, _ = _session(_Empty())

    assert state == notifier.SESSION_UNKNOWN


def test_missing_node_is_reported_as_bridge_unavailable(monkeypatch):
    monkeypatch.setattr(notifier, "_bridge_installed", lambda: False)

    class _Session:
        def account_session(self, account_id: str) -> Dict[str, Any]:
            return {"known": True, "status": "disconnected", "process": "none"}

    state, detail, process = _session(_Session())

    assert state == notifier.SESSION_BRIDGE_UNAVAILABLE
    assert "Node.js" in detail
    assert process == "none"


def test_a_serving_process_may_be_trusted_for_its_own_session(monkeypatch):
    monkeypatch.setattr(notifier, "_bridge_installed", lambda: True)

    class _Session:
        def account_session(self, account_id: str) -> Dict[str, Any]:
            return {
                "known": True,
                "status": "disconnected",
                "process": "",
                "shared_state": "connected",
                "shared_logged_out": False,
            }

    state, detail, process = _session(_Session())

    assert state == notifier.SESSION_CONNECTED
    assert "serving process" in detail
    # The owning process is identified without exposing its pid or the pid of
    # any bridge it runs.
    assert process == "external"


def test_a_shared_logged_out_state_is_never_connected(monkeypatch):
    monkeypatch.setattr(notifier, "_bridge_installed", lambda: True)

    class _Session:
        def account_session(self, account_id: str) -> Dict[str, Any]:
            return {
                "known": True,
                "status": "disconnected",
                "process": "exited",
                "shared_state": "connected",
                "shared_logged_out": True,
                "credentials": "present",
            }

    state, _, process = _session(_Session())

    assert state == notifier.SESSION_DISCONNECTED
    assert process == "exited"


def test_an_account_without_a_stored_login_is_missing(monkeypatch):
    monkeypatch.setattr(notifier, "_bridge_installed", lambda: True)

    class _Session:
        def account_session(self, account_id: str) -> Dict[str, Any]:
            return {
                "known": True,
                "status": "disconnected",
                "process": "none",
                "credentials": "missing",
            }

    state, detail, _ = _session(_Session())

    assert state == notifier.SESSION_NO_CREDENTIALS
    assert "no stored" in detail


# ---------------------------------------------------------------------------
# Delivery outcomes
# ---------------------------------------------------------------------------


def _authorized(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """Install a permissive gateway and return its audit calls."""

    class _Gateway:
        def __init__(self) -> None:
            self.calls: List[Dict[str, Any]] = []

        def authorize_tool_call(self, *args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(allowed=True, requires_approval=False)

        def record_outcome(self, tool: str, params: Any, **kwargs: Any) -> None:
            self.calls.append({"tool": tool, **kwargs})

    gateway = _Gateway()
    monkeypatch.setattr(
        "openjarvis.security.permission_gateway.get_default_gateway",
        lambda: gateway,
    )
    return gateway.calls


def _sending(monkeypatch: pytest.MonkeyPatch, error: Exception) -> Any:
    calls = _authorized(monkeypatch)
    subject = _notifier()
    monkeypatch.setattr(
        type(subject),
        "_route",
        lambda self: ("nico", "15551234567", SimpleNamespace(id="nico")),
    )

    def _raise(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(type(subject), "_service_send", _raise)
    return subject, calls


def test_an_unacknowledged_send_is_uncertain_and_audited(monkeypatch):
    subject, audit = _sending(
        monkeypatch, WhatsAppUncertainError("15551234567 did not acknowledge")
    )

    result = subject.send_text("hello")

    assert result.status == notifier.UNCERTAIN
    # Never retried automatically: the message may already be delivered.
    assert result.retryable is False
    assert "15551234567" not in result.detail
    assert audit and audit[-1]["success"] is False
    assert audit[-1]["detail"] == "uncertain"


def test_an_unavailable_service_is_retryable(monkeypatch):
    subject, audit = _sending(
        monkeypatch, WhatsAppUnavailableError("account 'nico' is not connected")
    )

    result = subject.send_text("hello")

    assert result.status == notifier.UNAVAILABLE
    assert result.retryable is True
    assert audit[-1]["detail"] == "unavailable"


def test_a_refused_recipient_is_a_permanent_failure(monkeypatch):
    subject, audit = _sending(
        monkeypatch, WhatsAppNotAllowedError("contact ***67 is not allowed")
    )

    result = subject.send_text("hello")

    assert result.status == notifier.FAILED
    assert result.retryable is False
    assert audit[-1]["detail"] == "not-allowed"


def test_a_rejected_message_is_a_permanent_failure(monkeypatch):
    subject, audit = _sending(monkeypatch, NicoWhatsAppError("message is empty"))

    result = subject.send_text("hello")

    assert result.status == notifier.FAILED
    assert audit[-1]["detail"] == "refused"


def test_an_unexpected_service_fault_is_retryable_and_log_safe(monkeypatch, caplog):
    subject, _ = _sending(monkeypatch, RuntimeError("15551234567 exploded"))

    with caplog.at_level("WARNING", logger="openjarvis.nico.notifier"):
        result = subject.send_text("hello")

    assert result.status == notifier.UNAVAILABLE
    assert result.retryable is True
    assert "15551234567" not in caplog.text
