"""Tests for encrypted NICO backups: create, verify, restore, refuse."""

from __future__ import annotations

import base64
import io
import json
import os
import sqlite3
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

import pytest
from click.testing import CliRunner

from openjarvis.nico.backup import (
    BACKUP_FORMAT,
    BACKUP_VERSION,
    MIN_PASSPHRASE_CHARS,
    BackupEntry,
    NicoBackupError,
    _seal,
    available_ciphers,
    create_backup,
    inspect_backup,
    read_container,
    resolve_passphrase,
    restore_backup,
    state_files,
    verify_backup,
)

PASSPHRASE = "correct horse battery staple"


def require_cryptography():
    return pytest.importorskip(
        "cryptography", reason="security-signing extra not installed"
    )


def backup_config(home: Path, **paths: Any) -> SimpleNamespace:
    values = {
        "approvals_db_path": str(home / "approvals_gateway.db"),
        "mobile_db_path": str(home / "nico_mobile.db"),
        "mobile_pairing_file": str(home / "nico_pairing.json"),
        "device_registry_file": str(home / "nico_devices.db"),
        "backup_dir": "",
    }
    values.update(paths)
    return SimpleNamespace(
        nico=SimpleNamespace(**values),
        scheduler=SimpleNamespace(db_path=str(home / "scheduler.db")),
        memory=SimpleNamespace(db_path=str(home / "memory.db")),
        sessions=SimpleNamespace(db_path=str(home / "sessions.db")),
        traces=SimpleNamespace(db_path=str(home / "traces.db")),
        security=SimpleNamespace(audit_log_path=str(home / "audit.db")),
    )


def make_sqlite(path: Path, value: str) -> None:
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS items(name TEXT)")
        connection.execute("INSERT INTO items(name) VALUES(?)", (value,))
        connection.commit()
    finally:
        connection.close()


def read_sqlite(path: Path) -> str:
    connection = sqlite3.connect(str(path))
    try:
        row = connection.execute("SELECT name FROM items ORDER BY rowid").fetchone()
        return row[0] if row else ""
    finally:
        connection.close()


@pytest.fixture
def home(isolated_openjarvis_home):
    return isolated_openjarvis_home


@pytest.fixture
def populated(home):
    """A NICO home with config, two databases and a pairing file."""
    (home / "config.toml").write_text("[nico]\nenabled = true\n", encoding="utf-8")
    make_sqlite(home / "approvals_gateway.db", "approval-one")
    make_sqlite(home / "nico_mobile.db", "mobile-message")
    from openjarvis.nico.mobile import PairingStore

    code = PairingStore(home / "nico_pairing.json").pair()
    return SimpleNamespace(home=home, config=backup_config(home), code=code)


class TestPassphrase:
    def test_reads_first_line_from_file(self, tmp_path):
        path = tmp_path / "pass.txt"
        path.write_text(PASSPHRASE + "\nignored\n", encoding="utf-8")
        assert resolve_passphrase(path) == PASSPHRASE

    def test_falls_back_to_environment(self, tmp_path, monkeypatch):
        monkeypatch.setenv("NICO_BACKUP_PASSPHRASE", PASSPHRASE)
        assert resolve_passphrase(None) == PASSPHRASE

    def test_rejects_short_passphrases(self, tmp_path):
        path = tmp_path / "pass.txt"
        path.write_text("short\n", encoding="utf-8")
        with pytest.raises(NicoBackupError, match="at least"):
            resolve_passphrase(path)

    def test_missing_file_is_reported(self, tmp_path):
        with pytest.raises(NicoBackupError, match="Could not read"):
            resolve_passphrase(tmp_path / "missing.txt")

    def test_minimum_length_is_documented(self):
        assert MIN_PASSPHRASE_CHARS >= 12


class TestStateFiles:
    def test_collects_existing_files_only(self, populated):
        names = {path.name for path in state_files(populated.config)}
        assert names == {
            "config.toml",
            "approvals_gateway.db",
            "nico_mobile.db",
            "nico_pairing.json",
        }

    def test_skips_paths_outside_the_home(self, populated, tmp_path):
        outside = tmp_path / "elsewhere.db"
        make_sqlite(outside, "outside")
        config = backup_config(populated.home)
        config.memory = SimpleNamespace(db_path=str(outside))
        names = {path.name for path in state_files(config)}
        assert "elsewhere.db" not in names


