"""Cross-process ownership of a WhatsApp auth directory.

Two bridges over one login invalidate the session, so ownership must be
exclusive and stale-aware. These tests use temporary directories and recorded
process identities; nothing starts a bridge and no credential file is read.
"""

from __future__ import annotations

import json
import os
from unittest.mock import patch

import pytest

from openjarvis.channels._stubs import ChannelStatus
from openjarvis.channels.bridge_ownership import (
    LOCK_NAME,
    STATUS_NAME,
    AuthDirLock,
    clear_bridge_status,
    describe_owner,
    read_bridge_status,
    write_bridge_status,
)
from openjarvis.channels.whatsapp_baileys import WhatsAppBaileysChannel

LIVE_OTHER_PID = os.getppid()


def _auth(tmp_path):  # noqa: ANN001
    directory = tmp_path / "auth"
    directory.mkdir()
    return directory


def _write_lock(directory, record: dict) -> None:  # noqa: ANN001
    (directory / LOCK_NAME).write_text(json.dumps(record), encoding="utf-8")


# ---------------------------------------------------------------------------
# Mutual exclusion
# ---------------------------------------------------------------------------


def test_a_second_owner_is_refused(tmp_path):
    directory = _auth(tmp_path)
    first = AuthDirLock(directory, role="serve")
    second = AuthDirLock(directory, role="cli")

    assert first.acquire() is True
    assert second.acquire() is False
    assert first.held is True
    assert second.held is False

    first.release()


def test_the_lock_is_released_on_normal_shutdown(tmp_path):
    directory = _auth(tmp_path)
    first = AuthDirLock(directory)
    assert first.acquire()

    first.release()

    assert (directory / LOCK_NAME).exists() is False
    assert AuthDirLock(directory).acquire() is True


def test_releasing_someone_elses_lock_does_not_delete_it(tmp_path):
    directory = _auth(tmp_path)
    owner = AuthDirLock(directory)
    assert owner.acquire()

    intruder = AuthDirLock(directory)
    intruder.release()

    assert (directory / LOCK_NAME).is_file()


def test_a_context_manager_refuses_a_busy_directory(tmp_path):
    directory = _auth(tmp_path)
    holder = AuthDirLock(directory)
    assert holder.acquire()

    # ``pytest.raises`` on the class name rather than the imported object: some
    # suites in this repository reload channel modules, which re-creates the
    # class object and defeats an identity comparison without changing behaviour.
    with pytest.raises(RuntimeError) as excinfo:
        with AuthDirLock(directory):
            pass
    assert type(excinfo.value).__name__ == "AuthDirBusy"
    assert "already owned" in str(excinfo.value)

    holder.release()


def test_a_second_owner_in_the_same_process_is_refused(tmp_path):
    """Two channel objects in one process are two bridges, not one owner."""
    directory = _auth(tmp_path)
    first = AuthDirLock(directory)
    assert first.acquire()

    assert AuthDirLock(directory).acquire() is False
    first.release()


# ---------------------------------------------------------------------------
# Stale ownership
# ---------------------------------------------------------------------------


def test_a_dead_owner_is_reclaimed(tmp_path):
    directory = _auth(tmp_path)
    _write_lock(
        directory,
        {
            "version": 1,
            "token": "dead-owner",
            "pid": 999_999_999,
            "start": "",
            "role": "serve",
            "created_at": 1.0,
        },
    )

    owner = AuthDirLock(directory)

    assert owner.owner_is_stale(owner.owner() or {}) is True
    assert owner.acquire() is True


def test_a_recycled_pid_is_not_mistaken_for_the_owner(tmp_path):
    directory = _auth(tmp_path)
    lock = AuthDirLock(directory)
    record = {
        "version": 1,
        "token": "old",
        "pid": LIVE_OTHER_PID,
        # A start token that cannot match the live process: this is what a
        # recycled pid looks like.
        "start": "posix:not-this-process:1",
        "role": "serve",
        "created_at": 1.0,
    }

    if lock.owner_is_stale(record) is False:
        pytest.skip("this platform exposes no process start token")

    _write_lock(directory, record)
    assert lock.acquire() is True


def test_a_live_owner_with_a_matching_start_token_is_never_stolen(tmp_path):
    directory = _auth(tmp_path)
    holder = AuthDirLock(directory)
    assert holder.acquire()
    record = holder.owner() or {}

    assert holder.owner_is_stale(record) is False
    assert AuthDirLock(directory).acquire() is False
    holder.release()


def test_an_unreadable_lock_file_does_not_block_forever(tmp_path):
    directory = _auth(tmp_path)
    (directory / LOCK_NAME).write_text("{not json", encoding="utf-8")

    assert AuthDirLock(directory).acquire() is True


