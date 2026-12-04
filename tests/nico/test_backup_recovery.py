"""Cross-platform backup, DPAPI compatibility and recovery (Audit Fix 5).

The Windows-only tests below (DPAPI) run for real on a Windows host. The
"clean Linux" migration test restores into a fresh directory with the same
AES-256-GCM format Linux uses; it does not run a Linux runtime, and the
Ubuntu job is what covers that path.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import sqlite3
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Optional

import pytest

from openjarvis.nico import backup as backup_module
from openjarvis.nico.backup import (
    BACKUP_FORMAT,
    BACKUP_VERSION,
    KNOWN_STATE,
    PROTECTED_STATE_NAMES,
    NicoBackupError,
    coverage,
    create_backup,
    estimate_backup_size,
    inspect_backup,
    restore_backup,
    state_files,
    state_paths,
    verify_backup,
)

PASSPHRASE = "correct horse battery staple"
AAD = backup_module._AAD_PREFIX.encode("ascii") + b"aes-256-gcm"


def require_cryptography():
    return pytest.importorskip(
        "cryptography", reason="security-signing extra not installed"
    )


def make_sqlite(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("CREATE TABLE items(name TEXT)")
        connection.execute("INSERT INTO items(name) VALUES(?)", (value,))
        connection.commit()
    finally:
        connection.close()


def read_sqlite(path: Path) -> str:
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        row = connection.execute("SELECT name FROM items ORDER BY rowid").fetchone()
        return row[0] if row else ""
    finally:
        connection.close()


def sqlite_integrity(path: Path) -> str:
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        return str(connection.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        connection.close()


def config_for(home: Path, **values: Any) -> SimpleNamespace:
    nico = SimpleNamespace(
        approvals_db_path=str(home / "approvals_gateway.db"),
        mobile_db_path=str(home / "nico_mobile.db"),
        mobile_pairing_file=str(home / "nico_pairing.json"),
        device_registry_file=str(home / "nico_devices.db"),
        backup_dir=str(values.get("backup_dir", "")),
        backup_interval_hours=values.get("backup_interval_hours", 24.0),
        backup_keep=values.get("backup_keep", 3),
    )
    return SimpleNamespace(nico=nico)


@pytest.fixture
def home(isolated_openjarvis_home) -> Path:
    return isolated_openjarvis_home


def craft(
    path: Path,
    *,
    files: Dict[str, bytes],
    passphrase: str = PASSPHRASE,
    kdf: Optional[Dict[str, Any]] = None,
    version: int = BACKUP_VERSION,
) -> None:
    """Write an archive with chosen ZIP contents and scrypt parameters."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    entries = []
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(f"files/{name}", data)
            entries.append(
                {
                    "name": name,
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            )
        archive.writestr(
            "manifest.json",
            json.dumps(
                {
                    "payload": "nico-state",
                    "format": BACKUP_FORMAT,
                    "version": version,
                    "created_at": "2026-01-01T00:00:00+00:00",
                    "entries": entries,
                }
            ),
        )
    salt = b"a" * 16
    nonce = b"b" * 12
    parameters = {
        "name": "scrypt",
        "salt": base64.b64encode(salt).decode("ascii"),
        "n": 16384,
        "r": 8,
        "p": 1,
        **(kdf or {}),
    }
    key = hashlib.scrypt(
        passphrase.encode("utf-8"),
        salt=salt,
        n=int(parameters["n"]),
        r=int(parameters["r"]),
        p=int(parameters["p"]),
        dklen=32,
        maxmem=backup_module.MAX_SCRYPT_MEMORY,
    )
    sealed = AESGCM(key).encrypt(nonce, buffer.getvalue(), AAD)
    container = {
        "format": BACKUP_FORMAT,
        "version": BACKUP_VERSION,
        "created_at": "2026-01-01T00:00:00+00:00",
        "cipher": "aes-256-gcm",
        "kdf": parameters,
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ciphertext": base64.b64encode(sealed).decode("ascii"),
    }
    path.write_text(json.dumps(container), encoding="utf-8")


# -- Phase 3: key derivation compatibility ---------------------------------


class TestKdfCompatibility:
    def test_new_archives_keep_the_format_defaults(self, home, tmp_path):
        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        archive = tmp_path / "state.nico-backup"
        create_backup(archive, passphrase=PASSPHRASE, config=config_for(home))
        container = json.loads(archive.read_text(encoding="utf-8"))
        # The written format must not change silently: older NICO builds
        # derive with exactly these parameters.
        assert container["kdf"] == {
            "name": "scrypt",
            "salt": container["kdf"]["salt"],
            "n": 16384,
            "r": 8,
            "p": 1,
        }

    def test_stored_scrypt_parameters_are_honoured(self, tmp_path):
        require_cryptography()
        archive = tmp_path / "other-params.nico-backup"
        craft(
            archive,
            files={"config.toml": b"[nico]\nenabled = true\n"},
            kdf={"n": 2048, "r": 4, "p": 2},
        )
        # Restoring must derive with the stored parameters, not this build's
        # defaults; otherwise an archive made elsewhere cannot be opened.
        report = verify_backup(archive, passphrase=PASSPHRASE)
        assert report["verified"] is True
        assert report["files"] == ["config.toml"]

    def test_out_of_range_parameters_are_refused_before_allocating(self):
        with pytest.raises(NicoBackupError, match="out of range"):
            backup_module._kdf_parameters({"kdf": {"name": "scrypt", "n": 1 << 21}})
        with pytest.raises(NicoBackupError, match=r"more than"):
            backup_module._kdf_parameters(
                {"kdf": {"name": "scrypt", "n": 1 << 20, "r": 32, "p": 16}}
            )
        assert backup_module.MAX_SCRYPT_MEMORY == 256 * 1024 * 1024

    def test_non_power_of_two_n_is_refused(self):
        with pytest.raises(NicoBackupError, match="power of two"):
            backup_module._kdf_parameters({"kdf": {"name": "scrypt", "n": 3000}})

    def test_unknown_kdf_is_refused(self):
        with pytest.raises(NicoBackupError, match="unsupported key-derivation"):
            backup_module._kdf_parameters({"kdf": {"name": "pbkdf2"}})

    def test_malformed_salt_is_refused(self, tmp_path):
        require_cryptography()
        archive = tmp_path / "bad-salt.nico-backup"
        craft(archive, files={"config.toml": b"x"})
        container = json.loads(archive.read_text(encoding="utf-8"))
        container["kdf"]["salt"] = base64.b64encode(b"short").decode("ascii")
        archive.write_text(json.dumps(container), encoding="utf-8")
        with pytest.raises(NicoBackupError, match="wrong length"):
            verify_backup(archive, passphrase=PASSPHRASE)


# -- Phase 2: coverage ------------------------------------------------------


class TestCoverage:
    def test_state_covers_memory_identity_conversations_and_integrations(self, home):
        expected = [
            "config.toml",
            "approvals_gateway.db",
            "approvals.db",
            "memory.db",
            "memory_facts.jsonl",
            "MEMORY.md",
            "USER.md",
            "sessions.db",
            "nico_shared.db",
            "agents.db",
            "scheduler.db",
            "digest.db",
            "traces.db",
            "audit.db",
            "nico_mobile.db",
            "nico_pairing.json",
            "nico_devices.db",
            "nico_rbac.json",
            "credentials.toml",
            "cloud-keys.env",
            ".vault_key",
            "operators/custom.py",
            "skills/learned/notes.md",
            "whatsapp_baileys_bridge/auth/creds.json",
        ]
        for name in expected:
            path = home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x", encoding="utf-8")
        found = {path.relative_to(home).as_posix() for path in state_paths(None)}
        assert found == set(expected)

    def test_runtime_files_are_excluded(self, home):
        for name in (
            "config.toml",
            "cache/model.bin",
            "logs/server.log",
            "runtime/pid",
            "backups/nico-backup-1.nico",
            "skill-cache/openclaw/x.json",
            "whatsapp_baileys_bridge/node_modules/pkg/index.js",
            "version-check.json",
            "sessions.db-wal",
            "sessions.db-shm",
            "slack-daemon.pid",
            ".config.toml.1a2b.nico-snapshot",
            ".config.toml.3c4d.nico-restore",
        ):
            path = home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x", encoding="utf-8")
        found = {path.relative_to(home).as_posix() for path in state_files(None)}
        assert found == {"config.toml"}

    def test_symlinks_are_not_followed(self, home, tmp_path):
        outside = tmp_path / "outside.txt"
        outside.write_text("not NICO state", encoding="utf-8")
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        try:
            os.symlink(outside, home / "linked.txt")
        except (OSError, NotImplementedError):
            pytest.skip("this host cannot create symlinks without privileges")
        found = {path.relative_to(home).as_posix() for path in state_paths(None)}
        assert "linked.txt" not in found

    @pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
    def test_restored_credentials_are_owner_only(self, home, tmp_path):
        require_cryptography()
        (home / "credentials.toml").write_text("token = 'abc'\n", encoding="utf-8")
        archive = tmp_path / "state.nico-backup"
        create_backup(archive, passphrase=PASSPHRASE, config=config_for(home))
        target = tmp_path / "restored"
        restore_backup(archive, passphrase=PASSPHRASE, target_home=target)
        mode = os.stat(target / "credentials.toml").st_mode & 0o777
        assert mode == 0o600


# -- Phase 4/5: restore safety and integrity ---------------------------------


class TestRestoreSafety:
    def _archive(self, home: Path, tmp_path: Path) -> Path:
        archive = tmp_path / "state.nico-backup"
        create_backup(archive, passphrase=PASSPHRASE, config=config_for(home))
        return archive

    def test_failed_commit_puts_the_existing_installation_back(
        self, home, tmp_path, monkeypatch
    ):
        require_cryptography()
        make_sqlite(home / "sessions.db", "new-conversation")
        (home / "config.toml").write_text("[nico]\nname = 'new'\n", encoding="utf-8")
        archive = self._archive(home, tmp_path)

        target = tmp_path / "target"
        target.mkdir()
        make_sqlite(target / "sessions.db", "old-conversation")
        (target / "config.toml").write_text("[nico]\nname = 'old'\n", encoding="utf-8")

        original = backup_module._atomic_replace
        calls = {"count": 0}

        def failing(source: Path, destination: Path) -> None:
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError("disk full")
            original(source, destination)

        monkeypatch.setattr(backup_module, "_atomic_replace", failing)
        with pytest.raises(NicoBackupError, match="previous state was put back"):
            restore_backup(
                archive, passphrase=PASSPHRASE, target_home=target, force=True
            )
        monkeypatch.setattr(backup_module, "_atomic_replace", original)

        assert read_sqlite(target / "sessions.db") == "old-conversation"
        assert "old" in (target / "config.toml").read_text(encoding="utf-8")
        leftovers = [
            path.name
            for path in target.iterdir()
            if path.name.endswith((".nico-restore", ".nico-pre-restore"))
        ]
        assert leftovers == []

    def test_interrupted_backup_leaves_no_archive(self, home, tmp_path, monkeypatch):
        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        archive = tmp_path / "interrupted.nico-backup"

        def failing(source: Path, destination: Path) -> None:
            raise OSError("device unplugged")

        monkeypatch.setattr(backup_module, "_atomic_replace", failing)
        with pytest.raises(NicoBackupError, match="Could not write"):
            create_backup(archive, passphrase=PASSPHRASE, config=config_for(home))
        assert not archive.exists()
        assert not [path for path in tmp_path.iterdir() if path.suffix == ".nico-tmp"]

    def test_corrupt_archive_changes_nothing(self, home, tmp_path, monkeypatch):
        require_cryptography()
        (home / "config.toml").write_text("[nico]\nname = 'new'\n", encoding="utf-8")
        archive = self._archive(home, tmp_path)
        target = tmp_path / "target"
        target.mkdir()
        (target / "config.toml").write_text("[nico]\nname = 'old'\n", encoding="utf-8")

        container = json.loads(archive.read_text(encoding="utf-8"))
        sealed = bytearray(base64.b64decode(container["ciphertext"]))
        sealed[-1] ^= 0x01
        container["ciphertext"] = base64.b64encode(bytes(sealed)).decode("ascii")
        archive.write_text(json.dumps(container), encoding="utf-8")

        with pytest.raises(NicoBackupError, match="wrong passphrase|modified"):
            restore_backup(
                archive, passphrase=PASSPHRASE, target_home=target, force=True
            )
        assert "old" in (target / "config.toml").read_text(encoding="utf-8")

    def test_wrong_passphrase_changes_nothing(self, home, tmp_path):
        require_cryptography()
        (home / "config.toml").write_text("[nico]\nname = 'new'\n", encoding="utf-8")
        archive = self._archive(home, tmp_path)
        target = tmp_path / "target"
        target.mkdir()
        (target / "config.toml").write_text("[nico]\nname = 'old'\n", encoding="utf-8")

        with pytest.raises(NicoBackupError, match="wrong passphrase|modified"):
            restore_backup(
                archive,
                passphrase="a completely different one",
                target_home=target,
                force=True,
            )
        assert "old" in (target / "config.toml").read_text(encoding="utf-8")

    def test_restore_refuses_a_symlinked_destination(self, home, tmp_path):
        require_cryptography()
        outside = tmp_path / "outside"
        outside.mkdir()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")

        target = tmp_path / "target"
        target.mkdir()
        try:
            os.symlink(outside, target / "sub")
        except (OSError, NotImplementedError):
            pytest.skip("this host cannot create symlinks without privileges")

        import zipfile as zip_module

        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        # Re-seal a payload that tries to write through the link.
        payload = io.BytesIO()
        data = b"[nico]\n"
        with zip_module.ZipFile(payload, "w") as zipped:
            zipped.writestr("files/sub/escape.toml", data)
            zipped.writestr(
                "manifest.json",
                json.dumps(
                    {
                        "payload": "nico-state",
                        "format": BACKUP_FORMAT,
                        "version": BACKUP_VERSION,
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "entries": [
                            {
                                "name": "sub/escape.toml",
                                "size": len(data),
                                "sha256": hashlib.sha256(data).hexdigest(),
                            }
                        ],
                    }
                ),
            )
        key = backup_module._derive_key(PASSPHRASE, b"s" * 16)
        nonce = b"n" * 12
        container = {
            "format": BACKUP_FORMAT,
            "version": BACKUP_VERSION,
            "created_at": "2026-01-01T00:00:00+00:00",
            "cipher": "aes-256-gcm",
            "kdf": {
                "name": "scrypt",
                "salt": base64.b64encode(b"s" * 16).decode("ascii"),
            },
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ciphertext": base64.b64encode(
                AESGCM(key).encrypt(nonce, payload.getvalue(), AAD)
            ).decode("ascii"),
        }
        escape = tmp_path / "escape.nico-backup"
        escape.write_text(json.dumps(container), encoding="utf-8")

        with pytest.raises(NicoBackupError, match="outside the NICO home"):
            restore_backup(escape, passphrase=PASSPHRASE, target_home=target)
        assert not (outside / "escape.toml").exists()

    def test_restored_sqlite_passes_integrity_check(self, home, tmp_path):
        require_cryptography()
        make_sqlite(home / "sessions.db", "conversation")
        archive = self._archive(home, tmp_path)
        target = tmp_path / "restored"
        restore_backup(archive, passphrase=PASSPHRASE, target_home=target)
        assert sqlite_integrity(target / "sessions.db") == "ok"
        assert read_sqlite(target / "sessions.db") == "conversation"

    def test_missing_payload_does_not_touch_existing_state(self, tmp_path):
        require_cryptography()
        archive = tmp_path / "missing.nico-backup"
        craft(archive, files={})
        target = tmp_path / "target"
        target.mkdir()
        (target / "config.toml").write_text("keep\n", encoding="utf-8")
        # An archive with no entries must fail loudly: restoring "nothing"
        # and reporting success is what hides a truncated backup.
        with pytest.raises(NicoBackupError, match="no files to restore"):
            restore_backup(archive, passphrase=PASSPHRASE, target_home=target)
        assert (target / "config.toml").read_text(encoding="utf-8") == "keep\n"


