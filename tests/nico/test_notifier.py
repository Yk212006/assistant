"""The WhatsApp notifier: routing, refusal and honest delivery states."""

from __future__ import annotations

import logging

import pytest

from openjarvis.channels._stubs import ChannelStatus
from openjarvis.core.config import JarvisConfig
from openjarvis.nico.notifier import (
    DELIVERED,
    FAILED,
    MAX_NOTIFICATION_CHARS,
    SENT,
    UNAVAILABLE,
    WhatsAppNotifier,
    compose,
)
from openjarvis.nico.whatsapp import (
    NicoWhatsApp,
    WhatsAppNotAllowedError,
    WhatsAppUnavailableError,
)
from openjarvis.security.permission_gateway import (
    get_default_gateway,
    install_default_gateway,
    reset_default_gateway,
)

CONTACT = "15551234567"


class _FakeChannel:
    """Stand-in for the Baileys channel: no Node bridge, no session."""

    def __init__(self, *, connected: bool = True, accepts: bool = True) -> None:
        self.connected = connected
        self.accepts = accepts
        self.sent: list[tuple[str, str, dict]] = []

    def status(self) -> ChannelStatus:
        return ChannelStatus.CONNECTED if self.connected else ChannelStatus.DISCONNECTED

    def connect(self) -> None:
        return None

    def disconnect(self) -> None:
        return None

    def send(self, to, text, conversation_id="", metadata=None) -> bool:
        self.sent.append((to, text, dict(metadata or {})))
        return self.connected and self.accepts


class _Service:
    """Minimal stand-in for :class:`NicoWhatsApp` with a canned send result."""

    def __init__(self, result=None, error=None) -> None:
        self.result = result if result is not None else {"contact": CONTACT}
        self.error = error
        self.calls: list[tuple] = []

    @property
    def accounts(self):
        class _Account:
            id = "assistant"
            role = "assistant"
            enabled = True

        return [_Account()]

    @property
    def allowlist(self):
        return [CONTACT]

    def send(self, account_id, contact, message):
        self.calls.append((account_id, contact, message))
        if self.error is not None:
            raise self.error
        return self.result


def _config(**overrides) -> JarvisConfig:
    config = JarvisConfig()
    config.engine.default = "ollama"
    config.nico.whatsapp_enabled = True
    config.nico.whatsapp_allowlist = CONTACT
    for key, value in overrides.items():
        setattr(config.nico, key, value)
    return config


def _real_service(config: JarvisConfig, channel: _FakeChannel) -> NicoWhatsApp:
    return NicoWhatsApp(
        config.nico,
        config.channel.whatsapp_baileys,
        channel_factory=lambda account: channel,
    )


@pytest.fixture
def authorized(gateway):
    """Install a real permission gateway for the delivery boundary."""
    install_default_gateway(gateway)
    yield gateway
    reset_default_gateway()


# ---------------------------------------------------------------------------
# Construction and routing
# ---------------------------------------------------------------------------


def test_notifier_requires_whatsapp_to_be_enabled():
    config = _config(whatsapp_enabled=False)

    notifier = WhatsAppNotifier(config)

    assert notifier.configured is False
    assert "enabled" in notifier.describe()["reason"]
    outcome = notifier("Report", "body")
    assert outcome.status == UNAVAILABLE
    assert outcome.retryable is True


def test_notifier_routes_through_the_assistant_account():
    config = _config()
    config.nico.whatsapp_accounts = [
        {"id": "mine", "auth_dir": "C:/auth/user", "role": "user"},
        {"id": "nico", "auth_dir": "C:/auth/nico", "role": "assistant"},
    ]

    description = WhatsAppNotifier(config).describe()

    assert description["configured"] is True
    assert description["account"] == "nico"
    assert description["recipient"] == "***67"


def test_description_reports_the_account_role_and_session(tmp_path):
    config = _config()
    config.nico.whatsapp_accounts = [
        {"id": "mine", "auth_dir": str(tmp_path / "mine"), "role": "user"},
        {
            "id": "nico",
            "auth_dir": str(tmp_path / "nico"),
            "role": "assistant",
        },
    ]
    notifier = WhatsAppNotifier(config)

    assert notifier.describe()["account_role"] == "assistant"
    # No QR login has stored credentials yet, so a send cannot work yet.
    assert notifier.describe()["session"] == "missing"

    (tmp_path / "nico").mkdir()
    (tmp_path / "nico" / "creds.json").write_text("{}", encoding="utf-8")

    assert notifier.describe()["session"] == "authenticated"


def test_a_user_role_account_is_only_used_without_an_assistant_account(tmp_path):
    config = _config()
    config.nico.whatsapp_accounts = [
        {"id": "mine", "auth_dir": str(tmp_path / "mine"), "role": "user"}
    ]

    description = WhatsAppNotifier(config).describe()

    assert description["configured"] is True
    assert description["account"] == "mine"
    assert description["account_role"] == "user"


