"""NICO Windows desktop control — input, processes, windows and files.

The original :mod:`openjarvis.nico.desktop` module only inspected the host and
opened documents. This module adds the missing automation layer the NICO audit
identified, while keeping the same shape:

* every operation is named, validated and bounded;
* keyboard/mouse/clipboard input uses the Win32 ``SendInput`` and clipboard
  APIs directly (no unaudited shell string is ever built from user input);
* process and window control use fixed PowerShell scripts and numeric PIDs or
  window handles;
* file operations stay inside ``security.allowed_dirs`` and refuse sensitive
  files; deletion additionally needs ``nico.desktop_file_delete_enabled`` and
  an explicit ``confirm=True`` from the already-approved call.

The universal permission gateway remains the authority for whether an action
runs. These checks must also hold when a caller forgets to ask.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from openjarvis.nico.desktop import (
    NicoDesktop,
    NicoDesktopError,
    WindowInfo,
    _allowed_dirs,
    _validate_path,
    _windows,
)

__all__ = [
    "APP_ALIASES",
    "DesktopController",
    "NicoDesktopControlError",
    "clipboard_supported",
    "parse_hotkey",
]

MAX_TYPE_CHARS = 4000
MAX_CLIPBOARD_CHARS = 100_000
MAX_READ_BYTES = 1_000_000
MAX_SEARCH_RESULTS = 200
_MAX_CONTENT_BYTES = 512_000

#: System-critical images that must never be stopped, on any platform. The
#: refusal is deliberately platform-independent: it must not depend on the
#: Windows-only process listing running first.
_PROTECTED_PROCESSES = frozenset(
    {
        "system",
        "registry",
        "smss",
        "csrss",
        "wininit",
        "winlogon",
        "services",
        "lsass",
        "explorer",
    }
)

#: Friendly names mapped to executables that may be launched without asking the
#: user for a filesystem path. Anything else needs an explicit .exe inside
#: ``security.allowed_dirs``.
APP_ALIASES: Dict[str, Tuple[str, ...]] = {
    "notepad": ("notepad.exe",),
    "calculator": ("calc.exe",),
    "calc": ("calc.exe",),
    "explorer": ("explorer.exe",),
    "file explorer": ("explorer.exe",),
    "cmd": ("cmd.exe",),
    "powershell": ("powershell.exe",),
    "terminal": ("wt.exe", "powershell.exe"),
    "windows terminal": ("wt.exe",),
    "paint": ("mspaint.exe",),
    "mspaint": ("mspaint.exe",),
    "snipping tool": ("snippingtool.exe",),
    "task manager": ("taskmgr.exe",),
    "control panel": ("control.exe",),
    "settings": ("ms-settings:",),
    "chrome": ("chrome.exe",),
    "google chrome": ("chrome.exe",),
    "edge": ("msedge.exe",),
    "microsoft edge": ("msedge.exe",),
    "firefox": ("firefox.exe",),
    "brave": ("brave.exe",),
    "vscode": ("code.cmd", "code.exe"),
    "vs code": ("code.cmd", "code.exe"),
    "visual studio code": ("code.cmd", "code.exe"),
    "word": ("winword.exe",),
    "excel": ("excel.exe",),
    "powerpoint": ("powerpnt.exe",),
    "outlook": ("outlook.exe",),
    "spotify": ("spotify.exe",),
    "discord": ("discord.exe",),
    "slack": ("slack.exe",),
    "teams": ("ms-teams.exe", "teams.exe"),
    "whatsapp": ("whatsapp.exe",),
    "vlc": ("vlc.exe",),
}

_VK_NAMES: Dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "escape": 0x1B,
    "esc": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "printscreen": 0x2C,
    "insert": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "win": 0x5B,
    "windows": 0x5B,
    "numlock": 0x90,
    "scrolllock": 0x91,
    "volumeup": 0xAF,
    "volumedown": 0xAE,
    "volumemute": 0xAD,
    "mediaplaypause": 0xB3,
    "medianext": 0xB0,
    "mediaprev": 0xB1,
}
for _index in range(1, 25):
    _VK_NAMES[f"f{_index}"] = 0x6F + _index
for _letter in "abcdefghijklmnopqrstuvwxyz":
    _VK_NAMES[_letter] = ord(_letter.upper())
for _digit in "0123456789":
    _VK_NAMES[_digit] = ord(_digit)
for _symbol, _code in {
    ";": 0xBA,
    "=": 0xBB,
    ",": 0xBC,
    "-": 0xBD,
    ".": 0xBE,
    "/": 0xBF,
    "`": 0xC0,
    "[": 0xDB,
    "\\": 0xDC,
    "]": 0xDD,
    "'": 0xDE,
}.items():
    _VK_NAMES[_symbol] = _code

_MODIFIERS = {
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "shift": 0x10,
    "win": 0x5B,
    "windows": 0x5B,
}

_KEYEVENTF_KEYUP = 0x0002
_INPUT_KEYBOARD = 1
_INPUT_MOUSE = 0
_MOUSEEVENTF_MOVE = 0x0001
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_MIDDLEDOWN = 0x0020
_MOUSEEVENTF_MIDDLEUP = 0x0040
_MOUSEEVENTF_WHEEL = 0x0800
_WHEEL_DELTA = 120
_SW_MINIMIZE = 6
_SW_MAXIMIZE = 3
_SW_RESTORE = 9
_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002

_HOTKEY_RE = re.compile(r"^[a-z0-9+ .\-/\\;,`\[\]']{1,60}$")
_SAFE_APP_NAME = re.compile(r"^[A-Za-z0-9 _.\-]{1,80}$")
_TITLE_LIMIT = 200

_LIST_PROCESSES_PS = (
    "Get-Process | Sort-Object ProcessName | ForEach-Object { "
    "[PSCustomObject]@{ name = $_.ProcessName; pid = $_.Id; "
    "memory_mb = [math]::Round($_.WorkingSet64 / 1MB, 1); "
    "title = $_.MainWindowTitle } } | ConvertTo-Json -Compress"
)

_LIST_APPS_PS = r"""
$roots = @(
    "$env:ProgramData\Microsoft\Windows\Start Menu\Programs",
    "$env:APPDATA\Microsoft\Windows\Start Menu\Programs"
)
$apps = foreach ($root in $roots) {
    if (Test-Path $root) {
        gci $root -Filter *.lnk -Recurse -ErrorAction SilentlyContinue |
            ForEach-Object {
                [PSCustomObject]@{ name = $_.BaseName; path = $_.FullName }
            }
    }
}
$apps | Sort-Object name -Unique | ConvertTo-Json -Compress
"""


class NicoDesktopControlError(NicoDesktopError):
    """Raised when a desktop control action is unavailable or refused."""


@dataclass(frozen=True, slots=True)
class ProcessInfo:
    """One running process."""

    name: str
    pid: int
    memory_mb: float = 0.0
    title: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "pid": self.pid,
            "memory_mb": self.memory_mb,
            "title": self.title,
        }


def clipboard_supported() -> bool:
    """Return whether this host provides the Win32 clipboard API."""
    return _windows() and hasattr(ctypes, "windll")


def parse_hotkey(combo: Any) -> List[int]:
    """Turn ``ctrl+alt+n`` into virtual-key codes, modifiers first.

    Unknown key names are refused instead of silently dropped, so a typo never
    turns into a different shortcut.
    """
    text = str(combo or "").strip().lower()
    if not text or not _HOTKEY_RE.fullmatch(text):
        raise NicoDesktopControlError(
            "A hotkey must look like 'ctrl+alt+n' (letters, digits and a few "
            "punctuation keys only)."
        )
    parts = [part for part in re.split(r"\s*\+\s*", text) if part]
    if not parts:
        raise NicoDesktopControlError("A hotkey needs at least one key.")
    codes: List[int] = []
    for part in parts:
        if part in _MODIFIERS:
            codes.append(_MODIFIERS[part])
            continue
        code = _VK_NAMES.get(part)
        if code is None:
            raise NicoDesktopControlError(f"Unknown key in hotkey: {part!r}")
        codes.append(code)
    if len(codes) > 8:
        raise NicoDesktopControlError("A hotkey may use at most 8 keys.")
    return codes


# -- Win32 plumbing --------------------------------------------------------


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_ulong),
        ("wParamL", ctypes.c_ushort),
        ("wParamH", ctypes.c_ushort),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("union", _INPUTUNION)]


def _user32() -> Any:
    if not clipboard_supported():  # pragma: no cover - non-Windows host
        raise NicoDesktopControlError(
            "This desktop control action needs Windows; this host is "
            f"{platform.system() or sys.platform}."
        )
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_bool
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    return user32


def _send_inputs(inputs: Sequence[_INPUT]) -> None:
    if not inputs:  # pragma: no cover - guarded by callers
        return
    count = len(inputs)
    array = (_INPUT * count)(*inputs)
    sent = _user32().SendInput(count, array, ctypes.sizeof(_INPUT))
    if sent != count:
        raise NicoDesktopControlError(
            "Windows rejected the synthetic input (SendInput returned "
            f"{sent} of {count})."
        )


def _keyboard_input(code: int, *, keyup: bool = False) -> _INPUT:
    item = _INPUT(type=_INPUT_KEYBOARD)
    item.union.ki = _KEYBDINPUT(
        wVk=code,
        wScan=0,
        dwFlags=_KEYEVENTF_KEYUP if keyup else 0,
        time=0,
        dwExtraInfo=None,
    )
    return item


def _mouse_input(flags: int, *, dx: int = 0, dy: int = 0, data: int = 0) -> _INPUT:
    item = _INPUT(type=_INPUT_MOUSE)
    item.union.mi = _MOUSEINPUT(
        dx=dx,
        dy=dy,
        mouseData=data & 0xFFFFFFFF,
        dwFlags=flags,
        time=0,
        dwExtraInfo=None,
    )
    return item


def _kernel32() -> Any:
    """Return kernel32 with 64-bit-safe signatures for clipboard memory."""
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_bool
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p
    return kernel32


def _read_clipboard() -> str:
    # Declared restypes matter: without them ctypes truncates 64-bit handles.
    user32 = _user32()
    kernel32 = _kernel32()
    if not user32.OpenClipboard(None):
        raise NicoDesktopControlError("The clipboard is busy; try again.")
    try:
        if not user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
            return ""
        handle = user32.GetClipboardData(_CF_UNICODETEXT)
        if not handle:
            return ""
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            raise NicoDesktopControlError("Could not lock the clipboard data.")
        try:
            return ctypes.wstring_at(pointer) or ""
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _write_clipboard(text: str) -> None:
    user32 = _user32()
    kernel32 = _kernel32()
    payload = text.encode("utf-16-le") + b"\x00\x00"
    if not user32.OpenClipboard(None):
        raise NicoDesktopControlError("The clipboard is busy; try again.")
    try:
        if not user32.EmptyClipboard():
            raise NicoDesktopControlError("Could not empty the clipboard.")
        handle = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(payload))
        if not handle:
            raise NicoDesktopControlError("Could not allocate clipboard memory.")
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            kernel32.GlobalFree(handle)
            raise NicoDesktopControlError("Could not lock clipboard memory.")
        try:
            ctypes.memmove(pointer, payload, len(payload))
        finally:
            kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(_CF_UNICODETEXT, handle):
            kernel32.GlobalFree(handle)
            raise NicoDesktopControlError("Windows rejected the clipboard write.")
    finally:
        user32.CloseClipboard()


def _run_ps_json(script: str, *, timeout: float = 20.0) -> Any:
    if not _windows():  # pragma: no cover - non-Windows host
        raise NicoDesktopControlError("This action needs Windows.")
    executable = shutil.which("powershell") or shutil.which("pwsh")
    if executable is None:
        raise NicoDesktopControlError("PowerShell was not found on PATH.")
    try:
        proc = subprocess.run(
            [executable, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise NicoDesktopControlError("PowerShell timed out.") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise NicoDesktopControlError(
            "PowerShell failed: " + (detail or f"exit {proc.returncode}")
        )
    raw = (proc.stdout or "").strip()
    if not raw:
        return []
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise NicoDesktopControlError(f"Unexpected PowerShell output: {exc}") from exc


def _as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


class DesktopController:
    """Desktop automation bound to one NICO configuration."""

    def __init__(self, config: Any) -> None:
        self.config = config
        self._desktop = NicoDesktop(config)

    # -- configuration -----------------------------------------------------

    def _nico(self) -> Any:
        return getattr(self.config, "nico", None)

    def input_enabled(self) -> bool:
        return bool(getattr(self._nico(), "desktop_input_enabled", True))

    def delete_enabled(self) -> bool:
        return bool(getattr(self._nico(), "desktop_file_delete_enabled", False))

    def _require_input(self, operation: str) -> None:
        if not self.input_enabled():
            raise NicoDesktopControlError(
                f"{operation} is disabled. Set nico.desktop_input_enabled = "
                "true and restart NICO."
            )
        _user32()

    # -- applications and processes ---------------------------------------

    def list_apps(self) -> List[Dict[str, str]]:
        """List Start-menu applications and the built-in friendly aliases."""
        installed: List[Dict[str, str]] = [
            {"name": name, "source": "alias"} for name in sorted(APP_ALIASES)
        ]
        if _windows():
            try:
                for item in _as_list(_run_ps_json(_LIST_APPS_PS)):
                    if isinstance(item, dict) and item.get("name"):
                        installed.append(
                            {
                                "name": str(item["name"]),
                                "source": "start-menu",
                                "path": str(item.get("path", "")),
                            }
                        )
            except NicoDesktopControlError:
                # Alias list is still useful when the Start menu is unreadable.
                pass
        seen: set[str] = set()
        unique: List[Dict[str, str]] = []
        for item in installed:
            key = item["name"].strip().lower()
            if key in seen:
                continue
            seen.add(key)
            unique.append(item)
        return unique

    def _resolve_launch(self, app: Any) -> str:
        text = str(app or "").strip()
        if not text:
            raise NicoDesktopControlError("An application name is required.")
        lowered = text.lower()
        candidates = APP_ALIASES.get(lowered)
        if candidates is None:
            if not _SAFE_APP_NAME.fullmatch(text):
                raise NicoDesktopControlError(
                    "An application name may only use letters, digits, spaces, "
                    "dots, dashes and underscores."
                )
            if lowered.endswith(".exe") or lowered.endswith(".cmd"):
                candidate_path = Path(text).expanduser()
                if not candidate_path.is_absolute():
                    raise NicoDesktopControlError(
                        "Launch a known application by name, or give an absolute "
                        "path inside security.allowed_dirs."
                    )
                target = _validate_path(
                    candidate_path, self.config, what="application path"
                )
                if not target.exists():
                    raise NicoDesktopControlError(
                        f"Application path does not exist: {target}"
                    )
                return str(target)
            # A bare unknown name may still be a PATH executable, but only when
            # it resolves on PATH and is not a shell built-in.
            found = shutil.which(text)
            if found is None:
                raise NicoDesktopControlError(
                    f"Unknown application {text!r}. Use `desktop apps` to list "
                    "known names, or pass an absolute .exe path inside "
                    "security.allowed_dirs."
                )
            return found
        for candidate in candidates:
            if candidate.endswith(":"):
                return candidate
            found = shutil.which(candidate)
            if found:
                return found
        raise NicoDesktopControlError(
            f"{text!r} is not installed (looked for {', '.join(candidates)})."
        )

    def launch(self, app: Any, *args: Any) -> Dict[str, Any]:
        """Launch a known application without a shell."""
        target = self._resolve_launch(app)
        arguments = [str(item) for item in (args or []) if str(item)]
        for argument in arguments:
            if any(char in argument for char in "\r\n\x00"):
                raise NicoDesktopControlError(
                    "Launch arguments contain control characters."
                )
        try:
            if target.endswith(":"):
                os.startfile(target)  # type: ignore[attr-defined]
                return {"app": str(app), "target": target, "pid": 0}
            proc = subprocess.Popen(
                [target, *arguments],
                close_fds=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise NicoDesktopControlError(f"Could not launch {app!r}: {exc}") from exc
        return {"app": str(app), "target": target, "pid": int(proc.pid)}

    def list_processes(self, filter_text: str = "") -> List[ProcessInfo]:
        """List running processes, optionally filtered by name or title."""
        if not _windows():  # pragma: no cover - non-Windows host
            raise NicoDesktopControlError("Process listing needs Windows.")
        processes: List[ProcessInfo] = []
        for item in _as_list(_run_ps_json(_LIST_PROCESSES_PS)):
            if not isinstance(item, dict):
                continue
            processes.append(
                ProcessInfo(
                    name=str(item.get("name", "")),
                    pid=int(item.get("pid", 0) or 0),
                    memory_mb=float(item.get("memory_mb", 0) or 0),
                    title=str(item.get("title", "") or ""),
                )
            )
        needle = str(filter_text or "").strip().lower()
        if needle:
            processes = [
                item
                for item in processes
                if needle in item.name.lower() or needle in item.title.lower()
            ]
        return processes

    def close_process(
        self,
        *,
        pid: Optional[int] = None,
        name: Optional[str] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Stop one process by exact PID or exact image name.

        Names resolve to the running process list; a wildcard or substring is
        never turned into a kill. System-critical names are refused.
        """
        # Argument validation and the protected-name refusal are not Windows
        # operations: refusing to stop `lsass` (or refusing an empty target)
        # must happen the same way on every host, not only where a process
        # listing is available.
        if pid is not None:
            if int(pid) <= 0:
                raise NicoDesktopControlError("A positive process id is required.")
        elif name:
            cleaned = str(name).strip().lower()
            if cleaned.endswith(".exe"):
                cleaned = cleaned[:-4]
            if not _SAFE_APP_NAME.fullmatch(cleaned):
                raise NicoDesktopControlError("Invalid process name.")
            if cleaned in _PROTECTED_PROCESSES:
                raise NicoDesktopControlError(
                    "Refusing to stop protected system processes: " + cleaned
                )
        else:
            raise NicoDesktopControlError("Give a process id or an exact name.")
        if not _windows():  # pragma: no cover - non-Windows host
            raise NicoDesktopControlError("Stopping a process needs Windows.")
        resolved: List[ProcessInfo] = []
        if pid is not None:
            wanted = int(pid)
            resolved = [item for item in self.list_processes() if item.pid == wanted]
        elif name:
            cleaned = str(name).strip().lower()
            if cleaned.endswith(".exe"):
                cleaned = cleaned[:-4]
            resolved = [
                item for item in self.list_processes() if item.name.lower() == cleaned
            ]
        if not resolved:
            raise NicoDesktopControlError("No matching process is running.")
        blocked = [
            item.name for item in resolved if item.name.lower() in _PROTECTED_PROCESSES
        ]
        if blocked:
            raise NicoDesktopControlError(
                "Refusing to stop protected system processes: "
                + ", ".join(sorted(set(blocked)))
            )
        stopped: List[int] = []
        for item in resolved:
            command = (
                f"Stop-Process -Id {item.pid} -Force"
                if force
                else f"Stop-Process -Id {item.pid}"
            )
            _run_ps_json(command + " -ErrorAction Stop; 'null'")
            stopped.append(item.pid)
        return {"stopped": stopped, "force": bool(force)}

    # -- windows -----------------------------------------------------------

    def windows(self) -> List[WindowInfo]:
        return self._desktop.windows()

    def _find_window(
        self, *, title: Optional[str], handle: Optional[int]
    ) -> WindowInfo:
        # Validate the requested target before enumerating windows: an empty
        # request is a caller error on every platform, and on Linux it must
        # not be reported as a missing Windows API.
        needle = str(title or "").strip().lower()
        if not handle:
            if not needle:
                raise NicoDesktopControlError("Give a window title or handle.")
            if len(needle) > _TITLE_LIMIT:
                raise NicoDesktopControlError("Window title is too long.")
        windows = self.windows()
        if handle:
            for item in windows:
                if item.handle == int(handle):
                    return item
            raise NicoDesktopControlError(f"No visible window with handle {handle}.")
        matches = [item for item in windows if needle in item.title.lower()]
        if not matches:
            raise NicoDesktopControlError(f"No window title contains {title!r}.")
        matches.sort(key=lambda item: len(item.title))
        return matches[0]

    def window_action(
        self,
        action: str,
        *,
        title: Optional[str] = None,
        handle: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Minimise, maximise, restore, focus or close one window."""
        name = str(action or "").strip().lower()
        if name not in {"minimize", "maximize", "restore", "focus", "close"}:
            raise NicoDesktopControlError(
                "Window action must be minimize, maximize, restore, focus or close."
            )
        window = self._find_window(title=title, handle=handle)
        user32 = _user32()
        if name == "focus":
            if not self._focus(window.handle):
                raise NicoDesktopControlError(
                    "Windows refused to bring that window to the foreground."
                )
        elif name == "close":
            # WM_CLOSE asks the application to close; it can prompt to save.
            user32.PostMessageW(window.handle, 0x0010, 0, 0)
        else:
            command = {
                "minimize": _SW_MINIMIZE,
                "maximize": _SW_MAXIMIZE,
                "restore": _SW_RESTORE,
            }[name]
            user32.ShowWindow(window.handle, command)
            if name != "minimize":
                user32.SetForegroundWindow(window.handle)
        return {"action": name, "window": window.to_dict()}

    def _focus(self, handle: int) -> bool:
        """Focus a window, attaching to its input queue when Windows refuses."""
        user32 = _user32()
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        user32.GetWindowThreadProcessId.restype = ctypes.c_ulong
        user32.GetWindowThreadProcessId.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_ulong),
        ]
        kernel32.GetCurrentThreadId.restype = ctypes.c_ulong
        if int(user32.GetForegroundWindow() or 0) == int(handle):
            return True
        process_id = ctypes.c_ulong()
        target_thread = int(
            user32.GetWindowThreadProcessId(
                ctypes.c_void_p(handle), ctypes.byref(process_id)
            )
        )
        this_thread = int(kernel32.GetCurrentThreadId())
        attached = False
        if target_thread and target_thread != this_thread:
            attached = bool(user32.AttachThreadInput(this_thread, target_thread, True))
        try:
            user32.BringWindowToTop(handle)
            user32.SetForegroundWindow(handle)
            user32.ShowWindow(handle, _SW_RESTORE)
        finally:
            if attached:
                user32.AttachThreadInput(this_thread, target_thread, False)
        return int(user32.GetForegroundWindow() or 0) == int(handle)

    def foreground_window(self) -> Optional["WindowInfo"]:
        """Return the window that currently has keyboard focus."""
        handle = int(_user32().GetForegroundWindow() or 0)
        if not handle:
            return None
        for window in self.windows():
            if window.handle == handle:
                return window
        return None

    # -- keyboard and mouse ------------------------------------------------

    def press(self, combo: Any) -> Dict[str, Any]:
        """Press one key combination and release it in reverse order."""
        codes = parse_hotkey(combo)
        self._require_input("Keyboard input")
        inputs = [_keyboard_input(code) for code in codes]
        inputs += [_keyboard_input(code, keyup=True) for code in reversed(codes)]
        _send_inputs(inputs)
        return {"hotkey": str(combo), "keys": len(codes)}

    def type_text(self, text: Any, *, interval: float = 0.0) -> Dict[str, Any]:
        """Type literal text using unicode keyboard events.

        Unicode input avoids keyboard-layout surprises and never interprets
        the text as a shortcut.
        """
        payload = str(text or "")
        if not payload:
            raise NicoDesktopControlError("Text to type is required.")
        if len(payload) > MAX_TYPE_CHARS:
            raise NicoDesktopControlError(
                f"Too much text to type ({len(payload)} > {MAX_TYPE_CHARS}); "
                "use the clipboard for large content."
            )
        self._require_input("Keyboard input")
        delay = max(0.0, min(float(interval or 0.0), 0.2))
        for char in payload:
            scan = ord(char)
            down = _INPUT(type=_INPUT_KEYBOARD)
            down.union.ki = _KEYBDINPUT(
                wVk=0, wScan=scan, dwFlags=0x0004, time=0, dwExtraInfo=None
            )
            up = _INPUT(type=_INPUT_KEYBOARD)
            up.union.ki = _KEYBDINPUT(
                wVk=0,
                wScan=scan,
                dwFlags=0x0004 | _KEYEVENTF_KEYUP,
                time=0,
                dwExtraInfo=None,
            )
            _send_inputs([down, up])
            if delay:
                time.sleep(delay)
        return {"chars": len(payload)}

    def _position(self, x: Optional[int], y: Optional[int]) -> Tuple[int, int]:
        user32 = _user32()
        if x is None or y is None:
            point = ctypes.wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(point))
            return int(point.x), int(point.y)
        return int(x), int(y)

    def mouse_move(self, x: int, y: int) -> Dict[str, Any]:
        self._require_input("Mouse input")
        if not (0 <= int(x) <= 100_000 and 0 <= int(y) <= 100_000):
            raise NicoDesktopControlError("Screen coordinates are out of range.")
        if not _user32().SetCursorPos(int(x), int(y)):
            raise NicoDesktopControlError("Windows refused the cursor move.")
        return {"x": int(x), "y": int(y)}

    def click(
        self,
        *,
        button: str = "left",
        double: bool = False,
        x: Optional[int] = None,
        y: Optional[int] = None,
    ) -> Dict[str, Any]:
        self._require_input("Mouse input")
        name = str(button or "left").strip().lower()
        flags = {
            "left": (_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP),
            "right": (_MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP),
            "middle": (_MOUSEEVENTF_MIDDLEDOWN, _MOUSEEVENTF_MIDDLEUP),
        }.get(name)
        if flags is None:
            raise NicoDesktopControlError("Mouse button must be left, right or middle.")
        if x is not None and y is not None:
            self.mouse_move(x, y)
        presses = 2 if double else 1
        inputs: List[_INPUT] = []
        for _ in range(presses):
            inputs.append(_mouse_input(flags[0]))
            inputs.append(_mouse_input(flags[1]))
        _send_inputs(inputs)
        return {"button": name, "double": bool(double), "presses": presses}

    def scroll(
        self, clicks: int, *, x: Optional[int] = None, y: Optional[int] = None
    ) -> Dict[str, Any]:
        self._require_input("Mouse input")
        amount = int(clicks)
        if amount == 0:
            raise NicoDesktopControlError("Scroll amount cannot be zero.")
        if abs(amount) > 50:
            raise NicoDesktopControlError("Scroll at most 50 notches at a time.")
        if x is not None and y is not None:
            self.mouse_move(x, y)
        _send_inputs([_mouse_input(_MOUSEEVENTF_WHEEL, data=amount * _WHEEL_DELTA)])
        return {"clicks": amount}

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        duration: float = 0.3,
    ) -> Dict[str, Any]:
        """Press the left button, move in steps, and release."""
        self._require_input("Mouse input")
        self.mouse_move(x1, y1)
        user32 = _user32()
        user32.mouse_event(_MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        try:
            steps = max(4, min(int(duration / 0.02), 60))
            for step in range(1, steps + 1):
                x = int(x1 + (x2 - x1) * step / steps)
                y = int(y1 + (y2 - y1) * step / steps)
                user32.SetCursorPos(x, y)
                time.sleep(max(0.0, float(duration)) / steps)
        finally:
            user32.mouse_event(_MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        return {"from": [int(x1), int(y1)], "to": [int(x2), int(y2)]}

    # -- clipboard ---------------------------------------------------------

    def clipboard_get(self) -> Dict[str, Any]:
        text = _read_clipboard()
        if len(text) > MAX_CLIPBOARD_CHARS:
            text = text[:MAX_CLIPBOARD_CHARS]
            truncated = True
        else:
            truncated = False
        return {"text": text, "chars": len(text), "truncated": truncated}

    def clipboard_set(self, text: Any) -> Dict[str, Any]:
        payload = str(text if text is not None else "")
        if len(payload) > MAX_CLIPBOARD_CHARS:
            raise NicoDesktopControlError(
                f"Clipboard text is too long ({len(payload)} > {MAX_CLIPBOARD_CHARS})."
            )
        from openjarvis.security.memory_privacy import detect_secret

        finding = detect_secret(payload)
        if finding:
            raise NicoDesktopControlError(
                f"Refusing to put credentials on the clipboard ({finding})."
            )
        _write_clipboard(payload)
        return {"chars": len(payload)}

    # -- files -------------------------------------------------------------

    def _allowed_roots(self) -> List[Path]:
        roots = _allowed_dirs(self.config)
        if not roots:
            raise NicoDesktopControlError(
                "File automation needs security.allowed_dirs to be configured; "
                "NICO will not operate on an unrestricted filesystem."
            )
        return roots

    def _file_path(self, value: Any, *, what: str) -> Path:
        path = _validate_path(Path(str(value or "")), self.config, what=what)
        roots = self._allowed_roots()
        if not any(path == root or path.is_relative_to(root) for root in roots):
            raise NicoDesktopControlError(f"Refusing {what}: outside allowed_dirs.")
        from openjarvis.security.file_policy import is_sensitive_file

        if is_sensitive_file(path):
            raise NicoDesktopControlError(f"Refusing {what}: sensitive file {path}")
        return path

    def file_search(
        self,
        query: str,
        *,
        root: Optional[str] = None,
        extension: str = "",
        content: bool = False,
        max_results: int = 50,
    ) -> List[Dict[str, Any]]:
        """Search by name, optional extension, and optionally file content."""
        needle = str(query or "").strip().lower()
        if not needle:
            raise NicoDesktopControlError("A file search query is required.")
        if len(needle) > 200:
            raise NicoDesktopControlError("The file search query is too long.")
        roots = self._allowed_roots()
        base = self._file_path(root, what="search root") if root else roots[0]
        if not base.is_dir():
            raise NicoDesktopControlError(f"Search root is not a directory: {base}")
        suffix = str(extension or "").strip().lower()
        if suffix and not suffix.startswith("."):
            suffix = "." + suffix
        limit = max(1, min(int(max_results or 50), MAX_SEARCH_RESULTS))
        from openjarvis.security.file_policy import is_sensitive_file

        results: List[Dict[str, Any]] = []
        for directory, dirnames, filenames in os.walk(base):
            dirnames[:] = [name for name in dirnames if not name.startswith(".")]
            for filename in filenames:
                path = Path(directory) / filename
                if suffix and path.suffix.lower() != suffix:
                    continue
                matched = needle in filename.lower()
                snippet = ""
                if (
                    not matched
                    and content
                    and path.stat().st_size <= _MAX_CONTENT_BYTES
                ):
                    if not is_sensitive_file(path):
                        try:
                            text = path.read_text(encoding="utf-8", errors="ignore")
                        except OSError:
                            text = ""
                        position = text.lower().find(needle)
                        if position >= 0:
                            matched = True
                            start = max(0, position - 60)
                            snippet = text[start : position + len(needle) + 60].replace(
                                "\n", " "
                            )
                if not matched:
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                results.append(
                    {
                        "path": str(path),
                        "name": filename,
                        "size_bytes": stat.st_size,
                        "modified": stat.st_mtime,
                        "snippet": snippet,
                    }
                )
                if len(results) >= limit:
                    return results
        return results

    def read_file(
        self, path: Any, *, max_bytes: int = MAX_READ_BYTES
    ) -> Dict[str, Any]:
        target = self._file_path(path, what="file read")
        if not target.is_file():
            raise NicoDesktopControlError(f"Not a file: {target}")
        limit = max(1, min(int(max_bytes or MAX_READ_BYTES), MAX_READ_BYTES))
        data = target.read_bytes()
        truncated = len(data) > limit
        text = data[:limit].decode("utf-8", errors="replace")
        return {
            "path": str(target),
            "content": text,
            "truncated": truncated,
            "size_bytes": len(data),
        }

    def write_file(
        self, path: Any, content: Any, *, append: bool = False, overwrite: bool = False
    ) -> Dict[str, Any]:
        target = self._file_path(path, what="file write")
        if target.exists() and not (append or overwrite):
            raise NicoDesktopControlError(
                f"{target} already exists; pass overwrite=true or append=true."
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = str(content if content is not None else "")
        mode = "a" if append else "w"
        with target.open(mode, encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
        return {"path": str(target), "chars": len(payload), "append": bool(append)}

    def copy_file(self, source: Any, destination: Any) -> Dict[str, Any]:
        src = self._file_path(source, what="file copy source")
        dst = self._file_path(destination, what="file copy destination")
        if not src.exists():
            raise NicoDesktopControlError(f"Source does not exist: {src}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)
        return {"source": str(src), "destination": str(dst)}

    def move_file(self, source: Any, destination: Any) -> Dict[str, Any]:
        src = self._file_path(source, what="file move source")
        dst = self._file_path(destination, what="file move destination")
        if not src.exists():
            raise NicoDesktopControlError(f"Source does not exist: {src}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        return {"source": str(src), "destination": str(dst)}

    def rename_file(self, path: Any, new_name: Any) -> Dict[str, Any]:
        target = self._file_path(path, what="file rename")
        name = str(new_name or "").strip()
        if (
            not name
            or name in {".", ".."}
            or any(char in name for char in '\\/:*?"<>|\r\n\x00')
        ):
            raise NicoDesktopControlError("A plain new file name is required.")
        destination = target.with_name(name)
        if destination.exists():
            raise NicoDesktopControlError(f"Destination exists: {destination}")
        target.rename(destination)
        return {"path": str(target), "renamed_to": str(destination)}

    def delete_file(self, path: Any, *, confirm: bool = False) -> Dict[str, Any]:
        """Delete one file or empty directory after explicit confirmation."""
        if not self.delete_enabled():
            raise NicoDesktopControlError(
                "File deletion is disabled. Set "
                "nico.desktop_file_delete_enabled = true to allow it."
            )
        if not confirm:
            raise NicoDesktopControlError(
                "Deletion needs confirm=true; NICO never deletes silently."
            )
        target = self._file_path(path, what="file delete")
        if not target.exists():
            raise NicoDesktopControlError(f"Path does not exist: {target}")
        if target.is_dir():
            try:
                target.rmdir()
            except OSError as exc:
                raise NicoDesktopControlError(
                    f"Directory is not empty or cannot be removed: {exc}"
                ) from exc
        else:
            target.unlink()
        return {"deleted": str(target)}


def controller(config: Any) -> DesktopController:
    """Return a :class:`DesktopController` for *config*."""
    return DesktopController(config)
