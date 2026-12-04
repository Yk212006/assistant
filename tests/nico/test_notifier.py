"""The WhatsApp notifier: routing, refusal and honest delivery states."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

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
    """Stand-in for the Baileys channel: no Node bridge, no real session.

    ``status_detail`` mirrors the channel's real read-only surface: booleans
    derived from the bridge's own events, never message text or QR data.
    """

    def __init__(
        self,
        *,
        connected: bool = True,
        accepts: bool = True,
        logged_out: bool = False,
        error: bool = False,
        qr_pending: bool = False,
        process: str = "none",
    ) -> None:
        self.connected = connected
        self.accepts = accepts
        self.logged_out = logged_out
        self.error = error
        self.qr_pending = qr_pending
        self.process = process
        self.sent: list[tuple[str, str, dict]] = []

    def status(self) -> ChannelStatus:
        return ChannelStatus.CONNECTED if self.connected else ChannelStatus.DISCONNECTED

    def status_detail(self) -> dict:
        # The production contract reports ``ChannelStatus.value``.
        return {
            "status": self.status().value,
            "logged_out": self.logged_out,
            "error": self.error,
            "qr_pending": self.qr_pending,
            "process": self.process,
        }

    def connect(self) -> None:
        return None

    def disconnect(self) -> None:
        return None

    def send(self, to, text, conversation_id="", metadata=None) -> bool:
        self.sent.append((to, text, dict(metadata or {})))
        return self.connected and self.accepts


class _Service:
    """Minimal stand-in for :class:`NicoWhatsApp` with a canned send result.

    It exposes no ``account_session``, so a session evaluated against it is
    ``unknown`` — never a claimed connection.
    """

    def __init__(
        self,
        result=None,
        error=None,
        *,
        role: str = "assistant",
        enabled: bool = True,
        accounts=None,
    ) -> None:
        self.result = result if result is not None else {"contact": CONTACT}
        self.error = error
        self.role = role
        self.configured_account = enabled
        self._accounts = accounts
        self.calls: list[tuple] = []

    @property
    def enabled(self) -> bool:
        return True

    @property
    def accounts(self):
        if self._accounts is not None:
            return self._accounts
        from types import SimpleNamespace

        return [
            SimpleNamespace(
                id="assistant",
                role=self.role,
                enabled=self.configured_account,
                auth_dir="",
            )
        ]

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


def _assistant_config(tmp_path, **overrides) -> JarvisConfig:
    """A NICO config with a dedicated assistant account and a real user one."""
    config = _config(**overrides)
    config.nico.whatsapp_accounts = [
        {"id": "mine", "auth_dir": str(tmp_path / "mine"), "role": "user"},
        {"id": "nico", "auth_dir": str(tmp_path / "nico"), "role": "assistant"},
    ]
    return config


def _bridge_present(monkeypatch) -> None:
    """Pin bridge availability so the tests do not depend on the host's Node."""
    monkeypatch.setattr("openjarvis.nico.notifier._bridge_installed", lambda: True)


@pytest.fixture
def authorized(tmp_path, audit_logger):
    """Install a gateway that pre-authorizes scheduled outbound sends.

    Autonomous delivery is a *pre-authorized* execution context: the
    operator's ``auto_approve_max_risk`` covers ``channel:send``, and every
    decision is still audited. A LOW-ceiling installation instead requires an
    explicit approval per notification; :func:`approval_gateway` covers that.
    """
    from openjarvis.security.permission_gateway import PermissionGateway, RiskLevel

    instance = PermissionGateway(
        db_path=str(tmp_path / "delivery-approvals.db"),
        auto_approve_max_risk=RiskLevel.HIGH,
        approval_ttl_seconds=60,
        audit_logger=audit_logger,
    )
    install_default_gateway(instance)
    yield instance
    reset_default_gateway()
    instance.close()


@pytest.fixture
def approval_gateway(gateway):
    """A LOW-ceiling gateway: a scheduled send needs explicit approval."""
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


def test_description_reports_the_account_role_and_session(tmp_path, monkeypatch):
    _bridge_present(monkeypatch)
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

    # A file on disk is not a session: it must never be reported as one.
    description = notifier.describe()
    assert description["session"] == "unverified"
    assert "unverified" in description["session_detail"]