def test_an_unknown_notification_account_is_not_configured(tmp_path):
    config = _config(whatsapp_notify_account="absent")
    config.nico.whatsapp_accounts = [
        {"id": "mine", "auth_dir": str(tmp_path / "mine"), "role": "user"}
    ]

    notifier = WhatsAppNotifier(config)

    assert notifier.configured is False
    assert "absent" in notifier.describe()["reason"]


def test_explicit_account_and_contact_override_the_defaults():
    config = _config()
    config.nico.whatsapp_accounts = [
        {"id": "mine", "auth_dir": "C:/auth/user", "role": "user"},
        {"id": "nico", "auth_dir": "C:/auth/nico", "role": "assistant"},
    ]
    config.nico.whatsapp_allowlist = f"{CONTACT},15559998888"

    description = WhatsAppNotifier(
        config, account_id="mine", recipient="15559998888"
    ).describe()

    assert description["account"] == "mine"
    assert description["recipient"] == "***88"


def test_configured_contact_outside_the_allowlist_is_permanent():
    config = _config(whatsapp_notify_contact="15550001111")

    outcome = WhatsAppNotifier(config)("Report", "body")

    assert outcome.status == FAILED
    assert outcome.retryable is False
    assert "allowlist" in outcome.detail


# ---------------------------------------------------------------------------
# Delivery outcomes
# ---------------------------------------------------------------------------


def test_text_delivery_goes_through_the_bridge(authorized):
    config = _config()
    channel = _FakeChannel()
    notifier = WhatsAppNotifier(config, service=_real_service(config, channel))

    outcome = notifier("Morning briefing", "Two things need you.")

    assert outcome.status == SENT
    assert outcome.ok is True
    assert outcome.retryable is False
    assert len(channel.sent) == 1
    to, text, metadata = channel.sent[0]
    assert to == f"{CONTACT}@s.whatsapp.net"
    assert "Morning briefing" in text
    assert "Two things need you." in text
    assert metadata["account"] == "default"


def test_missing_session_is_reported_as_unavailable(authorized):
    config = _config()
    channel = _FakeChannel(connected=False)
    notifier = WhatsAppNotifier(config, service=_real_service(config, channel))

    outcome = notifier("Report", "body")

    assert outcome.status == UNAVAILABLE
    assert outcome.retryable is True
    assert "not connected" in outcome.detail
    assert channel.sent == []


def test_disconnected_bridge_error_is_retryable(authorized):
    service = _Service(error=WhatsAppUnavailableError("bridge went away"))

    outcome = WhatsAppNotifier(_config(), service=service)("Report", "body")

    assert outcome.status == UNAVAILABLE
    assert outcome.retryable is True


def test_transient_provider_fault_is_retryable(authorized):
    service = _Service(error=TimeoutError("socket timed out"))

    outcome = WhatsAppNotifier(_config(), service=service)("Report", "body")

    assert outcome.status == UNAVAILABLE
    assert outcome.retryable is True
    assert "TimeoutError" in outcome.detail


def test_permanent_send_refusal_is_not_retryable(authorized):
    service = _Service(error=WhatsAppNotAllowedError("blocked contact"))

    outcome = WhatsAppNotifier(_config(), service=service)("Report", "body")

    assert outcome.status == FAILED
    assert outcome.retryable is False


def test_delivery_refuses_to_run_without_a_permission_gateway():
    reset_default_gateway()
    service = _Service()

    outcome = WhatsAppNotifier(_config(), service=service)("Report", "body")

    assert get_default_gateway() is None
    assert outcome.status == UNAVAILABLE
    assert outcome.retryable is True
    assert outcome.deferred is True
    assert "permission gateway" in outcome.detail
    assert service.calls == []


def test_provider_receipt_marks_the_message_delivered(authorized):
    service = _Service(result={"message_id": "wamid.1", "delivered": True})

    outcome = WhatsAppNotifier(_config(), service=service)("Report", "body")

    assert outcome.status == DELIVERED
    assert outcome.message_id == "wamid.1"


def test_accepted_message_is_sent_not_delivered(authorized):
    service = _Service(result={"message_id": "wamid.2"})

    outcome = WhatsAppNotifier(_config(), service=service)("Report", "body")

    assert outcome.status == SENT
    assert outcome.message_id == "wamid.2"
    assert WhatsAppNotifier.supports_receipts is False


# ---------------------------------------------------------------------------
# Message shape and log safety
# ---------------------------------------------------------------------------


def test_message_is_bounded_and_keeps_the_title():
    message = compose("Title", "x" * (MAX_NOTIFICATION_CHARS * 2))

    assert message.startswith("Title\n\n")
    assert len(message) == MAX_NOTIFICATION_CHARS


def test_logs_never_contain_the_number_or_message_body(authorized, caplog):
    service = _Service()
    notifier = WhatsAppNotifier(_config(), service=service)

    with caplog.at_level(logging.INFO, logger="openjarvis.nico.notifier"):
        notifier("Report", "bank balance is 42")

    text = caplog.text
    assert CONTACT not in text
    assert "bank balance" not in text
    assert "***67" in text
