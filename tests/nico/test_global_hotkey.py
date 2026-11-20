"""Tests for the system-wide push-to-talk hotkey.

The unit tests inject a fake Windows API, so they run on every platform. The
live class registers a real chord with this Windows session and posts a real
``WM_HOTKEY`` to the thread queue, which is the only way to prove the message
path rather than just the arithmetic.
"""

from __future__ import annotations

import os

import pytest
from click.testing import CliRunner

from openjarvis.nico.voice import (
    ERROR_HOTKEY_ALREADY_REGISTERED,
    GlobalHotkeyWaiter,
    NicoVoiceError,
)


class FakeHotkeyApi:
    """Records calls and replays a fixed number of presses."""

    def __init__(
        self, *, register_ok: bool = True, error: int = 0, presses: int = 1
    ) -> None:
        self.register_ok = register_ok
        self._error = error
        self.presses = presses
        self.registered: list[tuple[int, int, int]] = []
        self.unregistered: list[int] = []

    def register(self, hotkey_id: int, modifiers: int, vk: int) -> bool:
        if not self.register_ok:
            return False
        self.registered.append((hotkey_id, modifiers, vk))
        return True

    def unregister(self, hotkey_id: int) -> None:
        self.unregistered.append(hotkey_id)

    def last_error(self) -> int:
        return self._error

    def poll(self, hotkey_id: int, timeout: float) -> bool:
        if self.presses > 0:
            self.presses -= 1
            return True
        return False


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def test_registers_the_chord_with_the_windows_flags():
    api = FakeHotkeyApi()
    waiter = GlobalHotkeyWaiter("ctrl+alt+n", api=api)

    assert waiter.register() is True

    # MOD_ALT | MOD_CONTROL and the virtual-key code for N.
    assert api.registered == [(waiter.hotkey_id, 0x0001 | 0x0002, ord("N"))]


def test_register_is_idempotent():
    api = FakeHotkeyApi()
    waiter = GlobalHotkeyWaiter("ctrl+alt+n", api=api)

    waiter.register()
    waiter.register()

    assert len(api.registered) == 1


def test_a_taken_chord_is_reported_instead_of_downgraded():
    api = FakeHotkeyApi(register_ok=False, error=ERROR_HOTKEY_ALREADY_REGISTERED)
    waiter = GlobalHotkeyWaiter("ctrl+alt+n", api=api)

    with pytest.raises(NicoVoiceError) as excinfo:
        waiter.register()

    message = str(excinfo.value)
    assert "ctrl+alt+n" in message
    assert "already registered by another program" in message
    assert "nico.push_to_talk_hotkey" in message
    # Waiting retries the registration, so it reports the same failure rather
    # than quietly reading the terminal instead.
    with pytest.raises(NicoVoiceError, match="already registered"):
        waiter.wait(timeout=0.01)


def test_other_registration_failures_keep_the_error_code():
    api = FakeHotkeyApi(register_ok=False, error=87)
    waiter = GlobalHotkeyWaiter("ctrl+shift+k", api=api)

    with pytest.raises(NicoVoiceError, match="error 87"):
        waiter.register()


def test_without_a_windows_api_the_waiter_is_unavailable():
    waiter = GlobalHotkeyWaiter("ctrl+alt+n", api=None)

    assert waiter.available is False
    with pytest.raises(NicoVoiceError, match="Windows-only"):
        waiter.register()


# ---------------------------------------------------------------------------
# Waiting and releasing
# ---------------------------------------------------------------------------


def test_wait_returns_true_when_the_chord_is_pressed():
    api = FakeHotkeyApi(presses=1)
    waiter = GlobalHotkeyWaiter("ctrl+alt+n", api=api)

    assert waiter.wait(timeout=1.0) is True


def test_wait_times_out_without_a_press():
    api = FakeHotkeyApi(presses=0)
    waiter = GlobalHotkeyWaiter("ctrl+alt+n", api=api)

    assert waiter.wait(timeout=0.05) is False


def test_close_releases_the_chord_once():
    api = FakeHotkeyApi()
    waiter = GlobalHotkeyWaiter("ctrl+alt+n", api=api)
    waiter.register()

    waiter.close()
    waiter.close()

    assert api.unregistered == [waiter.hotkey_id]


def test_the_context_manager_releases_the_chord():
    api = FakeHotkeyApi()

    with GlobalHotkeyWaiter("ctrl+alt+n", api=api):
        pass

    assert len(api.registered) == 1
    assert api.unregistered == [api.registered[0][0]]


# ---------------------------------------------------------------------------
# CLI surface
# ---------------------------------------------------------------------------


def test_cli_requires_push_to_talk_for_the_global_hotkey():
    import openjarvis.nico.cli as module

    result = CliRunner().invoke(module.voice, ["--global-hotkey"])

    assert result.exit_code == 1
    assert "--push-to-talk" in result.output


def test_cli_advertises_the_global_hotkey_flag():
    import openjarvis.nico.cli as module

    result = CliRunner().invoke(module.voice, ["--help"])

    assert result.exit_code == 0
    assert "--global-hotkey" in result.output


# ---------------------------------------------------------------------------
# Live: a real registration on this Windows session
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.name != "nt", reason="RegisterHotKey is Windows-only")
class TestLiveGlobalHotkey:
    def test_registration_and_a_real_wm_hotkey_round_trip(self):
        import ctypes

        from openjarvis.nico.voice import WM_HOTKEY

        waiter = GlobalHotkeyWaiter("ctrl+alt+n")
        assert waiter.available is True
        waiter.register()
        try:
            thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
            posted = ctypes.windll.user32.PostThreadMessageW(
                thread_id, WM_HOTKEY, waiter.hotkey_id, 0
            )
            assert posted, "could not post WM_HOTKEY to this thread"
            assert waiter.wait(timeout=2.0) is True
        finally:
            waiter.close()

        # Releasing must actually free the chord for the next registration.
        again = GlobalHotkeyWaiter("ctrl+alt+n")
        again.register()
        again.close()