class TestCreateAndInspect:
    def test_passphrase_backup_uses_aes(self, populated, tmp_path):
        require_cryptography()
        archive = tmp_path / "state.nico-backup"
        report = create_backup(archive, passphrase=PASSPHRASE, config=populated.config)
        assert report["cipher"] == "aes-256-gcm"
        assert report["entries"] == 4
        assert "config.toml" in report["files"]

    def test_container_leaks_no_paths_or_passphrase(self, populated, tmp_path):
        require_cryptography()
        archive = tmp_path / "state.nico-backup"
        create_backup(archive, passphrase=PASSPHRASE, config=populated.config)
        text = archive.read_text(encoding="utf-8")
        assert PASSPHRASE not in text
        assert "config.toml" not in text
        assert "approvals_gateway.db" not in text
        container = json.loads(text)
        assert container["format"] == BACKUP_FORMAT
        assert container["cipher"] == "aes-256-gcm"
        assert container["kdf"]["name"] == "scrypt"

    def test_refuses_to_overwrite_an_existing_archive(self, populated, tmp_path):
        require_cryptography()
        archive = tmp_path / "state.nico-backup"
        archive.write_text("keep me", encoding="utf-8")
        with pytest.raises(NicoBackupError, match="already exists"):
            create_backup(archive, passphrase=PASSPHRASE, config=populated.config)

    def test_inspect_does_not_need_the_passphrase(self, populated, tmp_path):
        require_cryptography()
        archive = tmp_path / "state.nico-backup"
        create_backup(archive, passphrase=PASSPHRASE, config=populated.config)
        metadata = inspect_backup(archive)
        assert metadata["encrypted"] is True
        assert metadata["cipher"] == "aes-256-gcm"
        assert metadata["bytes"] > 0
        assert "files" not in metadata

    def test_rejects_another_tool_format(self, tmp_path):
        path = tmp_path / "other.json"
        path.write_text(json.dumps({"format": "something-else"}), encoding="utf-8")
        with pytest.raises(NicoBackupError, match="not a NICO backup"):
            read_container(path)

    def test_rejects_unknown_version(self, tmp_path):
        path = tmp_path / "future.json"
        path.write_text(
            json.dumps({"format": BACKUP_FORMAT, "version": BACKUP_VERSION + 1}),
            encoding="utf-8",
        )
        with pytest.raises(NicoBackupError, match="Unsupported backup version"):
            read_container(path)

    @pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
    def test_archive_is_private(self, populated, tmp_path):
        require_cryptography()
        archive = tmp_path / "state.nico-backup"
        create_backup(archive, passphrase=PASSPHRASE, config=populated.config)
        assert archive.stat().st_mode & 0o777 == 0o600


class TestVerifyAndRestore:
    def test_verify_reports_every_entry(self, populated, tmp_path):
        require_cryptography()
        archive = tmp_path / "state.nico-backup"
        create_backup(archive, passphrase=PASSPHRASE, config=populated.config)
        report = verify_backup(archive, passphrase=PASSPHRASE)
        assert report["verified"] is True
        assert report["entries"] == 4
        assert set(report["files"]) == {
            "config.toml",
            "approvals_gateway.db",
            "nico_mobile.db",
            "nico_pairing.json",
        }

    def test_restore_into_a_fresh_home(self, populated, tmp_path):
        require_cryptography()
        archive = tmp_path / "state.nico-backup"
        create_backup(archive, passphrase=PASSPHRASE, config=populated.config)
        target = tmp_path / "restored"
        report = restore_backup(archive, passphrase=PASSPHRASE, target_home=target)
        assert report["verified"] is True
        assert (target / "config.toml").read_text(encoding="utf-8").startswith("[nico]")
        assert read_sqlite(target / "approvals_gateway.db") == "approval-one"
        assert read_sqlite(target / "nico_mobile.db") == "mobile-message"

    def test_restored_pairing_code_still_matches(self, populated, tmp_path):
        require_cryptography()
        from openjarvis.nico.mobile import PairingStore

        archive = tmp_path / "state.nico-backup"
        create_backup(archive, passphrase=PASSPHRASE, config=populated.config)
        target = tmp_path / "restored"
        restore_backup(archive, passphrase=PASSPHRASE, target_home=target)
        restored = PairingStore(target / "nico_pairing.json")
        assert restored.verify(populated.code) is True

    def test_restore_refuses_to_clobber_without_force(self, populated, tmp_path):
        require_cryptography()
        archive = tmp_path / "state.nico-backup"
        create_backup(archive, passphrase=PASSPHRASE, config=populated.config)
        with pytest.raises(NicoBackupError, match="--force"):
            restore_backup(archive, passphrase=PASSPHRASE, target_home=populated.home)

    def test_force_replaces_state_and_drops_stale_wal(self, populated, tmp_path):
        require_cryptography()
        archive = tmp_path / "state.nico-backup"
        create_backup(archive, passphrase=PASSPHRASE, config=populated.config)
        wal = populated.home / "approvals_gateway.db-wal"
        wal.write_bytes(b"stale wal")
        restore_backup(
            archive,
            passphrase=PASSPHRASE,
            target_home=populated.home,
            force=True,
        )
        assert read_sqlite(populated.home / "approvals_gateway.db") == "approval-one"
        assert not wal.exists()

    def test_wrong_passphrase_is_refused(self, populated, tmp_path):
        require_cryptography()
        archive = tmp_path / "state.nico-backup"
        create_backup(archive, passphrase=PASSPHRASE, config=populated.config)
        with pytest.raises(NicoBackupError, match="wrong passphrase|modified"):
            verify_backup(archive, passphrase="wrong passphrase entirely")

    def test_tampered_ciphertext_is_refused(self, populated, tmp_path):
        require_cryptography()
        archive = tmp_path / "state.nico-backup"
        create_backup(archive, passphrase=PASSPHRASE, config=populated.config)
        container = json.loads(archive.read_text(encoding="utf-8"))
        sealed = bytearray(base64.b64decode(container["ciphertext"]))
        sealed[0] ^= 0x01
        container["ciphertext"] = base64.b64encode(bytes(sealed)).decode("ascii")
        archive.write_text(json.dumps(container), encoding="utf-8")
        with pytest.raises(NicoBackupError, match="wrong passphrase|modified"):
            verify_backup(archive, passphrase=PASSPHRASE)


