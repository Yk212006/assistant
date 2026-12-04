"""Tests for NICO's read-only UI Automation probe (port phase 1)."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from openjarvis.core.config import JarvisConfig
from openjarvis.nico import uia
from openjarvis.nico.uia import (
    UIAProbe,
    UIProbeError,
    UIProbeUnavailable,
    point_summary,
    probe_summary,
)

PAYLOAD = {
    "ok": True,
    "action": "list",
    "window": {
        "hwnd": 4660,
        "title": "Untitled - Notepad",
        "process": "notepad",
        "exe": "C:/Windows/notepad.exe",
        "pid": 4242,
        "rect": {"x": 100, "y": 80, "w": 1040, "h": 760},
    },
    "elements": [
        {
            "id": 1,
            "name": "File",
            "type": "MenuItem",
            "automationId": "File",
            "rect": {"x": 108, "y": 90, "w": 40, "h": 22},
            "enabled": True,
        },
        {
            "id": 2,
            "name": "Text editor",
            "type": "Edit",
            "automationId": "15",
            "rect": {"x": 108, "y": 130, "w": 1020, "h": 690},
            "enabled": True,
        },
    ],
    "truncated": False,
    "visited": 37,
    "ms": 84,
}


def _patched(monkeypatch, payload, *, windows=True, powershell="powershell"):
    monkeypatch.setattr(uia, "_windows", lambda: windows)
    monkeypatch.setattr(uia, "_powershell", lambda: powershell)
    monkeypatch.setattr(UIAProbe, "_run", lambda self, action, **options: payload)
    return UIAProbe()


def _stub_process(monkeypatch, payload):
    """Exercise the real run path: only the subprocess is faked."""
    monkeypatch.setattr(uia, "_windows", lambda: True)
    monkeypatch.setattr(uia, "_powershell", lambda: "powershell")
    body = json.dumps(payload)
    monkeypatch.setattr(
        uia.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(stdout=body, stderr="", returncode=0),
    )


def test_elements_parses_controls_and_window(monkeypatch):
    result = _patched(monkeypatch, PAYLOAD).elements(4660)

    assert result.window is not None
    assert result.window.title == "Untitled - Notepad"
    assert [element.name for element in result.elements] == ["File", "Text editor"]
    assert result.elements[0].rect.x == 108
    assert result.elements[1].type == "Edit"
    assert result.visited == 37
    assert result.elapsed_ms == 84


def test_single_element_is_accepted_not_only_a_list(monkeypatch):
    payload = dict(PAYLOAD)
    payload["elements"] = PAYLOAD["elements"][0]

    result = _patched(monkeypatch, payload).elements(4660)

    assert len(result.elements) == 1
    assert result.elements[0].name == "File"


def test_element_without_a_usable_rect_is_dropped(monkeypatch):
    payload = dict(PAYLOAD)
    payload["elements"] = [
        {
            "id": 1,
            "name": "Ghost",
            "type": "Button",
            "rect": {"x": 0, "y": 0, "w": 0, "h": 0},
        },
        PAYLOAD["elements"][0],
    ]

    result = _patched(monkeypatch, payload).elements(4660)

    assert [element.name for element in result.elements] == ["File"]


def test_point_lookup_reports_the_smallest_control(monkeypatch):
    payload = {
        "ok": True,
        "action": "at",
        "x": 300,
        "y": 400,
        "window": PAYLOAD["window"],
        "element": PAYLOAD["elements"][1],
        "searched": 12,
        "truncated": False,
        "ms": 51,
    }

    result = _patched(monkeypatch, payload).element_at(300, 400)

    assert result.element is not None
    assert result.element.type == "Edit"
    assert result.element.rect.center == (618, 475)
    assert result.window is not None and result.window.handle == 4660


def test_point_lookup_keeps_the_fallback_flag(monkeypatch):
    payload = {
        "ok": True,
        "action": "at",
        "x": 10,
        "y": 10,
        "window": PAYLOAD["window"],
        "element": dict(PAYLOAD["elements"][0], fallback=True),
    }

    result = _patched(monkeypatch, payload).element_at(10, 10)

    assert result.element is not None and result.element.fallback is True


def test_negative_point_is_rejected_before_any_process_starts(monkeypatch):
    probe = _patched(monkeypatch, PAYLOAD)

    with pytest.raises(UIProbeError, match="non-negative"):
        probe.element_at(-1, 20)


def test_missing_window_under_the_point_is_not_an_error(monkeypatch):
    payload = {"ok": True, "action": "at", "x": 5, "y": 5, "element": None}

    result = _patched(monkeypatch, payload).element_at(5, 5)

    assert result.element is None
    assert result.window is None


def test_probe_refuses_a_non_windows_host(monkeypatch):
    monkeypatch.setattr(uia, "_windows", lambda: False)

    with pytest.raises(UIProbeUnavailable, match="Windows feature"):
        UIAProbe().elements(1)


def test_probe_names_the_missing_powershell(monkeypatch):
    monkeypatch.setattr(uia, "_windows", lambda: True)
    monkeypatch.setattr(uia, "_powershell", lambda: None)

    with pytest.raises(UIProbeUnavailable, match="PowerShell"):
        UIAProbe().elements(1)


def test_probe_arguments_must_be_integers(monkeypatch):
    probe = _patched(monkeypatch, PAYLOAD)

    with pytest.raises(UIProbeError, match="must be an integer"):
        probe._argv("list", {"Title": "Notepad"})


def test_probe_runs_the_script_file_never_a_command_string(monkeypatch):
    probe = _patched(monkeypatch, PAYLOAD)
    argv = probe._argv("list", {"Handle": 4660, "Max": 150})

    assert "-File" in argv
    assert "-Command" not in argv
    assert argv[argv.index("-Action") + 1] == "list"
    assert str(uia.PROBE_SCRIPT) in argv


def test_probe_timeout_is_reported_as_a_probe_error(monkeypatch):
    monkeypatch.setattr(uia, "_windows", lambda: True)
    monkeypatch.setattr(uia, "_powershell", lambda: "powershell")

    def explode(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd="powershell", timeout=20)

    monkeypatch.setattr(uia.subprocess, "run", explode)

    with pytest.raises(UIProbeError, match="timed out"):
        UIAProbe().elements(1)


def test_probe_error_payload_becomes_an_exception(monkeypatch):
    _stub_process(monkeypatch, {"ok": False, "error": "No foreground window to read."})

    with pytest.raises(UIProbeError, match="No foreground window"):
        UIAProbe().elements(0)


def test_sidecar_is_read_only():
    script = uia.PROBE_SCRIPT.read_text(encoding="utf-8")

    for forbidden in (
        "SendInput",
        "mouse_event",
        "keybd_event",
        "SetCursorPos",
        "SendKeys",
        "watch.start",
    ):
        assert forbidden not in script
    assert "AutomationElement" in script
    assert "[ValidateSet('list', 'fg', 'at')]" in script


def test_tool_is_registered_read_only():
    from openjarvis.security.permission_gateway import TOOL_RISK, RiskLevel
    from openjarvis.tools.desktop import DesktopElementsTool

    tool = DesktopElementsTool()
    assert tool.spec.name == "desktop_elements"
    assert tool.spec.required_capabilities == ["desktop:read"]
    assert tool.spec.requires_confirmation is False
    assert TOOL_RISK["desktop_elements"] is RiskLevel.READ_ONLY


def test_tool_reports_controls_as_json(monkeypatch):
    from openjarvis.tools.desktop import DesktopElementsTool

    _patched(monkeypatch, PAYLOAD)
    result = DesktopElementsTool(JarvisConfig()).execute(handle=4660)

    assert result.success is True
    payload = json.loads(result.content)
    assert payload["count"] == 2
    assert payload["window"]["process"] == "notepad"


def test_summaries_are_json_safe(monkeypatch):
    probe = _patched(monkeypatch, PAYLOAD)
    listing = probe_summary(probe.elements(4660))

    point_payload = {
        "ok": True,
        "action": "at",
        "x": 300,
        "y": 400,
        "window": PAYLOAD["window"],
        "element": PAYLOAD["elements"][1],
    }
    point = point_summary(_patched(monkeypatch, point_payload).element_at(300, 400))

    assert json.loads(json.dumps(listing))["count"] == 2
    assert json.loads(json.dumps(point))["element"]["type"] == "Edit"


def _cli(monkeypatch, payload, args, *, via_process=False):
    from openjarvis.cli import cli, desktop_cmd

    if via_process:
        _stub_process(monkeypatch, payload)
    else:
        _patched(monkeypatch, payload)
    monkeypatch.setattr(desktop_cmd, "_desktop_config", lambda: JarvisConfig())
    monkeypatch.setattr(desktop_cmd, "_authorize", lambda *a, **k: None)
    return CliRunner().invoke(cli, ["desktop", "elements", *args])


def test_cli_lists_elements_as_json(monkeypatch):
    result = _cli(monkeypatch, PAYLOAD, ["--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert [element["name"] for element in payload["elements"]] == [
        "File",
        "Text editor",
    ]


def test_cli_lists_elements_for_a_human(monkeypatch):
    result = _cli(monkeypatch, PAYLOAD, ["--handle", "4660"])

    assert result.exit_code == 0, result.output
    assert "Notepad" in result.output
    assert "MenuItem" in result.output
    assert "Text editor" in result.output


def test_cli_at_flag_asks_about_a_point(monkeypatch):
    payload = {
        "ok": True,
        "action": "at",
        "x": 300,
        "y": 400,
        "window": PAYLOAD["window"],
        "element": PAYLOAD["elements"][1],
    }
    result = _cli(monkeypatch, payload, ["--at", "300,400", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["element"]["type"] == "Edit"


def test_cli_rejects_a_malformed_point(monkeypatch):
    result = _cli(monkeypatch, PAYLOAD, ["--at", "left-of-screen"])

    assert result.exit_code != 0
    assert "expected X,Y" in result.output


def test_cli_surfaces_a_probe_refusal(monkeypatch):
    result = _cli(
        monkeypatch,
        {"ok": False, "error": "No foreground window to read."},
        [],
        via_process=True,
    )

    assert result.exit_code != 0
    assert "No foreground window" in result.output
