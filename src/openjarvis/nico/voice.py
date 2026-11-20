"""NICO voice policy — wake word, push-to-talk and local-only speech output.

The speech engines live in :mod:`openjarvis.speech`; this module is the policy
layer NICO adds on top of them:

* which backend and voice NICO speaks with (``[nico] voice`` / ``voice_backend``),
* whether a transcribed utterance was addressed to NICO (the wake word),
* how push-to-talk is triggered from the terminal,
* the rule that a local-first NICO never hands speech text to a cloud TTS
  provider, and
* that speaking is an auditable action, asked of the permission gateway.

Everything here is deterministic: wake-word detection is a normalized phrase
match with a small, explicit table of spelling variants, so a transcript cannot
talk NICO into ignoring its own gate.
"""

from __future__ import annotations

import importlib.util
import itertools
import logging
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional

from openjarvis.nico.identity import is_nico_identity

logger = logging.getLogger("openjarvis.nico.voice")

DEFAULT_WAKE_WORD = "nico"
DEFAULT_PUSH_TO_TALK_HOTKEY = "ctrl+alt+n"

#: Text-to-speech backends that run on the user's own machine.
LOCAL_TTS_BACKENDS = frozenset({"kokoro"})
#: Text-to-speech backends that send the spoken text to a remote service.
CLOUD_TTS_BACKENDS = frozenset({"openai_tts", "cartesia", "elevenlabs"})

#: Spellings a local speech-to-text model realistically returns for a wake
#: word. Kept explicit: fuzzy matching that invents its own vocabulary would
#: let a transcript trigger the assistant by accident.
_MISHEARINGS = {
    "nico": ("niko", "neko", "nicoh", "nicko", "nikko", "nicco"),
    "jarvis": ("jervis", "jarvas", "jarves"),
}

#: Conversational openers people put in front of a wake word.
_GREETINGS = ("hey", "hi", "hello", "ok", "okay", "yo")


class NicoVoiceError(RuntimeError):
    """Raised when NICO's voice settings cannot be honored as configured."""