def test_a_user_role_account_is_never_used_for_notifications(tmp_path, monkeypatch):
    _bridge_present(monkeypatch)
    config = _config()
    config.nico.whatsapp_accounts = [
        {"id": "mine", "auth_dir": str(tmp_path / "mine"), "role": "user"}
    ]
    service = _Service(role="user")

    notifier = WhatsAppNotifier(config, service=service)
    description = notifier.describe()

    assert description["configured"] is False
    assert description["account"] == ""
    assert "role='assistant'" in description["reason"]
    assert "personal (role='user')" in description["reason"]

    outcome = notifier("Report", "body")
    assert outcome.status == UNAVAILABLE
    assert outcome.deferred is True
    assert service.calls == []


def test_a_disabled_assistant_account_is_not_used(tmp_path):
    config = _config()
    config.nico.whatsapp_accounts = [
        {"id": "mine", "auth_dir": str(tmp_path / "mine"), "role": "user"},
        {
            "id": "nico",
            "auth_dir": str(tmp_path / "nico"),
            "role": "assistant",
            "enabled": False,
        },
    ]

    description = WhatsAppNotifier(config).describe()

    assert description["configured"] is False
    assert "assistant" in description["reason"]
    assert "disabled" in description["reason"]


def test_multiple_assistant_accounts_are_chosen_deterministically(tmp_path):
    config = _config()
    config.nico.whatsapp_accounts = [
        {"id": "alpha", "auth_dir": str(tmp_path / "a"), "role": "assistant"},
        {"id": "beta", "auth_dir": str(tmp_path / "b"), "role": "assistant"},
    ]
    notifier = WhatsAppNotifier(config)

    # First enabled assistant account in config order, on every call.
    assert notifier.describe()["account"] == "alpha"
    assert notifier.describe()["account"] == "alpha"


def test_an_unknown_notification_account_is_not_configured(tmp_path):
    config = _config(whatsapp_notify_account="absent")
    config.nico.whatsapp_accounts = [
        {"id": "mine", "auth_dir": str(tmp_path / "mine"), "role": "user"}
    ]

    notifier = WhatsAppNotifier(config)

    assert notifier.configured is False
    assert "absent" in notifier.describe()["reason"]


def test_explicit_account_and_contact_override_the_defaults(tmp_path):
    config = _assistant_config(tmp_path)
    config.nico.whatsapp_allowlist = f"{CONTACT},15559998888"

    description = WhatsAppNotifier(
        config, account_id="nico", recipient="15559998888"
    ).describe()

    assert description["account"] == "nico"
    assert description["account_role"] == "assistant"
    assert description["recipient"] == "***88"


def test_explicit_account_override_cannot_select_a_personal_account(tmp_path):
    config = _assistant_config(tmp_path)
    service = _Service(
        accounts=[
            SimpleNamespace(id="mine", role="user", enabled=True, auth_dir=""),
            SimpleNamespace(id="nico", role="assistant", enabled=True, auth_dir=""),
        ]
    )

    notifier = WhatsAppNotifier(config, service=service, account_id="mine")

    assert notifier.configured is False
    assert "personal (role='user')" in notifier.describe()["reason"]
    outcome = notifier("Report", "body")
    assert outcome.status == UNAVAILABLE
    assert outcome.deferred is True
    assert service.calls == []


def test_configured_contact_outside_the_allowlist_is_permanent(tmp_path):
    config = _assistant_config(tmp_path, whatsapp_notify_contact="15550001111")

    outcome = WhatsAppNotifier(config)("Report", "body")

    assert outcome.status == FAILED
    assert outcome.retryable is False
    assert "allowlist" in outcome.detail


# ---------------------------------------------------------------------------
# Delivery outcomes
# ---------------------------------------------------------------------------


def test_text_delivery_goes_through_the_assistant_bridge(authorized, tmp_path):
    config = _assistant_config(tmp_path)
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
    # The assistant's own session, never the operator's personal one.
    assert metadata["account"] == "nico"