# -- Phase 4: Windows DPAPI -------------------------------------------------


class TestDpapi:
    @pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")
    def test_dpapi_archive_roundtrips_on_windows(self, home, tmp_path):
        make_sqlite(home / "sessions.db", "windows-conversation")
        archive = tmp_path / "windows.nico-backup"
        report = create_backup(archive, config=config_for(home))
        assert report["cipher"] == "dpapi"
        target = tmp_path / "restored"
        restore_backup(archive, target_home=target)
        assert read_sqlite(target / "sessions.db") == "windows-conversation"

    def test_dpapi_archive_is_refused_on_linux(self, home, tmp_path, monkeypatch):
        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        archive = tmp_path / "state.nico-backup"
        craft(archive, files={"config.toml": b"[nico]\n"})
        container = json.loads(archive.read_text(encoding="utf-8"))
        container["cipher"] = "dpapi"
        container["data"] = base64.b64encode(b"sealed").decode("ascii")
        archive.write_text(json.dumps(container), encoding="utf-8")
        monkeypatch.setattr(backup_module, "_is_windows", lambda: False)
        # The message must name the limit instead of looking like corruption.
        with pytest.raises(NicoBackupError, match="Windows DPAPI"):
            verify_backup(archive)


# -- Phase 7: the migration procedure ---------------------------------------