def normalize_phrase(text: str) -> str:
    """Lowercase, strip accents and collapse punctuation into single spaces."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    unaccented = "".join(char for char in decomposed if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", " ", unaccented.lower()).strip()


def _spellings(wake_word: str, variants: Iterable[str] = ()) -> tuple[str, ...]:
    """Return the normalized spellings accepted for *wake_word*."""
    base = normalize_phrase(wake_word)
    found = [base]
    for variant in _MISHEARINGS.get(base, ()) if not variants else ():
        found.append(variant)
    for variant in variants:
        found.append(normalize_phrase(variant))
    # Preserve order, drop empties and duplicates.
    return tuple(dict.fromkeys(word for word in found if word))


@dataclass(frozen=True, slots=True)
class WakeWordMatch:
    """Result of looking for the wake word in a transcript."""

    matched: bool
    command: str
    phrase: str = ""


class WakeWordMatcher:
    """Decide whether a transcript addresses NICO, and extract the request."""

    def __init__(
        self,
        wake_word: str = DEFAULT_WAKE_WORD,
        *,
        variants: Iterable[str] = (),
    ) -> None:
        self._wake_word = normalize_phrase(wake_word)
        if not self._wake_word:
            raise NicoVoiceError(
                "nico.wake_word is empty, so NICO could never be addressed by "
                'voice. Set a wake word, e.g. wake_word = "nico".'
            )
        spellings = _spellings(self._wake_word, variants)
        # Allow the separator inside a multi-word wake word to be a space,
        # comma, hyphen or underscore: "hey, nico" must match "hey nico".
        phrases = [
            re.escape(spelling).replace(r"\ ", r"[\s,_-]*") for spelling in spellings
        ]
        greeting = r"(?:(?:" + "|".join(_GREETINGS) + r")\b[\s,]*)?"
        self._pattern = re.compile(
            rf"(?<![a-z0-9]){greeting}(?:{'|'.join(phrases)})(?![a-z0-9])",
            re.IGNORECASE,
        )

    @property
    def wake_word(self) -> str:
        return self._wake_word

    def matches(self, text: str) -> bool:
        """Return whether *text* contains the wake word."""
        return bool(self._pattern.search(text or ""))

    def match(self, text: str) -> WakeWordMatch:
        """Return the match plus the request with the wake phrase removed."""
        text = text or ""
        found = self._pattern.search(text)
        if found is None:
            return WakeWordMatch(False, text.strip(), "")
        remainder = f"{text[: found.start()]} {text[found.end() :]}"
        command = re.sub(r"\s+", " ", remainder)
        # Drop the punctuation left where the wake phrase was, but keep any
        # punctuation that belongs to the request itself ("...is it?" stays).
        command = command.lstrip(" ,.!?;:-\u2014\t\n").rstrip()
        return WakeWordMatch(True, command, found.group(0).strip())


def wake_word_matcher(config: Any) -> WakeWordMatcher:
    """Build the matcher for *config* using ``[nico] wake_word``."""
    nico = getattr(config, "nico", None)
    word = getattr(nico, "wake_word", "") or DEFAULT_WAKE_WORD
    return WakeWordMatcher(word)


# ---------------------------------------------------------------------------
# Push-to-talk
# ---------------------------------------------------------------------------

_MODIFIERS = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "alt",
    "option": "alt",
    "opt": "alt",
    "shift": "shift",
    "win": "win",
    "meta": "win",
    "cmd": "win",
    "command": "win",
    "super": "win",
}
_MODIFIER_ORDER = ("ctrl", "alt", "shift", "win")


@dataclass(frozen=True, slots=True)
class Hotkey:
    """A single-key chord such as ``ctrl+alt+n``."""

    modifiers: frozenset[str]
    key: str

    def label(self) -> str:
        ordered = [name for name in _MODIFIER_ORDER if name in self.modifiers]
        return "+".join([*ordered, self.key])

    def keypress(self) -> str:
        """Return the character a terminal delivers for this chord.

        ``Ctrl`` plus a letter arrives as the matching C0 control character
        (``Ctrl-N`` is ``\\x0e``) on every terminal this CLI runs in. Alt and
        Win cannot be distinguished in a plain terminal read, so they are
        documentation for the chord the user pressed rather than separators.
        """
        if "ctrl" in self.modifiers and self.key.isalpha():
            return chr(ord(self.key) - 96)
        return self.key


def parse_hotkey(spec: str) -> Hotkey:
    """Parse ``ctrl+alt+n`` into a :class:`Hotkey`, rejecting invalid chords."""
    raw = (spec or "").strip()
    if not raw:
        raise NicoVoiceError(
            'nico.push_to_talk_hotkey is empty. Set a chord such as "ctrl+alt+n".'
        )
    parts = [part for part in re.split(r"\s*\+\s*", raw) if part]
    if len(parts) < 2 or len(parts) > 4:
        raise NicoVoiceError(
            f"nico.push_to_talk_hotkey={spec!r} must be one or more modifiers "
            "plus a single key, e.g. 'ctrl+alt+n'."
        )
    key = parts[-1].strip().lower()
    if len(key) != 1 or not (key.isalnum()):
        raise NicoVoiceError(
            f"nico.push_to_talk_hotkey={spec!r}: the final part must be a "
            "single letter or digit."
        )
    modifiers = set()
    for part in parts[:-1]:
        modifier = _MODIFIERS.get(part.strip().lower())
        if modifier is None:
            raise NicoVoiceError(
                f"nico.push_to_talk_hotkey={spec!r}: unknown modifier "
                f"{part.strip()!r}; use ctrl, alt, shift or win."
            )
        modifiers.add(modifier)
    if "ctrl" not in modifiers:
        raise NicoVoiceError(
            f"nico.push_to_talk_hotkey={spec!r} must include 'ctrl': without "
            "it the chord is ordinary typing and would trigger recording."
        )
    return Hotkey(frozenset(modifiers), key)


def _windows_key_source() -> Optional[Callable[[float], Optional[str]]]:
    try:
        import msvcrt
    except ImportError:  # pragma: no cover - Windows only
        return None

    def read(timeout: float) -> Optional[str]:
        deadline = time.monotonic() + max(timeout, 0.0)
        while time.monotonic() < deadline:
            if msvcrt.kbhit():
                char = msvcrt.getwch()
                if char in ("\x00", "\xe0"):
                    # Arrow/function keys arrive as a two-character sequence.
                    msvcrt.getwch()
                    continue
                return char
            time.sleep(0.01)
        return None

    return read


def _posix_key_source() -> Optional[Callable[[float], Optional[str]]]:
    import select
    import termios
    import tty

    def read(timeout: float) -> Optional[str]:
        try:
            fd = sys.stdin.fileno()
        except (AttributeError, ValueError):
            return None
        if not os.isatty(fd):
            return None
        try:
            previous = termios.tcgetattr(fd)
        except Exception:
            return None
        try:
            tty.setcbreak(fd)
            ready, _, _ = select.select([sys.stdin], [], [], max(timeout, 0.0))
            if not ready:
                return None
            return sys.stdin.read(1)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, previous)

    return read


def default_key_source() -> Optional[Callable[[float], Optional[str]]]:
    """Return a non-blocking single-key reader for this terminal, if any."""
    if not getattr(sys.stdin, "isatty", lambda: False)():
        return None
    if os.name == "nt":
        return _windows_key_source()
    return _posix_key_source()


class PushToTalkListener:
    """Wait for the configured hotkey on the terminal's standard input.

    This is intentionally a terminal reader, not a global keyboard hook: it
    needs no extra dependency and no accessibility/screen-recording
    permission, and it only listens while NICO is explicitly waiting for the
    user to start talking.
    """

    def __init__(
        self,
        hotkey: str | Hotkey = DEFAULT_PUSH_TO_TALK_HOTKEY,
        *,
        key_source: Callable[[float], Optional[str]] | None = None,
    ) -> None:
        self.hotkey = hotkey if isinstance(hotkey, Hotkey) else parse_hotkey(hotkey)
        self._source = key_source
        self._expected = self.hotkey.keypress()

    @property
    def available(self) -> bool:
        return self._source is not None or default_key_source() is not None

    def wait(self, timeout: Optional[float] = None) -> bool:
        """Block until the chord is pressed. Returns False on timeout."""
        source = self._source or default_key_source()
        if source is None:
            return False
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if deadline is None:
                slice_seconds = 0.05
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                slice_seconds = min(0.05, remaining)
            char = source(slice_seconds)
            if not char:
                continue
            if char == "\x03":  # Ctrl-C read in raw mode
                raise KeyboardInterrupt
            if char == self._expected:
                return True


WM_HOTKEY = 0x0312
ERROR_HOTKEY_ALREADY_REGISTERED = 1409
#: ``MOD_*`` flags from WinUser.h.
_MODIFIER_FLAGS = {"alt": 0x0001, "ctrl": 0x0002, "shift": 0x0004, "win": 0x0008}
_HOTKEY_IDS = itertools.count(0xB000)
_UNSET = object()


class _WindowsHotkeyApi:
    """Minimal ctypes surface: register a chord, drain this thread's queue."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._wintypes = wintypes
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)

    def register(self, hotkey_id: int, modifiers: int, vk: int) -> bool:
        return bool(self._user32.RegisterHotKey(None, hotkey_id, modifiers, vk))

    def unregister(self, hotkey_id: int) -> None:
        self._user32.UnregisterHotKey(None, hotkey_id)

    def last_error(self) -> int:
        return int(self._ctypes.get_last_error())

    def poll(self, hotkey_id: int, timeout: float) -> bool:
        """Return True if this thread received WM_HOTKEY for *hotkey_id*."""
        message = self._wintypes.MSG()
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            while self._user32.PeekMessageW(
                self._ctypes.byref(message),
                None,
                0,
                0,
                1,  # PM_REMOVE
            ):
                if message.message == WM_HOTKEY and int(message.wParam) == hotkey_id:
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)


