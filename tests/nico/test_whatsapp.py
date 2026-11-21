"""Offline tests for NICO's WhatsApp policy, tools and CLI surface."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from openjarvis.channels._stubs import ChannelStatus
from openjarvis.core.types import ToolCall
from openjarvis.nico.whatsapp import (
    MAX_MESSAGE_CHARS,
    NicoWhatsApp,
    NicoWhatsAppError,
    WhatsAppNotAllowedError,
    WhatsAppNotConfiguredError,
    WhatsAppUnavailableError,
    contact_jid,
    normalize_contact,
    parse_allowlist,
)
from openjarvis.security.permission_gateway import (
    ActionRequest,
    PermissionGateway,
    RiskLevel,
    classify_risk,
)
from openjarvis.tools._stubs import ToolExecutor
from openjarvis.tools.whatsapp import WhatsAppSendTool, WhatsAppStatusTool

_PERSONAL = "+15551234567"
_ASSISTANT = "+15557654321"


class FakeChannel:
    def __init__(self, account: Any, *, connect: bool = True) -> None:
        self.account = account
        self.connect_result = connect
        self.status_value = ChannelStatus.DISCONNECTED
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.sent: List[tuple] = []
        self.send_result = True

    def connect(self) -> None:
        self.connect_calls += 1
        if self.connect_result:
            self.status_value = ChannelStatus.CONNECTED

    def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.status_value = ChannelStatus.DISCONNECTED

    def status(self) -> ChannelStatus:
        return self.status_value

    def send(
        self,
        channel: str,
        content: str,
        *,
        conversation_id: str = "",
        metadata: Dict[str, Any] | None = None,
    ) -> bool:
        self.sent.append((channel, content, conversation_id, dict(metadata or {})))
        return self.send_result


class Factory:
    def __init__(self, *, connect: bool = True) -> None:
        self.connect = connect
        self.channels: Dict[str, FakeChannel] = {}
        self.calls: List[str] = []

    def __call__(self, account: Any) -> FakeChannel:
        self.calls.append(account.id)
        channel = FakeChannel(account, connect=self.connect)
        self.channels[account.id] = channel
        return channel


def _account(
    account_id: str,
    *,
    role: str = "user",
    enabled: bool = True,
    auth_dir: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=account_id,
        auth_dir=(f"C:/nico/whatsapp/{account_id}" if auth_dir is None else auth_dir),
        display_name=account_id.title(),
        role=role,
        enabled=enabled,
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


def _baileys(**overrides: Any) -> SimpleNamespace:
    values = {
        "auth_dir": "C:/nico/whatsapp/default",
        "assistant_name": "NICO",
        "assistant_has_own_number": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _service(factory: Factory | None = None, **overrides: Any) -> NicoWhatsApp:
    return NicoWhatsApp(
        _nico(**overrides),
        _baileys(),
        channel_factory=factory or Factory(),
    )


def _executor(tool: Any, gateway: Any = None, agent_id: str = "test.whatsapp"):
    return ToolExecutor([tool], action_gateway=gateway, agent_id=agent_id)


def _call(executor: ToolExecutor, name: str, params: dict):
    return executor.execute(
        ToolCall(id="test-call", name=name, arguments=json.dumps(params))
    )


@pytest.mark.parametrize(
    "value",
    [
        "+15551234567",
        "15551234567",
        "+1 (555) 123-4567",
        "15551234567@s.whatsapp.net",
        "15551234567:12@s.whatsapp.net",
        "  +1-555-123-4567  ",
    ],
)
def test_normalize_contact_accepts_phone_formats(value: str) -> None:
    assert normalize_contact(value) == "15551234567"


@pytest.mark.parametrize(
    "value",
    ["", "abc", "12345", "1234567890123456", "+1555 123 4567 x", "123-456"],
)
def test_normalize_contact_rejects_invalid_values(value: str) -> None:
    with pytest.raises(NicoWhatsAppError):
        normalize_contact(value)


def test_contact_jid_is_individual() -> None:
    assert contact_jid(_PERSONAL) == "15551234567@s.whatsapp.net"


def test_parse_allowlist_dedupes_and_rejects_invalid_entries() -> None:
    assert parse_allowlist(f"{_PERSONAL}, 15551234567 ,15557654321") == [
        "15551234567",
        "15557654321",
    ]
    with pytest.raises(NicoWhatsAppError):
        parse_allowlist("not-a-number")


def test_empty_allowlist_denies_everyone() -> None:
    service = _service(whatsapp_allowlist="")
    assert service.allowlist == []
    assert service.is_allowed(_PERSONAL) is False
    with pytest.raises(WhatsAppNotAllowedError):
        service.send("personal", _PERSONAL, "hello")


def test_default_account_falls_back_to_baileys_config() -> None:
    factory = Factory()
    service = NicoWhatsApp(
        _nico(whatsapp_accounts=[]),
        _baileys(assistant_has_own_number=True),
        channel_factory=factory,
    )
    assert [account.id for account in service.accounts] == ["default"]
    assert service.accounts[0].role == "assistant"
    service.send("default", _PERSONAL, "hello")
    assert factory.calls == ["default"]


def test_accounts_require_unique_ids_and_auth_dirs() -> None:
    with pytest.raises(NicoWhatsAppError):
        NicoWhatsApp(
            _nico(
                whatsapp_accounts=[
                    _account("work"),
                    _account("work", auth_dir="C:/other"),
                ]
            ),
            _baileys(),
            channel_factory=Factory(),
        )
    with pytest.raises(NicoWhatsAppError):
        NicoWhatsApp(
            _nico(whatsapp_accounts=[_account("work", auth_dir="")]),
            _baileys(),
            channel_factory=Factory(),
        )
    with pytest.raises(NicoWhatsAppError):
        NicoWhatsApp(
            _nico(whatsapp_accounts=[_account("Bad Id")]),
            _baileys(),
            channel_factory=Factory(),
        )
    with pytest.raises(NicoWhatsAppError):
        NicoWhatsApp(
            _nico(whatsapp_accounts=[_account("work", role="admin")]),
            _baileys(),
            channel_factory=Factory(),
        )


def test_dual_accounts_are_routed_independently() -> None:
    factory = Factory()
    service = _service(factory)
    service.send("personal", _PERSONAL, "from the user's number")
    service.send("assistant", _ASSISTANT, "from the assistant number")
    assert factory.calls == ["personal", "assistant"]
    assert factory.channels["personal"].sent[0][:2] == (
        contact_jid(_PERSONAL),
        "from the user's number",
    )
    assert factory.channels["assistant"].sent[0][:2] == (
        contact_jid(_ASSISTANT),
        "from the assistant number",
    )
    assert factory.channels["personal"].sent[0][3]["account"] == "personal"
    assert factory.channels["assistant"].sent[0][3]["account"] == "assistant"


def test_disabled_whatsapp_refuses_send_and_inbound() -> None:
    factory = Factory()
    service = _service(factory, whatsapp_enabled=False)
    with pytest.raises(WhatsAppNotConfiguredError):
        service.send("personal", _PERSONAL, "hello")
    assert factory.calls == []
    assert service.filter_inbound("personal", _PERSONAL, "hello") is None


def test_unknown_or_disabled_account_is_refused() -> None:
    factory = Factory()
    service = _service(
        factory,
        whatsapp_accounts=[
            _account("personal"),
            _account("assistant", role="assistant", enabled=False),
        ],
    )
    with pytest.raises(NicoWhatsAppError):
        service.send("missing", _PERSONAL, "hello")
    with pytest.raises(WhatsAppNotConfiguredError):
        service.send("assistant", _ASSISTANT, "hello")
    assert factory.calls == []


def test_send_rejects_unlisted_contact_before_creating_a_channel() -> None:
    factory = Factory()
    service = _service(factory)
    with pytest.raises(WhatsAppNotAllowedError):
        service.send("personal", "+15550000000", "hello")
    assert factory.calls == []


def test_send_connects_once_and_reports_the_target() -> None:
    factory = Factory()
    service = _service(factory)
    result = service.send("personal", _PERSONAL, "hello")
    channel = factory.channels["personal"]
    assert channel.connect_calls == 1
    assert result == {
        "account": "personal",
        "contact": "15551234567",
        "jid": "15551234567@s.whatsapp.net",
        "chars": 5,
        # A send is reported as sent only after the bridge acknowledged it, and
        # the provider id is empty when the bridge reported none.
        "status": "sent",
        "message_id": "",
    }


def test_send_refuses_when_the_bridge_never_connects() -> None:
    factory = Factory(connect=False)
    service = _service(factory)
    with pytest.raises(WhatsAppUnavailableError):
        service.send("personal", _PERSONAL, "hello")
    assert factory.channels["personal"].sent == []


def test_send_reports_a_bridge_refusal() -> None:
    factory = Factory()
    service = _service(factory)

    def build(account: Any) -> FakeChannel:
        channel = FakeChannel(account)
        channel.send_result = False
        return channel

    service._factory = build  # type: ignore[attr-defined]
    with pytest.raises(WhatsAppUnavailableError):
        service.send("personal", _PERSONAL, "hello")


@pytest.mark.parametrize(
    "message",
    ["", "   ", "x" * (MAX_MESSAGE_CHARS + 1), "hello\x00world"],
)
def test_send_bounds_message_text(message: str) -> None:
    factory = Factory()
    service = _service(factory)
    with pytest.raises(NicoWhatsAppError):
        service.send("personal", _PERSONAL, message)
    assert factory.calls == []


def test_filter_inbound_allows_an_allow_listed_contact() -> None:
    service = _service()
    message = service.filter_inbound(
        "personal",
        "15551234567@s.whatsapp.net",
        "hi",
        conversation_id="15551234567@s.whatsapp.net",
        message_id="m1",
    )
    assert message is not None
    assert message.sender == "15551234567"
    assert message.text == "hi"
    assert message.message_id == "m1"


def test_filter_inbound_blocks_groups_unless_allowed() -> None:
    service = _service()
    assert (
        service.filter_inbound(
            "personal",
            _PERSONAL,
            "group hello",
            conversation_id="123456789@g.us",
            is_group=True,
        )
        is None
    )
    allowed = _service(whatsapp_allow_groups=True)
    message = allowed.filter_inbound(
        "personal",
        _PERSONAL,
        "group hello",
        conversation_id="123456789@g.us",
        is_group=True,
    )
    assert message is not None
    assert message.is_group is True


def test_filter_inbound_blocks_unknown_senders_and_own_messages() -> None:
    service = _service()
    assert service.filter_inbound("personal", "+15550000000", "hi") is None
    assert service.filter_inbound("personal", _PERSONAL, "hi", from_me=True) is None
    assert service.filter_inbound("missing", _PERSONAL, "hi") is None


def test_inbound_text_is_truncated() -> None:
    service = _service()
    message = service.filter_inbound("personal", _PERSONAL, "y" * 9000)
    assert message is not None
    assert message.text.endswith("[truncated]")
    assert len(message.text) <= MAX_MESSAGE_CHARS + 20


def test_status_does_not_open_the_bridge() -> None:
    factory = Factory()
    service = _service(factory)
    payload = service.status()
    assert factory.calls == []
    assert payload["enabled"] is True
    assert payload["allowlist"] == ["15551234567", "15557654321"]
    assert [account["id"] for account in payload["accounts"]] == [
        "personal",
        "assistant",
    ]
    assert all(account["connected"] is False for account in payload["accounts"])


def test_whatsapp_risk_tiers_and_confirmation() -> None:
    assert (
        classify_risk(ActionRequest("whatsapp_send", {}, capabilities=()))
        is RiskLevel.HIGH
    )
    assert (
        classify_risk(ActionRequest("whatsapp_status", {}, capabilities=()))
        is RiskLevel.READ_ONLY
    )
    assert WhatsAppSendTool().spec.requires_confirmation is True
    assert WhatsAppSendTool().spec.required_capabilities == ["channel:send"]
    assert WhatsAppStatusTool().spec.requires_confirmation is False


def test_tools_have_canonical_capabilities_and_boundary_classes() -> None:
    from openjarvis.security.capabilities import DEFAULT_TOOL_CAPABILITIES
    from openjarvis.security.data_boundary_audit import (
        CHANNEL_OUTBOUND_TOOLS,
        LOCAL_ACCESS_TOOLS,
    )

    assert "whatsapp_send" in DEFAULT_TOOL_CAPABILITIES
    assert "whatsapp_status" in DEFAULT_TOOL_CAPABILITIES
    assert "whatsapp_send" in CHANNEL_OUTBOUND_TOOLS
    assert "whatsapp_status" in LOCAL_ACCESS_TOOLS


def test_status_tool_reports_configuration() -> None:
    service = _service()
    result = WhatsAppStatusTool(service=service).execute()
    payload = json.loads(result.content)
    assert result.success is True
    assert payload["operation"] == "whatsapp.status"
    assert payload["allowlist"] == ["15551234567", "15557654321"]
    assert len(payload["accounts"]) == 2


def test_gateway_denial_never_creates_a_channel(tmp_path) -> None:
    factory = Factory()
    gateway = PermissionGateway(
        db_path=str(tmp_path / "whatsapp-deny.db"),
        auto_approve_max_risk=RiskLevel.LOW,
    )
    result = _call(
        _executor(WhatsAppSendTool(service=_service(factory)), gateway),
        "whatsapp_send",
        {"account": "personal", "contact": _PERSONAL, "message": "hello"},
    )
    assert result.success is False
    assert result.metadata["approval_required"] is True
    assert factory.calls == []
    gateway.close()


def test_approved_send_executes_once(tmp_path) -> None:
    factory = Factory()
    gateway = PermissionGateway(
        db_path=str(tmp_path / "whatsapp-approve.db"),
        auto_approve_max_risk=RiskLevel.LOW,
    )
    executor = _executor(WhatsAppSendTool(service=_service(factory)), gateway)
    params = {
        "account": "assistant",
        "contact": _PERSONAL,
        "message": "approved message",
    }
    first = _call(executor, "whatsapp_send", params)
    gateway.approve(first.metadata["approval_id"])
    second = _call(executor, "whatsapp_send", params)
    third = _call(executor, "whatsapp_send", params)
    assert second.success is True
    assert factory.channels["assistant"].sent[0][1] == "approved message"
    assert third.success is False
    assert len(factory.channels["assistant"].sent) == 1
    gateway.close()


def test_send_tool_reports_an_unavailable_bridge() -> None:
    factory = Factory(connect=False)
    result = WhatsAppSendTool(service=_service(factory)).execute(
        account="personal", contact=_PERSONAL, message="hello"
    )
    assert result.success is False
    assert "not connected" in result.content


def test_whatsapp_cli_group_is_registered() -> None:
    from openjarvis.cli import cli

    result = CliRunner().invoke(cli, ["whatsapp", "--help"])
    assert result.exit_code == 0
    assert "status" in result.output
    assert "contacts" in result.output
    assert "send" in result.output


def test_whatsapp_accounts_are_parsed_from_toml(tmp_path) -> None:
    from openjarvis.core.config import load_config

    path = tmp_path / "config.toml"
    path.write_text(
        f"""
