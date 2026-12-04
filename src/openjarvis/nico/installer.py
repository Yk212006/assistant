"""NICO installer — prerequisites, shim, service, startup, uninstall.

The repository already ships ``deploy/windows/install.ps1`` for the heavy,
networked work (git, uv, Ollama, model download). This module owns everything
after the code is on disk and importable, and it is deliberately boring:

* every check reports ``ok`` / ``missing`` / ``blocked`` / ``skipped`` with the
  command that fixes it, and nothing is assumed;
* every action is idempotent, refuses to overwrite without ``force`` and is
  dry-runnable;
* registering a logon task or a startup entry is opt-in, because both change
  what happens when the user logs in;
* uninstalling keeps data unless ``purge`` is explicit, and refuses to delete a
  directory that does not look like NICO's own state.

Nothing here needs administrator rights: the task is per-user (``ONLOGON``,
``LIMITED``) and the shim lives in the user's own install root.
"""

from __future__ import annotations

import gc
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from openjarvis.core.paths import get_config_dir

logger = logging.getLogger("openjarvis.nico.installer")

TASK_NAME = "NICO"
SERVICE_WRAPPER = "NICO-serve.cmd"
STARTUP_ENTRY = "NICO.cmd"
DEFAULT_SERVICE_HOST = "127.0.0.1"
DEFAULT_SERVICE_PORT = 8787
#: Files that prove a directory is NICO's own state before anything is deleted.
_OWNED_MARKERS = (
    "config.toml",
    "nico_pairing.json",
    "approvals_gateway.db",
    "nico_mobile.db",
    "scheduler.db",
    "MEMORY.md",
)

#: Rotate the supervised startup capture at this size (5 MiB).
SERVICE_LOG_MAX_BYTES = 5 * 1024 * 1024

_MINIMAL_CONFIG = """\
# NICO configuration written by `nico install apply`.
[engine]
default = "ollama"

[engine.ollama]
host = "http://localhost:11434"

[intelligence]
default_model = "{model}"

[agent]
default_agent = "simple"

[nico]
enabled = true
assistant_name = "NICO"
local_only = true
default_model = "{model}"
mobile_enabled = false
"""


class NicoInstallError(RuntimeError):
    """Raised when an install step cannot be performed safely."""


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def install_root() -> Path:
    """Return the directory that holds the shim and service wrapper."""
    configured = os.environ.get("NICO_INSTALL_ROOT", "").strip()
    if configured:
        return Path(configured).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "NICO"
    return Path.home() / ".local" / "share" / "nico"


def startup_dir() -> Path:
    """Return the per-user startup directory for this platform."""
    if os.name == "nt":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return (
            Path(appdata)
            / "Microsoft"
            / "Windows"
            / "Start Menu"
            / "Programs"
            / "Startup"
        )
    return Path.home() / ".config" / "autostart"


def _graphical_session() -> bool:
    """Whether an XDG autostart entry could actually run on this host.

    A headless server has no display and no session bus, so the entry would be
    written and then never executed. systemd (or launchd) is the supported
    mechanism there.
    """
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        return True
    return os.environ.get("XDG_SESSION_TYPE", "").lower() in {"x11", "wayland"}


@dataclass(frozen=True, slots=True)
class InstallPaths:
    """Every path the installer touches, resolved once."""

    root: Path
    data_home: Path
    bin_dir: Path
    startup: Path
    task_name: str = TASK_NAME

    @property
    def shim(self) -> Path:
        return self.bin_dir / ("nico.cmd" if os.name == "nt" else "nico")

    @property
    def service_wrapper(self) -> Path:
        return self.bin_dir / SERVICE_WRAPPER

    @property
    def startup_entry(self) -> Path:
        return self.startup / (STARTUP_ENTRY if os.name == "nt" else "nico.desktop")

    @property
    def config_path(self) -> Path:
        # Must be the same file load_config() reads: an explicit
        # OPENJARVIS_CONFIG overrides the data directory, and a status report
        # that inspected a different file would contradict `nico health`.
        configured = os.environ.get("OPENJARVIS_CONFIG")
        if configured:
            return Path(configured).expanduser().resolve()
        return self.data_home / "config.toml"

    @property
    def log_path(self) -> Path:
        return self.data_home / "logs" / "server.log"

    @property
    def console_log_path(self) -> Path:
        """Startup output that precedes the server's rotating log handler."""
        return self.data_home / "logs" / "service.console.log"

    def to_dict(self) -> Dict[str, str]:
        return {
            "root": str(self.root),
            "data_home": str(self.data_home),
            "bin_dir": str(self.bin_dir),
            "shim": str(self.shim),
            "service_wrapper": str(self.service_wrapper),
            "startup_entry": str(self.startup_entry),
            "config": str(self.config_path),
            "log": str(self.log_path),
            "console_log": str(self.console_log_path),
            "task_name": self.task_name,
        }