def _windows_hotkey_api() -> Optional[_WindowsHotkeyApi]:
    if os.name != "nt":
        return None
    try:
        return _WindowsHotkeyApi()
    except Exception:  # pragma: no cover - ctypes exists on Windows
        logger.debug("Windows hotkey API unavailable", exc_info=True)
        return None


class GlobalHotkeyWaiter:
    """System-wide push-to-talk: Windows owns the chord, not the terminal.

    :class:`PushToTalkListener` only sees keys typed at NICO's own terminal.
    This registers the chord with ``RegisterHotKey`` instead, so it works while
    any other window has focus — with the trade-off that the registration must
    actually succeed. Another program already owning the chord is reported as a
    configuration error rather than silently falling back to the terminal.

    ``register``/``wait``/``close`` must run on the same thread: ``WM_HOTKEY``
    is posted to the message queue of the thread that registered it.
    """

    def __init__(
        self,
        hotkey: str | Hotkey = DEFAULT_PUSH_TO_TALK_HOTKEY,
        *,
        api: Any = _UNSET,
        hotkey_id: Optional[int] = None,
    ) -> None:
        self.hotkey = hotkey if isinstance(hotkey, Hotkey) else parse_hotkey(hotkey)
        # ``api=None`` means "no backend on this platform"; omitting it asks for
        # the real Windows one.
        self._api = _windows_hotkey_api() if api is _UNSET else api
        self._id = int(hotkey_id) if hotkey_id else next(_HOTKEY_IDS)
        self._registered = False
        self.error = ""

    @property
    def available(self) -> bool:
        return self._api is not None

    @property
    def hotkey_id(self) -> int:
        """The id Windows uses for this registration (also in ``WM_HOTKEY``)."""
        return self._id

    def _failure_text(self, code: int) -> str:
        label = self.hotkey.label()
        if code == ERROR_HOTKEY_ALREADY_REGISTERED:
            return (
                f"{label} is already registered by another program, so NICO "
                "cannot use it globally; close that program or set "
                "nico.push_to_talk_hotkey to a different chord."
            )
        return f"Windows refused the global hotkey {label} (error {code})."

    def register(self) -> bool:
        """Register the chord, raising :class:`NicoVoiceError` if it cannot."""
        if self._api is None:
            raise NicoVoiceError(
                "Global push-to-talk hotkeys are Windows-only; drop "
                "--global-hotkey to read the chord from this terminal instead."
            )
        if self._registered:
            return True
        modifiers = 0
        for name in self.hotkey.modifiers:
            modifiers |= _MODIFIER_FLAGS[name]
        virtual_key = ord(self.hotkey.key.upper())
        if not self._api.register(self._id, modifiers, virtual_key):
            code = (
                int(self._api.last_error()) if hasattr(self._api, "last_error") else 0
            )
            self.error = self._failure_text(code)
            raise NicoVoiceError(self.error)
        self._registered = True
        return True

    def wait(self, timeout: Optional[float] = None) -> bool:
        """Block until the chord is pressed. Returns False on timeout."""
        if not self._registered:
            self.register()
        if timeout is None:
            while not self._api.poll(self._id, 0.25):
                pass
            return True
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if self._api.poll(self._id, min(0.25, remaining)):
                return True

    def close(self) -> None:
        """Release the chord; safe to call more than once."""
        if self._registered and self._api is not None:
            self._api.unregister(self._id)
        self._registered = False

    def __enter__(self) -> "GlobalHotkeyWaiter":
        self.register()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Audio devices and speech status
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AudioDevice:
    index: int
    name: str
    inputs: int
    outputs: int
    sample_rate: float
    host_api: str = ""
    is_default_input: bool = False
    is_default_output: bool = False

    def label(self, kind: str) -> str:
        marker = ""
        if kind == "input" and self.is_default_input:
            marker = " (default)"
        if kind == "output" and self.is_default_output:
            marker = " (default)"
        return (
            f"[{self.index}] {self.name}{marker} — "
            f"{self.inputs} in / {self.outputs} out @ {self.sample_rate:.0f} Hz"
        )