def test_missing_session_is_reported_as_unavailable(authorized, tmp_path):
    config = _assistant_config(tmp_path)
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
# Session detection: credentials are never authentication
# ---------------------------------------------------------------------------


def test_credentials_present_without_a_connected_bridge_are_unverified(
    tmp_path, monkeypatch
):
    _bridge_present(monkeypatch)
    config = _assistant_config(tmp_path)
    auth = tmp_path / "nico"
    auth.mkdir()
    (auth / "creds.json").write_text("{}", encoding="utf-8")

    description = WhatsAppNotifier(config).describe()

    assert description["session"] == "unverified"
    assert "credentials are present" in description["session_detail"]
    assert "unverified" in description["session_detail"]


def test_a_disconnected_bridge_is_reported_as_disconnected(tmp_path, monkeypatch):
    _bridge_present(monkeypatch)
    config = _assistant_config(tmp_path)
    auth = tmp_path / "nico"
    auth.mkdir()
    (auth / "creds.json").write_text("{}", encoding="utf-8")
    service = _real_service(config, _FakeChannel(connected=False))
    service.channel_for("nico")

    description = WhatsAppNotifier(config, service=service).describe()

    assert description["session"] == "disconnected"
    assert "not connected" in description["session_detail"]


def test_a_connected_bridge_is_reported_as_connected(tmp_path, monkeypatch):
    _bridge_present(monkeypatch)
    config = _assistant_config(tmp_path)
    service = _real_service(config, _FakeChannel(connected=True))
    service.channel_for("nico")

    description = WhatsAppNotifier(config, service=service).describe()

    assert description["session"] == "connected"
    assert description["session_detail"]


def test_an_expired_login_is_reported_as_auth_invalid(tmp_path, monkeypatch):
    _bridge_present(monkeypatch)
    config = _assistant_config(tmp_path)
    channel = _FakeChannel(connected=False, logged_out=True)
    service = _real_service(config, channel)
    service.channel_for("nico")

    description = WhatsAppNotifier(config, service=service).describe()

    assert description["session"] == "auth-invalid"
    assert "invalidated" in description["session_detail"]


def test_a_bridge_error_never_carries_the_bridge_message(tmp_path, monkeypatch):
    _bridge_present(monkeypatch)
    config = _assistant_config(tmp_path)
    channel = _FakeChannel(connected=False, error=True)
    service = _real_service(config, channel)
    service.channel_for("nico")

    description = WhatsAppNotifier(config, service=service).describe()

    assert description["session"] == "bridge-error"
    assert CONTACT not in json.dumps(description)


def test_a_missing_bridge_is_reported_as_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr("openjarvis.nico.notifier._bridge_installed", lambda: False)
    config = _assistant_config(tmp_path)
    service = _real_service(config, _FakeChannel(connected=True))
    service.channel_for("nico")

    description = WhatsAppNotifier(config, service=service).describe()

    assert description["session"] == "bridge-unavailable"
    assert "Node.js" in description["session_detail"]


class _CrashedProcess:
    """A bridge process that has already exited on its own."""

    pid = 4242

    def poll(self) -> int:
        return 1


def test_an_exited_bridge_process_is_reported_as_exited_not_connected(
    tmp_path, monkeypatch
):
    from openjarvis.channels._stubs import ChannelStatus
    from openjarvis.channels.whatsapp_baileys import WhatsAppBaileysChannel

    _bridge_present(monkeypatch)
    config = _assistant_config(tmp_path)
    auth = tmp_path / "nico"
    auth.mkdir()
    (auth / "creds.json").write_text("{}", encoding="utf-8")
    channel = WhatsAppBaileysChannel(auth_dir=str(auth))
    # The bridge had reported a session, then its process died with no event.
    channel._process = _CrashedProcess()
    channel._status = ChannelStatus.CONNECTED
    service = _real_service(config, channel)
    service.channel_for("nico")

    description = WhatsAppNotifier(config, service=service).describe()

    assert description["session"] == "disconnected"
    assert description["bridge_process"] == "exited"
    assert "process exited" in description["session_detail"]
    assert "connected" not in description["session_detail"]
    assert CONTACT not in json.dumps(description)


