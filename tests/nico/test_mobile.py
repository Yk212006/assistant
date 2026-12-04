"""Tests for NICO mobile access: pairing, continuity, WhatsApp chat and web."""

from __future__ import annotations

import http.client
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from click.testing import CliRunner

from openjarvis.nico.mobile import (
    MAX_CHAT_CHARS,
    MobileConversationStore,
    MobileNotPairedError,
    MobilePairingLockedError,
    NicoMobileChat,
    NicoMobileError,
    PairingStore,
    WhatsAppChatBridge,
    chunk_reply,
    generate_pair_code,
    normalize_pair_code,
)
from openjarvis.nico.mobile_web import create_mobile_server, is_loopback_host

ALLOWED = "15551234567"


# ---------------------------------------------------------------------------
# Fixtures and fakes
# ---------------------------------------------------------------------------


def nico_config(**overrides: Any) -> SimpleNamespace:
    values = {
        "assistant_name": "NICO",
        "mobile_max_history": 20,
        "mobile_allow_approvals": True,
        "auto_approve_max_risk": "low",
        "whatsapp_enabled": True,
        "whatsapp_allowlist": ALLOWED,
        "whatsapp_allow_groups": False,
        "whatsapp_accounts": [],
        "mobile_enabled": True,
        "mobile_db_path": "",
        "mobile_pairing_file": "",
    }
    values.update(overrides)
    return SimpleNamespace(
        nico=SimpleNamespace(**values),
        channel=SimpleNamespace(whatsapp_baileys=None),
    )


class FakeChannel:
    channel_id = "whatsapp_baileys"

    def __init__(self) -> None:
        from openjarvis.channels._stubs import ChannelStatus

        self.sent: List[Dict[str, str]] = []
        self.handlers: List[Any] = []
        self._status = ChannelStatus.CONNECTED

    def connect(self) -> None:
        pass

    def disconnect(self) -> None:
        pass

    def send(self, channel, content, *, conversation_id="", metadata=None) -> bool:
        self.sent.append({"to": channel, "text": content})
        return True

    def status(self):
        return self._status

    def list_channels(self):
        return ["whatsapp_baileys"]

    def on_message(self, handler) -> None:
        self.handlers.append(handler)


def whatsapp_service(channel: FakeChannel, **overrides: Any):
    from openjarvis.nico.whatsapp import NicoWhatsApp

    config = nico_config(**overrides)
    return NicoWhatsApp(
        nico=config.nico,
        baileys=SimpleNamespace(auth_dir="/tmp/nico-wa-auth", assistant_name="NICO"),
        channel_factory=lambda account: channel,
    )


class FakeGateway:
    """A gateway double exposing only the approval surface mobile uses."""

    def __init__(self) -> None:
        from openjarvis.security.permission_gateway import RiskLevel

        self.auto_approve_max_risk = RiskLevel.LOW
        self.records: List[Any] = []
        self.decisions: List[Dict[str, Any]] = []

    def add(self, risk: Any, *, confirmation_code: str = "SECRET-CODE") -> Any:
        from openjarvis.security.permission_gateway import ApprovalRecord

        record = ApprovalRecord(
            id=f"approval-{len(self.records) + 1}",
            fingerprint="fp",
            tool="desktop_open",
            agent_id="simple",
            params_preview='{"target": "notepad"}',
            risk=risk,
            status="pending",
            created_at=1000.0,
            expires_at=9999999999.0,
            confirmation_code=confirmation_code,
        )
        self.records.append(record)
        return record

    def pending(self):
        return [record for record in self.records if record.status == "pending"]

    def approve(self, approval_id, *, decided_by="", confirmation="", remember=False):
        record = next(
            (r for r in self.records if r.id == approval_id),
            None,
        )
        if record is None:
            raise ValueError(f"Unknown approval request: {approval_id}")
        from openjarvis.security.permission_gateway import RiskLevel

        critical = record.risk >= RiskLevel.CRITICAL
        if critical and confirmation != record.confirmation_code:
            raise ValueError(
                "Critical actions require the confirmation code shown when the "
                "approval was requested"
            )
        record.status = "approved"
        self.decisions.append({"id": approval_id, "approve": True, "by": decided_by})
        return record

    def deny(self, approval_id, *, decided_by="", remember=False):
        record = next(
            (r for r in self.records if r.id == approval_id),
            None,
        )
        if record is None:
            raise ValueError(f"Unknown approval request: {approval_id}")
        record.status = "denied"
        self.decisions.append({"id": approval_id, "approve": False, "by": decided_by})
        return record


@pytest.fixture
def chat(monkeypatch):
    calls: List[Dict[str, Any]] = []

    def fake_ask(prompt, prior):
        calls.append({"prompt": prompt, "prior": list(prior)})
        return f"echo: {prompt}"

    instance = NicoMobileChat(nico_config(), ask=fake_ask)
    instance.calls = calls  # type: ignore[attr-defined]
    yield instance
    instance.close()


@pytest.fixture
def code(tmp_path) -> str:
    store = PairingStore(tmp_path / "pairing.json")
    return store.pair()


@pytest.fixture
def pairing(tmp_path, code) -> PairingStore:
    return PairingStore(tmp_path / "pairing.json")


# ---------------------------------------------------------------------------
# Pairing
# ---------------------------------------------------------------------------