def audio_devices() -> Dict[str, Any]:
    """Enumerate PortAudio's real input and output devices.

    Raises :class:`NicoVoiceError` when the audio stack is missing or PortAudio
    cannot enumerate devices, so a caller never reports a device list it did
    not actually read.
    """
    try:
        import sounddevice as sd
    except Exception as exc:  # pragma: no cover - depends on install
        raise NicoVoiceError(
            "The audio stack is not installed, so NICO cannot use a "
            "microphone or speaker. Install it with: uv sync --extra speech"
        ) from exc

    try:
        entries = list(sd.query_devices())
        defaults = sd.default.device
    except Exception as exc:
        raise NicoVoiceError(
            f"PortAudio could not enumerate audio devices: {exc}"
        ) from exc

    if isinstance(defaults, (list, tuple)) and len(defaults) == 2:
        default_in, default_out = defaults
    else:  # pragma: no cover - older sounddevice returns one value
        default_in = default_out = defaults

    inputs: List[AudioDevice] = []
    outputs: List[AudioDevice] = []
    for index, entry in enumerate(entries):
        device = AudioDevice(
            index=index,
            name=str(entry.get("name", "")),
            inputs=int(entry.get("max_input_channels", 0) or 0),
            outputs=int(entry.get("max_output_channels", 0) or 0),
            sample_rate=float(entry.get("default_samplerate", 0) or 0),
            host_api=str(entry.get("hostapi", "")),
            is_default_input=index == default_in,
            is_default_output=index == default_out,
        )
        if device.inputs:
            inputs.append(device)
        if device.outputs:
            outputs.append(device)
    return {
        "input": inputs,
        "output": outputs,
        "default_input": default_in,
        "default_output": default_out,
    }


