"""``nico voice`` — a hands-free voice loop with wake word or push-to-talk.

The loop is deliberately thin: speech-to-text, the permission gateway and the
inference engine are the existing OpenJarvis components. What NICO adds is the
activation rule (wake word or explicit hotkey), the local-only voice profile and
the fact that every request is a normal engine turn with the NICO persona.
"""

from __future__ import annotations

import logging
from typing import Any, List, Optional

from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape

from openjarvis.cli._voice_chat import VOICE_EXIT, VoiceSession, record_voice, speak
from openjarvis.core.types import Message, Role

logger = logging.getLogger("openjarvis.nico.voice")

EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_NO_AUDIO = 2

_HELP = (
    "[bold]Commands:[/bold]\n"
    "  /quit, /exit  — end the voice session\n"
    "  /clear        — forget the conversation\n"
    "  /model        — show the model in use\n"
    "  /help         — this message"
)


class VoiceLoop:
    """Drive record → think → speak until the user stops it."""

    def __init__(
        self,
        config: Any,
        *,
        push_to_talk: bool = False,
        global_hotkey: bool = False,
        speak_replies: bool = True,
        console: Optional[Console] = None,
    ) -> None:
        self.config = config
        self.push_to_talk = push_to_talk
        self.global_hotkey = global_hotkey
        self.speak_replies = speak_replies
        self.console = console or Console(stderr=True)
        self._session = VoiceSession(config)
        self._history: List[Message] = []
        self._engine: Any = None
        self._engine_name = ""
        self._model = ""
        self._engine_kwargs: dict[str, Any] = {}
        self._matcher: Any = None
        self._listener: Any = None
        self._profile: Any = None

    # -- setup ------------------------------------------------------------
    def prepare(self) -> Optional[int]:
        """Resolve voice, engine and activation. Returns an exit code on failure."""
        from openjarvis.nico.voice import (
            GlobalHotkeyWaiter,
            NicoVoiceError,
            PushToTalkListener,
            WakeWordMatcher,
            resolve_voice_profile,
        )

        try:
            self._profile = resolve_voice_profile(self.config)
        except NicoVoiceError as exc:
            self.console.print(f"[red]{escape(str(exc))}[/red]")
            return EXIT_CONFIG

        if self._session.get_stt_backend() is None:
            self.console.print(
                "[red]No speech-to-text backend is available. Install the "
                "local one with: uv sync --extra speech[/red]"
            )
            return EXIT_NO_AUDIO

        if self.push_to_talk:
            try:
                if self.global_hotkey:
                    # The chord must be registered with Windows, which can fail
                    # if another program owns it; that is reported, never
                    # downgraded silently to the terminal listener.
                    waiter = GlobalHotkeyWaiter(self._profile.push_to_talk_hotkey)
                    if not waiter.available:
                        self.console.print(
                            "[red]Global push-to-talk hotkeys need Windows; drop "
                            "--global-hotkey to read the chord from this "
                            "terminal.[/red]"
                        )
                        return EXIT_CONFIG
                    waiter.register()
                    self._listener = waiter
                else:
                    self._listener = PushToTalkListener(
                        self._profile.push_to_talk_hotkey
                    )
            except NicoVoiceError as exc:
                self.console.print(f"[red]{escape(str(exc))}[/red]")
                return EXIT_CONFIG
            if not self.global_hotkey and not self._listener.available:
                self.console.print(
                    "[red]Push-to-talk needs an interactive terminal on stdin; "
                    "run it directly in a terminal, use --global-hotkey for a "
                    "system-wide chord, or use the wake word instead.[/red]"
                )
                return EXIT_CONFIG
        elif self._profile.wake_word_required:
            self._matcher = WakeWordMatcher(self._profile.wake_word)

        self._engine, self._engine_name, self._model = self._resolve_engine()
        if self._engine is None:
            return EXIT_CONFIG

        agent = getattr(self.config, "agent", None)
        system_prompt = getattr(agent, "system_prompt", "")
        if not system_prompt:
            system_prompt = getattr(
                getattr(self.config, "agent", None), "default_system_prompt", ""
            )
        if system_prompt:
            self._history.append(Message(role=Role.SYSTEM, content=system_prompt))
        return None

    def _resolve_engine(self) -> tuple[Any, str, str]:
        from openjarvis.engine import get_engine
        from openjarvis.intelligence import register_builtin_models
        from openjarvis.nico.profile import describe_identity

        register_builtin_models()
        resolved = get_engine(self.config, None)
        if resolved is None:
            self.console.print(
                "[red]No inference engine is available, so NICO cannot answer. "
                "Start Ollama and check `nico health`.[/red]"
            )
            return None, "", ""

        engine_name, engine = resolved
        model = describe_identity(self.config).get("model", "") or ""
        try:
            from openjarvis.security import setup_security

            engine = setup_security(self.config, engine, None).engine
        except Exception as exc:
            logger.debug("Security setup unavailable for voice: %s", exc)
        return engine, engine_name, model

    # -- loop -------------------------------------------------------------
    def run(self, *, once: bool = False) -> int:
        failure = self.prepare()
        if failure is not None:
            return failure

        assert self._profile is not None
        activation = (
            f"press [magenta]{escape(self._listener.hotkey.label())}[/magenta] to talk"
            if self.push_to_talk
            else f'say "[magenta]{escape(self._profile.wake_word)}[/magenta]" '
            "then your request"
        )
        self.console.print(
            f"[green bold]{escape(getattr(self._profile, 'backend', 'voice'))} "
            "voice ready[/green bold]\n"
            f"  Engine: [cyan]{escape(self._engine_name)}[/cyan]  "
            f"Model: [cyan]{escape(self._model or 'default')}[/cyan]\n"
            f"  Activation: {activation}; Ctrl+C stops the session."
        )

        try:
            while True:
                command = self._listen()
                if command is VOICE_EXIT:
                    self.console.print("\n[dim]Voice session ended.[/dim]")
                    return EXIT_OK
                if not command:
                    continue

                lowered = command.lower()
                if lowered in ("/quit", "/exit", "/q"):
                    self.console.print("[dim]Voice session ended.[/dim]")
                    return EXIT_OK
                if lowered == "/clear":
                    self._history = [
                        message
                        for message in self._history
                        if message.role == Role.SYSTEM
                    ]
                    self.console.print("[dim]Conversation cleared.[/dim]")
                    continue
                if lowered == "/model":
                    self.console.print(
                        f"Engine: [cyan]{escape(self._engine_name)}[/cyan]  "
                        f"Model: [cyan]{escape(self._model or 'default')}[/cyan]"
                    )
                    continue
                if lowered == "/help":
                    self.console.print(_HELP)
                    continue

                if not self._answer(command):
                    return EXIT_CONFIG
                if once:
                    return EXIT_OK
        except KeyboardInterrupt:
            self.console.print("\n[dim]Voice session ended.[/dim]")
            return EXIT_OK
        finally:
            close = getattr(self._listener, "close", None)
            if callable(close):
                close()

    def _listen(self) -> Any:
        if self._listener is not None:
            self.console.print(
                f"[dim]Waiting for {escape(self._listener.hotkey.label())}…[/dim]"
            )
            if not self._listener.wait():
                return None
        return record_voice(self.console, self._session, matcher=self._matcher)

    def _answer(self, command: str) -> bool:
        self._history.append(Message(role=Role.USER, content=command))
        kwargs: dict[str, Any] = dict(self._engine_kwargs)
        if self._model:
            kwargs["model"] = self._model
        try:
            from openjarvis.nico.admission import conversation_scope

            # Voice is P0: while NICO is answering out loud, background work is
            # deferred and cooperative tasks yield at their next checkpoint.
            with conversation_scope(self.config, voice=True):
                result = self._engine.generate(self._history, **kwargs)
            content = (
                result.get("content", "") if isinstance(result, dict) else str(result)
            )
        except Exception as exc:
            self.console.print(f"[red]Generation failed: {escape(str(exc))}[/red]")
            self._history.pop()
            return True

        self._history.append(Message(role=Role.ASSISTANT, content=content))
        self.console.print()
        self.console.print(Markdown(content))
        self.console.print()
        if self.speak_replies:
            speak(content, self.console, self._session)
        return True


def run_voice_session(
    config: Any,
    *,
    push_to_talk: bool = False,
    global_hotkey: bool = False,
    once: bool = False,
    speak_replies: bool = True,
    console: Optional[Console] = None,
) -> int:
    """Run one hands-free NICO session and return a process exit code."""
    loop = VoiceLoop(
        config,
        push_to_talk=push_to_talk,
        global_hotkey=global_hotkey,
        speak_replies=speak_replies,
        console=console,
    )
    return loop.run(once=once)


__all__ = [
    "EXIT_CONFIG",
    "EXIT_NO_AUDIO",
    "EXIT_OK",
    "VoiceLoop",
    "run_voice_session",
]
