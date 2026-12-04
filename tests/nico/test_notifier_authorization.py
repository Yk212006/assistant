"""Scheduled notification delivery goes through the Phase 1 security boundary.

The notifier is the unattended send path, so it must be authorized and audited
exactly like the manual ``whatsapp_send`` tool. These tests use stand-in
services: no bridge, no session and no message ever leaves the process.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from openjarvis.core.config import JarvisConfig
from openjarvis.nico.notifier import (
    APPROVAL_REQUIRED,
    FAILED,
    SENT,
    WhatsAppNotifier,
)
from openjarvis.security.permission_gateway import (
    PermissionGateway,
    RiskLevel,
    get_default_gateway,
    install_default_gateway,
    reset_default_gateway,
)

CONTACT = "15551234567"


class _Service:
    """A service double that records sends and returns an accepted result."""

    enabled = True
    supports_client_id = True

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    @property
    def accounts(self):
        return [SimpleNamespace(id="nico", role="assistant", enabled=True, auth_dir="")]

    @property
    def allowlist(self):
        return [CONTACT]

    def send(self, account_id, contact, message, *, client_id=""):
        self.calls.append((account_id, contact, message, client_id))
        return {"account": account_id, "contact": contact, "status": "sent"}


def _config() -> JarvisConfig:
    config = JarvisConfig()
    config.engine.default = "ollama"
    config.nico.whatsapp_enabled = True
    config.nico.whatsapp_allowlist = CONTACT
    return config


@pytest.fixture(autouse=True)
def _clean_gateway():
    reset_default_gateway()
    yield
    reset_default_gateway()


def _install(tmp_path, *, ceiling: RiskLevel) -> PermissionGateway:
    gateway = PermissionGateway(
        db_path=str(tmp_path / f"approvals-{ceiling.label}.db"),
        auto_approve_max_risk=ceiling,
        approval_ttl_seconds=60,
    )
    install_default_gateway(gateway)
    return gateway


# ---------------------------------------------------------------------------
# Authorized delivery
# ---------------------------------------------------------------------------


def test_a_pre_authorized_notification_is_delivered(tmp_path):
    _install(tmp_path, ceiling=RiskLevel.HIGH)
    service = _Service()

    outcome = WhatsAppNotifier(_config(), service=service)("Report", "body")

    assert outcome.status == SENT
    assert len(service.calls) == 1


def test_the_authorization_decision_and_outcome_are_audited(tmp_path):
    from openjarvis.security.audit import AuditLogger

    audit = AuditLogger(db_path=tmp_path / "audit.db")
    gateway = PermissionGateway(
        db_path=str(tmp_path / "approvals.db"),
        auto_approve_max_risk=RiskLevel.HIGH,
        audit_logger=audit,
    )
    install_default_gateway(gateway)
    service = _Service()
    try:
        WhatsAppNotifier(_config(), service=service)("Report", "body")
        events = audit.query(limit=20)
    finally:
        audit.close()

    assert get_default_gateway() is gateway
    assert len(service.calls) == 1
    decisions = [event.action_taken for event in events]
    assert any(action.startswith("allow") for action in decisions)
    assert any(action.startswith("tool-result-success") for action in decisions)
    # The audit row describes the action without the number or the body.
    preview = "\n".join(event.content_preview for event in events)
    assert "whatsapp_send" in preview
    assert CONTACT not in preview


# ---------------------------------------------------------------------------
# Approval required
# ---------------------------------------------------------------------------


def test_a_low_tier_installation_requires_an_approval_and_does_not_send(tmp_path):
    gateway = _install(tmp_path, ceiling=RiskLevel.LOW)
    service = _Service()

    outcome = WhatsAppNotifier(_config(), service=service)("Report", "body")

    assert outcome.status == APPROVAL_REQUIRED
    assert outcome.approval_id
    # Nothing left the process before a human decided.
    assert service.calls == []
    pending = gateway.pending()
    assert [record.id for record in pending] == [outcome.approval_id]
    assert pending[0].tool == "whatsapp_send"


def test_the_approval_preview_hides_the_recipient_and_the_message(tmp_path):
    gateway = _install(tmp_path, ceiling=RiskLevel.LOW)
    service = _Service()
    secret = "the safe word is pineapple"

    outcome = WhatsAppNotifier(_config(), service=service)("Report", secret)

    record = gateway.pending()[0]
    payload = json.dumps(
        {
            "preview": record.params_preview,
            "id": record.id,
            "fingerprint": record.fingerprint,
        }
    )
    assert outcome.status == APPROVAL_REQUIRED
    assert CONTACT not in payload
    assert secret not in payload
    assert "pineapple" not in payload


def test_an_approved_notification_is_delivered_on_the_next_attempt(tmp_path):
    gateway = _install(tmp_path, ceiling=RiskLevel.LOW)
    service = _Service()
    notifier = WhatsAppNotifier(_config(), service=service)

    first = notifier("Report", "body")
    assert first.status == APPROVAL_REQUIRED
    gateway.approve(first.approval_id)

    second = notifier("Report", "body")

    assert second.status == SENT
    assert len(service.calls) == 1


def test_an_approval_for_one_message_does_not_authorize_another(tmp_path):
    gateway = _install(tmp_path, ceiling=RiskLevel.LOW)
    service = _Service()
    notifier = WhatsAppNotifier(_config(), service=service)

    first = notifier("Report", "first body")
    gateway.approve(first.approval_id)

    second = notifier("Report", "second body")

    assert second.status == APPROVAL_REQUIRED
    assert service.calls == []


def test_a_denied_approval_never_sends(tmp_path):
    gateway = _install(tmp_path, ceiling=RiskLevel.LOW)
    service = _Service()
    notifier = WhatsAppNotifier(_config(), service=service)

    first = notifier("Report", "body")
    gateway.deny(first.approval_id)

    second = notifier("Report", "body")

    assert second.status == APPROVAL_REQUIRED
    assert second.approval_id != first.approval_id
    assert service.calls == []


# ---------------------------------------------------------------------------
# Denials
# ---------------------------------------------------------------------------


def test_a_revoked_tool_is_denied_without_sending(tmp_path):
    gateway = _install(tmp_path, ceiling=RiskLevel.HIGH)
    gateway.revoke("tool:whatsapp_send", "test revocation")
    service = _Service()

    outcome = WhatsAppNotifier(_config(), service=service)("Report", "body")

    assert outcome.status == FAILED
    assert outcome.retryable is False
    assert service.calls == []


def test_a_missing_gateway_defers_without_sending():
    service = _Service()

    outcome = WhatsAppNotifier(_config(), service=service)("Report", "body")

    assert outcome.deferred is True
    assert service.calls == []


def test_the_send_carries_the_notification_idempotency_key(tmp_path):
    _install(tmp_path, ceiling=RiskLevel.HIGH)
    service = _Service()

    WhatsAppNotifier(_config(), service=service)(
        "Report", "body", client_id="nico-1-abc"
    )

    assert service.calls[0][3] == "nico-1-abc"


def test_a_connected_session_is_required_before_asking_for_approval(tmp_path):
    """An expired login must not create approval prompts nobody can use."""
    _install(tmp_path, ceiling=RiskLevel.LOW)

    class _ExpiredService(_Service):
        def account_session(self, account_id):  # noqa: ANN001
            return {
                "account": "nico",
                "known": True,
                "role": "assistant",
                "channel": True,
                "status": "error",
                "logged_out": True,
                "error": True,
                "qr_pending": False,
                "process": "running",
                "credentials": "present",
            }

    expired = _ExpiredService()
    notifier = WhatsAppNotifier(_config(), service=expired)
    outcome = notifier("Report", "body")

    assert outcome.status != APPROVAL_REQUIRED
    assert expired.calls == []