MIGRATION_FILES = {
    "config.toml": b"[nico]\nenabled = true\ndefault_model = 'qwen3:8b'\n",
    "USER.md": b"# User\n\nName: owner\n",
    "MEMORY.md": b"# Memory\n\n- prefers local models\n",
    "memory_facts.jsonl": b'{"fact": "likes tea"}\n',
    "credentials.toml": b"weather_token = 'abc'\n",
    "nico_pairing.json": b'{"code": "1234"}\n',
}


def _windows_machine(home: Path) -> None:
    for name, data in MIGRATION_FILES.items():
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    make_sqlite(home / "sessions.db", "conversation-from-windows")
    make_sqlite(home / "memory.db", "long-term-memory")
    make_sqlite(home / "nico_devices.db", "phone-device")
    make_sqlite(home / "scheduler.db", "scheduled-task")


class TestMigrationScenario:
    def test_windows_backup_restores_into_a_clean_home(self, home, tmp_path):
        """The documented migration, with the target as a fresh directory.

        The crypto is the same on both platforms, so this proves the archive
        and the restore logic; it does not run Linux, produce Linux
        permissions or start NICO there.
        """
        require_cryptography()
        _windows_machine(home)
        archive = tmp_path / "migration.nico-backup"
        created = create_backup(archive, passphrase=PASSPHRASE, config=config_for(home))
        assert created["entries"] == len(MIGRATION_FILES) + 4
        verified = verify_backup(archive, passphrase=PASSPHRASE)
        assert verified["verified"] is True

        linux = tmp_path / "linux-home"
        restored = restore_backup(archive, passphrase=PASSPHRASE, target_home=linux)
        assert restored["verified"] is True

        # Conversations and long-term memory.
        assert read_sqlite(linux / "sessions.db") == "conversation-from-windows"
        assert read_sqlite(linux / "memory.db") == "long-term-memory"
        assert (linux / "memory_facts.jsonl").read_bytes() == (
            MIGRATION_FILES["memory_facts.jsonl"]
        )
        # Configuration, identity and preferences.
        assert (linux / "config.toml").read_bytes() == MIGRATION_FILES["config.toml"]
        assert (linux / "USER.md").read_bytes() == MIGRATION_FILES["USER.md"]
        assert (linux / "MEMORY.md").read_bytes() == MIGRATION_FILES["MEMORY.md"]
        # Authentication: pairing code and device registry.
        assert (linux / "nico_pairing.json").read_bytes() == (
            MIGRATION_FILES["nico_pairing.json"]
        )
        assert read_sqlite(linux / "nico_devices.db") == "phone-device"
        # Integrations and the scheduler's persistent records.
        assert (linux / "credentials.toml").read_bytes() == (
            MIGRATION_FILES["credentials.toml"]
        )
        assert read_sqlite(linux / "scheduler.db") == "scheduled-task"

    def test_the_migration_uses_the_passphrase_format(self, home, tmp_path):
        require_cryptography()
        _windows_machine(home)
        archive = tmp_path / "migration.nico-backup"
        created = create_backup(archive, passphrase=PASSPHRASE, config=config_for(home))
        # A DPAPI archive stays on the machine that wrote it, so the
        # migration procedure has to insist on a passphrase archive.
        assert created["cipher"] == "aes-256-gcm"
        assert inspect_backup(archive)["cipher"] == "aes-256-gcm"
        assert verify_backup(archive, passphrase=PASSPHRASE)["verified"] is True