@dataclass(frozen=True, slots=True)
class SpeechStatus:
    """What NICO can actually do with audio on this machine."""

    ok: bool
    detail: str
    inputs: int = 0
    outputs: int = 0
    missing: tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "detail": self.detail,
            "inputs": self.inputs,
            "outputs": self.outputs,
            "missing": list(self.missing),
        }


def _installed(module: str) -> bool:
    """Return whether *module* can be imported, without importing it.

    ``find_spec`` alone is not enough: a module already in ``sys.modules``
    (loaded by an earlier import) reports its spec through that entry.
    """
    if module in sys.modules:
        return sys.modules[module] is not None
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):  # pragma: no cover - import edge cases
        return False


def speech_status(config: Any) -> SpeechStatus:
    """Report installed speech components and the real audio device counts."""
    missing = tuple(
        name
        for name, module in (
            ("faster-whisper", "faster_whisper"),
            ("sounddevice", "sounddevice"),
            ("soundfile", "soundfile"),
        )
        if not _installed(module)
    )
    try:
        profile = resolve_voice_profile(config)
        backend = profile.backend
    except NicoVoiceError as exc:
        return SpeechStatus(False, str(exc), missing=missing)

    tts_module = {
        "kokoro": "kokoro",
        "openai_tts": "openai",
        "cartesia": "cartesia",
        "elevenlabs": "elevenlabs",
    }.get(backend, backend)
    tts_ready = _installed(tts_module)

    inputs = outputs = 0
    device_note = "audio devices not enumerated"
    if "sounddevice" not in missing:
        try:
            devices = audio_devices()
        except NicoVoiceError as exc:
            device_note = str(exc)
        else:
            inputs = len(devices["input"])
            outputs = len(devices["output"])
            device_note = f"{inputs} input / {outputs} output device(s)"

    problems: List[str] = []
    if missing:
        problems.append("missing " + ", ".join(missing))
    if not tts_ready:
        problems.append(f"TTS backend {backend!r} is not installed")
    if not inputs:
        problems.append("no microphone detected")
    if not outputs:
        problems.append("no speaker detected")

    if problems:
        return SpeechStatus(
            False,
            f"{device_note}; " + "; ".join(problems),
            inputs=inputs,
            outputs=outputs,
            missing=missing,
        )
    return SpeechStatus(
        True,
        f"faster-whisper + {backend} ({profile.voice_id or 'backend default'}), "
        f"{device_note}",
        inputs=inputs,
        outputs=outputs,
    )


# ---------------------------------------------------------------------------
# Voice profile
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VoiceProfile:
    """The voice NICO should use, independent of the raw speech config."""

    backend: str
    voice_id: str
    speed: float
    wake_word: str
    push_to_talk_hotkey: str
    wake_word_required: bool
    local_only: bool
    active: bool


def nico_profile_active(config: Any) -> bool:
    """Return whether the NICO profile governs this process's voice."""
    nico = getattr(config, "nico", None)
    return bool(getattr(nico, "enabled", False)) or is_nico_identity()


