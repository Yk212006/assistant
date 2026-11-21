"""Tests for secure file creation helpers (Section 4)."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

from openjarvis.security.file_utils import (
    _BROAD_WINDOWS_SIDS,
    acl_is_private,
    secure_create,
    secure_mkdir,
    secure_write_text,
    windows_acl_sids,
    windows_current_user_sid,
)


def _tempdir() -> "tempfile.TemporaryDirectory[str]":
    return tempfile.TemporaryDirectory()


class TestSecureMkdir:
    """secure_mkdir should create owner-only directories."""

    def test_creates_directory_with_700(self) -> None:
        with _tempdir() as tmp:
            target = Path(tmp) / "secure_dir"
            result = secure_mkdir(target)
            assert result.is_dir()
            # POSIX: 0o700. Windows: a DACL with no broad principal.
            assert acl_is_private(target)

    def test_creates_parent_directories(self) -> None:
        with _tempdir() as tmp:
            target = Path(tmp) / "a" / "b" / "c"
            result = secure_mkdir(target)
            assert result.is_dir()

    def test_existing_directory_gets_permission_fix(self) -> None:
        with _tempdir() as tmp:
            target = Path(tmp) / "existing"
            target.mkdir(mode=0o755)
            secure_mkdir(target)
            assert acl_is_private(target)


class TestSecureCreate:
    """secure_create should create owner-only files."""

    def test_creates_file_with_600(self) -> None:
        with _tempdir() as tmp:
            target = Path(tmp) / "secure_file.db"
            result = secure_create(target)
            assert result.exists()
            assert acl_is_private(target)

    def test_existing_file_gets_permission_fix(self) -> None:
        with _tempdir() as tmp:
            target = Path(tmp) / "existing.db"
            target.write_text("data")
            os.chmod(target, 0o644)
            secure_create(target)
            assert acl_is_private(target)

    def test_creates_parent_directory_with_700(self) -> None:
        with _tempdir() as tmp:
            target = Path(tmp) / "sub" / "file.db"
            secure_create(target)
            assert acl_is_private(target.parent)


class TestSecureWrite:
    def test_written_secret_is_owner_only(self) -> None:
        with _tempdir() as tmp:
            target = Path(tmp) / "secret.txt"
            secure_write_text(target, "not-a-real-secret")
            assert target.read_text() == "not-a-real-secret"
            assert acl_is_private(target)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL semantics")
class TestWindowsAcl:
    """The Windows path must change the real DACL, not just a mode bit."""

    def test_private_file_excludes_broad_principals(self, tmp_path) -> None:
        target = secure_create(tmp_path / "secret.bin")
        sids = windows_acl_sids(target)
        assert sids is not None, "the ACL should be readable for verification"
        assert not (sids & _BROAD_WINDOWS_SIDS)
        current = windows_current_user_sid()
        assert current is not None
        assert current in sids

    def test_private_directory_excludes_broad_principals(self, tmp_path) -> None:
        target = secure_mkdir(tmp_path / "private")
        sids = windows_acl_sids(target)
        assert sids is not None
        assert not (sids & _BROAD_WINDOWS_SIDS)