def craft_archive(
    path: Path,
    *,
    manifest_entries,
    files: Dict[str, bytes],
    passphrase: str,
) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(f"files/{name}", data)
        archive.writestr(
            "manifest.json",
            json.dumps(
                {
                    "payload": "nico-state",
                    "format": BACKUP_FORMAT,
                    "version": BACKUP_VERSION,
                    "created_at": "2026-01-01T00:00:00+00:00",
                    "entries": manifest_entries,
                }
            ),
        )
    container = {
        "format": BACKUP_FORMAT,
        "version": BACKUP_VERSION,
        "created_at": "2026-01-01T00:00:00+00:00",
        **_seal(buffer.getvalue(), passphrase),
    }
    path.write_text(json.dumps(container), encoding="utf-8")


class TestHostileArchives:
    def test_entry_name_traversal_is_refused(self):
        with pytest.raises(NicoBackupError, match="unsafe"):
            BackupEntry.from_dict(
                {"name": "../escape.txt", "size": 1, "sha256": "a" * 64}
            )

    def test_absolute_entry_name_is_refused(self):
        with pytest.raises(NicoBackupError, match="unsafe"):
            BackupEntry.from_dict(
                {"name": "/etc/passwd", "size": 1, "sha256": "a" * 64}
            )

    def test_manifest_hash_mismatch_is_refused(self, tmp_path):
        require_cryptography()
        import hashlib

        payload = b"hello"
        digest = hashlib.sha256(b"other").hexdigest()
        archive = tmp_path / "tampered.nico-backup"
        craft_archive(
            archive,
            manifest_entries=[
                {"name": "config.toml", "size": len(payload), "sha256": digest}
            ],
            files={"config.toml": payload},
            passphrase=PASSPHRASE,
        )
        with pytest.raises(NicoBackupError, match="Integrity check failed"):
            verify_backup(archive, passphrase=PASSPHRASE)

    def test_missing_payload_is_refused(self, tmp_path):
        require_cryptography()
        import hashlib

        archive = tmp_path / "missing.nico-backup"
        craft_archive(
            archive,
            manifest_entries=[
                {
                    "name": "config.toml",
                    "size": 1,
                    "sha256": hashlib.sha256(b"x").hexdigest(),
                }
            ],
            files={},
            passphrase=PASSPHRASE,
        )
        with pytest.raises(NicoBackupError, match="missing its payload"):
            verify_backup(archive, passphrase=PASSPHRASE)

    def test_a_lying_manifest_size_is_refused(self, tmp_path):
        require_cryptography()
        import hashlib

        payload = b"x" * 4096
        archive = tmp_path / "lying-size.nico-backup"
        craft_archive(
            archive,
            manifest_entries=[
                {
                    "name": "config.toml",
                    "size": 1,
                    "sha256": hashlib.sha256(payload).hexdigest(),
                }
            ],
            files={"config.toml": payload},
            passphrase=PASSPHRASE,
        )
        # A declared size that is smaller than the entry is how a crafted
        # archive hides its real payload; refuse instead of reading it.
        with pytest.raises(NicoBackupError, match="declares"):
            verify_backup(archive, passphrase=PASSPHRASE)

    def test_an_entry_over_the_size_limit_is_refused(self, tmp_path):
        require_cryptography()
        import hashlib

        from openjarvis.nico import backup as backup_module

        payload = b"x" * 16
        archive = tmp_path / "oversized.nico-backup"
        craft_archive(
            archive,
            manifest_entries=[
                {
                    "name": "config.toml",
                    "size": backup_module.MAX_ENTRY_BYTES + 1,
                    "sha256": hashlib.sha256(payload).hexdigest(),
                }
            ],
            files={"config.toml": payload},
            passphrase=PASSPHRASE,
        )
        with pytest.raises(NicoBackupError, match="larger than expected"):
            verify_backup(archive, passphrase=PASSPHRASE)

    def test_a_huge_declared_total_is_refused_before_reading(self, tmp_path):
        require_cryptography()
        import hashlib

        payload = b"x"
        files = {f"file{index}.toml": payload for index in range(3)}
        entries = [
            {
                "name": name,
                "size": 200 * 1024 * 1024,
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
            for name in files
        ]
        archive = tmp_path / "huge-total.nico-backup"
        craft_archive(
            archive,
            manifest_entries=entries,
            files=files,
            passphrase=PASSPHRASE,
        )
        # Every payload is held in memory during a restore, so the declared
        # total is bounded before the first entry is decompressed.
        with pytest.raises(NicoBackupError, match="more state than"):
            verify_backup(archive, passphrase=PASSPHRASE)


class TestCipherAvailability:
    def test_reports_modes(self):
        ciphers = available_ciphers()
        assert set(ciphers) == {"aes-256-gcm", "dpapi"}
        assert ciphers["dpapi"] is (os.name == "nt")

    @pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")
    def test_dpapi_roundtrip_without_a_passphrase(self, populated, tmp_path):
        archive = tmp_path / "state.nico-backup"
        report = create_backup(archive, config=populated.config)
        assert report["cipher"] == "dpapi"
        target = tmp_path / "restored"
        restore_backup(archive, target_home=target)
        assert read_sqlite(target / "approvals_gateway.db") == "approval-one"

    @pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")
    def test_dpapi_archive_reports_its_limit(self, populated, tmp_path):
        archive = tmp_path / "state.nico-backup"
        create_backup(archive, config=populated.config)
        assert inspect_backup(archive)["cipher"] == "dpapi"


class TestBackupCli:
    def invoke(self, monkeypatch, args, config):
        from openjarvis.cli.backup_cmd import backup

        monkeypatch.setattr("openjarvis.core.config.load_config", lambda: config)
        return CliRunner().invoke(backup, args)

    def test_create_inspect_verify_restore(self, populated, tmp_path, monkeypatch):
        require_cryptography()
        pass_file = tmp_path / "pass.txt"
        pass_file.write_text(PASSPHRASE + "\n", encoding="utf-8")
        archive = tmp_path / "cli.nico-backup"

        result = self.invoke(
            monkeypatch,
            [
                "create",
                "--out",
                str(archive),
                "--passphrase-file",
                str(pass_file),
                "--json",
            ],
            populated.config,
        )
        assert result.exit_code == 0, result.output
        created = json.loads(result.output)
        assert created["cipher"] == "aes-256-gcm"
        assert PASSPHRASE not in result.output

        result = self.invoke(monkeypatch, ["inspect", str(archive)], populated.config)
        assert result.exit_code == 0, result.output
        assert "aes-256-gcm" in result.output

        result = self.invoke(
            monkeypatch,
            ["verify", str(archive), "--passphrase-file", str(pass_file)],
            populated.config,
        )
        assert result.exit_code == 0, result.output
        assert "Verified" in result.output

        target = tmp_path / "cli-restore"
        result = self.invoke(
            monkeypatch,
            [
                "restore",
                str(archive),
                "--passphrase-file",
                str(pass_file),
                "--home",
                str(target),
            ],
            populated.config,
        )
        assert result.exit_code == 0, result.output
        assert (target / "config.toml").exists()

    def test_wrong_passphrase_exits_non_zero(self, populated, tmp_path, monkeypatch):
        require_cryptography()
        pass_file = tmp_path / "pass.txt"
        pass_file.write_text(PASSPHRASE + "\n", encoding="utf-8")
        archive = tmp_path / "cli.nico-backup"
        self.invoke(
            monkeypatch,
            [
                "create",
                "--out",
                str(archive),
                "--passphrase-file",
                str(pass_file),
            ],
            populated.config,
        )
        wrong = tmp_path / "wrong.txt"
        wrong.write_text("another long passphrase\n", encoding="utf-8")
        result = self.invoke(
            monkeypatch,
            ["verify", str(archive), "--passphrase-file", str(wrong)],
            populated.config,
        )
        assert result.exit_code != 0
        assert "Could not decrypt" in result.output

    def test_missing_archive_is_reported(self, populated, tmp_path, monkeypatch):
        result = self.invoke(
            monkeypatch, ["inspect", str(tmp_path / "nope")], populated.config
        )
        assert result.exit_code != 0
        assert "Could not read" in result.output
