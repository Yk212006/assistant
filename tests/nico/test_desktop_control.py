"""Tests for NICO's desktop control layer (input, processes, files)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from openjarvis.core.config import JarvisConfig
from openjarvis.nico.desktop_control import (
    APP_ALIASES,
    DesktopController,
    NicoDesktopControlError,
    parse_hotkey,
)

WINDOWS = sys.platform == "win32"


def _config(root: Path, **nico: object) -> JarvisConfig:
    config = JarvisConfig()
    config.nico.enabled = True
    config.security.allowed_dirs = [str(root)]
    for key, value in nico.items():
        setattr(config.nico, key, value)
    return config


# -- hotkeys ---------------------------------------------------------------


def test_parse_hotkey_orders_modifiers_before_the_key():
    assert parse_hotkey("ctrl+alt+n") == [0x11, 0x12, ord("N")]
    assert parse_hotkey("Ctrl + S") == [0x11, ord("S")]
    assert parse_hotkey("f5") == [0x74]


def test_parse_hotkey_refuses_unknown_keys_and_shell_text():
    with pytest.raises(NicoDesktopControlError, match="Unknown key"):
        parse_hotkey("ctrl+banana")
    with pytest.raises(NicoDesktopControlError, match="hotkey"):
        parse_hotkey("ctrl+n; rm -rf /")


def test_known_application_aliases_include_the_common_apps():
    for name in ("notepad", "calculator", "explorer", "chrome", "vscode"):
        assert name in APP_ALIASES


def test_launch_refuses_an_unknown_bare_name():
    config = _config(Path.cwd())
    with pytest.raises(NicoDesktopControlError, match="Unknown application"):
        DesktopController(config).launch("definitely-not-an-app-xyz")


def test_launch_refuses_shell_metacharacters():
    config = _config(Path.cwd())
    with pytest.raises(NicoDesktopControlError):
        DesktopController(config).launch("notepad & calc")


# -- configuration vetoes --------------------------------------------------


def test_typing_is_refused_when_input_is_disabled(tmp_path):
    config = _config(tmp_path, desktop_input_enabled=False)
    with pytest.raises(NicoDesktopControlError, match="disabled"):
        DesktopController(config).type_text("hello")


def test_oversized_typing_is_refused():
    config = _config(Path.cwd())
    with pytest.raises(NicoDesktopControlError, match="Too much text"):
        DesktopController(config).type_text("x" * 5000)


def test_clipboard_write_refuses_detected_credentials():
    config = _config(Path.cwd())
    secret = "sk-" + "a" * 40
    with pytest.raises(NicoDesktopControlError, match="credentials"):
        DesktopController(config).clipboard_set(secret)


# -- files -----------------------------------------------------------------


def test_write_read_and_search_inside_allowed_dir(tmp_path):
    config = _config(tmp_path)
    control = DesktopController(config)
    target = tmp_path / "notes" / "todo.txt"

    written = control.write_file(target, "buy milk\ncall mom\n", overwrite=True)
    assert written["chars"] == 18
    assert control.read_file(target)["content"].startswith("buy milk")

    by_name = control.file_search("todo")
    assert [item["name"] for item in by_name] == ["todo.txt"]

    by_extension = control.file_search("todo", extension=".md")
    assert by_extension == []

    by_content = control.file_search("call mom", content=True)
    assert by_content and by_content[0]["snippet"].startswith("buy milk")


def test_write_refuses_to_overwrite_without_permission(tmp_path):
    config = _config(tmp_path)
    control = DesktopController(config)
    target = tmp_path / "a.txt"
    control.write_file(target, "one", overwrite=True)
    with pytest.raises(NicoDesktopControlError, match="already exists"):
        control.write_file(target, "two")
    control.write_file(target, "two\n", append=True)
    assert "two" in control.read_file(target)["content"]


def test_paths_outside_allowed_dirs_are_refused(tmp_path):
    inside = tmp_path / "inside"
    inside.mkdir()
    config = _config(inside)
    outside = tmp_path / "outside.txt"
    with pytest.raises(Exception, match="outside security.allowed_dirs"):
        DesktopController(config).write_file(outside, "nope", overwrite=True)


def test_unrestricted_configuration_refuses_file_automation(tmp_path):
    config = JarvisConfig()
    config.nico.enabled = True
    config.security.allowed_dirs = []
    with pytest.raises(NicoDesktopControlError, match="allowed_dirs"):
        DesktopController(config).file_search("anything")


def test_copy_move_and_rename(tmp_path):
    config = _config(tmp_path)
    control = DesktopController(config)
    source = tmp_path / "source.txt"
    control.write_file(source, "payload", overwrite=True)

    copied = tmp_path / "copied.txt"
    control.copy_file(source, copied)
    assert copied.read_text() == "payload"

    moved = tmp_path / "moved.txt"
    control.move_file(copied, moved)
    assert moved.exists() and not copied.exists()

    renamed = control.rename_file(moved, "renamed.txt")
    assert Path(renamed["renamed_to"]).name == "renamed.txt"


def test_delete_requires_opt_in_and_confirmation(tmp_path):
    config = _config(tmp_path)
    control = DesktopController(config)
    target = tmp_path / "remove.txt"
    control.write_file(target, "x", overwrite=True)

    with pytest.raises(NicoDesktopControlError, match="disabled"):
        control.delete_file(target, confirm=True)

    enabled = _config(tmp_path, desktop_file_delete_enabled=True)
    enabled_control = DesktopController(enabled)
    with pytest.raises(NicoDesktopControlError, match="confirm=true"):
        enabled_control.delete_file(target)
    assert target.exists()

    enabled_control.delete_file(target, confirm=True)
    assert not target.exists()


def test_sensitive_files_are_refused(tmp_path):
    config = _config(tmp_path)
    control = DesktopController(config)
    with pytest.raises(Exception, match="sensitive file"):
        control.write_file(tmp_path / ".env", "SECRET=1", overwrite=True)


def test_window_action_requires_a_real_target():
    config = _config(Path.cwd())
    with pytest.raises(NicoDesktopControlError, match="title or handle"):
        DesktopController(config).window_action("focus")


@pytest.mark.skipif(
    not WINDOWS, reason="focus drives the Win32 user32 API; Linux asserts the refusal"
)
def test_focus_refuses_when_windows_will_not_raise_the_window(monkeypatch):
    from openjarvis.nico.desktop import WindowInfo

    control = DesktopController(_config(Path.cwd()))
    window = WindowInfo(process="notepad.exe", pid=1, title="scratch.txt", handle=7)
    monkeypatch.setattr(control, "_find_window", lambda **_kwargs: window)
    monkeypatch.setattr(control, "_focus", lambda handle: False)
    with pytest.raises(NicoDesktopControlError, match="refused"):
        control.window_action("focus", handle=7)

    monkeypatch.setattr(control, "_focus", lambda handle: True)
    result = control.window_action("focus", handle=7)
    assert result["window"]["handle"] == 7


def test_protected_processes_are_refused(monkeypatch):
    from openjarvis.nico.desktop_control import ProcessInfo

    config = _config(Path.cwd())
    control = DesktopController(config)
    monkeypatch.setattr(
        control,
        "list_processes",
        lambda *_args, **_kwargs: [ProcessInfo(name="lsass", pid=1234)],
    )
    with pytest.raises(NicoDesktopControlError, match="protected"):
        control.close_process(name="lsass")


@pytest.mark.skipif(WINDOWS, reason="Windows runs the real Win32 window path")
def test_windows_only_window_operations_are_refused_on_linux():
    """A non-Windows host refuses the operation instead of pretending it ran."""
    from openjarvis.nico.desktop import NicoDesktopError

    control = DesktopController(_config(Path.cwd()))
    # Focusing by handle lists windows first on this path, so either platform
    # refusal message is acceptable; both name Windows as the requirement.
    with pytest.raises(
        NicoDesktopError, match="(needs Windows|Windows desktop operation)"
    ):
        control.window_action("focus", handle=7)