# -- Phase 6: concurrency ----------------------------------------------------


class TestSchedulerLock:
    def _config(self, directory: Path) -> SimpleNamespace:
        return config_for(directory, backup_dir=str(directory))

    def test_second_run_is_refused_while_a_backup_is_running(
        self, home, tmp_path, monkeypatch
    ):
        from openjarvis.nico import backup_schedule

        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        monkeypatch.setattr(
            backup_module, "state_files", lambda config=None: [home / "config.toml"]
        )
        directory = tmp_path / "ssd"
        directory.mkdir()
        config = self._config(directory)
        monkeypatch.setenv("NICO_BACKUP_PASSPHRASE", PASSPHRASE)

        with backup_schedule.exclusive(directory):
            with pytest.raises(backup_schedule.BackupScheduleError, match="already"):
                backup_schedule.run_scheduled(config, force=True)

    def test_lock_is_released_after_a_run(self, home, tmp_path, monkeypatch):
        from openjarvis.nico import backup_schedule

        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        monkeypatch.setattr(
            backup_module, "state_files", lambda config=None: [home / "config.toml"]
        )
        directory = tmp_path / "ssd"
        directory.mkdir()
        monkeypatch.setenv("NICO_BACKUP_PASSPHRASE", PASSPHRASE)

        report = backup_schedule.run_scheduled(self._config(directory), force=True)
        assert report["ran"] is True
        assert not (directory / backup_schedule._LOCK_NAME).exists()

    def test_a_stale_lock_is_broken_once(self, home, tmp_path, monkeypatch):
        from openjarvis.nico import backup_schedule

        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        monkeypatch.setattr(
            backup_module, "state_files", lambda config=None: [home / "config.toml"]
        )
        directory = tmp_path / "ssd"
        directory.mkdir()
        lock = directory / backup_schedule._LOCK_NAME
        lock.write_text("dead\n", encoding="utf-8")
        old = lock.stat().st_mtime - backup_schedule._LOCK_STALE_SECONDS - 60
        os.utime(lock, (old, old))
        monkeypatch.setenv("NICO_BACKUP_PASSPHRASE", PASSPHRASE)

        report = backup_schedule.run_scheduled(self._config(directory), force=True)
        assert report["ran"] is True

    def test_list_backups_ignores_the_lock(self, tmp_path):
        from openjarvis.nico import backup_schedule

        directory = tmp_path / "ssd"
        directory.mkdir()
        (directory / backup_schedule._LOCK_NAME).write_text("x", encoding="utf-8")
        (directory / "nico-backup-20260101-000000.nico").write_text(
            "archive", encoding="utf-8"
        )
        listed = backup_schedule.list_backups(self._config(directory))
        assert [path.name for path in listed] == ["nico-backup-20260101-000000.nico"]