def test_a_live_bridge_error_is_not_reported_as_a_missing_runtime(
    tmp_path, monkeypatch
):
    _bridge_present(monkeypatch)
    config = _assistant_config(tmp_path)
    channel = _FakeChannel(connected=False, error=True, process="running")
    service = _real_service(config, channel)
    service.channel_for("nico")

    description = WhatsAppNotifier(config, service=service).describe()

    assert description["session"] == "bridge-error"
    assert description["bridge_process"] == "running"
    assert "running" in description["session_detail"]
    # A live bridge is not a missing runtime.
    assert "Node.js" not in description["session_detail"]


def test_an_uninspectable_session_is_unknown_not_connected():
    description = WhatsAppNotifier(_config(), service=_Service()).describe()

    assert description["session"] == "unknown"
    assert "no session state" in description["session_detail"]
    assert "connected" not in description["session_detail"]


def test_real_bridge_events_drive_the_session_state(tmp_path, monkeypatch):
    """Feed the channel the events the real bridge emits, in its own order."""
    from openjarvis.channels.whatsapp_baileys import WhatsAppBaileysChannel

    _bridge_present(monkeypatch)
    config = _assistant_config(tmp_path)
    auth = tmp_path / "nico"
    auth.mkdir()
    (auth / "creds.json").write_text("{}", encoding="utf-8")
    channel = WhatsAppBaileysChannel(auth_dir=str(tmp_path / "nico"))
    service = _real_service(config, channel)
    service.channel_for("nico")
    notifier = WhatsAppNotifier(config, service=service)

    channel._handle_bridge_event({"type": "status", "status": "connected"})
    assert notifier.describe()["session"] == "connected"

    channel._handle_bridge_event({"type": "status", "status": "disconnected"})
    assert notifier.describe()["session"] == "disconnected"

    channel._handle_bridge_event(
        {"type": "error", "message": "Logged out from WhatsApp"}
    )
    assert notifier.describe()["session"] == "auth-invalid"

    # A successful re-login clears the stale logout state.
    channel._handle_bridge_event({"type": "status", "status": "connected"})
    assert notifier.describe()["session"] == "connected"


def test_a_pending_qr_login_is_never_authenticated(tmp_path, monkeypatch):
    from openjarvis.channels.whatsapp_baileys import WhatsAppBaileysChannel

    _bridge_present(monkeypatch)
    config = _assistant_config(tmp_path)
    channel = WhatsAppBaileysChannel(auth_dir=str(tmp_path / "nico"))
    service = _real_service(config, channel)
    service.channel_for("nico")

    channel._handle_bridge_event({"type": "qr", "data": "2@runtime-qr"})
    description = WhatsAppNotifier(config, service=service).describe()

    # Waiting for a scan is a missing login, never a session.
    assert description["session"] == "missing"
    assert "runtime-qr" not in json.dumps(description)


def test_a_never_logged_in_channel_is_missing_not_disconnected(tmp_path, monkeypatch):
    from openjarvis.channels.whatsapp_baileys import WhatsAppBaileysChannel

    _bridge_present(monkeypatch)
    config = _assistant_config(tmp_path)
    channel = WhatsAppBaileysChannel(auth_dir=str(tmp_path / "nico"))
    service = _real_service(config, channel)
    service.channel_for("nico")

    assert WhatsAppNotifier(config, service=service).describe()["session"] == "missing"


def test_credential_contents_never_reach_status_or_logs(tmp_path, monkeypatch, caplog):
    _bridge_present(monkeypatch)
    config = _assistant_config(tmp_path)
    secret = "SESSION-SECRET-MARKER"
    auth = tmp_path / "nico"
    auth.mkdir()
    (auth / "creds.json").write_text(
        '{"me": {"id": "%s"}, "noiseKey": "%s"}' % (secret, secret), encoding="utf-8"
    )

    with caplog.at_level(logging.DEBUG, logger="openjarvis.nico.notifier"):
        description = WhatsAppNotifier(config).describe()
        notifier = WhatsAppNotifier(config, service=_Service())
        notifier("Report", "body")

    assert secret not in json.dumps(description)
    assert secret not in caplog.text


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
