"""Bounded supervised logs: rotation, failure handling and wiring."""

from __future__ import annotations

import logging
from pathlib import Path

from openjarvis.cli.log_config import setup_logging
from openjarvis.nico.installer import Installer, InstallPaths
from openjarvis.nico.log_rotation import DEFAULT_MAX_BYTES, log_size, rotate_log


def installer(tmp_path: Path, *, platform: str = "nt") -> Installer:
    paths = InstallPaths(
        root=tmp_path / "install",
        data_home=tmp_path / "data",
        bin_dir=tmp_path / "install" / "bin",
        startup=tmp_path / "startup",
    )
    return Installer(
        paths=paths,
        config=None,
        runner=lambda argv, timeout=30.0: None,
        which=lambda name: None,
        ollama_probe=lambda: (False, [], ""),
        env={},
        executable="/opt/nico/bin/nico",
        platform=platform,
    )


def test_missing_log_is_not_rotated(tmp_path):
    assert rotate_log(tmp_path / "absent.log") is None


def test_small_log_is_left_alone(tmp_path):
    log = tmp_path / "small.log"
    log.write_text("x" * 10, encoding="utf-8")
    assert rotate_log(log, max_bytes=1024) is None
    assert log.read_text(encoding="utf-8") == "x" * 10
    assert not (tmp_path / "small.log.1").exists()


def test_large_log_is_rotated(tmp_path):
    log = tmp_path / "big.log"
    log.write_text("x" * 2048, encoding="utf-8")
    rotated = rotate_log(log, max_bytes=1024, backups=3)
    assert rotated == tmp_path / "big.log.1"
    assert rotated.read_text(encoding="utf-8") == "x" * 2048
    assert log.exists() is False


def test_backups_are_capped(tmp_path):
    log = tmp_path / "big.log"
    log.write_text("newest", encoding="utf-8")
    (tmp_path / "big.log.1").write_text("old-1", encoding="utf-8")
    (tmp_path / "big.log.2").write_text("old-2", encoding="utf-8")
    (tmp_path / "big.log.3").write_text("old-3", encoding="utf-8")

    rotate_log(log, max_bytes=1, backups=3)

    assert (tmp_path / "big.log.1").read_text(encoding="utf-8") == "newest"
    assert (tmp_path / "big.log.2").read_text(encoding="utf-8") == "old-1"
    assert (tmp_path / "big.log.3").read_text(encoding="utf-8") == "old-2"
    assert not (tmp_path / "big.log.4").exists()


def test_zero_backups_deletes_the_rotated_file(tmp_path):
    log = tmp_path / "big.log"
    log.write_text("x" * 64, encoding="utf-8")
    rotate_log(log, max_bytes=1, backups=0)
    assert not log.exists()


def test_locked_file_is_reported_not_truncated(tmp_path, monkeypatch):
    log = tmp_path / "busy.log"
    log.write_text("important", encoding="utf-8")

    def locked(self, target):
        raise OSError(32, "The process cannot access the file")

    monkeypatch.setattr(Path, "replace", locked)
    assert rotate_log(log, max_bytes=1, force=True) is None
    assert log.read_text(encoding="utf-8") == "important"


def test_log_size_of_missing_file_is_zero(tmp_path):
    assert log_size(tmp_path / "absent.log") == 0


def test_windows_wrapper_rotates_its_console_capture(tmp_path):
    body = installer(tmp_path).paths and installer(tmp_path)._wrapper_body()
    assert "GEQ" in body
    assert "move /y" in body
    assert "service.console.log" in body
    # The rotating app log is written by the server, not by this redirect.
    assert '>> "%LOG%" 2>&1' in body


def test_posix_wrapper_rotates_too(tmp_path):
    body = installer(tmp_path, platform="posix")._wrapper_body()
    assert "wc -c" in body
    assert 'mv "$LOG" "$LOG.1"' in body


def test_console_log_path_is_separate_from_the_app_log(tmp_path):
    paths = installer(tmp_path).paths
    assert paths.console_log_path != paths.log_path
    assert paths.console_log_path.name == "service.console.log"


def test_rotating_file_handler_bounds_a_written_log(tmp_path):
    log = tmp_path / "serve.log"
    logger = setup_logging(log_file=log, max_bytes=256, backups=2)
    logger = logging.getLogger("openjarvis")
    try:
        for index in range(200):
            logger.warning("line %03d %s", index, "x" * 20)
        assert log.exists()
        assert (tmp_path / "serve.log.1").exists()
        total = sum(path.stat().st_size for path in tmp_path.glob("serve.log*"))
        assert total < 4096
    finally:
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            extra = logging.getLogger(name)
            for handler in list(extra.handlers):
                handler.close()
                extra.removeHandler(handler)


def test_default_window_is_bounded():
    assert 1024 * 1024 <= DEFAULT_MAX_BYTES <= 64 * 1024 * 1024