# -- Audit Fix 5 (Part A): the coverage contract ------------------------------


class TestCoverageContract:
    """Persistent state that lives in a runtime-looking place is covered."""

    def _config(self, home: Path) -> SimpleNamespace:
        return config_for(home)

    def test_a_database_in_a_runtime_directory_is_still_backed_up(self, home, tmp_path):
        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        make_sqlite(home / "cache" / "sessions.db", "conversation")
        found = {path.relative_to(home).as_posix() for path in state_paths(None)}
        # A component that put its database under cache/ is still state:
        # excluding it by directory would silently break a restore.
        assert found == {"config.toml", "cache/sessions.db"}
        archive = tmp_path / "state.nico-backup"
        report = create_backup(
            archive, passphrase=PASSPHRASE, config=self._config(home)
        )
        assert "cache/sessions.db" in report["files"]
        target = tmp_path / "restored"
        restore_backup(archive, passphrase=PASSPHRASE, target_home=target)
        assert read_sqlite(target / "cache" / "sessions.db") == "conversation"

    def test_sensitive_files_stay_in_the_encrypted_archive(self, home, tmp_path):
        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        (home / "logs").mkdir()
        (home / "logs" / "credentials.toml").write_bytes(
            b"token = 'never-in-plaintext'\n"
        )
        (home / "cache").mkdir()
        (home / "cache" / ".vault_key").write_bytes(b"vault-key-bytes")
        archive = tmp_path / "state.nico-backup"
        report = create_backup(
            archive, passphrase=PASSPHRASE, config=self._config(home)
        )
        assert {"logs/credentials.toml", "cache/.vault_key"} <= set(report["files"])
        sealed = archive.read_bytes()
        assert b"never-in-plaintext" not in sealed
        assert b"vault-key-bytes" not in sealed
        target = tmp_path / "restored"
        restore_backup(archive, passphrase=PASSPHRASE, target_home=target)
        assert (target / "logs" / "credentials.toml").read_bytes() == (
            b"token = 'never-in-plaintext'\n"
        )
        assert (target / "cache" / ".vault_key").read_bytes() == (b"vault-key-bytes")

    def test_a_new_component_is_copied_and_reported_for_review(self, home, tmp_path):
        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        make_sqlite(home / "innovations.db", "new-component")
        archive = tmp_path / "state.nico-backup"
        report = create_backup(
            archive, passphrase=PASSPHRASE, config=self._config(home)
        )
        # Covered, but named: a component added later must not be assumed
        # to be runtime data, so the contract is reviewed.
        assert "innovations.db" in report["files"]
        assert report["review"] == ["innovations.db"]
        assert report["shadowed"] == []
        target = tmp_path / "restored"
        restore_backup(archive, passphrase=PASSPHRASE, target_home=target)
        assert read_sqlite(target / "innovations.db") == "new-component"

    def test_state_looking_files_in_a_runtime_directory_are_reported(
        self, home, tmp_path
    ):
        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        (home / "cache" / "pearl").mkdir(parents=True)
        make_sqlite(home / "cache" / "pearl" / "benchmark.db", "cached")
        (home / "cache" / "model.bin").write_bytes(b"\x00" * 8)
        archive = tmp_path / "state.nico-backup"
        report = create_backup(
            archive, passphrase=PASSPHRASE, config=self._config(home)
        )
        # A cached database stays out, but it is named for review instead
        # of being silently trusted as disposable.
        assert report["files"] == ["config.toml"]
        assert report["review"] == []
        assert report["shadowed"] == ["cache/pearl/benchmark.db"]

    def test_the_executable_runtime_stays_out_of_the_archive(self, home, tmp_path):
        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        (home / "cache").mkdir()
        (home / "cache" / "model.bin").write_bytes(b"weights")
        (home / "logs").mkdir()
        (home / "logs" / "server.log").write_text("log\n", encoding="utf-8")
        (home / "runtime").mkdir()
        (home / "runtime" / "pid").write_text("1\n", encoding="utf-8")
        archive = tmp_path / "state.nico-backup"
        report = create_backup(
            archive, passphrase=PASSPHRASE, config=self._config(home)
        )
        assert report["files"] == ["config.toml"]
        assert report["shadowed"] == []

    def test_known_components_are_classified(self, home):
        for name in (
            "config.toml",
            "sessions.db",
            "credentials.toml",
            "skills/learned/notes.md",
            "operators/custom.py",
        ):
            path = home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x", encoding="utf-8")
        report = coverage(None)
        assert report["unclassified"] == []
        assert report["files"] == 5
        assert "skills/learned/notes.md" in report["components"]["skills"]
        assert "credentials.toml" in report["components"]["integrations"]
        assert "sessions.db" in report["components"]["conversations"]

    def test_a_new_component_is_flagged_by_coverage(self, home):
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        (home / "innovations.db").write_text("x", encoding="utf-8")
        report = coverage(None)
        assert report["unclassified"] == ["innovations.db"]
        assert report["files"] == 2