def resolve_paths() -> InstallPaths:
    root = install_root()
    return InstallPaths(
        root=root,
        data_home=Path(get_config_dir()),
        bin_dir=root / "bin",
        startup=startup_dir(),
    )


# ---------------------------------------------------------------------------
# Command runner
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CommandResult:
    argv: Sequence[str]
    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def detail(self, limit: int = 300) -> str:
        text = (self.stderr or self.stdout or "").strip()
        return text[:limit]


def run_command(
    argv: Sequence[str], *, timeout: Optional[float] = 30.0
) -> CommandResult:
    """Run one command, never raising for a non-zero exit."""
    try:
        completed = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return CommandResult(argv=argv, returncode=127, stderr="command not found")
    except subprocess.TimeoutExpired:
        return CommandResult(argv=argv, returncode=124, stderr="timed out")
    return CommandResult(
        argv=argv,
        returncode=completed.returncode,
        stdout=completed.stdout or "",
        stderr=completed.stderr or "",
    )


CommandRunner = Callable[..., CommandResult]


# ---------------------------------------------------------------------------
# Prerequisites
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Check:
    key: str
    label: str
    status: str
    detail: str = ""
    remedy: str = ""

    def to_dict(self) -> Dict[str, str]:
        return {
            "key": self.key,
            "label": self.label,
            "status": self.status,
            "detail": self.detail,
            "remedy": self.remedy,
        }


@dataclass(slots=True)
class ActionResult:
    key: str
    status: str
    detail: str = ""
    command: Sequence[str] = field(default_factory=tuple)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "status": self.status,
            "detail": self.detail,
            "command": list(self.command),
        }


def probe_ollama(
    host: str = "http://localhost:11434",
    *,
    timeout: float = 1.5,
) -> tuple[bool, List[str], str]:
    """Return ``(reachable, model_names, error)`` for the local Ollama."""
    import urllib.error
    import urllib.request

    url = host.rstrip("/") + "/api/tags"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, [], str(exc)
    models = [
        str(item.get("name") or item.get("model") or "")
        for item in (payload.get("models") or [])
        if isinstance(item, dict)
    ]
    return True, [name for name in models if name], ""


def _model_present(models: Sequence[str], wanted: str) -> bool:
    target = wanted.strip().lower()
    if not target:
        return False
    for name in models:
        candidate = name.strip().lower()
        if candidate == target:
            return True
        # Ollama lists "qwen2.5:3b" as "qwen2.5:3b" but "llama3" as "llama3:latest".
        if ":" not in target and candidate == f"{target}:latest":
            return True
        if ":" not in candidate and target == f"{candidate}:latest":
            return True
    return False


