"""Voice tests for NICO — wake word, push-to-talk, local-only speech output.

The audio hardware is not touched here: device enumeration is exercised with a
fake ``sounddevice`` module, and the speech backends are stubs. Live microphone
and speaker verification is recorded separately in the phase evidence.
"""

from __future__ import annotations

import io
import sys
import types

import pytest
from rich.console import Console

from openjarvis.core.config import JarvisConfig
from openjarvis.nico.voice import (
    NicoVoiceError,
    PushToTalkListener,
    WakeWordMatcher,
    allowed_tts_backends,
    audio_devices,
    authorize_voice_output,
    normalize_phrase,
    parse_hotkey,
    resolve_voice_profile,
    speech_status,
    voice_activation,
)


class _Console:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def print(self, message, **kwargs) -> None:
        self.messages.append(str(message))


def _nico_config() -> JarvisConfig:
    config = JarvisConfig()
    config.nico.enabled = True
    config.nico.voice = "af_heart"
    config.nico.voice_backend = "kokoro"
    config.nico.wake_word = "nico"
    return config


# ---------------------------------------------------------------------------
# Wake word
# ---------------------------------------------------------------------------


def test_normalize_phrase_strips_accents_and_punctuation():
    assert normalize_phrase("  Héy,  NICO!! ") == "hey nico"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("nico turn on the lights", "turn on the lights"),
        ("Hey, NICO. What time is it?", "What time is it?"),
        ("ok nico shut down the music", "shut down the music"),
        ("niko, open the notes", "open the notes"),
    ],
)
def test_wake_word_extracts_the_request(text, expected):
    matcher = WakeWordMatcher("nico")
    heard = matcher.match(text)
    assert heard.matched is True
    assert heard.command == expected


def test_wake_word_alone_is_a_match_with_no_request():
    heard = WakeWordMatcher("nico").match("Hey NICO!")
    assert heard.matched is True
    assert heard.command == ""


@pytest.mark.parametrize(
    "text",
    ["turn on the lights", "nicotine is not a wake word", "the nicos are here"],
)
def test_unrelated_speech_is_not_addressed_to_nico(text):
    matcher = WakeWordMatcher("nico")
    assert matcher.matches(text) is False
    assert matcher.match(text).matched is False


def test_multi_word_wake_word_and_custom_variants():
    matcher = WakeWordMatcher("hey nico", variants=["hay niko"])
    assert matcher.matches("hay niko, play something") is True
    assert matcher.match("hay niko, play something").command == "play something"


def test_empty_wake_word_is_rejected():
    with pytest.raises(NicoVoiceError):
        WakeWordMatcher("   ")


# ---------------------------------------------------------------------------
# Push to talk
# ---------------------------------------------------------------------------


def test_hotkey_parses_modifiers_and_produces_control_character():
    hotkey = parse_hotkey("Ctrl+Alt+N")
    assert hotkey.label() == "ctrl+alt+n"
    assert hotkey.keypress() == "\x0e"


@pytest.mark.parametrize("spec", ["", "n", "ctrl+alt", "ctrl+alt+f13", "hyper+n"])
def test_invalid_hotkeys_are_rejected(spec):
    with pytest.raises(NicoVoiceError):
        parse_hotkey(spec)


def test_hotkey_without_ctrl_is_rejected():
    with pytest.raises(NicoVoiceError, match="ctrl"):
        parse_hotkey("alt+n")


def test_push_to_talk_waits_for_the_configured_chord():
    keys = iter(["a", "n", "\x0e"])
    listener = PushToTalkListener(
        "ctrl+alt+n", key_source=lambda timeout: next(keys, None)
    )
    assert listener.available is True
    assert listener.wait(timeout=1.0) is True


def test_push_to_talk_returns_false_on_timeout():
    listener = PushToTalkListener("ctrl+alt+n", key_source=lambda timeout: None)
    assert listener.wait(timeout=0.01) is False