# -- Backup finalization: one discovery walk and the disk pre-check -------------


class TestSingleDiscoveryWalk:
    """Discovery, classification and reporting come from one snapshot."""

    def _config(self, home: Path) -> SimpleNamespace:
        return config_for(home)

    def test_one_walk_and_every_view_agree(self, home, tmp_path, monkeypatch):
        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        make_sqlite(home / "sessions.db", "conversation")
        (home / "cache" / "pearl").mkdir(parents=True)
        make_sqlite(home / "cache" / "pearl" / "benchmark.db", "cached")
        (home / "innovation-notes").mkdir()
        (home / "innovation-notes" / "fit.jsonl").write_text("{}\n", encoding="utf-8")
        walks = []
        original = backup_module.os.walk

        def counting_walk(*args, **kwargs):
            walks.append(1)
            return original(*args, **kwargs)

        monkeypatch.setattr(backup_module.os, "walk", counting_walk)
        archive = tmp_path / "state.nico-backup"
        report = create_backup(
            archive, passphrase=PASSPHRASE, config=self._config(home)
        )
        # The backup must scan the home once: the same snapshot feeds the
        # selection, the classification, the manifest and the reports.
        assert len(walks) == 1
        selected = {path.relative_to(home).as_posix() for path in state_paths(None)}
        assert selected == set(report["files"])
        assert report["shadowed"] == ["cache/pearl/benchmark.db"]
        assert report["review"] == ["innovation-notes/fit.jsonl"]
        found = coverage(None)
        assert found["files"] == len(selected)
        assert found["unclassified"] == ["innovation-notes/fit.jsonl"]
        assert found["shadowed"] == report["shadowed"]
        assert state_paths(None) == state_files(None)

    def test_the_coverage_reporting_snapshot_is_taken_once(self, home, monkeypatch):
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        walks = []
        original = backup_module.os.walk

        def counting_walk(*args, **kwargs):
            walks.append(1)
            return original(*args, **kwargs)

        monkeypatch.setattr(backup_module.os, "walk", counting_walk)
        report = coverage(None)
        assert len(walks) == 1
        assert report["files"] == 1
        assert report["components"] == {"configuration": ["config.toml"]}

    def test_the_contract_still_names_every_component(self):
        # Merging the walks must not shrink the coverage contract.
        assert len(KNOWN_STATE) == 17
        assert len(PROTECTED_STATE_NAMES) == 28

    def test_every_protected_name_is_copied_inside_a_runtime_directory(
        self, home, tmp_path
    ):
        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        expected = {"config.toml"}
        for index, name in enumerate(sorted(PROTECTED_STATE_NAMES)):
            relative = Path(("cache", "logs", "runtime")[index % 3]) / name
            path = home / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"state")
            expected.add(relative.as_posix())
        selected = {path.relative_to(home).as_posix() for path in state_paths(None)}
        assert expected <= selected
        archive = tmp_path / "state.nico-backup"
        report = create_backup(
            archive, passphrase=PASSPHRASE, config=self._config(home)
        )
        assert expected <= set(report["files"])
        assert report["shadowed"] == []
        target = tmp_path / "restored"
        restore_backup(archive, passphrase=PASSPHRASE, target_home=target)
        for name in expected:
            assert (target / name).is_file()