class TestPairing:
    def test_generated_code_shape(self):
        generated = generate_pair_code()
        parts = generated.split("-")
        assert len(parts) == 3
        assert all(len(part) == 4 for part in parts)
        assert normalize_pair_code(generated) == generated

    def test_codes_are_not_repeated(self):
        codes = {generate_pair_code() for _ in range(50)}
        assert len(codes) == 50

    def test_normalize_accepts_spacing_and_case(self):
        assert normalize_pair_code("k7qf 2m9x 4trb") == "K7QF-2M9X-4TRB"
        assert normalize_pair_code("k7qf-2m9x-4trb") == "K7QF-2M9X-4TRB"

    def test_normalize_rejects_wrong_length(self):
        with pytest.raises(NicoMobileError):
            normalize_pair_code("ABC")

    def test_normalize_rejects_invalid_character(self):
        with pytest.raises(NicoMobileError):
            normalize_pair_code("IIII-0000-1111")

    def test_pair_writes_only_a_digest(self, tmp_path):
        store = PairingStore(tmp_path / "pairing.json")
        created = store.pair()
        text = (tmp_path / "pairing.json").read_text(encoding="utf-8")
        assert created not in text
        assert "code_hash" in text

    def test_pair_refuses_to_overwrite(self, tmp_path):
        store = PairingStore(tmp_path / "pairing.json")
        store.pair()
        with pytest.raises(NicoMobileError):
            store.pair()

    def test_rotate_invalidates_the_old_code(self, tmp_path):
        store = PairingStore(tmp_path / "pairing.json")
        old = store.pair()
        new = store.pair(rotate=True)
        assert old != new
        assert store.verify(new) is True
        assert store.verify(old) is False

    def test_explicit_code_is_accepted(self, tmp_path):
        store = PairingStore(tmp_path / "pairing.json")
        store.pair("K7QF-2M9X-4TRB")
        assert store.verify("k7qf 2m9x 4trb") is True

    def test_verify_wrong_code(self, pairing):
        assert pairing.verify("AAAA-AAAA-AAAA") is False

    def test_verify_without_file_raises(self, tmp_path):
        with pytest.raises(MobileNotPairedError):
            PairingStore(tmp_path / "missing.json").verify("AAAA-AAAA-AAAA")

    def test_lockout_after_repeated_failures(self, tmp_path):
        store = PairingStore(tmp_path / "pairing.json")
        store.pair()
        for _ in range(8):
            assert store.verify("AAAA-AAAA-AAAA") is False
        with pytest.raises(MobilePairingLockedError):
            store.verify("AAAA-AAAA-AAAA")

    def test_successful_pairing_clears_failures(self, tmp_path):
        store = PairingStore(tmp_path / "pairing.json")
        created = store.pair()
        for _ in range(5):
            store.verify("AAAA-AAAA-AAAA")
        assert store.verify(created) is True
        for _ in range(7):
            store.verify("AAAA-AAAA-AAAA")
        assert store.verify(created) is True

    def test_forget_removes_the_code(self, tmp_path):
        store = PairingStore(tmp_path / "pairing.json")
        store.pair()
        assert store.forget() is True
        assert store.forget() is False
        assert store.status()["paired"] is False

    @pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
    def test_pairing_file_is_private(self, tmp_path):
        store = PairingStore(tmp_path / "pairing.json")
        store.pair()
        mode = (tmp_path / "pairing.json").stat().st_mode & 0o777
        assert mode == 0o600

    def test_status_never_exposes_the_digest(self, tmp_path, code):
        store = PairingStore(tmp_path / "pairing.json")
        status = store.status()
        assert status["paired"] is True
        assert code not in json.dumps(status)
        assert "hash" not in json.dumps(status)


# ---------------------------------------------------------------------------
# Conversation store and chat
# ---------------------------------------------------------------------------


class TestStore:
    def test_history_roundtrip(self, tmp_path):
        store = MobileConversationStore(tmp_path / "m.db")
        store.append("web:main", "user", "hello")
        store.append("web:main", "assistant", "hi")
        rows = store.history("web:main")
        assert [row["role"] for row in rows] == ["user", "assistant"]
        assert rows[0]["content"] == "hello"
        store.close()

    def test_history_limit_keeps_the_newest(self, tmp_path):
        store = MobileConversationStore(tmp_path / "m.db")
        for index in range(5):
            store.append("web:main", "user", f"m{index}")
        rows = store.history("web:main", limit=2)
        assert [row["content"] for row in rows] == ["m3", "m4"]
        store.close()

    def test_reset_clears_only_one_thread(self, tmp_path):
        store = MobileConversationStore(tmp_path / "m.db")
        store.append("web:main", "user", "a")
        store.append("wa:default:1", "user", "b")
        removed = store.reset("web:main")
        assert removed == 1
        assert store.history("web:main") == []
        assert store.history("wa:default:1")
        store.close()

    def test_conversations_lists_threads(self, tmp_path):
        store = MobileConversationStore(tmp_path / "m.db")
        store.append("web:main", "user", "a")
        store.append("web:main", "assistant", "b")
        listed = store.conversations()
        assert listed[0]["id"] == "web:main"
        assert listed[0]["messages"] == 2
        store.close()