def test_push_to_talk_reports_unavailable_without_a_terminal():
    listener = PushToTalkListener("ctrl+alt+n", key_source=None)
    # A test process has no interactive stdin, so no default reader exists.
    assert listener.available is False
    assert listener.wait(timeout=0.01) is False


# ---------------------------------------------------------------------------
# Voice profile and local-only output
# ---------------------------------------------------------------------------


def test_nico_voice_settings_win_when_the_profile_is_active():
    config = _nico_config()
    config.speech.voice_id = "bm_george"
    config.speech.tts_backend = "kokoro"
    config.nico.voice_speed = 0.95
    profile = resolve_voice_profile(config)
    assert profile.active is True
    assert (profile.backend, profile.voice_id, profile.speed) == (
        "kokoro",
        "af_heart",
        0.95,
    )


def test_plain_openjarvis_keeps_its_speech_settings():
    config = JarvisConfig()
    config.speech.voice_id = "bm_george"
    profile = resolve_voice_profile(config)
    assert profile.active is False
    assert profile.voice_id == "bm_george"


def test_local_first_refuses_a_cloud_voice():
    config = _nico_config()
    config.nico.voice_backend = "elevenlabs"
    config.nico.local_only = True
    with pytest.raises(NicoVoiceError, match="cloud"):
        resolve_voice_profile(config)


def test_cloud_voice_is_allowed_when_the_user_opts_out_of_local_only():
    config = _nico_config()
    config.nico.voice_backend = "elevenlabs"
    config.nico.local_only = False
    assert resolve_voice_profile(config).backend == "elevenlabs"


def test_local_only_restricts_the_tts_fallback_chain():
    config = _nico_config()
    assert allowed_tts_backends(config) == ("kokoro",)


def test_plain_openjarvis_keeps_the_full_tts_fallback_chain():
    assert "openai_tts" in allowed_tts_backends(JarvisConfig())


def test_voice_activation_requires_the_wake_word_only_for_nico():
    config = _nico_config()
    matcher, notice = voice_activation(config)
    assert matcher is not None
    assert matcher.wake_word == "nico"
    assert "Wak" in (notice or "") or "wak" in (notice or "")

    matcher, notice = voice_activation(config, require_wake_word=False)
    assert matcher is None and notice is None

    matcher, notice = voice_activation(JarvisConfig())
    assert matcher is None and notice is None


def test_voice_activation_reports_a_cloud_voice_instead_of_using_it():
    config = _nico_config()
    config.nico.voice_backend = "cartesia"
    config.nico.local_only = True
    matcher, notice = voice_activation(config)
    assert matcher is None
    assert "cloud" in (notice or "")


# ---------------------------------------------------------------------------
# Spoken actions go through the permission gateway
# ---------------------------------------------------------------------------


class _Denied:
    allowed = False


class _AllowingGateway:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def authorize_tool_call(self, tool, params, *, agent_id=""):
        self.calls.append((tool, params, agent_id))
        return type("Decision", (), {"allowed": True})()


def _install_tts(monkeypatch, synthesized):
    import openjarvis.speech  # noqa: F401
    from openjarvis.core.registry import TTSRegistry
    from openjarvis.speech.tts import TTSResult

    class Backend:
        backend_id = "kokoro"

        def health(self):
            return True

        def synthesize(self, text, **kwargs):
            synthesized.append(text)
            return TTSResult(audio=b"wav", sample_rate=24000, format="wav")

    monkeypatch.setattr(TTSRegistry, "contains", lambda key: key == "kokoro")
    monkeypatch.setattr(TTSRegistry, "get", lambda key: Backend)


def test_authorize_voice_output_targets_the_text_to_speech_tool():
    gateway = _AllowingGateway()
    decision = authorize_voice_output("hello", backend="kokoro", gateway=gateway)
    assert decision.allowed is True
    assert gateway.calls[0][0] == "text_to_speech"
    assert gateway.calls[0][1]["channel"] == "voice"
    assert gateway.calls[0][2] == "nico.voice"


