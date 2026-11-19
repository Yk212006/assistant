"""Tests for WhatsApp voice notes and durable duplicate protection."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from openjarvis.core.config import JarvisConfig
from openjarvis.nico import whatsapp as wa
from openjarvis.nico.mobile import WhatsAppChatBridge


def _nico(**overrides):
    values = {
        "whatsapp_enabled": True,
        "whatsapp_allowlist": "15551234567",
        "whatsapp_allow_groups": False,
        "whatsapp_accounts": [
            SimpleNamespace(
                id="default",
                auth_dir="auth",
                display_name="NICO",
                role="assistant",
                enabled=True,
            )
        ],
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _baileys():
    return SimpleNamespace(
        auth_dir="auth", assistant_name="NICO", assistant_has_own_number=True
    )


def test_audio_without_text_is_accepted_when_a_file_is_present():
    service = wa.NicoWhatsApp(nico=_nico(), baileys=_baileys())
    message = service.filter_inbound(
        "default",
        "15551234567",
        "",
        media_kind="audio",
        media_path="C:/tmp/note.ogg",
        message_id="m1",
    )
    assert message is not None
    assert message.media_kind == "audio"
    assert message.text == ""


def test_audio_without_a_file_is_rejected():
    service = wa.NicoWhatsApp(nico=_nico(), baileys=_baileys())
    assert (
        service.filter_inbound("default", "15551234567", "", media_kind="audio") is None
    )


def test_unsupported_media_kind_is_rejected():
    service = wa.NicoWhatsApp(nico=_nico(), baileys=_baileys())
    assert (
        service.filter_inbound("default", "15551234567", "hello", media_kind="video")
        is None
    )


def test_transcribe_voice_note_uses_the_configured_backend(tmp_path, monkeypatch):
    note = tmp_path / "note.ogg"
    note.write_bytes(b"OggS-fake")
    seen = {}

    class Backend:
        def transcribe(self, data, *, format="wav", language=None):
            seen["bytes"] = data
            seen["format"] = format
            return SimpleNamespace(
                text="  set a timer  ", language="en", duration_seconds=2.5
            )

    monkeypatch.setattr(
        "openjarvis.speech._discovery.get_speech_backend", lambda config: Backend()
    )
    result = wa.transcribe_voice_note(note, config=JarvisConfig())
    assert result["text"] == "set a timer"
    assert result["language"] == "en"
    assert seen["format"] == "ogg"


def test_transcription_refuses_a_cloud_backend_while_local_only():
    from openjarvis.core.config import JarvisConfig

    config = JarvisConfig()
    config.nico.local_only = True
    config.speech.backend = "deepgram"
    with pytest.raises(wa.NicoWhatsAppError, match="local-only"):
        wa.transcribe_voice_note(b"OggS", config=config)


class _Chat:
    def __init__(self) -> None:
        self.turns = []
        self.config = JarvisConfig()
        self.config.nico.enabled = True

    def respond(self, conversation, text, source=""):
        self.turns.append((conversation, text, source))
        return SimpleNamespace(reply=f"echo: {text}")


def test_bridge_transcribes_a_voice_note(monkeypatch, tmp_path):
    note = tmp_path / "note.ogg"
    note.write_bytes(b"OggS-fake")
    monkeypatch.setattr(
        wa,
        "transcribe_voice_note",
        lambda path: {"text": "open notepad", "language": "en"},
    )
    chat = _Chat()
    bridge = WhatsAppChatBridge(
        chat,
        wa.NicoWhatsApp(nico=_nico(), baileys=_baileys()),
        dedupe_path=str(tmp_path / "seen.json"),
    )
    reply = bridge.handle_inbound(
        "default",
        "15551234567",
        "",
        media_kind="voice",
        media_path=str(note),
        message_id="voice-1",
    )
    assert reply == "echo: open notepad"
    assert chat.turns[0][1] == "open notepad"


def test_duplicate_message_is_ignored_even_after_a_restart(tmp_path):
    chat = _Chat()
    seen = str(tmp_path / "seen.json")
    first = WhatsAppChatBridge(
        chat,
        wa.NicoWhatsApp(nico=_nico(), baileys=_baileys()),
        dedupe_path=seen,
    )
    assert (
        first.handle_inbound("default", "15551234567", "hello", message_id="dup-1")
        == "echo: hello"
    )
    assert (
        first.handle_inbound("default", "15551234567", "hello", message_id="dup-1")
        is None
    )

    second = WhatsAppChatBridge(
        chat,
        wa.NicoWhatsApp(nico=_nico(), baileys=_baileys()),
        dedupe_path=seen,
    )
    assert (
        second.handle_inbound("default", "15551234567", "hello", message_id="dup-1")
        is None
    )
    assert len(chat.turns) == 1
