"""Tests for guarded browser uploads and downloads."""

from __future__ import annotations

from pathlib import Path

import pytest

from openjarvis.core.config import JarvisConfig
from openjarvis.security import browser_guard
from openjarvis.tools import browser


def _config(tmp_path: Path, **nico: object) -> JarvisConfig:
    config = JarvisConfig()
    config.nico.enabled = True
    config.nico.browser_download_dir = str(tmp_path / "downloads")
    for key, value in nico.items():
        setattr(config.nico, key, value)
    return config


@pytest.fixture(autouse=True)
def _allowed(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "openjarvis.tools._paths.resolve_allowed_dirs",
        lambda allowed=None: [str(tmp_path)],
    )


def test_upload_path_accepts_a_document_inside_allowed_dirs(tmp_path):
    target = tmp_path / "report.pdf"
    target.write_bytes(b"%PDF-1.4")
    resolved, reason = browser.validate_upload_path(str(target))
    assert resolved == target.resolve()
    assert reason == ""


def test_upload_path_refuses_executables_and_sensitive_files(tmp_path):
    script = tmp_path / "setup.exe"
    script.write_bytes(b"MZ")
    assert browser.validate_upload_path(str(script))[0] is None

    env = tmp_path / ".env"
    env.write_text("TOKEN=1", encoding="utf-8")
    assert browser.validate_upload_path(str(env))[0] is None


def test_upload_path_refuses_files_outside_allowed_dirs(tmp_path, monkeypatch):
    outside = tmp_path.parent / "outside-doc.txt"
    outside.write_text("x", encoding="utf-8")
    monkeypatch.setattr(
        "openjarvis.tools._paths.resolve_allowed_dirs",
        lambda allowed=None: [str(tmp_path / "inside")],
    )
    assert browser.validate_upload_path(str(outside))[0] is None


def test_upload_path_enforces_the_size_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(browser, "_MAX_TRANSFER_BYTES", 4)
    target = tmp_path / "big.txt"
    target.write_text("too large", encoding="utf-8")
    resolved, reason = browser.validate_upload_path(str(target))
    assert resolved is None and "25 MB" in reason


def test_upload_domain_allow_list_supports_wildcards(tmp_path):
    config = _config(tmp_path, browser_upload_domains="example.com, *.trusted.test")
    assert browser.host_allowed_for_upload("https://example.com/form", config)
    assert browser.host_allowed_for_upload("https://a.trusted.test/upload", config)
    assert not browser.host_allowed_for_upload("https://evil.test/form", config)
    assert not browser.host_allowed_for_upload("https://notexample.com/", config)


def test_upload_domains_default_to_deny_everything(tmp_path):
    config = _config(tmp_path)
    assert browser.upload_domains(config) == []
    assert not browser.host_allowed_for_upload("https://example.com", config)


def test_download_destination_uses_configured_directory(tmp_path):
    target, reason = browser.validate_download_destination(
        "statement.pdf", config=_config(tmp_path)
    )
    assert target == (tmp_path / "downloads" / "statement.pdf").resolve()
    assert reason == ""


def test_download_destination_refuses_executables_and_collisions(tmp_path):
    config = _config(tmp_path)
    assert browser.validate_download_destination("setup.exe", config=config)[0] is None

    existing = tmp_path / "downloads" / "statement.pdf"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"old")
    resolved, reason = browser.validate_download_destination(
        "statement.pdf", config=config
    )
    assert resolved is None and "already exists" in reason


def test_guard_blocks_downloads_by_default_and_allows_an_approved_one():
    class Download:
        url = "https://example.com/file.pdf"
        suggested_filename = "file.pdf"

        def __init__(self) -> None:
            self.cancelled = False

        def cancel(self) -> None:
            self.cancelled = True

    guard = browser_guard.BrowserGuard()
    blocked = Download()
    guard._on_download(blocked)
    assert blocked.cancelled is True
    assert guard.report()["blocked_download_count"] == 1

    guard.allow_downloads = True
    allowed = Download()
    guard._on_download(allowed)
    assert allowed.cancelled is False
    report = guard.report()
    assert report["allowed_download_count"] == 1
    assert report["allowed_downloads"][0]["filename"] == "file.pdf"