class TestChat:
    def test_respond_persists_both_sides(self, chat):
        reply = chat.respond("web:main", "hello")
        assert reply.reply == "echo: hello"
        rows = chat.store.history("web:main")
        assert [row["role"] for row in rows] == ["user", "assistant"]

    def test_prior_messages_are_replayed(self, chat):
        chat.respond("web:main", "first")
        chat.respond("web:main", "second")
        prior = chat.calls[-1]["prior"]
        assert [message.content for message in prior] == ["first", "echo: first"]

    def test_threads_are_isolated(self, chat):
        chat.respond("web:main", "first")
        chat.respond("web:other", "second")
        assert chat.calls[-1]["prior"] == []

    def test_default_conversation_id(self, chat):
        reply = chat.respond("", "hello", source="whatsapp")
        assert reply.conversation_id == "whatsapp:default"

    def test_empty_message_is_refused(self, chat):
        with pytest.raises(NicoMobileError):
            chat.respond("web:main", "   ")

    def test_too_long_message_is_refused(self, chat):
        with pytest.raises(NicoMobileError):
            chat.respond("web:main", "x" * (MAX_CHAT_CHARS + 1))

    def test_control_characters_are_refused(self, chat):
        with pytest.raises(NicoMobileError):
            chat.respond("web:main", "hello\x00world")

    def test_bad_conversation_id_is_refused(self, chat):
        with pytest.raises(NicoMobileError):
            chat.respond("../etc/passwd", "hello")

    def test_empty_reply_is_an_error(self, tmp_path):
        instance = NicoMobileChat(nico_config(), ask=lambda prompt, prior: "  ")
        with pytest.raises(NicoMobileError):
            instance.respond("web:main", "hello")
        instance.close()

    def test_engine_failure_keeps_the_user_message(self, tmp_path):
        def boom(prompt, prior):
            raise RuntimeError("no engine")

        instance = NicoMobileChat(nico_config(), ask=boom)
        with pytest.raises(NicoMobileError, match="no engine"):
            instance.respond("web:main", "hello")
        rows = instance.store.history("web:main")
        assert [row["role"] for row in rows] == ["user"]
        instance.close()

    def test_dict_result_uses_content(self, tmp_path):
        instance = NicoMobileChat(
            nico_config(), ask=lambda prompt, prior: {"content": "from dict"}
        )
        assert instance.respond("web:main", "hello").reply == "from dict"
        instance.close()

    def test_history_and_reset(self, chat):
        chat.respond("web:main", "hello")
        assert len(chat.history("web:main")) == 2
        assert chat.reset("web:main") == 2
        assert chat.history("web:main") == []

    def test_status_reports_state(self, chat):
        chat.respond("web:main", "hello")
        status = chat.status()
        assert status["assistant"] == "NICO"
        assert status["tier"] == "assist"
        assert status["conversations"] == 1
        assert status["approvals_allowed"] is True

    def test_history_limit_zero_disables_replay(self, tmp_path):
        instance = NicoMobileChat(
            nico_config(mobile_max_history=0),
            ask=lambda prompt, prior: "ok",
        )
        instance.respond("web:main", "a")
        second = instance.respond("web:main", "b")
        assert second.prompt == "b"
        assert len(instance.history("web:main")) == 4
        instance.close()


class TestChunking:
    def test_short_reply_is_one_chunk(self):
        assert chunk_reply("hello") == ["hello"]

    def test_empty_reply_is_no_chunks(self):
        assert chunk_reply("") == []

    def test_long_reply_splits_under_the_limit(self):
        text = ("paragraph " * 200 + "\n\n") * 3
        chunks = chunk_reply(text, limit=400)
        assert len(chunks) > 1
        assert all(len(chunk) <= 400 for chunk in chunks)
        assert "".join(chunk.replace("\n", "") for chunk in chunks).replace(
            " ", ""
        ) == text.replace("\n", "").replace(" ", "")

    def test_unbroken_word_is_hard_split(self):
        chunks = chunk_reply("x" * 500, limit=100)
        assert [len(chunk) for chunk in chunks] == [100] * 5


# ---------------------------------------------------------------------------
# Approvals through the mobile chat
# ---------------------------------------------------------------------------


class TestMobileApprovals:
    def test_pending_hides_confirmation_code(self, tmp_path):
        from openjarvis.security.permission_gateway import RiskLevel

        gateway = FakeGateway()
        gateway.add(RiskLevel.HIGH)
        instance = NicoMobileChat(nico_config(), gateway=gateway)
        pending = instance.pending_approvals()
        assert pending[0]["id"] == "approval-1"
        assert pending[0]["confirmation_required"] is False
        serialized = json.dumps(pending)
        assert "SECRET-CODE" not in serialized
        assert "confirmation_code" not in serialized
        instance.close()

    def test_critical_requires_confirmation_flag(self, tmp_path):
        from openjarvis.security.permission_gateway import RiskLevel

        gateway = FakeGateway()
        gateway.add(RiskLevel.CRITICAL)
        instance = NicoMobileChat(nico_config(), gateway=gateway)
        assert instance.pending_approvals()[0]["confirmation_required"] is True
        instance.close()

    def test_approve_records_the_decision(self, tmp_path):
        from openjarvis.security.permission_gateway import RiskLevel

        gateway = FakeGateway()
        gateway.add(RiskLevel.HIGH)
        instance = NicoMobileChat(nico_config(), gateway=gateway)
        result = instance.decide_approval("approval-1", approve=True)
        assert result["status"] == "approved"
        assert gateway.decisions[-1]["approve"] is True
        instance.close()

    def test_critical_without_code_is_refused(self, tmp_path):
        from openjarvis.security.permission_gateway import RiskLevel

        gateway = FakeGateway()
        gateway.add(RiskLevel.CRITICAL)
        instance = NicoMobileChat(nico_config(), gateway=gateway)
        with pytest.raises(NicoMobileError, match="confirmation code"):
            instance.decide_approval("approval-1", approve=True)
        instance.close()

    def test_critical_with_code_is_allowed(self, tmp_path):
        from openjarvis.security.permission_gateway import RiskLevel

        gateway = FakeGateway()
        gateway.add(RiskLevel.CRITICAL)
        instance = NicoMobileChat(nico_config(), gateway=gateway)
        result = instance.decide_approval(
            "approval-1", approve=True, confirmation="SECRET-CODE"
        )
        assert result["status"] == "approved"
        instance.close()

    def test_deny_records_the_decision(self, tmp_path):
        from openjarvis.security.permission_gateway import RiskLevel

        gateway = FakeGateway()
        gateway.add(RiskLevel.MEDIUM)
        instance = NicoMobileChat(nico_config(), gateway=gateway)
        assert instance.decide_approval("approval-1", approve=False)["status"] == (
            "denied"
        )
        instance.close()

    def test_approvals_can_be_disabled(self, tmp_path):
        gateway = FakeGateway()
        instance = NicoMobileChat(
            nico_config(mobile_allow_approvals=False), gateway=gateway
        )
        with pytest.raises(NicoMobileError, match="disabled"):
            instance.decide_approval("approval-1", approve=True)
        instance.close()

    def test_unknown_approval_is_reported(self, tmp_path):
        instance = NicoMobileChat(nico_config(), gateway=FakeGateway())
        with pytest.raises(NicoMobileError, match="not found|Unknown|StopIteration"):
            instance.decide_approval("missing", approve=True)
        instance.close()


