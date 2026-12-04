"""Install, inspect and remove NICO's systemd units on Linux.

The three units live in ``deploy/systemd``; until now the only way to deploy
them was a stack of ``sudo`` commands copied out of the documentation. This
module is that deployment step: it creates the service user, the directories
and the environment file, copies the units, enables them, and can take the
units back off again.

Guarantees:

- Nothing is installed off Linux, and nothing is changed without root. A dry
  run changes nothing and needs no privileges.
- An existing ``/etc/openjarvis/env`` is never rewritten: the API key and the
  backup passphrase in it are the owner's secrets, not something an installer
  may rotate. A missing file is created 0600 (root-only) with a new key.
- ``systemctl enable`` is not ``systemctl start``: the server and the timer
  start only with ``start=True`` (``jarvis systemd install --start``).
- The code the service executes (the checkout and ``.venv``) is root-owned and
  not group/other writable, so a compromised server cannot persist by
  rewriting the binary it runs. The state directory stays writable by the
  service user, which is the only place the server needs to write.
- Removal deletes the unit files and their ``systemctl enable`` symlinks only.
  It never deletes ``/etc/openjarvis/env``, the checkout, the service user or
  any SQLite database, log, TLS key or backup under the install root.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from openjarvis.nico.installer import ActionResult, CommandResult, run_command

SERVICE_USER = "openjarvis"
SERVICE_GROUP = "openjarvis"
# A service account without a login shell: the server is started by systemd,
# nobody logs in as it.
NO_LOGIN_SHELL = "/usr/sbin/nologin"

SERVER_UNIT = "openjarvis.service"
BACKUP_SERVICE_UNIT = "openjarvis-backup.service"
BACKUP_TIMER_UNIT = "openjarvis-backup.timer"
UNIT_FILES = (SERVER_UNIT, BACKUP_SERVICE_UNIT, BACKUP_TIMER_UNIT)

# The oneshot backup service is started by the timer through ``Unit=``; it is
# installed but not enabled, because its own ``[Install]`` target would add a
# second, boot-time wake-up beside the timer.
ENABLED_UNITS = (SERVER_UNIT, BACKUP_TIMER_UNIT)
ENABLED_BY = {
    SERVER_UNIT: "multi-user.target.wants",
    BACKUP_TIMER_UNIT: "timers.target.wants",
}

# Directories under the install root that hold code the service executes.
# ``chown -R root:root`` makes them unwritable for the service user; the state
# directory (``.openjarvis``) is deliberately absent from this list.
CODE_PATHS = (
    ".venv",
    "src",
    "deploy",
    "frontend",
    "rust",
    "scripts",
    "pyproject.toml",
    "uv.lock",
)
STATE_DIR = ".openjarvis"

CONTROL_ACTIONS = ("start", "stop", "restart")


class SystemdError(RuntimeError):
    """Raised when a systemd deployment step cannot be performed safely."""


@dataclass(frozen=True, slots=True)
class SystemdPaths:
    """Where a Linux host keeps each piece of the systemd deployment.

    ``prefix`` exists so the install/remove workflow can be exercised against
    a temporary directory in tests; it is ``/`` on a real host.
    """

    prefix: Path = Path("/")
    source: Path = field(
        default_factory=lambda: (
            Path(__file__).resolve().parents[3] / "deploy" / "systemd"
        )
    )

    @property
    def unit_dir(self) -> Path:
        """The directory systemd reads unit files from."""
        return self.prefix / "etc" / "systemd" / "system"

    @property
    def etc_dir(self) -> Path:
        """The directory that holds the environment file."""
        return self.prefix / "etc" / "openjarvis"

    @property
    def env_file(self) -> Path:
        """The ``EnvironmentFile=`` both units read."""
        return self.etc_dir / "env"

    @property
    def install_dir(self) -> Path:
        """The checkout, the virtual environment and the state home."""
        return self.prefix / "opt" / "openjarvis"

    @property
    def executable(self) -> Path:
        """The ``jarvis`` binary the units' ``ExecStart`` runs."""
        return self.install_dir / ".venv" / "bin" / "jarvis"

    def to_dict(self) -> Dict[str, str]:
        return {
            "unit_dir": str(self.unit_dir),
            "source": str(self.source),
            "env_file": str(self.env_file),
            "install_dir": str(self.install_dir),
            "executable": str(self.executable),
        }


def _generate_api_key() -> str:
    """Create an API key in the same format as ``jarvis auth create-key``."""
    from openjarvis.server.auth_middleware import generate_api_key

    return generate_api_key()