def resolve_voice_profile(config: Any) -> VoiceProfile:
    """Resolve the effective voice settings and enforce local-first output.

    When the NICO profile is active ``[nico] voice`` wins over
    ``speech.voice_id``; otherwise OpenJarvis behaves exactly as before.
    """
    nico = getattr(config, "nico", None)
    speech = getattr(config, "speech", None)
    active = nico_profile_active(config)

    backend = (
        (getattr(nico, "voice_backend", "") if active else "")
        or getattr(speech, "tts_backend", "")
        or "kokoro"
    )
    voice_id = (
        (getattr(nico, "voice", "") if active else "")
        or getattr(speech, "voice_id", "")
        or ""
    )
    speed = getattr(nico, "voice_speed", None) if active else None
    if speed is None:
        speed = getattr(speech, "voice_speed", 1.0)
    local_only = active and bool(getattr(nico, "local_only", True))

    if local_only and backend in CLOUD_TTS_BACKENDS:
        raise NicoVoiceError(
            f"nico.local_only is true but the text-to-speech backend is "
            f"{backend!r}, which sends the reply text to a cloud service. Set "
            "nico.voice_backend = 'kokoro' for local speech, or set "
            "nico.local_only = false to authorise cloud speech."
        )

    return VoiceProfile(
        backend=backend,
        voice_id=voice_id,
        speed=float(speed),
        wake_word=normalize_phrase(getattr(nico, "wake_word", "") or DEFAULT_WAKE_WORD)
        or DEFAULT_WAKE_WORD,
        push_to_talk_hotkey=getattr(nico, "push_to_talk_hotkey", "")
        or DEFAULT_PUSH_TO_TALK_HOTKEY,
        wake_word_required=bool(getattr(nico, "wake_word_required", True)),
        local_only=local_only,
        active=active,
    )


def allowed_tts_backends(config: Any) -> tuple[str, ...]:
    """Return the TTS backends this configuration may use.

    A local-first NICO drops cloud backends from the fallback chain instead of
    quietly uploading reply text when the local engine is unhealthy.
    """
    order = ("kokoro", "openai_tts", "cartesia", "elevenlabs")
    try:
        local_only = resolve_voice_profile(config).local_only
    except NicoVoiceError:
        # An unusable configuration is not permission to use the cloud.
        local_only = True
    if local_only:
        return tuple(key for key in order if key in LOCAL_TTS_BACKENDS)
    return order


def voice_activation(
    config: Any,
    *,
    require_wake_word: Optional[bool] = None,
) -> tuple[Optional[WakeWordMatcher], Optional[str]]:
    """Return ``(matcher, notice)`` for a voice session.

    ``matcher`` is ``None`` when the wake word is not required, which keeps
    ``jarvis chat --voice`` behaving exactly as before.
    """
    try:
        profile = resolve_voice_profile(config)
    except NicoVoiceError as exc:
        return None, f"Voice: {exc}"

    required = require_wake_word
    if required is None:
        required = profile.active and profile.wake_word_required
    if not required or not profile.active:
        return None, None

    matcher = WakeWordMatcher(profile.wake_word)
    notice = f'Wake word active: start a spoken request with "{matcher.wake_word}".'
    return matcher, notice


def authorize_voice_output(
    text: str,
    *,
    backend: str = "",
    gateway: Any = None,
) -> Any:
    """Ask the permission gateway whether NICO may speak *text*.

    Returns the gateway's decision, or ``None`` when no gateway is installed
    (plain OpenJarvis without the NICO profile). Callers must treat a denied
    decision as final and a raised error as a refusal: voice output is an
    action like any other.
    """
    if gateway is None:
        from openjarvis.security.permission_gateway import get_default_gateway

        gateway = get_default_gateway()
    if gateway is None:
        return None
    return gateway.authorize_tool_call(
        "text_to_speech",
        {"text": text, "backend": backend, "channel": "voice"},
        agent_id="nico.voice",
    )


__all__ = [
    "AudioDevice",
    "CLOUD_TTS_BACKENDS",
    "DEFAULT_PUSH_TO_TALK_HOTKEY",
    "DEFAULT_WAKE_WORD",
    "Hotkey",
    "LOCAL_TTS_BACKENDS",
    "NicoVoiceError",
    "PushToTalkListener",
    "SpeechStatus",
    "VoiceProfile",
    "WakeWordMatch",
    "WakeWordMatcher",
    "allowed_tts_backends",
    "audio_devices",
    "authorize_voice_output",
    "default_key_source",
    "nico_profile_active",
    "normalize_phrase",
    "parse_hotkey",
    "resolve_voice_profile",
    "speech_status",
    "voice_activation",
    "wake_word_matcher",
]