# ---------------------------------------------------------------------------
# WhatsApp bridge
# ---------------------------------------------------------------------------


class TestWhatsAppBridge:
    def bridge(self, chat, channel=None, **overrides):
        channel = channel or FakeChannel()
        service = whatsapp_service(channel, **overrides)
        return WhatsAppChatBridge(chat, service), channel

    def test_unknown_sender_is_ignored(self, chat):
        bridge, _ = self.bridge(chat)
        reply = bridge.handle_inbound("default", "15550000000", "hello")
        assert reply is None
        assert chat.calls == []

    def test_from_me_is_ignored(self, chat):
        bridge, _ = self.bridge(chat)
        assert bridge.handle_inbound("default", ALLOWED, "hi", from_me=True) is None

    def test_group_message_is_ignored(self, chat):
        bridge, _ = self.bridge(chat)
        assert (
            bridge.handle_inbound("default", ALLOWED, "hi", conversation_id="123@g.us")
            is None
        )

    def test_allowlisted_message_is_answered(self, chat):
        bridge, _ = self.bridge(chat)
        reply = bridge.handle_inbound("default", ALLOWED, "hello")
        assert reply == "echo: hello"

    def test_transport_jid_sender_is_normalized(self, chat):
        bridge, _ = self.bridge(chat)
        reply = bridge.handle_inbound("default", f"{ALLOWED}@s.whatsapp.net", "hello")
        assert reply == "echo: hello"

    def test_duplicate_message_id_is_answered_once(self, chat):
        bridge, _ = self.bridge(chat)
        first = bridge.handle_inbound("default", ALLOWED, "hi", message_id="m1")
        second = bridge.handle_inbound("default", ALLOWED, "hi", message_id="m1")
        assert first == "echo: hi"
        assert second is None
        assert len(chat.calls) == 1

    def test_help_lists_commands(self, chat):
        bridge, _ = self.bridge(chat)
        reply = bridge.handle_inbound("default", ALLOWED, "/help")
        assert "/approve" in reply
        assert "/reset" in reply

    def test_reset_clears_the_thread(self, chat):
        bridge, _ = self.bridge(chat)
        bridge.handle_inbound("default", ALLOWED, "hello")
        reply = bridge.handle_inbound("default", ALLOWED, "/reset")
        assert "cleared" in reply.lower()

    def test_status_reports_pending_approvals(self, chat):
        bridge, _ = self.bridge(chat)
        reply = bridge.handle_inbound("default", ALLOWED, "/status")
        assert "Pending approvals" in reply
        assert "assist" in reply

    def test_unknown_command_returns_help(self, chat):
        bridge, _ = self.bridge(chat)
        reply = bridge.handle_inbound("default", ALLOWED, "/banana")
        assert "Unknown command" in reply

    def test_approvals_list_is_empty_by_default(self, chat):
        bridge, _ = self.bridge(chat)
        reply = bridge.handle_inbound("default", ALLOWED, "/approvals")
        assert "No actions are waiting" in reply

    def test_approve_command_records_the_decision(self, tmp_path):
        from openjarvis.security.permission_gateway import RiskLevel

        gateway = FakeGateway()
        gateway.add(RiskLevel.MEDIUM)
        chat = NicoMobileChat(nico_config(), ask=lambda p, c: "ok", gateway=gateway)
        service = whatsapp_service(FakeChannel())
        bridge = WhatsAppChatBridge(chat, service)
        reply = bridge.handle_inbound("default", ALLOWED, "/approve approval-1")
        assert "Approved" in reply
        assert gateway.decisions[-1]["approve"] is True
        chat.close()

    def test_deny_command_records_the_decision(self, tmp_path):
        from openjarvis.security.permission_gateway import RiskLevel

        gateway = FakeGateway()
        gateway.add(RiskLevel.MEDIUM)
        chat = NicoMobileChat(nico_config(), ask=lambda p, c: "ok", gateway=gateway)
        bridge = WhatsAppChatBridge(chat, whatsapp_service(FakeChannel()))
        reply = bridge.handle_inbound("default", ALLOWED, "/deny approval-1")
        assert "Denied" in reply
        assert gateway.decisions[-1]["approve"] is False
        chat.close()

    def test_approve_without_id_shows_usage(self, chat):
        bridge, _ = self.bridge(chat)
        assert "Usage" in bridge.handle_inbound("default", ALLOWED, "/approve")

    def test_approvals_disabled_is_reported(self, tmp_path):
        chat = NicoMobileChat(
            nico_config(mobile_allow_approvals=False), ask=lambda p, c: "ok"
        )
        bridge = WhatsAppChatBridge(chat, whatsapp_service(FakeChannel()))
        reply = bridge.handle_inbound("default", ALLOWED, "/approvals")
        assert "disabled" in reply.lower()
        chat.close()

    def test_disabled_whatsapp_ignores_everything(self, chat):
        bridge, _ = self.bridge(chat, whatsapp_enabled=False)
        assert bridge.handle_inbound("default", ALLOWED, "hello") is None

    def test_empty_allowlist_ignores_everything(self, chat):
        bridge, _ = self.bridge(chat, whatsapp_allowlist="")
        assert bridge.handle_inbound("default", ALLOWED, "hello") is None

    def test_empty_text_is_ignored(self, chat):
        bridge, _ = self.bridge(chat)
        assert bridge.handle_inbound("default", ALLOWED, "   ") is None

    def test_channel_callback_sends_the_reply(self, chat):
        channel = FakeChannel()
        bridge, _ = self.bridge(chat, channel)
        from openjarvis.channels._stubs import ChannelMessage

        bridge._on_channel_message(
            ChannelMessage(
                channel="whatsapp_baileys",
                sender=f"{ALLOWED}@s.whatsapp.net",
                content="hello",
                message_id="m1",
                conversation_id=f"{ALLOWED}@s.whatsapp.net",
            )
        )
        assert channel.sent == [
            {"to": f"{ALLOWED}@s.whatsapp.net", "text": "echo: hello"}
        ]

    def test_channel_callback_ignores_strangers(self, chat):
        channel = FakeChannel()
        bridge, _ = self.bridge(chat, channel)
        from openjarvis.channels._stubs import ChannelMessage

        bridge._on_channel_message(
            ChannelMessage(
                channel="whatsapp_baileys",
                sender="15550000000@s.whatsapp.net",
                content="hello",
                conversation_id="15550000000@s.whatsapp.net",
            )
        )
        assert channel.sent == []

    def test_unexpected_error_does_not_escape(self, tmp_path):
        def boom(prompt, prior):
            raise ValueError("weird")

        chat = NicoMobileChat(nico_config(), ask=boom)
        bridge = WhatsAppChatBridge(chat, whatsapp_service(FakeChannel()))
        reply = bridge.handle_inbound("default", ALLOWED, "hello")
        assert reply is not None
        assert reply.startswith("NICO could not answer that")
        assert reply.count("NICO") == 1
        chat.close()


