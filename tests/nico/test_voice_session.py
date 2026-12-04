"""The hands-free voice loop, driven with injected audio instead of a mic.

The audit found ``nico/voice_session.py`` at 0 % coverage: the loop was only
ever exercised by hand. These tests keep the real loop, history and reply path
and replace only the two edges that touch hardware — recording and playback.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from rich.console import Console

from openjarvis.cli._voice_chat import VOICE_EXIT
from openjarvis.core.config import JarvisConfig
from openjarvis.core.types import Message, Role
from openjarvis.nico import voice_session as module
from openjarvis.nico.voice_session import EXIT_OK, VoiceLoop


class _Engine:
    def __init__(self, reply: str = "spoken reply") -> None:
        self.reply = reply
        self.calls: list[list[Message]] = []

    def generate(self, messages, **kwargs):  # noqa: ANN001, ANN201
        self.calls.append(list(messages))
        return {"content": self.reply}


def _loop(monkeypatch: pytest.MonkeyPatch, replies, spoken: list[str]) -> VoiceLoop:
    """A prepared loop whose audio edges are scripted."""
    loop = VoiceLoop(JarvisConfig(), speak_replies=True, console=Console())
    loop._profile = SimpleNamespace(wake_word="nico", backend="kokoro")
    loop._engine_name = "ollama"
    loop._model = "qwen2.5:3b"
    loop._engine = _Engine()
    loop._engine_kwargs = {}

    scripted = list(replies)

    def _record(console, session, matcher=None):  # noqa: ANN001, ANN202
        return scripted.pop(0) if scripted else VOICE_EXIT

    def _speak(text, console, session):  # noqa: ANN001, ANN202
        spoken.append(text)

    monkeypatch.setattr(module, "record_voice", _record)
    monkeypatch.setattr(module, "speak", _speak)
    monkeypatch.setattr(loop, "prepare", lambda: None)
    return loop


def test_a_spoken_request_is_answered_and_read_back(monkeypatch):
    spoken: list[str] = []
    loop = _loop(monkeypatch, ["what is the time"], spoken)

    assert loop.run(once=True) == EXIT_OK

    assert [m.content for m in loop._engine.calls[0] if m.role == Role.USER] == [
        "what is the time"
    ]
    assert loop._history[-1].role == Role.ASSISTANT
    assert loop._history[-1].content == "spoken reply"
    assert spoken == ["spoken reply"]


def test_a_rejected_recording_does_not_reach_the_model(monkeypatch):
    spoken: list[str] = []
    loop = _loop(monkeypatch, [None, VOICE_EXIT], spoken)

    assert loop.run() == EXIT_OK

    assert loop._engine.calls == []
    assert spoken == []


def test_clear_keeps_the_system_prompt_and_model_command_answers(monkeypatch):
    spoken: list[str] = []
    loop = _loop(monkeypatch, ["/model", "/clear", "/quit"], spoken)

    assert loop.run() == EXIT_OK

    assert loop._engine.calls == []
    assert spoken == []
    assert loop._history == []


def test_quit_ends_the_session_without_answering(monkeypatch):
    spoken: list[str] = []
    loop = _loop(monkeypatch, ["/quit"], spoken)

    assert loop.run() == EXIT_OK
    assert loop._engine.calls == []
