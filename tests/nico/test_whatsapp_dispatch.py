"""Outbound acknowledgement, session reporting and voice-note input edges.

The behaviour protected here is the delivery contract: a NICO send is reported
as sent only after the bridge *acknowledged* it, an unanswered send is
uncertain and is never retried automatically, a refusal explains itself with
the recipient redacted, and every diagnostic path degrades to a safe answer
instead of raising.

Everything is offline. No bridge is started, no account is connected, and no
credential, QR code or network session is read.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from openjarvis.core.config import JarvisConfig
from openjarvis.nico import whatsapp as wa

_PERSONAL = "+15551234567"
_ASSISTANT = "+15557654321"


class Outcome:
    """Stand-in for the channel's ``SendResult`` (attribute-compatible)."""

    def __init__(
        self,
        ok: bool,
        *,
        status: str = "sent",
        message_id: str = "",
        code: str = "",
        detail: str = "",
    ) -> None:
        self.ok = ok
        self.status = status
        self.message_id = message_id
        self.code = code
        self.detail = detail


class BridgeChannel:
    """A channel double that answers sends with a correlated outcome."""

    def __init__(
        self,
        account: Any,
        *,
        outcome: Outcome | None = None,
        connect_error: Exception | None = None,
    ) -> None:
        self.account = account
        self.outcome = outcome if outcome is not None else Outcome(True, message_id="w")
        self.connect_error = connect_error
        self.status_value = wa.ChannelStatus.DISCONNECTED
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.detailed: List[tuple] = []
        self.legacy: List[tuple] = []

    def connect(self) -> None:
        self.connect_calls += 1
        if self.connect_error is not None:
            raise self.connect_error
        self.status_value = wa.ChannelStatus.CONNECTED

    def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.status_value = wa.ChannelStatus.DISCONNECTED

    def status(self) -> Any:
        return self.status_value

    def send_detailed(
        self,
        channel: str,
        content: str,
        *,
        conversation_id: str = "",
        metadata: Dict[str, Any] | None = None,
    ) -> Outcome:
        self.detailed.append((channel, content, conversation_id, dict(metadata or {})))
        return self.outcome

    def send(
        self,
        channel: str,
        content: str,
        *,
        conversation_id: str = "",
        metadata: Dict[str, Any] | None = None,
    ) -> bool:
        self.legacy.append((channel, content, dict(metadata or {})))
        return True


class Factory:
    def __init__(self, **channel_kwargs: Any) -> None:
        self.channel_kwargs = channel_kwargs
        self.channels: Dict[str, BridgeChannel] = {}
        self.calls: List[str] = []

    def __call__(self, account: Any) -> BridgeChannel:
        self.calls.append(account.id)
        channel = BridgeChannel(account, **self.channel_kwargs)
        self.channels[account.id] = channel
        return channel


def _account(account_id: str, *, role: str = "user") -> SimpleNamespace:
    return SimpleNamespace(
        id=account_id,
        auth_dir=f"C:/nico/whatsapp/{account_id}",
        display_name=account_id.title(),
        role=role,
        enabled=True,
    )