def test_speak_does_not_synthesize_when_the_gateway_denies(monkeypatch):
    import openjarvis.security.permission_gateway as gateway_module
    from openjarvis.cli._voice_chat import VoiceSession, speak

    synthesized: list[str] = []
    _install_tts(monkeypatch, synthesized)
    played: list[bytes] = []
    monkeypatch.setattr(
        "openjarvis.speech.voice_io.play_wav",
        lambda audio, **kwargs: played.append(audio),
    )

    class _DenyingGateway:
        def authorize_tool_call(self, *args, **kwargs):
            return _Denied()

    monkeypatch.setattr(
        gateway_module, "get_default_gateway", lambda: _DenyingGateway()
    )

    output = io.StringIO()
    console = Console(file=output, width=100)
    speak("This must not be spoken", console, VoiceSession(JarvisConfig()))

    assert synthesized == []
    assert played == []
    assert "blocked" in output.getvalue()


def test_speak_fails_closed_when_the_gateway_raises(monkeypatch):
    import openjarvis.security.permission_gateway as gateway_module
    from openjarvis.cli._voice_chat import VoiceSession, speak

    synthesized: list[str] = []
    _install_tts(monkeypatch, synthesized)

    class _BrokenGateway:
        def authorize_tool_call(self, *args, **kwargs):
            raise RuntimeError("approval store unavailable")

    monkeypatch.setattr(gateway_module, "get_default_gateway", lambda: _BrokenGateway())

    output = io.StringIO()
    speak(
        "Do not speak this",
        Console(file=output, width=100),
        VoiceSession(JarvisConfig()),
    )

    assert synthesized == []
    assert "blocked" in output.getvalue()


# ---------------------------------------------------------------------------
# Microphone/speaker reporting
# ---------------------------------------------------------------------------


def _fake_sounddevice(monkeypatch, devices, default=(0, 1)):
    module = types.ModuleType("sounddevice")
    module.query_devices = lambda: devices
    module.default = types.SimpleNamespace(device=list(default))
    monkeypatch.setitem(sys.modules, "sounddevice", module)
    return module


def test_audio_devices_separates_inputs_and_outputs(monkeypatch):
    _fake_sounddevice(
        monkeypatch,
        [
            {
                "name": "Mic",
                "max_input_channels": 2,
                "max_output_channels": 0,
                "default_samplerate": 48000,
                "hostapi": 0,
            },
            {
                "name": "Speakers",
                "max_input_channels": 0,
                "max_output_channels": 2,
                "default_samplerate": 44100,
                "hostapi": 0,
            },
        ],
    )
    listing = audio_devices()
    assert [device.name for device in listing["input"]] == ["Mic"]
    assert [device.name for device in listing["output"]] == ["Speakers"]
    assert listing["input"][0].is_default_input is True
    assert listing["output"][0].is_default_output is True
    assert "(default)" in listing["input"][0].label("input")


def test_audio_devices_raises_a_clear_error_without_sounddevice(monkeypatch):
    monkeypatch.setitem(sys.modules, "sounddevice", None)
    with pytest.raises(NicoVoiceError, match="audio stack"):
        audio_devices()


def test_speech_status_counts_real_devices(monkeypatch):
    _fake_sounddevice(
        monkeypatch,
        [
            {
                "name": "Mic",
                "max_input_channels": 1,
                "max_output_channels": 0,
                "default_samplerate": 16000,
                "hostapi": 0,
            },
            {
                "name": "Speakers",
                "max_input_channels": 0,
                "max_output_channels": 2,
                "default_samplerate": 24000,
                "hostapi": 0,
            },
        ],
    )
    status = speech_status(_nico_config())
    assert status.inputs == 1
    assert status.outputs == 1
    assert "kokoro" in status.detail or "TTS backend" in status.detail