[engine]
default = "ollama"

[nico]
enabled = true
whatsapp_enabled = true
whatsapp_allowlist = ["{_PERSONAL}", "{_ASSISTANT}"]
whatsapp_allow_groups = false

[[nico.whatsapp_accounts]]
id = "personal"
auth_dir = "C:/nico/whatsapp/personal"
display_name = "Yatin"
role = "user"

[[nico.whatsapp_accounts]]
id = "assistant"
auth_dir = "C:/nico/whatsapp/assistant"
display_name = "NICO"
role = "assistant"
enabled = true
""",
        encoding="utf-8",
    )
    load_config.cache_clear()
    config = load_config(path)
    assert config.nico.whatsapp_enabled is True
    assert config.nico.whatsapp_allowlist == f"{_PERSONAL},{_ASSISTANT}"
    assert config.nico.whatsapp_allow_groups is False
    assert [account.id for account in config.nico.whatsapp_accounts] == [
        "personal",
        "assistant",
    ]
    assert config.nico.whatsapp_accounts[1].role == "assistant"

    service = NicoWhatsApp(config.nico, config.channel.whatsapp_baileys)
    assert [account.id for account in service.accounts] == [
        "personal",
        "assistant",
    ]
    assert service.allowlist == ["15551234567", "15557654321"]