def _nico(**overrides: Any) -> SimpleNamespace:
    values = {
        "whatsapp_enabled": True,
        "whatsapp_allowlist": f"{_PERSONAL},{_ASSISTANT}",
        "whatsapp_allow_groups": False,
        "whatsapp_accounts": [
            _account("personal", role="user"),
            _account("assistant", role="assistant"),
        ],
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _baileys() -> SimpleNamespace:
    return SimpleNamespace(
        auth_dir="C:/nico/whatsapp/default",
        assistant_name="NICO",
        assistant_has_own_number=False,
    )


def _service(
    factory: Any = None,
    *,
    channel_factory: Any = None,
    **overrides: Any,
) -> wa.NicoWhatsApp:
    chosen = channel_factory if channel_factory is not None else factory
    return wa.NicoWhatsApp(
        _nico(**overrides),
        _baileys(),
        channel_factory=chosen,
    )


# -- outbound: the correlated acknowledgement is the only proof of delivery ----


def test_send_reports_a_bridge_acknowledgement_and_forwards_the_client_id() -> None:
    factory = Factory(outcome=Outcome(True, status="sent", message_id="wamid.ABC123"))
    service = _service(factory)

    result = service.send("assistant", _PERSONAL, "hello", client_id="notif-42")

    channel = factory.channels["assistant"]
    assert channel.connect_calls == 1
    # The acknowledged path must never fall through to the legacy boolean send.
    assert channel.legacy == []
    assert channel.detailed == [
        (
            "15551234567@s.whatsapp.net",
            "hello",
            "",
            {
                "account": "assistant",
                "source": "nico",
                "client_id": "notif-42",
            },
        )
    ]
    assert result == {
        "account": "assistant",
        "contact": "15551234567",
        "jid": "15551234567@s.whatsapp.net",
        "chars": 5,
        "status": "sent",
        "message_id": "wamid.ABC123",
    }


def test_an_unanswered_send_is_uncertain_and_is_never_retried() -> None:
    factory = Factory(outcome=Outcome(False, status="uncertain", code="ack-timeout"))
    service = _service(factory)

    with pytest.raises(wa.WhatsAppUncertainError) as excinfo:
        service.send("personal", _PERSONAL, "hello")

    # Uncertain is a kind of unavailability, so callers that already handle a
    # failed send still catch it, but the message must say what it means.
    assert isinstance(excinfo.value, wa.WhatsAppUnavailableError)
    assert "ack-timeout" in str(excinfo.value)
    assert "not retried automatically" in str(excinfo.value)
    assert len(factory.channels["personal"].detailed) == 1


def test_a_refused_send_reports_a_redacted_reason() -> None:
    factory = Factory(
        outcome=Outcome(
            False,
            status="failed",
            code="not-connected",
            detail="Send failed: 15551234567@s.whatsapp.net is not on WhatsApp",
        )
    )
    service = _service(factory)

    with pytest.raises(wa.WhatsAppUnavailableError) as excinfo:
        service.send("personal", _PERSONAL, "hello")

    message = str(excinfo.value)
    assert "not-connected" in message
    assert "***@s.whatsapp.net" in message
    assert "15551234567" not in message


def test_send_wraps_a_channel_that_cannot_connect() -> None:
    factory = Factory(connect_error=RuntimeError("bridge spawn denied"))
    service = _service(factory)

    with pytest.raises(
        wa.WhatsAppUnavailableError, match="could not connect: RuntimeError"
    ):
        service.send("personal", _PERSONAL, "hello")

    assert factory.channels["personal"].detailed == []


# -- lifecycle ----------------------------------------------------------------


def test_connect_starts_the_requested_account_and_reports_its_status() -> None:
    factory = Factory()
    service = _service(factory)

    assert service.connect("personal") == "connected"
    assert factory.calls == ["personal"]
    assert factory.channels["personal"].connect_calls == 1
    # The other account's bridge is never started as a side effect.
    assert "assistant" not in factory.channels

    with pytest.raises(wa.WhatsAppNotConfiguredError):
        _service(whatsapp_enabled=False).connect("personal")


def test_disconnect_all_closes_every_channel_and_survives_a_failure() -> None:
    factory = Factory()
    service = _service(factory)
    service.channel_for("personal")
    service.channel_for("assistant")

    def already_gone() -> None:
        raise RuntimeError("bridge already exited")

    factory.channels["assistant"].disconnect = already_gone  # type: ignore[method-assign]

    service.disconnect_all()

    assert factory.channels["personal"].disconnect_calls == 1
    # Channels are dropped, so a later send starts from a fresh bridge.
    service.channel_for("personal")
    assert factory.calls == ["personal", "assistant", "personal"]


def test_the_default_factory_binds_a_channel_to_the_account_auth_dir() -> None:
    from openjarvis.channels.whatsapp_baileys import WhatsAppBaileysChannel

    service = _service()

    channel = service.channel_for("assistant")

    assert isinstance(channel, WhatsAppBaileysChannel)
    # Constructing a channel is not connecting it: nothing is spawned.
    assert channel.status() == wa.ChannelStatus.DISCONNECTED


# -- configuration helpers ----------------------------------------------------


def test_an_allowlist_may_be_given_as_a_list() -> None:
    assert wa.parse_allowlist(
        [" +1 555 123 4567 ", "", 15559876543, "+15551234567"]
    ) == ["15551234567", "15559876543"]


def test_is_allowed_refuses_a_value_that_is_not_a_phone_number() -> None:
    service = _service()

    assert service.is_allowed(_PERSONAL) is True
    assert service.is_allowed("not-a-number") is False


def test_allow_groups_and_enabled_reflect_the_configuration() -> None:
    assert _service().allow_groups is False
    configured = _service(whatsapp_allow_groups=True)
    assert configured.allow_groups is True
    assert configured.enabled is True


# -- session reporting: diagnostics never raise and never guess ----------------


class DetaillessChannel:
    """A channel that can report a status but has no locked snapshot."""

    def __init__(self, status: Any) -> None:
        self.status_value = status

    def status(self) -> Any:
        return self.status_value


class BrokenDetailChannel(DetaillessChannel):
    def status_detail(self) -> Dict[str, Any]:
        raise RuntimeError("bridge state is unreadable")


def test_account_session_reports_an_unknown_account_as_unknown() -> None:
    session = _service().account_session("nobody")

    assert session["account"] == "nobody"
    assert session["known"] is False
    assert session["channel"] is False
    assert session["status"] == ""
    assert session["process"] == "unknown"
    assert session["credentials"] == "unknown"


def test_account_session_reads_a_channel_without_a_snapshot() -> None:
    channel = DetaillessChannel(wa.ChannelStatus.CONNECTED)
    service = _service(channel_factory=lambda account: channel)
    service.channel_for("personal")

    session = service.account_session("personal")

    assert session["known"] is True
    assert session["channel"] is True
    assert session["status"] == "connected"
    assert session["process"] == "unknown"


def test_account_session_survives_a_channel_that_cannot_report_detail() -> None:
    channel = BrokenDetailChannel(wa.ChannelStatus.CONNECTED)
    service = _service(channel_factory=lambda account: channel)
    service.channel_for("personal")

    session = service.account_session("personal")

    # A broken snapshot degrades to the coarse status and neutral flags; it
    # never claims a login state the bridge did not report.
    assert session["status"] == "connected"
    assert session["logged_out"] is False
    assert session["error"] is False
    assert session["qr_pending"] is False
    assert session["process"] == "unknown"


def test_account_session_reports_an_unreadable_status_as_unknown() -> None:
    class UnreadableChannel:
        def status(self) -> Any:
            raise RuntimeError("status unavailable")

    service = _service(channel_factory=lambda account: UnreadableChannel())
    service.channel_for("personal")

    session = service.account_session("personal")

    # An unreadable status is reported as unknown, never guessed or raised.
    assert session["status"] == ""
    assert session["process"] == "unknown"


def test_account_session_reports_credentials_unknown_when_the_probe_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class UnreadablePath:
        def __init__(self, value: Any) -> None:
            self.value = value

        def expanduser(self) -> "UnreadablePath":
            return self

        def __truediv__(self, other: Any) -> "UnreadablePath":
            return self

        def is_file(self) -> bool:
            raise OSError("access denied")

    monkeypatch.setattr(wa, "Path", UnreadablePath)

    session = _service().account_session("personal")

    assert session["credentials"] == "unknown"


# -- inbound ------------------------------------------------------------------


def test_filter_inbound_drops_a_sender_that_is_not_a_phone_number() -> None:
    assert _service().filter_inbound("personal", "unknown-sender", "hello") is None


# -- voice notes: bounded local input -----------------------------------------


def test_a_missing_voice_note_is_refused(tmp_path: Any) -> None:
    with pytest.raises(wa.NicoWhatsAppError, match="Voice note not found"):
        wa.transcribe_voice_note(tmp_path / "missing.ogg", config=JarvisConfig())


def test_a_voice_note_file_over_the_limit_is_refused(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wa, "MAX_VOICE_BYTES", 4)
    note = tmp_path / "big.ogg"
    note.write_bytes(b"OggS-extra")

    with pytest.raises(wa.NicoWhatsAppError, match="limited to 25 MB"):
        wa.transcribe_voice_note(note, config=JarvisConfig())


def test_empty_voice_note_bytes_are_refused() -> None:
    with pytest.raises(wa.NicoWhatsAppError, match="empty"):
        wa.transcribe_voice_note(b"", config=JarvisConfig())


def test_voice_note_bytes_over_the_limit_are_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(wa, "MAX_VOICE_BYTES", 3)

    with pytest.raises(wa.NicoWhatsAppError, match="limited to 25 MB"):
        wa.transcribe_voice_note(b"OggS", config=JarvisConfig())


def test_transcription_loads_the_configuration_when_none_is_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded = JarvisConfig()
    monkeypatch.setattr("openjarvis.core.config.load_config", lambda: loaded)
    monkeypatch.setattr(
        "openjarvis.speech._discovery.get_speech_backend",
        lambda config: SimpleNamespace(
            transcribe=lambda data, format="wav", language=None: SimpleNamespace(
                text="  set a timer  ", language="en", duration_seconds=2.5
            )
        ),
    )

    result = wa.transcribe_voice_note(b"OggS")

    assert result == {"text": "set a timer", "language": "en", "duration_seconds": 2.5}


def test_transcription_reports_a_missing_speech_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "openjarvis.speech._discovery.get_speech_backend", lambda config: None
    )

    with pytest.raises(wa.WhatsAppUnavailableError, match="No speech-to-text backend"):
        wa.transcribe_voice_note(b"OggS", config=JarvisConfig())