def test_the_owner_record_never_contains_credentials(tmp_path):
    directory = _auth(tmp_path)
    lock = AuthDirLock(directory, role="serve")
    assert lock.acquire()

    raw = (directory / LOCK_NAME).read_text(encoding="utf-8")
    record = json.loads(raw)

    assert set(record) == {"version", "token", "pid", "start", "role", "created_at"}


# ---------------------------------------------------------------------------
# Shared status for other processes
# ---------------------------------------------------------------------------


def test_a_status_file_round_trips_coarse_state_only(tmp_path):
    directory = _auth(tmp_path)

    assert write_bridge_status(
        directory,
        state="connected",
        account="nico",
        bridge_pid=4242,
        last_connected_at=123.0,
    )

    status = read_bridge_status(directory)
    assert status["state"] == "connected"
    assert status["account"] == "nico"
    assert status["bridge_pid"] == 4242
    assert status["owner_pid"] == os.getpid()
    assert "age_seconds" in status


def test_a_stale_status_is_not_reported_as_connected(tmp_path):
    directory = _auth(tmp_path)
    assert write_bridge_status(directory, state="connected")

    status = read_bridge_status(directory, now=10**12)

    assert status == {}


def test_a_corrupt_status_file_is_not_trusted(tmp_path):
    directory = _auth(tmp_path)
    (directory / STATUS_NAME).write_text("not json", encoding="utf-8")

    assert read_bridge_status(directory) == {}


def test_a_status_from_a_dead_owner_is_not_trusted(tmp_path):
    directory = _auth(tmp_path)
    path = directory / STATUS_NAME
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "state": "connected",
                "owner_pid": 999_999_999,
                "updated_at": 1e12,
            }
        ),
        encoding="utf-8",
    )

    assert read_bridge_status(directory, now=1e12) == {}


def test_an_unknown_schema_version_is_refused(tmp_path):
    directory = _auth(tmp_path)
    (directory / STATUS_NAME).write_text(
        json.dumps({"version": 99, "state": "connected", "owner_pid": os.getpid()}),
        encoding="utf-8",
    )

    assert read_bridge_status(directory) == {}


def test_a_clean_shutdown_clears_the_shared_status(tmp_path):
    directory = _auth(tmp_path)
    assert write_bridge_status(directory, state="connected")

    clear_bridge_status(directory)

    assert (directory / STATUS_NAME).exists() is False


def test_describe_owner_reports_the_holder(tmp_path):
    directory = _auth(tmp_path)
    holder = AuthDirLock(directory, role="serve")
    assert holder.acquire()

    owner = describe_owner(directory)

    assert owner == {"owned": True, "pid": os.getpid(), "role": "serve", "stale": False}
    holder.release()
    assert describe_owner(directory)["owned"] is False


# ---------------------------------------------------------------------------
# The channel respects ownership
# ---------------------------------------------------------------------------


def test_the_channel_refuses_to_bridge_a_directory_owned_elsewhere(
    tmp_path, monkeypatch
):  # noqa: ANN001
    directory = _auth(tmp_path)
    # A live lock owned by another process: the parent test runner's pid is
    # genuinely alive and is not this process.
    _write_lock(
        directory,
        {
            "version": 1,
            "token": "other-process",
            "pid": LIVE_OTHER_PID,
            "start": "",
            "role": "serve",
            "created_at": 1.0,
        },
    )
    channel = WhatsAppBaileysChannel(auth_dir=str(directory), role="cli")
    channel._runtime_dir = tmp_path
    monkeypatch.setattr(
        WhatsAppBaileysChannel,
        "_ensure_bridge",
        lambda self: tmp_path / "bridge.js",
    )

    with patch("openjarvis.channels.whatsapp_baileys.subprocess.Popen") as spawn:
        channel.connect()

    spawn.assert_not_called()
    assert channel.status() == ChannelStatus.ERROR
    assert channel._process is None


def test_the_channel_publishes_state_and_releases_its_lock(tmp_path, monkeypatch):
    directory = _auth(tmp_path)
    channel = WhatsAppBaileysChannel(auth_dir=str(directory), role="serve")
    channel._runtime_dir = tmp_path
    monkeypatch.setattr(
        WhatsAppBaileysChannel, "_ensure_bridge", lambda self: tmp_path / "bridge.js"
    )

    class _Process:
        pid = 777
        stdin = None
        stdout = None
        stderr = None

        def poll(self):  # noqa: ANN001
            return None

        def terminate(self):  # noqa: ANN001
            return None

        def wait(self, timeout=None):  # noqa: ANN001
            return 0

    monkeypatch.setattr(
        "openjarvis.channels.whatsapp_baileys.subprocess.Popen",
        lambda *args, **kwargs: _Process(),
    )

    channel.connect()
    assert (directory / LOCK_NAME).is_file()
    assert read_bridge_status(directory)["state"] == "connecting"

    channel.disconnect()

    assert (directory / LOCK_NAME).exists() is False
    assert (directory / STATUS_NAME).exists() is False