class TestDiskSpacePreCheck:
    """A backup must not start when its destination cannot hold it."""

    def _config(self, home: Path) -> SimpleNamespace:
        return config_for(home)

    def _plenty(self) -> SimpleNamespace:
        return SimpleNamespace(total=10**12, used=0, free=10**12)

    def _scarce(self) -> SimpleNamespace:
        return SimpleNamespace(total=10**9, used=10**9, free=1024)

    def test_a_backup_that_fits_is_written(self, home, tmp_path):
        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        estimate = estimate_backup_size(self._config(home))
        assert estimate["payload_bytes"] > 0
        assert estimate["required_bytes"] > estimate["payload_bytes"]
        archive = tmp_path / "state.nico-backup"
        report = create_backup(
            archive, passphrase=PASSPHRASE, config=self._config(home)
        )
        assert report["entries"] == 1
        assert archive.is_file()

    def test_a_backup_that_does_not_fit_is_refused(self, home, tmp_path, monkeypatch):
        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        monkeypatch.setattr(
            backup_module.shutil, "disk_usage", lambda path: self._scarce()
        )
        archive = tmp_path / "state.nico-backup"
        with pytest.raises(NicoBackupError, match="Not enough free space"):
            create_backup(archive, passphrase=PASSPHRASE, config=self._config(home))
        assert not archive.exists()
        assert not list(tmp_path.glob(".*.nico-tmp"))

    def test_the_destination_filesystem_is_measured(self, home, tmp_path, monkeypatch):
        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        external = tmp_path / "external"
        external.mkdir()

        def fake_usage(path):
            # The NICO home has plenty of room; the external drive does
            # not. A backup to the drive must use the drive's free space.
            if str(path).startswith(str(external)):
                return self._scarce()
            return self._plenty()

        monkeypatch.setattr(backup_module.shutil, "disk_usage", fake_usage)
        archive = external / "state.nico-backup"
        with pytest.raises(NicoBackupError, match="Not enough free space"):
            create_backup(archive, passphrase=PASSPHRASE, config=self._config(home))
        assert not archive.exists()

    def test_the_home_free_space_does_not_stand_in_for_the_destination(
        self, home, tmp_path, monkeypatch
    ):
        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        external = tmp_path / "external"
        external.mkdir()

        def fake_usage(path):
            if str(path).startswith(str(external)):
                return self._plenty()
            return self._scarce()

        monkeypatch.setattr(backup_module.shutil, "disk_usage", fake_usage)
        archive = external / "state.nico-backup"
        report = create_backup(
            archive, passphrase=PASSPHRASE, config=self._config(home)
        )
        assert report["entries"] == 1

    def test_an_unmeasurable_filesystem_is_refused(self, home, tmp_path, monkeypatch):
        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        monkeypatch.setattr(backup_module, "free_bytes", lambda destination: None)
        archive = tmp_path / "state.nico-backup"
        with pytest.raises(NicoBackupError, match="Could not determine the free space"):
            create_backup(archive, passphrase=PASSPHRASE, config=self._config(home))
        assert not archive.exists()

    def test_a_vanishing_disk_leaves_no_archive_and_keeps_old_backups(
        self, home, tmp_path, monkeypatch
    ):
        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        older = tmp_path / "nico-backup-20260101-000000.nico"
        older.write_bytes(b"older backup")
        archive = tmp_path / "state.nico-backup"

        def out_of_space(source, target):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(backup_module, "_atomic_replace", out_of_space)
        with pytest.raises(NicoBackupError, match="Could not write the backup"):
            create_backup(archive, passphrase=PASSPHRASE, config=self._config(home))
        assert not archive.exists()
        assert older.read_bytes() == b"older backup"
        assert not list(tmp_path.glob(".*.nico-tmp"))
        assert not list(tmp_path.glob(".*.nico-snapshot"))

    def test_a_restore_that_does_not_fit_is_refused_before_writing(
        self, home, tmp_path, monkeypatch
    ):
        require_cryptography()
        (home / "config.toml").write_text("[nico]\n", encoding="utf-8")
        make_sqlite(home / "sessions.db", "conversation")
        archive = tmp_path / "state.nico-backup"
        create_backup(archive, passphrase=PASSPHRASE, config=self._config(home))
        target = tmp_path / "restored"
        target.mkdir()
        (target / "keep.txt").write_text("existing\n", encoding="utf-8")
        monkeypatch.setattr(
            backup_module.shutil, "disk_usage", lambda path: self._scarce()
        )
        with pytest.raises(
            NicoBackupError, match="Not enough free space for a restore"
        ):
            restore_backup(
                archive, passphrase=PASSPHRASE, target_home=target, force=True
            )
        assert (target / "keep.txt").read_text(encoding="utf-8") == "existing\n"
        assert not (target / "sessions.db").exists()
        assert not list(target.glob(".*.nico-restore"))