class Installer:
    """Checks, provisioning and removal for one NICO installation."""

    def __init__(
        self,
        paths: Optional[InstallPaths] = None,
        *,
        config: Any = None,
        runner: Optional[CommandRunner] = None,
        which: Callable[[str], Optional[str]] = shutil.which,
        ollama_probe: Callable[[], tuple[bool, List[str], str]] = probe_ollama,
        env: Optional[Dict[str, str]] = None,
        executable: Optional[str] = None,
        platform: Optional[str] = None,
    ) -> None:
        self._paths = paths or resolve_paths()
        self._config = config
        self._run = runner or run_command
        self._which = which
        self._probe = ollama_probe
        self._env = dict(os.environ if env is None else env)
        self._executable = _nico_executable() if executable is None else executable
        self._platform = platform or ("nt" if os.name == "nt" else "posix")

    @property
    def paths(self) -> InstallPaths:
        return self._paths

    def _config_value(self, name: str, default: Any = "") -> Any:
        nico = getattr(self._config, "nico", None) if self._config else None
        return getattr(nico, name, default) if nico is not None else default

    def _intelligence_model(self, default: str = "qwen2.5:3b") -> str:
        nico = getattr(self._config, "nico", None) if self._config else None
        intelligence = (
            getattr(self._config, "intelligence", None) if self._config else None
        )
        return str(
            getattr(nico, "default_model", "")
            or getattr(intelligence, "default_model", "")
            or default
        )

    # -- checks ------------------------------------------------------------

    def checks(
        self,
        *,
        model: str = "",
        service: bool = False,
        supervision: Optional[Dict[str, Any]] = None,
        facts: Optional[Any] = None,
    ) -> List[Check]:
        paths = self._paths
        wanted = model.strip() or self._intelligence_model()
        check_list: List[Check] = []

        check_list.append(
            Check(
                "python",
                "Python interpreter",
                "ok" if sys.version_info >= (3, 11) else "blocked",
                f"{sys.version.split()[0]} at {sys.executable}",
                "" if sys.version_info >= (3, 11) else "Install Python 3.11-3.13.",
            )
        )

        uv = self._which("uv")
        if not uv:
            check_list.append(
                Check(
                    "uv",
                    "uv package manager",
                    "missing",
                    "not on PATH",
                    "Install uv: https://astral.sh/uv "
                    "(or `winget install astral-sh.uv`).",
                )
            )
        else:
            version = self._run([uv, "--version"], timeout=10.0)
            check_list.append(
                Check(
                    "uv",
                    "uv package manager",
                    "ok" if version.ok else "error",
                    version.detail(120) or uv,
                    "" if version.ok else "Reinstall uv and retry.",
                )
            )

        ollama_cli = self._which("ollama")
        check_list.append(
            Check(
                "ollama-cli",
                "Ollama CLI",
                "ok" if ollama_cli else "missing",
                ollama_cli or "not on PATH",
                "" if ollama_cli else "Install from https://ollama.com/download.",
            )
        )

        reachable, models, error = self._probe()
        check_list.append(
            Check(
                "ollama-service",
                "Ollama service",
                "ok" if reachable else "missing",
                f"reachable ({len(models)} model(s))" if reachable else error,
                ""
                if reachable
                else "Start it with `ollama serve` (or launch the Ollama app).",
            )
        )
        if reachable:
            present = _model_present(models, wanted)
            check_list.append(
                Check(
                    "model",
                    f"Model {wanted}",
                    "ok" if present else "missing",
                    "installed" if present else "not in the Ollama model list",
                    "" if present else f"Run `ollama pull {wanted}`.",
                )
            )
        else:
            check_list.append(
                Check(
                    "model",
                    f"Model {wanted}",
                    "blocked",
                    "cannot verify until Ollama is reachable",
                    f"Start Ollama, then `ollama pull {wanted}`.",
                )
            )

        # One shared source of truth: the same facts `nico health` reports.
        # A configured-but-disabled profile is not a missing file, and neither
        # is a file that exists but contains invalid NICO settings.
        from openjarvis.nico.status import read_config_facts

        config_facts = (
            facts if facts is not None else read_config_facts(paths.config_path)
        )
        check_list.append(_config_check(config_facts))

        writable = _writable(paths.data_home)
        check_list.append(
            Check(
                "data",
                "Data directory",
                "ok" if writable else "blocked",
                str(paths.data_home),
                "" if writable else "Fix permissions or set OPENJARVIS_HOME elsewhere.",
            )
        )

        from openjarvis.nico.backup import available_ciphers

        ciphers = [name for name, ready in available_ciphers().items() if ready]
        # DPAPI is a Windows-only cipher. Telling a Linux owner to "use Windows
        # DPAPI" names a fallback their machine does not have; there the extra
        # (AES-256-GCM) is the only way to encrypt a backup at all.
        if self._platform == "nt":
            encryption_remedy = (
                "Install the security-signing extra for portable AES-256-GCM, "
                "or omit the passphrase to use Windows DPAPI."
            )
        else:
            encryption_remedy = (
                "Install the security-signing extra for AES-256-GCM; this "
                "platform has no Windows DPAPI fallback, so a passphrase "
                "backup is the only way to encrypt one. Run: "
                "uv sync --extra security-signing"
            )
        check_list.append(
            Check(
                "encryption",
                "Backup encryption",
                "ok" if ciphers else "missing",
                ", ".join(ciphers) if ciphers else "no cipher available",
                "" if ciphers else encryption_remedy,
            )
        )

        check_list.append(
            Check(
                "shim",
                "`nico` command shim",
                "ok" if paths.shim.is_file() else "missing",
                str(paths.shim),
                "" if paths.shim.is_file() else "Run `nico install apply`.",
            )
        )

        # Registration is not survival: the task or startup entry can exist while
        # the watchdog is gone or out of restarts, so report the live process.
        check_list.append(
            self._supervision_check(
                self.supervision_status() if supervision is None else supervision
            )
        )

        if self._platform == "nt":
            check_list.append(self._service_check(required=service))
            check_list.append(
                Check(
                    "startup",
                    "Logon startup entry",
                    "ok" if paths.startup_entry.is_file() else "missing",
                    str(paths.startup_entry),
                    ""
                    if paths.startup_entry.is_file()
                    else "Optional: `nico install apply --startup`.",
                )
            )
        else:
            check_list.append(
                Check(
                    "service",
                    "Service registration",
                    "skipped",
                    "systemd/launchd units ship in deploy/",
                    "Use `deploy/systemd/openjarvis.service` or the launchd plist.",
                )
            )
            check_list.append(
                Check(
                    "startup",
                    "Logon startup entry",
                    "skipped",
                    "headless session: an XDG autostart entry would not run"
                    if not _graphical_session()
                    else "not managed on this platform",
                    "Use `deploy/systemd/openjarvis.service` or the launchd plist.",
                )
            )

        return check_list

    def supervision_status(self) -> Dict[str, Any]:
        """Report the detached watchdog without starting or stopping anything."""
        from openjarvis.nico.recovery import (
            DEFAULT_BUDGET_WINDOW,
            DEFAULT_JOURNAL,
            DEFAULT_MAX_RESTARTS,
            recent_restarts,
            watchdog_state,
        )

        try:
            state = watchdog_state()
        except Exception:  # pragma: no cover - damaged state must not break status
            logger.debug("Could not read the watchdog state", exc_info=True)
            return {"running": False}
        if state is None:
            return {"running": False}
        window = float(state.get("budget_window", DEFAULT_BUDGET_WINDOW) or 0.0)
        maximum = int(state.get("max_restarts", DEFAULT_MAX_RESTARTS) or 0)
        journal = Path(str(state.get("journal") or DEFAULT_JOURNAL))
        spent = 0
        if window > 0:
            try:
                spent = recent_restarts(journal, window_seconds=window)
            except OSError:  # pragma: no cover - unreadable journal
                logger.debug("Could not read the watchdog journal", exc_info=True)
        return {
            "running": True,
            "pid": state.get("pid"),
            "url": str(state.get("url") or ""),
            "interval": state.get("interval"),
            "max_restarts": maximum,
            "budget_window": window,
            "restarts_in_window": spent,
            "journal": str(journal),
        }

    def _supervision_check(self, supervision: Dict[str, Any]) -> Check:
        if not supervision.get("running"):
            return Check(
                "supervision",
                "Crash recovery watchdog",
                "skipped",
                "not running",
                "Optional: `nico watchdog start`, or `nico install apply "
                "--startup` so it starts at logon.",
            )
        spent = int(supervision.get("restarts_in_window") or 0)
        maximum = int(supervision.get("max_restarts") or 0)
        if not supervision.get("budget_window"):
            detail = "budget history disabled"
        elif spent >= maximum:
            detail = f"restart budget exhausted ({spent}/{maximum})"
        else:
            detail = f"{spent} of {maximum} restarts spent"
        return Check(
            "supervision",
            "Crash recovery watchdog",
            "ok",
            f"PID {supervision.get('pid')} on "
            f"{supervision.get('url') or 'unknown URL'}, {detail}",
            "",
        )

    def _service_check(self, *, required: bool = False) -> Check:
        result = self._run(
            ["schtasks", "/Query", "/TN", self._paths.task_name, "/FO", "LIST"],
            timeout=15.0,
        )
        registered = result.ok
        return Check(
            "service",
            f"Logon task '{self._paths.task_name}'",
            "ok" if registered else ("missing" if required else "skipped"),
            "registered" if registered else "not registered",
            ""
            if registered
            else "Optional: `nico install apply --service` (per-user, no admin).",
        )

    def status(self, *, model: str = "") -> Dict[str, Any]:
        import openjarvis
        from openjarvis.nico.status import (
            Requirement,
            evaluate_status,
            read_config_facts,
        )

        facts = read_config_facts(self._paths.config_path)
        supervision = self.supervision_status()
        checks = self.checks(model=model, supervision=supervision, facts=facts)
        required = {"python", "uv", "ollama-service", "model", "config", "data"}
        requirements = [
            Requirement(
                key=check.key,
                label=check.label,
                ok=check.status in {"ok", "skipped"},
                required=check.key in required,
                detail=check.detail,
                remedy=check.remedy,
            )
            for check in checks
        ]
        service_registered = next(
            (check.status == "ok" for check in checks if check.key == "service"),
            False,
        )
        startup_installed = self._paths.startup_entry.is_file()
        installation = {
            "shim": self._paths.shim.is_file(),
            "service_wrapper": self._paths.service_wrapper.is_file(),
            "service_registered": service_registered,
            "startup_entry": startup_installed,
        }
        installation["installed"] = bool(installation["shim"])
        runtime = {
            "running": bool(supervision.get("running")),
            "pid": supervision.get("pid"),
            "url": str(supervision.get("url") or ""),
        }
        state = evaluate_status(
            facts,
            requirements,
            installation=installation,
            runtime=runtime,
        )
        return {
            "version": getattr(openjarvis, "__version__", ""),
            "paths": self._paths.to_dict(),
            "checks": [check.to_dict() for check in checks],
            "ready": state.ready,
            "state": state.state,
            "explanation": state.explain(),
            "config": facts.to_dict(),
            "service_registered": service_registered,
            "startup_installed": startup_installed,
            "supervision": supervision,
        }

    # -- provisioning ------------------------------------------------------

    def write_config(self, *, model: str = "", force: bool = False) -> ActionResult:
        target = self._paths.config_path
        chosen = model.strip() or self._intelligence_model()
        if target.exists() and not force:
            return ActionResult(
                "config", "skipped", f"{target} already exists (use --force to replace)"
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_MINIMAL_CONFIG.format(model=chosen), encoding="utf-8")
        try:
            os.chmod(target, 0o600)
        except OSError:  # pragma: no cover - Windows best effort
            pass
        return ActionResult("config", "ok", f"wrote {target} for {chosen}")

    def _shim_body(self) -> str:
        if not self._executable:
            raise NicoInstallError(
                "Could not find the NICO entry point next to this interpreter. "
                "Run the installer through the project's virtual environment."
            )
        if self._platform == "nt":
            return f'@echo off\r\nsetlocal\r\n"{self._executable}" %*\r\n'
        return f'#!/bin/sh\nexec "{self._executable}" "$@"\n'

    def install_shim(self, *, force: bool = False) -> ActionResult:
        target = self._paths.shim
        if target.exists() and not force:
            return ActionResult("shim", "skipped", f"{target} already exists")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self._shim_body(), encoding="utf-8", newline="")
        if self._platform != "nt":
            try:
                os.chmod(target, 0o755)
            except OSError:  # pragma: no cover
                pass
        return ActionResult("shim", "ok", f"wrote {target}")

    def add_to_path(self) -> ActionResult:
        """Add the shim directory to the user PATH (Windows only, no admin)."""
        if self._platform != "nt":
            return ActionResult(
                "path",
                "skipped",
                f"add {self._paths.bin_dir} to PATH in your shell profile",
            )
        current = _read_user_path()
        entries = [_expand(entry) for entry in current.split(";") if entry.strip()]
        wanted = str(self._paths.bin_dir)
        normalised = wanted.rstrip("\\/").lower()
        if any(entry.rstrip("\\/").lower() == normalised for entry in entries):
            return ActionResult("path", "skipped", f"{wanted} already on the user PATH")
        updated = current.rstrip(";")
        updated = f"{updated};{wanted}" if updated else wanted
        _write_user_path(updated)
        return ActionResult(
            "path", "ok", f"added {wanted} to the user PATH (open a new terminal)"
        )

    def supervision_command(self) -> List[str]:
        """The logon task's command: the watchdog, not a bare `serve`.

        Running `serve` directly means nothing restarts it when it dies, so a
        reboot would end crash recovery until someone noticed. The watchdog
        launches the server on this address and heals it afterwards.
        """
        host, port = DEFAULT_SERVICE_HOST, DEFAULT_SERVICE_PORT
        url = f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
        return [str(self._executable or "nico"), "watchdog", "--url", url]

    def _wrapper_body(self) -> str:
        """The logon task's wrapper, with bounded log growth.

        The server writes its application and access logs through a rotating
        handler. This wrapper only captures what happens before that handler
        exists (the banner, an import failure, a crash), and rotates that
        capture at every start. ``move`` failing because a previous process
        still holds the file is the expected Windows outcome and is left
        alone rather than truncating a live log.
        """
        self._paths.log_path.parent.mkdir(parents=True, exist_ok=True)
        command = " ".join(f'"{part}"' for part in self.supervision_command())
        log = str(self._paths.console_log_path)
        if self._platform == "nt":
            return (
                "@echo off\r\n"
                "setlocal\r\n"
                f'set "LOG={log}"\r\n'
                'if exist "%LOG%" for %%A in ("%LOG%") do '
                f"if %%~zA GEQ {SERVICE_LOG_MAX_BYTES} (\r\n"
                '  if exist "%LOG%.3" del /q "%LOG%.3"\r\n'
                '  if exist "%LOG%.2" move /y "%LOG%.2" "%LOG%.3" >nul 2>&1\r\n'
                '  if exist "%LOG%.1" move /y "%LOG%.1" "%LOG%.2" >nul 2>&1\r\n'
                '  move /y "%LOG%" "%LOG%.1" >nul 2>&1\r\n'
                ")\r\n"
                f'{command} >> "%LOG%" 2>&1\r\n'
            )
        # POSIX installs rotate the same capture through the same helper.
        return (
            "#!/bin/sh\n"
            f'LOG="{log}"\n'
            f'if [ -f "$LOG" ] && [ "$(wc -c < "$LOG")" \
-ge {SERVICE_LOG_MAX_BYTES} ]; then\n'
            '  rm -f "$LOG.3"\n'
            '  [ -f "$LOG.2" ] && mv "$LOG.2" "$LOG.3"\n'
            '  [ -f "$LOG.1" ] && mv "$LOG.1" "$LOG.2"\n'
            '  mv "$LOG" "$LOG.1"\n'
            "fi\n"
            f'{command} >> "$LOG" 2>&1\n'
        )

    def install_service(self, *, dry_run: bool = False) -> ActionResult:
        if self._platform != "nt":
            if dry_run:
                return ActionResult(
                    "service", "skipped", "not managed on this platform"
                )
            raise NicoInstallError(
                "Only the Windows logon task is managed here; use the shipped "
                "systemd unit or launchd plist on this platform."
            )
        wrapper = self._paths.service_wrapper
        wrapper.parent.mkdir(parents=True, exist_ok=True)
        if not dry_run:
            wrapper.write_text(self._wrapper_body(), encoding="utf-8", newline="")
        argv = [
            "schtasks",
            "/Create",
            "/F",
            "/SC",
            "ONLOGON",
            "/TN",
            self._paths.task_name,
            "/TR",
            f'"{wrapper}"',
            "/RL",
            "LIMITED",
        ]
        if dry_run:
            return ActionResult("service", "planned", "per-user logon task", argv)
        result = self._run(argv, timeout=30.0)
        if not result.ok:
            return ActionResult(
                "service", "failed", result.detail() or "schtasks failed", argv
            )
        return ActionResult(
            "service", "ok", f"registered '{self._paths.task_name}'", argv
        )

    def remove_service(self, *, dry_run: bool = False) -> ActionResult:
        if self._platform != "nt":
            return ActionResult("service", "skipped", "no managed task here")
        argv = ["schtasks", "/Delete", "/F", "/TN", self._paths.task_name]
        if dry_run:
            return ActionResult("service", "planned", "remove the logon task", argv)
        result = self._run(argv, timeout=30.0)
        if not result.ok:
            return ActionResult("service", "skipped", "task was not registered", argv)
        return ActionResult("service", "ok", "removed the logon task", argv)

    def _startup_body(self) -> str:
        # Same supervisor as the logon task: a bare `serve` here would come back
        # after logon but never be restarted if it died.
        command = " ".join(f'"{part}"' for part in self.supervision_command())
        if self._platform == "nt":
            # `start` returns immediately, so logon is not blocked by the
            # watchdog, which runs until shutdown.
            return f'@echo off\r\nstart "" {command}\r\n'
        return (
            "[Desktop Entry]\nType=Application\nName=NICO\n"
            f"Exec={command}\nX-GNOME-Autostart-enabled=true\n"
        )

    def install_startup(self, *, dry_run: bool = False) -> ActionResult:
        target = self._paths.startup_entry
        if self._platform != "nt" and not _graphical_session():
            # Reporting "ok" for an entry that can never run would tell a
            # headless server owner they have boot persistence when they do not.
            return ActionResult(
                "startup",
                "skipped",
                "no graphical session: an XDG autostart entry would never run "
                "here; enable deploy/systemd/openjarvis.service (or the launchd "
                "plist) instead",
            )
        body = self._startup_body()
        if dry_run:
            return ActionResult("startup", "planned", f"write {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8", newline="")
        return ActionResult("startup", "ok", f"wrote {target}")

    def remove_startup(self, *, dry_run: bool = False) -> ActionResult:
        target = self._paths.startup_entry
        if dry_run:
            return ActionResult("startup", "planned", f"remove {target}")
        if not target.exists():
            return ActionResult("startup", "skipped", "no startup entry")
        target.unlink()
        return ActionResult("startup", "ok", f"removed {target}")

    def pull_model(self, model: str = "", *, dry_run: bool = False) -> ActionResult:
        chosen = model.strip() or self._intelligence_model()
        argv = ["ollama", "pull", chosen]
        if dry_run:
            return ActionResult("model", "planned", f"pull {chosen}", argv)
        result = self._run(argv, timeout=None)
        if not result.ok:
            return ActionResult(
                "model", "failed", result.detail() or "ollama pull failed", argv
            )
        return ActionResult("model", "ok", f"pulled {chosen}", argv)

    def apply(
        self,
        *,
        model: str = "",
        force: bool = False,
        service: bool = False,
        startup: bool = False,
        pull: bool = False,
        add_path: bool = False,
        dry_run: bool = False,
    ) -> List[ActionResult]:
        """Run the requested provisioning steps, in dependency order."""
        results: List[ActionResult] = []
        if dry_run:
            results.append(
                ActionResult("config", "planned", f"write {self._paths.config_path}")
            )
            results.append(ActionResult("shim", "planned", f"write {self._paths.shim}"))
            if pull:
                results.append(self.pull_model(model, dry_run=True))
            if startup:
                results.append(self.install_startup(dry_run=True))
            if service:
                results.append(self.install_service(dry_run=True))
            if add_path:
                results.append(
                    ActionResult(
                        "path", "planned", f"add {self._paths.bin_dir} to the user PATH"
                    )
                )
            return results

        results.append(self.write_config(model=model, force=force))
        results.append(self.install_shim(force=force))
        if add_path:
            results.append(self.add_to_path())
        if pull:
            results.append(self.pull_model(model))
        if startup:
            results.append(self.install_startup())
        if service:
            results.append(self.install_service())
        return results

    # -- removal -----------------------------------------------------------

    def uninstall(
        self,
        *,
        purge: bool = False,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Remove the shim, service and startup entry; data only with *purge*."""
        actions = [
            self.remove_service(dry_run=dry_run),
            self.remove_startup(dry_run=dry_run),
        ]
        shim = self._paths.shim
        if dry_run:
            actions.append(
                ActionResult("shim", "planned", f"remove {shim} and the wrapper")
            )
        else:
            removed: List[str] = []
            for path in (shim, self._paths.service_wrapper):
                if path.exists():
                    path.unlink()
                    removed.append(str(path))
            try:
                self._paths.bin_dir.rmdir()
            except OSError:
                pass
            actions.append(
                ActionResult(
                    "shim",
                    "ok" if removed else "skipped",
                    ", ".join(removed) if removed else "no shim installed",
                )
            )

        purged = False
        data_detail = "kept (pass --purge to delete NICO state)"
        if purge:
            target = self._paths.data_home
            reason = unsafe_data_reason(target)
            if reason:
                actions.append(
                    ActionResult("data", "blocked", f"refusing to delete: {reason}")
                )
                data_detail = f"refusing: {reason}"
            elif dry_run:
                actions.append(ActionResult("data", "planned", f"delete {target}"))
                data_detail = f"would delete {target}"
            else:
                release_state_handles()
                try:
                    shutil.rmtree(target)
                except OSError as exc:
                    actions.append(
                        ActionResult(
                            "data",
                            "blocked",
                            f"could not delete {target}: {exc}",
                        )
                    )
                    data_detail = f"could not delete: {exc}"
                else:
                    purged = True
                    actions.append(ActionResult("data", "ok", f"deleted {target}"))
                    data_detail = f"deleted {target}"

        return {
            "actions": [action.to_dict() for action in actions],
            "purged": purged,
            "data": data_detail,
            "paths": self._paths.to_dict(),
        }

    # -- update ------------------------------------------------------------

    def update(self, *, apply: bool = False, dry_run: bool = False) -> Dict[str, Any]:
        """Report the checkout version, and optionally pull and resync."""
        repo = Path(__file__).resolve().parents[3]
        git_dir = repo / ".git"
        commands: List[Dict[str, Any]] = []
        if not git_dir.exists():
            return {
                "installed": "not a git checkout",
                "repo": str(repo),
                "steps": [],
                "applied": False,
            }
        head = self._run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"])
        status = self._run(["git", "-C", str(repo), "status", "--porcelain"])
        dirty = bool((status.stdout or "").strip())
        # Both steps must target the reported checkout. `uv sync` alone would
        # resync whatever directory the caller happens to be in.
        steps = [
            ["git", "-C", str(repo), "pull", "--ff-only"],
            ["uv", "sync", "--project", str(repo)],
        ]
        if dry_run or not apply:
            return {
                "installed": (head.stdout or "").strip() or "unknown",
                "repo": str(repo),
                "dirty": dirty,
                "steps": [{"command": step, "status": "planned"} for step in steps],
                "applied": False,
            }
        if dirty:
            raise NicoInstallError(
                "The checkout has uncommitted changes; commit or stash them before "
                "updating so `git pull --ff-only` cannot mix them."
            )
        for step in steps:
            result = self._run(step, timeout=None)
            commands.append(
                {
                    "command": step,
                    "status": "ok" if result.ok else "failed",
                    "detail": "" if result.ok else result.detail(),
                }
            )
            if not result.ok:
                break
        return {
            "installed": (head.stdout or "").strip() or "unknown",
            "repo": str(repo),
            "dirty": dirty,
            "steps": commands,
            "applied": all(step["status"] == "ok" for step in commands),
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _nico_executable() -> str:
    """Return the console script for this environment, or an empty string."""
    candidates = (
        "nico.exe",
        "nico",
        "nico.cmd",
    )
    base = Path(sys.executable).parent
    for name in candidates:
        candidate = base / name
        if candidate.is_file():
            return str(candidate)
    return ""


def _writable(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".nico-write-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def release_state_handles() -> None:
    """Close process-wide state so Windows can unlink the database files.

    Loading a NICO profile installs the permission gateway, which keeps the
    approvals database open (and its audit logger keeps ``audit.db`` open).
    ``uninstall --purge`` may run in that same process, so both are closed
    first; failure here is reported by the delete itself, never hidden.
    """
    try:
        from openjarvis.security.permission_gateway import (
            get_default_gateway,
            reset_default_gateway,
        )
    except Exception:  # pragma: no cover - gateway is a core dependency
        return
    gateway = get_default_gateway()
    if gateway is not None:
        close = getattr(getattr(gateway, "_audit", None), "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # pragma: no cover - best effort
                logger.debug("Could not close the audit logger", exc_info=True)
    try:
        reset_default_gateway()
    except Exception:  # pragma: no cover - best effort
        logger.debug("Could not close the permission gateway", exc_info=True)
    gc.collect()


def unsafe_data_reason(path: Path) -> str:
    """Return why *path* must not be deleted, or an empty string when safe."""
    try:
        resolved = path.expanduser().resolve()
    except OSError as exc:  # pragma: no cover - defensive
        return f"cannot resolve path ({exc})"
    home = Path.home().resolve()
    if resolved == home:
        return "that is your home directory"
    if resolved.parent == resolved:
        return "that is a drive or filesystem root"
    if len(resolved.parts) < 3:
        return "that path is too close to the filesystem root"
    if not resolved.exists():
        return "the directory does not exist"
    if not any((resolved / marker).exists() for marker in _OWNED_MARKERS):
        return "the directory does not contain NICO state"
    return ""


def _expand(value: str) -> str:
    return os.path.expandvars(os.path.expanduser(value))


def _read_user_path() -> str:
    if os.name != "nt":  # pragma: no cover - guarded by callers
        return ""
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_READ
        ) as key:
            value, _ = winreg.QueryValueEx(key, "Path")
            return str(value or "")
    except FileNotFoundError:
        return ""


def _write_user_path(value: str) -> None:
    if os.name != "nt":  # pragma: no cover - guarded by callers
        return
    import winreg

    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_SET_VALUE
    ) as key:
        winreg.SetValueEx(key, "Path", 0, winreg.REG_EXPAND_SZ, value)


def format_report(payload: Dict[str, Any]) -> str:
    """Render a ``status`` payload as plain text for the CLI."""
    lines = [f"NICO {payload.get('version') or ''}".rstrip()]
    for item in payload.get("checks", []):
        lines.append(
            f"  [{item['status']:>7}] {item['label']}: {item['detail']}"
            + (f"  -> {item['remedy']}" if item.get("remedy") else "")
        )
    if payload.get("explanation"):
        lines.append(f"  state: {payload.get('state')} — {payload['explanation']}")
    lines.append(
        "  ready: " + ("yes" if payload.get("ready") else "no — see the remedies above")
    )
    return "\n".join(lines)


def _config_check(facts: Any) -> "Check":
    """Describe the NICO configuration from shared facts, never by guessing."""
    path = str(facts.path) if facts.path is not None else "(no config path)"
    remedy = "Run `nico install apply` to write a local-first config."
    if not facts.exists:
        return Check(
            "config", "NICO configuration", "missing", f"{path} (missing)", remedy
        )
    if not facts.parses or facts.error:
        return Check(
            "config",
            "NICO configuration",
            "error",
            f"{path}: {facts.error or 'cannot be parsed'}",
            "Fix the TOML syntax, then run `nico doctor`.",
        )
    if not facts.section_present:
        return Check(
            "config",
            "NICO configuration",
            "missing",
            f"{path} has no [nico] section",
            remedy,
        )
    if facts.problems:
        return Check(
            "config",
            "NICO configuration",
            "error",
            f"{path}: " + "; ".join(facts.problems),
            "Fix the listed NICO settings, then run `nico doctor`.",
        )
    if not facts.profile_enabled:
        detail = f"{path} ([nico] enabled is not set"
        if facts.identity_active:
            detail += "; only the `nico` command identity loads the profile"
        detail += ")"
        return Check(
            "config",
            "NICO configuration",
            "missing",
            detail,
            "Set [nico] enabled = true, or run `nico install apply`.",
        )
    detail = f"{path} ([nico] enabled)"
    if facts.security_profile:
        detail += f", security.profile={facts.security_profile}"
    return Check("config", "NICO configuration", "ok", detail)


def timestamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


__all__ = [
    "ActionResult",
    "Check",
    "CommandResult",
    "DEFAULT_SERVICE_HOST",
    "DEFAULT_SERVICE_PORT",
    "InstallPaths",
    "Installer",
    "NicoInstallError",
    "TASK_NAME",
    "format_report",
    "install_root",
    "probe_ollama",
    "release_state_handles",
    "resolve_paths",
    "run_command",
    "startup_dir",
    "unsafe_data_reason",
]