# ---------------------------------------------------------------------------
# Mobile web server
# ---------------------------------------------------------------------------


@pytest.fixture
def web(chat, pairing, code, tmp_path):
    from openjarvis.nico.remote import DeviceRegistry

    registry = DeviceRegistry(tmp_path / "devices.db")
    server = create_mobile_server(
        chat, pairing, host="127.0.0.1", port=0, devices=registry
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    status, _, enrolled, _ = request(
        server,
        "/v1/mobile/pair",
        method="POST",
        body={"code": code, "label": "test phone"},
    )
    assert status == 200, enrolled
    yield SimpleNamespace(
        server=server,
        code=code,
        chat=chat,
        registry=registry,
        token=enrolled["token"],
        device_id=enrolled["device_id"],
    )
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
    registry.close()


def request(
    server,
    path: str,
    *,
    method: str = "GET",
    body: Optional[Dict[str, Any]] = None,
    token: Optional[str] = None,
    headers: Optional[Dict[str, str]] = None,
):
    host, port = server.server_address[:2]
    connection = http.client.HTTPConnection(str(host), int(port), timeout=5)
    payload = None
    request_headers = dict(headers or {})
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    if token:
        request_headers["Authorization"] = f"Bearer {token}"
    try:
        connection.request(method, path, body=payload, headers=request_headers)
        response = connection.getresponse()
        raw = response.read()
        text = raw.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        return response.status, dict(response.getheaders()), parsed, text
    finally:
        connection.close()


class TestMobileWeb:
    def test_page_is_served_with_csp(self, web):
        status, headers, _, text = request(web.server, "/m/")
        assert status == 200
        assert "NICO" in text
        assert "script-src 'self'" in headers["Content-Security-Policy"]
        assert headers["X-Content-Type-Options"] == "nosniff"

    def test_root_also_serves_the_app(self, web):
        status, _, _, text = request(web.server, "/")
        assert status == 200
        assert "/m/app.js" in text

    def test_static_assets_are_served(self, web):
        for path, marker in [
            ("/m/app.js", "nico.device-token"),
            ("/m/app.css", "--bg"),
            ("/m/sw.js", "nico-shell"),
            ("/m/icon.svg", "<svg"),
            ("/m/manifest.webmanifest", "start_url"),
        ]:
            status, headers, _, text = request(web.server, path)
            assert status == 200, path
            assert marker in text, path
            assert headers["Cache-Control"].startswith("public")

    def test_dashboard_reports_the_calling_device(self, web):
        status, _, payload, _ = request(
            web.server, "/v1/mobile/dashboard", token=web.token
        )
        assert status == 200
        assert payload["device_id"] == web.device_id
        assert payload["device_label"] == "test phone"
        assert payload["device_expires_at"]

    def test_client_shows_the_expired_and_renewal_paths(self, web):
        _, _, _, js = request(web.server, "/m/app.js")
        assert "expired-device" in js
        assert "'/v1/mobile/renew'" in js
        assert "This device token expired" in js
        assert "setToken(data.token)" in js

    def test_client_does_not_clear_the_token_on_a_failed_renewal(self, web):
        _, _, _, js = request(web.server, "/m/app.js")
        renew = js[js.index("renewBtn').addEventListener") :]
        failure = renew[
            renew.index("if (error.message !== 'expired')") : renew.index(".finally(")
        ]
        # A refused or failed renewal surfaces the error and keeps the token;
        # only an authentication answer clears it.
        assert "forgetToken" not in failure
        assert "Could not renew this device token" in failure

    def test_app_script_escapes_the_newlines_it_joins(self, web):
        # A real newline inside a JS string literal stops the whole script from
        # parsing, which would leave the app unable to authenticate at all.
        _, _, _, text = request(web.server, "/m/app.js")
        assert "join('\n')" not in text
        assert "join('\\n')" in text
        _, headers, _, _ = request(web.server, "/m/sw.js")
        assert headers["Service-Worker-Allowed"] == "/"

    def test_healthz_is_open(self, web):
        status, _, payload, _ = request(web.server, "/healthz")
        assert status == 200
        assert payload["status"] == "ok"

    def test_status_requires_pairing(self, web):
        status, headers, payload, _ = request(web.server, "/v1/mobile/status")
        assert status == 401
        assert payload["code"] == "unpaired"
        assert "Bearer" in headers["WWW-Authenticate"]

    def test_status_rejects_an_unknown_token(self, web):
        status, _, payload, _ = request(
            web.server, "/v1/mobile/status", token="AAAA-AAAA-AAAA"
        )
        assert status == 401
        assert payload["code"] == "bad-device"

    def test_status_with_device_token(self, web):
        status, _, payload, _ = request(
            web.server, "/v1/mobile/status", token=web.token
        )
        assert status == 200
        assert payload["assistant"] == "NICO"
        assert payload["pairing"]["paired"] is True
        assert payload["device_id"] == web.device_id
        assert payload["device_label"] == "test phone"

    def test_pairing_code_is_not_a_credential(self, web):
        status, _, payload, _ = request(web.server, "/v1/mobile/status", token=web.code)
        assert status == 401
        assert payload["code"] == "bad-device"

    def test_chat_roundtrip(self, web):
        status, _, payload, _ = request(
            web.server,
            "/v1/mobile/chat",
            method="POST",
            token=web.token,
            body={"conversation_id": "web:main", "message": "hello"},
        )
        assert status == 200
        assert payload["reply"] == "echo: hello"

    def test_chat_history_is_persisted(self, web):
        request(
            web.server,
            "/v1/mobile/chat",
            method="POST",
            token=web.token,
            body={"message": "hello"},
        )
        status, _, payload, _ = request(
            web.server, "/v1/mobile/history?conversation_id=web:main", token=web.token
        )
        assert status == 200
        assert [row["role"] for row in payload["messages"]] == ["user", "assistant"]

    def test_chat_requires_auth(self, web):
        status, _, payload, _ = request(
            web.server,
            "/v1/mobile/chat",
            method="POST",
            body={"message": "hello"},
        )
        assert status == 401
        assert payload["code"] == "unpaired"

    def test_invalid_body_is_refused(self, web):
        status, _, payload, _ = request(
            web.server,
            "/v1/mobile/chat",
            method="POST",
            token=web.token,
            body={"message": ""},
        )
        assert status == 400
        assert "required" in payload["error"].lower()

    def test_reset_clears_the_thread(self, web):
        request(
            web.server,
            "/v1/mobile/chat",
            method="POST",
            token=web.token,
            body={"message": "hello"},
        )
        status, _, payload, _ = request(
            web.server,
            "/v1/mobile/reset",
            method="POST",
            token=web.token,
            body={"conversation_id": "web:main"},
        )
        assert status == 200
        assert payload["removed"] == 2

    def test_approvals_and_decisions(self, web):
        from openjarvis.security.permission_gateway import RiskLevel

        gateway = FakeGateway()
        gateway.add(RiskLevel.MEDIUM)
        web.chat._gateway = gateway
        status, _, payload, _ = request(
            web.server, "/v1/mobile/approvals", token=web.token
        )
        assert status == 200
        assert payload["approvals"][0]["id"] == "approval-1"

        status, _, payload, _ = request(
            web.server,
            "/v1/mobile/approvals/approval-1/approve",
            method="POST",
            token=web.token,
            body={},
        )
        assert status == 200
        assert payload["status"] == "approved"

        gateway.add(RiskLevel.MEDIUM)
        status, _, payload, _ = request(
            web.server,
            "/v1/mobile/approvals/approval-2/deny",
            method="POST",
            token=web.token,
            body={},
        )
        assert status == 200
        assert payload["status"] == "denied"

    def test_pair_endpoint_issues_a_device_token(self, web):
        status, _, payload, _ = request(
            web.server,
            "/v1/mobile/pair",
            method="POST",
            body={"code": web.code, "label": "second device"},
        )
        assert status == 200
        assert payload["token"].startswith("nico_")
        assert payload["token"] != web.code
        assert "code" not in payload
        assert payload["device_id"] != web.device_id
        assert payload["label"] == "second device"

    def test_pair_endpoint_rejects_wrong_code(self, web):
        status, _, payload, _ = request(
            web.server,
            "/v1/mobile/pair",
            method="POST",
            body={"code": "AAAA-AAAA-AAAA"},
        )
        assert status == 401
        assert payload["code"] == "bad-code"

    def test_cross_origin_post_is_refused(self, web):
        status, _, payload, _ = request(
            web.server,
            "/v1/mobile/chat",
            method="POST",
            token=web.token,
            body={"message": "hello"},
            headers={"Origin": "http://evil.example"},
        )
        assert status == 403
        assert payload["code"] == "origin"

    def test_same_origin_post_is_allowed(self, web):
        host, port = web.server.server_address[:2]
        status, _, _, _ = request(
            web.server,
            "/v1/mobile/chat",
            method="POST",
            token=web.token,
            body={"message": "hello"},
            headers={"Origin": f"http://{host}:{port}"},
        )
        assert status == 200

    def test_unknown_route(self, web):
        status, _, payload, _ = request(web.server, "/v1/mobile/nope", token=web.token)
        assert status == 404
        assert payload["code"] == "not-found"

    def test_conversations_route(self, web):
        request(
            web.server,
            "/v1/mobile/chat",
            method="POST",
            token=web.token,
            body={"message": "hello"},
        )
        status, _, payload, _ = request(
            web.server, "/v1/mobile/conversations", token=web.token
        )
        assert status == 200
        assert payload["conversations"][0]["id"] == "web:main"

    def test_loopback_detection(self):
        assert is_loopback_host("127.0.0.1") is True
        assert is_loopback_host("localhost") is True
        assert is_loopback_host("0.0.0.0") is False
        assert is_loopback_host("192.168.1.5") is False


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class TestMobileCli:
    def invoke(self, monkeypatch, config, args):
        from openjarvis.cli.mobile_cmd import mobile

        monkeypatch.setattr("openjarvis.core.config.load_config", lambda: config)
        return CliRunner().invoke(mobile, args)

    def test_pair_requires_mobile_enabled(self, monkeypatch):
        result = self.invoke(monkeypatch, nico_config(mobile_enabled=False), ["pair"])
        assert result.exit_code != 0
        assert "Mobile access is disabled" in result.output

    def test_pair_prints_a_code(self, monkeypatch, tmp_path):
        config = nico_config(mobile_pairing_file=str(tmp_path / "pairing.json"))
        result = self.invoke(monkeypatch, config, ["pair"])
        assert result.exit_code == 0, result.output
        assert "Paired" in result.output
        assert "nico mobile web" in result.output

    def test_pair_json(self, monkeypatch, tmp_path):
        config = nico_config(mobile_pairing_file=str(tmp_path / "pairing.json"))
        result = self.invoke(monkeypatch, config, ["pair", "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["status"] == "paired"
        assert payload["code"] == normalize_pair_code(payload["code"])

    def test_pair_twice_needs_rotate(self, monkeypatch, tmp_path):
        config = nico_config(mobile_pairing_file=str(tmp_path / "pairing.json"))
        self.invoke(monkeypatch, config, ["pair"])
        result = self.invoke(monkeypatch, config, ["pair"])
        assert result.exit_code != 0
        assert "--rotate" in result.output

    def test_status_on_unpaired_install(self, monkeypatch, tmp_path):
        config = nico_config(
            mobile_pairing_file=str(tmp_path / "pairing.json"),
            mobile_db_path=str(tmp_path / "mobile.db"),
        )
        result = self.invoke(monkeypatch, config, ["status", "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["enabled"] is True
        assert payload["pairing"]["paired"] is False

    def test_status_after_pairing(self, monkeypatch, tmp_path):
        config = nico_config(
            mobile_pairing_file=str(tmp_path / "pairing.json"),
            mobile_db_path=str(tmp_path / "mobile.db"),
        )
        self.invoke(monkeypatch, config, ["pair"])
        result = self.invoke(monkeypatch, config, ["status"])
        assert result.exit_code == 0, result.output
        assert "Pairing: paired" in result.output

    def test_web_requires_pairing(self, monkeypatch, tmp_path):
        config = nico_config(
            mobile_pairing_file=str(tmp_path / "pairing.json"),
            mobile_db_path=str(tmp_path / "mobile.db"),
        )
        result = self.invoke(monkeypatch, config, ["web", "--port", "1"])
        assert result.exit_code != 0
        assert "nico mobile pair" in result.output

    def test_web_refuses_public_bind(self, monkeypatch, tmp_path):
        config = nico_config(
            mobile_pairing_file=str(tmp_path / "pairing.json"),
            mobile_db_path=str(tmp_path / "mobile.db"),
        )
        self.invoke(monkeypatch, config, ["pair"])
        result = self.invoke(
            monkeypatch, config, ["web", "--host", "0.0.0.0", "--port", "1"]
        )
        assert result.exit_code != 0
        assert "--allow-network" in result.output

    def test_whatsapp_check_requires_allowlist(self, monkeypatch, tmp_path):
        config = nico_config(
            mobile_db_path=str(tmp_path / "mobile.db"),
            whatsapp_allowlist="",
        )
        result = self.invoke(monkeypatch, config, ["whatsapp", "--check"])
        assert result.exit_code != 0
        assert "allow-list is empty" in result.output

    def test_whatsapp_requires_enabled(self, monkeypatch, tmp_path):
        config = nico_config(
            mobile_db_path=str(tmp_path / "mobile.db"),
            whatsapp_enabled=False,
        )
        result = self.invoke(monkeypatch, config, ["whatsapp", "--check"])
        assert result.exit_code != 0
        assert "WhatsApp is disabled" in result.output

    def test_whatsapp_check_reports_accounts(self, monkeypatch, tmp_path):
        config = nico_config(mobile_db_path=str(tmp_path / "mobile.db"))
        result = self.invoke(monkeypatch, config, ["whatsapp", "--check"])
        assert result.exit_code == 0, result.output
        assert "Allow-listed contacts: 1" in result.output


# ---------------------------------------------------------------------------
# Device identity (P0-3)
# ---------------------------------------------------------------------------


def _audit_rows(path) -> List[tuple]:
    import sqlite3

    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            "SELECT event_type, actor_type, actor_id, device_id, surface,"
            " content_preview, action_taken FROM security_events ORDER BY id"
        ).fetchall()
    finally:
        connection.close()


class TestDeviceIdentity:
    def test_dashboard_identity_comes_from_the_token(self, web):
        status, _, payload, _ = request(
            web.server,
            "/v1/mobile/dashboard?device_id=deadbeef",
            token=web.token,
            headers={"X-Device-Id": "deadbeef", "X-Actor-Id": "owner"},
        )
        assert status == 200
        assert payload["device_id"] == web.device_id
        assert payload["device_id"] != "deadbeef"

    def test_two_devices_report_their_own_identity_concurrently(self, web):
        status, _, second, _ = request(
            web.server,
            "/v1/mobile/pair",
            method="POST",
            body={"code": web.code, "label": "second phone"},
        )
        assert status == 200, second
        pairs = [
            (web.token, web.device_id),
            (second["token"], second["device_id"]),
        ] * 8

        def dashboard(pair):
            token, expected = pair
            code, _, payload, _ = request(
                web.server, "/v1/mobile/dashboard", token=token
            )
            return code, payload.get("device_id"), expected

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(dashboard, pairs))
        assert all(code == 200 and seen == expected for code, seen, expected in results)

    def test_client_retries_a_rotated_token_instead_of_forgetting_it(self, web):
        _, _, _, js = request(web.server, "/m/app.js")
        api = js[js.index("function api(") : js.index("function showPairing")]
        assert "var presented = token();" in api
        assert "token() !== presented" in api
        assert "return api(path, options, true)" in api
        # The retry is decided before any token is cleared.
        assert api.index("token() !== presented") < api.index("forgetToken()")

    def test_unauthenticated_request_sets_no_actor(self, web):
        from openjarvis.security.actor import current_actor

        status, _, payload, _ = request(web.server, "/v1/mobile/status")
        assert status == 401
        assert payload["code"] == "unpaired"
        assert current_actor() is None

    def test_renewal_rotates_the_token_and_audits_the_device(self, web, tmp_path):
        from openjarvis.security.actor import current_actor

        audit_path = tmp_path / "audit.db"
        web.chat.config.security = SimpleNamespace(audit_log_path=str(audit_path))
        old = web.token
        status, _, payload, _ = request(
            web.server, "/v1/mobile/renew", method="POST", body={}, token=old
        )
        assert status == 200, payload
        assert payload["device_id"] == web.device_id
        assert payload["token"] != old
        assert payload["expires_at"]

        # The rotated credential is the live one; the old one is refused.
        assert (
            request(web.server, "/v1/mobile/status", token=payload["token"])[0] == 200
        )
        assert request(web.server, "/v1/mobile/status", token=old)[0] == 401

        rows = _audit_rows(audit_path)
        renewed = [row for row in rows if row[0] == "device_renewed"]
        assert renewed, rows
        _, actor_type, actor_id, device_id, surface, preview, action = renewed[-1]
        assert (actor_type, actor_id, device_id, surface) == (
            "mobile",
            web.device_id,
            web.device_id,
            "mobile-web",
        )
        assert action == "renewed"
        # No credential material anywhere in the record.
        recorded = " ".join(
            str(cell) for row in rows for cell in row if cell is not None
        )
        assert old not in recorded
        assert payload["token"] not in recorded
        assert current_actor() is None

    def test_enrollment_is_audited_without_the_pairing_code(self, web, tmp_path):
        audit_path = tmp_path / "audit.db"
        web.chat.config.security = SimpleNamespace(audit_log_path=str(audit_path))
        status, _, issued, _ = request(
            web.server,
            "/v1/mobile/pair",
            method="POST",
            body={"code": web.code, "label": "third phone"},
        )
        assert status == 200, issued
        rows = _audit_rows(audit_path)
        enrolled = [row for row in rows if row[0] == "device_enrolled"]
        assert enrolled
        assert enrolled[-1][1] == "mobile"
        assert enrolled[-1][3] == issued["device_id"]
        recorded = " ".join(
            str(cell) for row in rows for cell in row if cell is not None
        )
        assert issued["token"] not in recorded
        assert web.code not in recorded

    def test_whatsapp_identity_is_established_only_after_the_allowlist(self):
        from openjarvis.security.actor import current_actor

        seen: Dict[str, Any] = {}

        def ask(prompt, prior):
            seen["actor"] = current_actor()
            return "ok"

        chat = NicoMobileChat(nico_config(), ask=ask)
        bridge = WhatsAppChatBridge(chat, whatsapp_service(FakeChannel()))
        try:
            # Not allow-listed: refused before any identity exists.
            assert bridge.handle_inbound("default", "15550000000", "hello") is None
            assert seen == {}

            assert bridge.handle_inbound("default", ALLOWED, "hello") == "ok"
            actor = seen["actor"]
            assert actor.actor_type == "whatsapp"
            assert actor.subject == f"whatsapp:{ALLOWED}"
            assert actor.device_id == ""
            assert current_actor() is None
        finally:
            chat.close()

    def test_whatsapp_decision_is_attributed_to_the_contact(self, tmp_path):
        from openjarvis.security.actor import current_actor
        from openjarvis.security.permission_gateway import RiskLevel

        gateway = FakeGateway()
        gateway.add(RiskLevel.MEDIUM)
        chat = NicoMobileChat(nico_config(), ask=lambda p, c: "ok", gateway=gateway)
        bridge = WhatsAppChatBridge(chat, whatsapp_service(FakeChannel()))

        seen: Dict[str, Any] = {}
        original = gateway.approve

        def spy(*args, **kwargs):
            seen["actor"] = current_actor()
            seen["decided_by"] = kwargs.get("decided_by")
            return original(*args, **kwargs)

        gateway.approve = spy  # type: ignore[method-assign]
        try:
            assert "Approved" in bridge.handle_inbound(
                "default", ALLOWED, "/approve approval-1"
            )
            assert seen["actor"].actor_type == "whatsapp"
            assert seen["decided_by"] == "whatsapp"
        finally:
            chat.close()