def test_health_reports_the_speech_device_counts(monkeypatch):
    from openjarvis.nico.health import run_health_checks
    from openjarvis.security.permission_gateway import reset_default_gateway

    _fake_sounddevice(
        monkeypatch,
        [
            {
                "name": "Mic",
                "max_input_channels": 1,
                "max_output_channels": 0,
                "default_samplerate": 16000,
                "hostapi": 0,
            },
            {
                "name": "Speakers",
                "max_input_channels": 0,
                "max_output_channels": 2,
                "default_samplerate": 24000,
                "hostapi": 0,
            },
        ],
    )
    reset_default_gateway()
    config = _nico_config()
    try:
        report = run_health_checks(config, probe_network=False)
    finally:
        reset_default_gateway()
    speech = next(check for check in report.checks if check.name == "speech")
    assert speech.status in ("ok", "warn", "skipped")
    assert "input" in speech.detail or "device" in speech.detail


# ---------------------------------------------------------------------------
# Recorded speech is gated by the wake word
# ---------------------------------------------------------------------------


class _StubBackend:
    def __init__(self, text: str) -> None:
        self._text = text

    def transcribe(self, audio, *, format="wav", language=None):
        from openjarvis.speech._stubs import TranscriptionResult

        return TranscriptionResult(text=self._text)


class _StubSession:
    def __init__(self, text: str) -> None:
        self.backend = _StubBackend(text)

    def get_stt_backend(self):
        return self.backend

    def get_stt_language(self):
        return None


def _record(monkeypatch, text, matcher):
    import openjarvis.speech.voice_io as voice_io
    from openjarvis.cli._voice_chat import record_voice

    monkeypatch.setattr(voice_io, "record_until_silence", lambda **kwargs: b"wav")
    console = _Console()
    return record_voice(console, _StubSession(text), matcher=matcher), console


def test_recorded_speech_without_the_wake_word_is_ignored(monkeypatch):
    result, console = _record(
        monkeypatch, "turn on the lights", WakeWordMatcher("nico")
    )
    assert result is None
    assert any("Ignored" in message for message in console.messages)


def test_recorded_speech_with_the_wake_word_is_acted_on(monkeypatch):
    result, _ = _record(
        monkeypatch, "NICO, turn on the lights", WakeWordMatcher("nico")
    )
    assert result == "turn on the lights"


def test_wake_word_alone_asks_for_the_request(monkeypatch):
    result, console = _record(monkeypatch, "hey nico", WakeWordMatcher("nico"))
    assert result is None
    assert any("did not catch" in message for message in console.messages)


def test_recorded_speech_is_untouched_without_a_matcher(monkeypatch):
    result, _ = _record(monkeypatch, "turn on the lights", None)
    assert result == "turn on the lights"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_voice_devices_lists_microphones_and_speakers(monkeypatch):
    from click.testing import CliRunner

    from openjarvis.cli import cli
    from openjarvis.nico.voice import AudioDevice

    devices = {
        "input": [
            AudioDevice(
                index=1,
                name="Mic",
                inputs=2,
                outputs=0,
                sample_rate=48000,
                is_default_input=True,
            )
        ],
        "output": [
            AudioDevice(
                index=3,
                name="Speakers",
                inputs=0,
                outputs=2,
                sample_rate=44100,
                is_default_output=True,
            )
        ],
        "default_input": 1,
        "default_output": 3,
    }
    import openjarvis.nico.voice as voice_module

    monkeypatch.setattr(voice_module, "audio_devices", lambda: devices)
    result = CliRunner().invoke(cli, ["--quiet", "voice", "--devices"])
    assert result.exit_code == 0, result.output
    assert "Microphones (1)" in result.output
    assert "Speakers (1)" in result.output
    assert "(default)" in result.output


def test_voice_devices_reports_a_missing_audio_stack(monkeypatch):
    from click.testing import CliRunner

    import openjarvis.nico.voice as voice_module
    from openjarvis.cli import cli

    def _raise():
        raise NicoVoiceError("The audio stack is not installed")

    monkeypatch.setattr(voice_module, "audio_devices", _raise)
    result = CliRunner().invoke(cli, ["--quiet", "voice", "--devices"])
    assert result.exit_code != 0
    assert "audio stack" in result.output
