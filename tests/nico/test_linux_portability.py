"""Linux-portability checks for the NICO server (Audit Fix 4).

Every test here runs on all platforms. On Windows it exercises the POSIX
branches explicitly (platform flags are passed in, never guessed from
``os.name`` at call time); on the Ubuntu CI job the same branches run for real.
Nothing here proves a real Linux deployment — it proves the code and the
service files have no Windows-only assumption left in the server path.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "openjarvis"

#: Modules that only exist on Windows. Importing one at module scope in any
#: OpenJarvis module makes that module unimportable on Linux — including the
#: server entry points, which import large parts of the tree.
WINDOWS_ONLY_MODULES = {
    "_winapi",
    "msvcrt",
    "pywintypes",
    "win32api",
    "win32com",
    "win32con",
    "win32gui",
    "win32process",
    "winreg",
    "winsound",
}

#: The server path that must stay importable on a headless Linux host.
SERVER_MODULES = (
    "cli/serve.py",
    "cli/daemon_cmd.py",
    "server/daemon.py",
    "server/multidevice.py",
    "server/routes.py",
    "nico/runtime.py",
    "nico/remote.py",
    "nico/tls.py",
    "nico/backup.py",
    "nico/backup_schedule.py",
)


def _module_scope_imports(path: Path) -> set[str]:
    """Return the top-level module names imported at module scope.

    A guarded ``if os.name == "nt": import msvcrt`` lives inside an ``If``
    node, so it is deliberately not counted: that form is safe on Linux.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    return names


def test_no_module_scope_windows_only_imports_anywhere() -> None:
    offenders = {
        str(path.relative_to(SRC_ROOT)): sorted(
            _module_scope_imports(path) & WINDOWS_ONLY_MODULES
        )
        for path in sorted(SRC_ROOT.rglob("*.py"))
        if _module_scope_imports(path) & WINDOWS_ONLY_MODULES
    }
    assert offenders == {}


@pytest.mark.parametrize("relative", SERVER_MODULES)
def test_server_module_files_import_no_windows_only_module(relative: str) -> None:
    path = SRC_ROOT / relative
    assert path.is_file(), f"server module moved: {relative}"
    assert _module_scope_imports(path) & WINDOWS_ONLY_MODULES == set()


def test_systemd_unit_is_lf_and_hardened_for_a_headless_host() -> None:
    text = (REPO_ROOT / "deploy" / "systemd" / "openjarvis.service").read_text(
        encoding="utf-8"
    )
    assert "\r\n" not in text, "a CRLF unit file is parsed as one long line by systemd"
    for directive in (
        "[Unit]",
        "[Service]",
        "[Install]",
        "After=network-online.target",
        "Wants=network-online.target",
        "User=openjarvis",
        "WorkingDirectory=/opt/openjarvis",
        "EnvironmentFile=/etc/openjarvis/env",
        "NoNewPrivileges=true",
        "ProtectSystem=strict",
        "ReadWritePaths=/opt/openjarvis",
        "UMask=0077",
        "PYTHONUNBUFFERED=1",
        "Restart=on-failure",
        "TimeoutStopSec=20",
        "WantedBy=multi-user.target",
    ):
        assert directive in text, f"missing {directive}"
    lowered = text.lower()
    assert "powershell" not in lowered
    assert "display=" not in lowered, "the server unit must not require a display"


def test_config_dir_honors_posix_environment_overrides(monkeypatch, tmp_path) -> None:
    from openjarvis.core.paths import get_config_dir

    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    assert get_config_dir() == (tmp_path / "home").resolve()

    monkeypatch.delenv("OPENJARVIS_HOME")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert get_config_dir() == (tmp_path / "xdg" / "openjarvis").resolve()


def test_backup_passphrase_resolves_from_the_environment(monkeypatch) -> None:
    from openjarvis.nico.backup import resolve_passphrase

    monkeypatch.setenv("NICO_BACKUP_PASSPHRASE", "a-long-enough-passphrase")
    assert resolve_passphrase() == "a-long-enough-passphrase"


def test_posix_backup_without_a_passphrase_names_the_env_var(monkeypatch) -> None:
    from openjarvis.nico import backup as backup_module

    monkeypatch.setattr(backup_module, "_is_windows", lambda: False)
    with pytest.raises(backup_module.NicoBackupError, match="NICO_BACKUP_PASSPHRASE"):
        backup_module._seal(b"payload", "")


@pytest.mark.parametrize(
    ("device", "mount", "opts", "windows", "expected"),
    [
        # Linux: removable media is mounted under a conventional directory.
        ("/dev/sdb1", "/media/owner/SSD", "rw,nosuid,nodev", False, True),
        ("/dev/sdc1", "/run/media/owner/SSD", "rw,nosuid,nodev", False, True),
        ("/dev/sda1", "/", "rw,relatime", False, False),
        ("/dev/sda2", "/opt/openjarvis", "rw,relatime", False, False),
        # macOS mount root.
        ("/dev/disk1s1", "/Volumes/Backup", "rw", False, True),
        # Windows keeps the drive-letter heuristic.
        ("E:", "E:\\", "rw,fixed", True, True),
        ("C:", "C:\\", "rw,fixed", True, False),
        # An explicit "removable" mount option wins everywhere.
        ("/dev/sdb1", "/mnt/anything", "rw,removable", False, True),
    ],
)
def test_external_mount_detection_is_platform_aware(
    device: str, mount: str, opts: str, windows: bool, expected: bool
) -> None:
    from openjarvis.nico.backup_schedule import _is_external_mount

    assert _is_external_mount(device, mount, opts, windows=windows) is expected


def test_installer_skips_autostart_without_a_graphical_session(
    monkeypatch, tmp_path
) -> None:
    from openjarvis.nico import installer as installer_module

    for name in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_SESSION_TYPE"):
        monkeypatch.delenv(name, raising=False)
    assert installer_module._graphical_session() is False

    paths = installer_module.InstallPaths(
        root=tmp_path / "root",
        data_home=tmp_path / "data",
        bin_dir=tmp_path / "bin",
        startup=tmp_path / "autostart",
    )
    installer = installer_module.Installer(
        paths=paths, platform="posix", executable="/usr/bin/nico"
    )

    skipped = installer.install_startup(dry_run=True)
    assert skipped.status == "skipped"
    assert "systemd" in skipped.detail
    assert not (tmp_path / "autostart").exists()

    # A Linux desktop with a session still gets its XDG entry.
    monkeypatch.setenv("DISPLAY", ":0")
    assert installer_module._graphical_session() is True
    assert installer.install_startup(dry_run=True).status == "planned"