def _default_euid() -> int:
    geteuid = getattr(os, "geteuid", None)
    return int(geteuid()) if geteuid is not None else 0


class SystemdServices:
    """Install, inspect, control or remove the shipped systemd units."""

    def __init__(
        self,
        *,
        paths: Optional[SystemdPaths] = None,
        runner: Callable[..., CommandResult] = run_command,
        platform: Optional[str] = None,
        key_factory: Callable[[], str] = _generate_api_key,
        euid: Optional[Callable[[], int]] = None,
    ) -> None:
        self._paths = paths if paths is not None else SystemdPaths()
        self._runner = runner
        self._platform = platform or ("nt" if os.name == "nt" else "posix")
        self._key_factory = key_factory
        self._euid = euid or _default_euid

    @property
    def paths(self) -> SystemdPaths:
        return self._paths

    # -- guards ------------------------------------------------------------

    def _require_linux(self) -> None:
        if self._platform != "posix":
            raise SystemdError(
                "the NICO systemd units are installed on Linux only; on this "
                "platform use `jarvis install apply --service` (Windows) or the "
                "launchd plist in deploy/launchd (macOS)."
            )

    def _require_root(self, *, dry_run: bool) -> None:
        self._require_linux()
        if dry_run:
            return
        if self._euid() != 0:
            raise SystemdError(
                "installing systemd services needs root: re-run this command "
                "with sudo, or use --dry-run to print the exact steps."
            )

    def _run(self, argv: Sequence[str]) -> CommandResult:
        return self._runner(list(argv))

    def _planned(self, key: str, argv: Sequence[str], detail: str) -> ActionResult:
        return ActionResult(key, "planned", detail, argv)

    # -- install -----------------------------------------------------------

    def install(self, *, dry_run: bool = False, start: bool = False) -> Dict[str, Any]:
        """Create the user, directories, env file and units, then enable them.

        Enabling starts nothing; ``start=True`` is what starts the server and
        the timer. ``dry_run`` writes nothing and prints the commands.
        """
        self._require_root(dry_run=dry_run)
        actions: List[ActionResult] = [
            self._install_user(dry_run=dry_run),
            self._install_root(dry_run=dry_run),
            self._protect_code(dry_run=dry_run),
            self._install_state(dry_run=dry_run),
            self._install_env(dry_run=dry_run),
            self._install_passphrase(),
            self._install_units(dry_run=dry_run),
            self._reload(dry_run=dry_run),
        ]

        # A unit that cannot start would be enabled into a restart loop until
        # StartLimitBurst stops it for good; report the missing binary and
        # leave the units disabled instead of pretending the install works.
        runtime = self._paths.executable.is_file()
        actions.append(
            ActionResult(
                "runtime",
                "ok" if runtime or dry_run else "blocked",
                (
                    f"{self._paths.executable} exists"
                    if runtime
                    else f"{self._paths.executable} is missing: run `uv sync "
                    "--extra server --extra security-signing` as root in "
                    f"{self._paths.install_dir}"
                ),
            )
        )
        if runtime or dry_run:
            actions.append(self._enable(dry_run=dry_run))
            if start:
                actions.append(self._control("start", dry_run=dry_run))
        else:
            actions.append(
                ActionResult(
                    "enable",
                    "skipped",
                    "the units are installed but not enabled until the server "
                    "binary exists",
                )
            )

        return {
            "actions": [action.to_dict() for action in actions],
            "changed": any(action.status == "ok" for action in actions),
            "started": bool(start) and runtime,
            "paths": self._paths.to_dict(),
        }

    def _user_exists(self) -> bool:
        return self._run(["id", "-u", SERVICE_USER]).ok

    def _group_exists(self) -> bool:
        return self._run(["getent", "group", SERVICE_GROUP]).ok

    def _install_user(self, *, dry_run: bool) -> ActionResult:
        if self._user_exists():
            return ActionResult(
                "user", "skipped", f"the {SERVICE_USER} user already exists"
            )
        if not self._group_exists() and not dry_run:
            group = self._run(["groupadd", "--system", SERVICE_GROUP])
            if not group.ok:
                return ActionResult(
                    "user",
                    "blocked",
                    group.detail() or f"could not create {SERVICE_GROUP}",
                    group.argv,
                )
        command = [
            "useradd",
            "--system",
            "--gid",
            SERVICE_GROUP,
            "--home-dir",
            str(self._paths.install_dir),
            "--no-create-home",
            "--shell",
            NO_LOGIN_SHELL,
            SERVICE_USER,
        ]
        if dry_run:
            return self._planned(
                "user",
                command,
                f"create the {SERVICE_USER} system user without a login shell",
            )
        result = self._run(command)
        if not result.ok:
            return ActionResult("user", "blocked", result.detail(), command)
        return ActionResult(
            "user",
            "ok",
            f"created {SERVICE_USER} with {SERVICE_GROUP} and no login shell",
            command,
        )

    def _install_root(self, *, dry_run: bool) -> ActionResult:
        target = self._paths.install_dir
        command = [
            "install",
            "-d",
            "-m",
            "0755",
            "-o",
            "root",
            "-g",
            "root",
            str(target),
        ]
        if dry_run:
            return self._planned("install-root", command, f"create {target}")
        existed = target.is_dir()
        result = self._run(command)
        if not result.ok:
            return ActionResult("install-root", "blocked", result.detail(), command)
        return ActionResult(
            "install-root",
            "skipped" if existed else "ok",
            f"{target} exists (0755, root-owned)",
            command,
        )

    def _protect_code(self, *, dry_run: bool) -> ActionResult:
        present = [
            self._paths.install_dir / name
            for name in CODE_PATHS
            if (self._paths.install_dir / name).exists()
        ]
        if not present:
            return ActionResult(
                "code",
                "skipped",
                f"no checkout under {self._paths.install_dir} to protect",
            )
        chown = ["chown", "-R", "root:root", *[str(path) for path in present]]
        chmod = ["chmod", "-R", "go-w", *[str(path) for path in present]]
        detail = (
            "root-own the checkout and .venv so the service user can run the "
            "server but not modify the code it executes"
        )
        if dry_run:
            return self._planned("code", chown, detail)
        owned = self._run(chown)
        if not owned.ok:
            return ActionResult("code", "blocked", owned.detail(), chown)
        mode = self._run(chmod)
        if not mode.ok:
            return ActionResult("code", "blocked", mode.detail(), chmod)
        return ActionResult("code", "ok", detail, chown)

    def _install_state(self, *, dry_run: bool) -> ActionResult:
        state = self._paths.install_dir / STATE_DIR
        # The state directory is created (and owned) after the code is made
        # root-owned, so it stays the one place the service user may write.
        command = [
            "install",
            "-d",
            "-m",
            "0700",
            "-o",
            SERVICE_USER,
            "-g",
            SERVICE_GROUP,
            str(state),
        ]
        if dry_run:
            return self._planned(
                "state", command, f"create {state}, owner-only for {SERVICE_USER}"
            )
        result = self._run(command)
        if not result.ok:
            return ActionResult("state", "blocked", result.detail(), command)
        for follow_up in (
            ["chown", "-R", f"{SERVICE_USER}:{SERVICE_GROUP}", str(state)],
            ["chmod", "0700", str(state)],
        ):
            applied = self._run(follow_up)
            if not applied.ok:
                return ActionResult("state", "blocked", applied.detail(), follow_up)
        return ActionResult(
            "state",
            "ok",
            f"{state} is owner-only and owned by {SERVICE_USER}",
            command,
        )

    def _install_env(self, *, dry_run: bool) -> ActionResult:
        env = self._paths.env_file
        if env.is_file():
            return ActionResult(
                "env",
                "kept",
                f"{env} exists; the API key and the backup passphrase in it "
                "were not touched",
            )
        if dry_run:
            return self._planned(
                "env",
                ["install", "-d", "-m", "0755", str(self._paths.etc_dir)],
                f"create {env} (0600, root-only) with a generated OPENJARVIS_API_KEY",
            )
        etc = self._paths.etc_dir
        try:
            etc.mkdir(parents=True, exist_ok=True)
            os.chmod(etc, 0o755)
        except OSError as exc:
            return ActionResult("env", "blocked", f"could not create {etc}: {exc}")
        key = self._key_factory()
        # O_EXCL: never replace a file that appeared since the check above.
        try:
            descriptor = os.open(env, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return ActionResult(
                "env", "kept", f"{env} appeared while installing; left untouched"
            )
        except OSError as exc:
            return ActionResult("env", "blocked", f"could not create {env}: {exc}")
        # The key is written to the file only; it is never echoed or logged.
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(f"OPENJARVIS_API_KEY={key}\n")
        try:
            os.chmod(env, 0o600)
        except OSError as exc:  # pragma: no cover - unusual filesystem
            return ActionResult(
                "env", "blocked", f"could not restrict {env} to 0600: {exc}"
            )
        return ActionResult(
            "env",
            "ok",
            f"created {env} (0600) with a new OPENJARVIS_API_KEY; add "
            "NICO_BACKUP_PASSPHRASE there to make scheduled backups "
            "encryptable on Linux",
        )

    def _has_passphrase(self) -> bool:
        """Whether the env file sets a non-empty backup passphrase.

        Only presence is reported; the value is never read out or logged.
        """
        try:
            text = self._paths.env_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        for line in text.splitlines():
            name, _, value = line.partition("=")
            if name.strip() == "NICO_BACKUP_PASSPHRASE":
                return bool(value.strip())
        return False

    def _install_passphrase(self) -> ActionResult:
        # Deliberately not generated: an unrecorded passphrase makes every
        # archive unreadable, so the owner decides it.
        if not self._paths.env_file.is_file():
            return ActionResult(
                "passphrase",
                "missing",
                "no environment file yet, so no backup passphrase either",
            )
        if self._has_passphrase():
            return ActionResult("passphrase", "ok", "NICO_BACKUP_PASSPHRASE is set")
        return ActionResult(
            "passphrase",
            "missing",
            "set NICO_BACKUP_PASSPHRASE (12+ characters) in "
            f"{self._paths.env_file}; without it every scheduled backup "
            "fails instead of writing an unencrypted archive",
        )

    def _install_units(self, *, dry_run: bool) -> ActionResult:
        missing = [
            name for name in UNIT_FILES if not (self._paths.source / name).is_file()
        ]
        if missing:
            return ActionResult(
                "units",
                "blocked",
                "these units are missing from the checkout: " + ", ".join(missing),
            )
        targets = [self._paths.unit_dir / name for name in UNIT_FILES]
        if dry_run:
            return self._planned(
                "units",
                ["install", "-m", "0644", *[str(path) for path in targets]],
                "copy " + ", ".join(path.name for path in targets) + f" to "
                f"{self._paths.unit_dir}",
            )
        try:
            self._paths.unit_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return ActionResult(
                "units",
                "blocked",
                f"could not create {self._paths.unit_dir}: {exc}",
            )
        written: List[str] = []
        for name, target in zip(UNIT_FILES, targets):
            source = self._paths.source / name
            try:
                # A Windows checkout can carry CRLF; systemd would read the
                # trailing \r as part of the last value on every line.
                data = source.read_bytes().replace(b"\r\n", b"\n")
                target.write_bytes(data)
                os.chmod(target, 0o644)
            except OSError as exc:
                return ActionResult(
                    "units", "blocked", f"could not install {target}: {exc}"
                )
            written.append(str(target))
        return ActionResult("units", "ok", "installed " + ", ".join(written))

    def _reload(self, *, dry_run: bool) -> ActionResult:
        command = ["systemctl", "daemon-reload"]
        if dry_run:
            return self._planned(
                "daemon-reload", command, "reload the systemd manager configuration"
            )
        result = self._run(command)
        return ActionResult(
            "daemon-reload",
            "ok" if result.ok else "failed",
            result.detail() or "reloaded the systemd manager configuration",
            command,
        )

    def _enable(self, *, dry_run: bool) -> ActionResult:
        command = ["systemctl", "enable", *ENABLED_UNITS]
        detail = "enabled the server and the backup timer at boot; nothing was started"
        if dry_run:
            return self._planned("enable", command, detail)
        result = self._run(command)
        if not result.ok:
            return ActionResult("enable", "failed", result.detail(), command)
        return ActionResult("enable", "ok", detail, command)

    # -- control -----------------------------------------------------------

    def control(self, action: str, *, dry_run: bool = False) -> ActionResult:
        """Start, stop or restart the server (and the backup timer)."""
        if action not in CONTROL_ACTIONS:
            raise ValueError(
                f"unknown action {action!r}; expected one of "
                + ", ".join(CONTROL_ACTIONS)
            )
        self._require_root(dry_run=dry_run)
        units = [SERVER_UNIT, BACKUP_TIMER_UNIT]
        if action == "restart":
            units = [SERVER_UNIT]
        command = ["systemctl", action, *units]
        if dry_run:
            return self._planned(action, command, " ".join(units))
        result = self._run(command)
        return ActionResult(
            action,
            "ok" if result.ok else "failed",
            result.detail() or " ".join(units),
            command,
        )

    def _control(self, action: str, *, dry_run: bool = False) -> ActionResult:
        return self.control(action, dry_run=dry_run)

    # -- status ------------------------------------------------------------

    def status(self) -> Dict[str, Any]:
        """Report each unit's file, enablement and runtime state."""
        self._require_linux()
        units: List[Dict[str, Any]] = []
        for name in UNIT_FILES:
            path = self._paths.unit_dir / name
            units.append(
                {
                    "unit": name,
                    "installed": path.is_file(),
                    "enabled": _unit_state(
                        self._run(["systemctl", "is-enabled", name])
                    ),
                    "active": _unit_state(self._run(["systemctl", "is-active", name])),
                }
            )
        return {
            "units": units,
            "env_file": str(self._paths.env_file),
            "env_present": self._paths.env_file.is_file(),
            "passphrase_present": self._has_passphrase(),
            "install_dir": str(self._paths.install_dir),
            "executable_present": self._paths.executable.is_file(),
        }

    # -- remove ------------------------------------------------------------

    def uninstall(self, *, dry_run: bool = False) -> Dict[str, Any]:
        """Stop and disable the units, delete their files, keep every byte of data."""
        self._require_root(dry_run=dry_run)
        actions: List[ActionResult] = []
        disable = ["systemctl", "disable", "--now", *ENABLED_UNITS]
        stop_backup = ["systemctl", "stop", BACKUP_SERVICE_UNIT]
        if dry_run:
            actions.append(
                self._planned(
                    "disable",
                    disable,
                    "stop and disable the server and the backup timer",
                )
            )
            actions.append(self._planned("stop", stop_backup, "stop a running backup"))
        else:
            result = self._run(disable)
            actions.append(
                ActionResult(
                    "disable",
                    "ok" if result.ok else "failed",
                    result.detail()
                    or "stopped and disabled the server and the backup timer",
                    disable,
                )
            )
            result = self._run(stop_backup)
            actions.append(
                ActionResult(
                    "stop",
                    "ok" if result.ok else "skipped",
                    result.detail() or "no backup was running",
                    stop_backup,
                )
            )
        actions.append(self._remove_units(dry_run=dry_run))
        actions.append(self._reload(dry_run=dry_run))

        kept = (
            f"left the {SERVICE_USER} user, {self._paths.env_file}, "
            f"{self._paths.install_dir} (config, databases, TLS keys, logs) "
            "and every backup in place"
        )
        actions.append(ActionResult("data", "kept", kept))
        return {
            "actions": [action.to_dict() for action in actions],
            "changed": any(action.status == "ok" for action in actions),
            "data": kept,
            "paths": self._paths.to_dict(),
        }

    def _remove_units(self, *, dry_run: bool) -> ActionResult:
        targets = [self._paths.unit_dir / name for name in UNIT_FILES]
        links = [
            self._paths.unit_dir / target / name for name, target in ENABLED_BY.items()
        ]
        if dry_run:
            existing = [str(path) for path in (*targets, *links) if _present(path)]
            return self._planned(
                "units",
                ["rm", "-f", *existing],
                "remove the unit files and their enable symlinks only",
            )
        removed: List[str] = []
        for path in (*targets, *links):
            if not _present(path):
                continue
            try:
                path.unlink()
            except OSError as exc:
                return ActionResult(
                    "units", "blocked", f"could not remove {path}: {exc}"
                )
            removed.append(str(path))
        return ActionResult(
            "units",
            "ok" if removed else "skipped",
            "removed " + ", ".join(removed) if removed else "no unit installed",
        )


def _present(path: Path) -> bool:
    """Whether a unit file or an ``enable`` symlink exists (broken or not)."""
    return path.is_file() or path.is_symlink()


def _unit_state(result: CommandResult) -> str:
    """The first line of ``is-enabled``/``is-active`` output."""
    # `systemctl is-enabled` exits non-zero for a disabled unit, so the exit
    # status alone does not describe the state; the printed word does.
    lines = (result.stdout or "").strip().splitlines()
    return lines[0].strip() if lines else "unknown"


__all__ = [
    "BACKUP_SERVICE_UNIT",
    "BACKUP_TIMER_UNIT",
    "CODE_PATHS",
    "ENABLED_UNITS",
    "SERVICE_GROUP",
    "SERVICE_USER",
    "SERVER_UNIT",
    "STATE_DIR",
    "SystemdError",
    "SystemdPaths",
    "SystemdServices",
    "UNIT_FILES",
]
