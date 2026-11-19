"""Tests for NICO's constrained Windows desktop operations."""

from __future__ import annotations

import os

import pytest

from openjarvis.core.config import JarvisConfig
from openjarvis.nico.desktop import (
    NicoDesktop,
    NicoDesktopError,
    nic_desktop_active,
    screen_awareness_enabled,
)


def _nico_config(*, screen_awareness: bool = False) -> JarvisConfig:
    config = JarvisConfig()
    config.nico.enabled = True
    config.nico.screen_awareness = screen_awareness
    return config


def test_desktop_info_is_read_only_and_reports_opt_in():
    config = _nico_config(screen_awareness=False)
    info = NicoDesktop(config).info()
    assert "platform" in info and "disk" in info and "screen" in info
    assert info["screen_awareness"] is False
    assert nic_desktop_active(config) is True
    assert screen_awareness_enabled(config) is False


def test_screen_capture_is_refused_when_awareness_is_off(monkeypatch):
    config = _nico_config(screen_awareness=False)
    called = False

    def fail_if_called(*_args, **_kwargs):
        nonlocal called
        called = True
        return "capture.png"

    monkeypatch.setattr(
        "openjarvis.cli._screen.capture_screen_to_temp", fail_if_called
    )
    with pytest.raises(NicoDesktopError, match="Screen awareness is off"):
        NicoDesktop(config).capture_screen()
    assert called is False


def test_screen_capture_runs_after_explicit_opt_in(monkeypatch):
    config = _nico_config(screen_awareness=True)
    monkeypatch.setattr("openjarvis.nico.desktop._windows", lambda: True)
    monkeypatch.setattr(
        "openjarvis.cli._screen.capture_screen_to_temp",
        lambda output_path=None: output_path or "temporary.png",
    )
    path = NicoDesktop(config).capture_screen()
    assert path == "temporary.png"


def test_screen_capture_script_does_not_interpolate_the_path():
    from openjarvis.cli._screen import _PS_CAPTURE

    assert "$env:NICO_CAPTURE_PATH" in _PS_CAPTURE
    assert "{path}" not in _PS_CAPTURE


def test_window_list_parses_powershell_json(monkeypatch):
    monkeypatch.setattr("openjarvis.nico.desktop._windows", lambda: True)
    monkeypatch.setattr(
        "openjarvis.nico.desktop._run_powershell",
        lambda _script, timeout=20.0: (
            '[{"process":"explorer","pid":12,"title":"Desktop","handle":99}]'
        ),
    )
    windows = NicoDesktop(JarvisConfig()).windows()
    assert windows[0].process == "explorer"
    assert windows[0].pid == 12
    assert windows[0].title == "Desktop"


def test_open_refuses_an_empty_path(monkeypatch):
    monkeypatch.setattr("openjarvis.nico.desktop._windows", lambda: True)
    with pytest.raises(NicoDesktopError, match="non-empty desktop path"):
        NicoDesktop(JarvisConfig()).open_path("   ")


def test_open_refuses_executables(tmp_path, monkeypatch):
    executable = tmp_path / "setup.exe"
    executable.write_text("not really an executable", encoding="utf-8")
    monkeypatch.setattr("openjarvis.nico.desktop._windows", lambda: True)
    monkeypatch.setattr(os, "startfile", lambda _path: None, raising=False)
    with pytest.raises(NicoDesktopError, match="executable or unsupported"):
        NicoDesktop(JarvisConfig()).open_path(str(executable))


def test_open_refuses_sensitive_files(tmp_path, monkeypatch):
    secret = tmp_path / ".env"
    secret.write_text("TOKEN=not-real", encoding="utf-8")
    monkeypatch.setattr("openjarvis.nico.desktop._windows", lambda: True)
    with pytest.raises(NicoDesktopError, match="sensitive"):
        NicoDesktop(JarvisConfig()).open_path(str(secret))


def test_open_respects_allowed_directories(tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("hello", encoding="utf-8")
    config = JarvisConfig()
    config.security.allowed_dirs = [str(allowed)]
    monkeypatch.setattr("openjarvis.nico.desktop._windows", lambda: True)
    with pytest.raises(NicoDesktopError, match="outside security.allowed_dirs"):
        NicoDesktop(config).open_path(str(outside))


def test_open_document_uses_shell_association(tmp_path, monkeypatch):
    document = tmp_path / "notes.txt"
    document.write_text("hello", encoding="utf-8")
    opened: list[str] = []
    monkeypatch.setattr("openjarvis.nico.desktop._windows", lambda: True)
    monkeypatch.setattr(os, "startfile", opened.append, raising=False)

    target = NicoDesktop(JarvisConfig()).open_path(str(document))

    assert target == document.resolve()
    assert opened == [str(document.resolve())]
