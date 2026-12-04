"""A backup is admitted like any other workload, and its space is rechecked.

Phase 6 of Audit Fix 6: storage-heavy work estimates what it needs, asks the
resource controller, rechecks free space against the real container, and never
deletes an older backup to make room. A refusal leaves the NICO state and the
destination untouched.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from openjarvis.nico import backup as backup_module
from openjarvis.nico.admission import P_INTERACTIVE, AdmissionController
from openjarvis.nico.backup import NicoBackupError, create_backup
from openjarvis.nico.resources import (
    ResourceGovernor,
    ResourceSample,
    ResourceThresholds,
)


class Clock:
    def __init__(self) -> None:
        self.value = 1000.0

    def __call__(self) -> float:
        return self.value


class Sampler:
    def __init__(self, sample: ResourceSample) -> None:
        self.sample = sample

    def __call__(self) -> ResourceSample:
        return self.sample


def sample(**overrides) -> ResourceSample:
    values = dict(
        ram=30.0,
        cpu=10.0,
        disk=40.0,
        free_gb=300.0,
        total_mb=16384.0,
    )
    values.update(overrides)
    return ResourceSample(
        at=0.0,
        cpu_percent=values["cpu"],
        ram_used_mb=values["total_mb"] * values["ram"] / 100.0,
        ram_total_mb=values["total_mb"],
        ram_percent=values["ram"],
        disk_free_gb=values["free_gb"],
        disk_percent=values["disk"],
        vram_source="integrated",
    )


def controller(reading: ResourceSample | None = None) -> AdmissionController:
    clock = Clock()
    governor = ResourceGovernor(
        sampler=Sampler(reading or sample()),
        thresholds=ResourceThresholds(sustained_samples=3, sample_interval_seconds=0),
        clock=clock,
    )
    return AdmissionController(governor=governor, clock=clock, defer_seconds=60.0)


@pytest.fixture
def home_state(tmp_path, monkeypatch):
    """A minimal NICO home with one state file and a stubbed discovery walk."""
    home = tmp_path / "home"
    home.mkdir()
    config_file = home / "config.toml"
    config_file.write_text("[nico]\nenabled = true\n", encoding="utf-8")
    snapshot = backup_module._Discovery(home=home, files=(config_file,), shadowed=())
    monkeypatch.setattr(backup_module, "_discover", lambda config=None: snapshot)
    return home


def use_controller(monkeypatch, instance: AdmissionController) -> None:
    monkeypatch.setattr(
        "openjarvis.nico.admission.get_admission_controller",
        lambda config=None: instance,
    )


def no_temporaries(directory: Path) -> list[str]:
    return [
        item.name
        for item in directory.rglob("*")
        if item.name.endswith(".nico-tmp") or item.name.endswith(".nico-snapshot")
    ]


# ---------------------------------------------------------------------------
# Admission
# ---------------------------------------------------------------------------


def test_a_backup_is_deferred_while_the_user_is_talking(
    home_state, tmp_path, monkeypatch
):
    control = controller()
    use_controller(monkeypatch, control)
    destination = tmp_path / "out" / "state.nico-backup"

    with control.conversation():
        with pytest.raises(NicoBackupError, match="deferred"):
            create_backup(destination, config=SimpleNamespace(nico=SimpleNamespace()))

    assert destination.exists() is False
    assert no_temporaries(tmp_path) == []


def test_a_backup_is_admitted_when_the_machine_is_free(
    home_state, tmp_path, monkeypatch
):
    pytest.importorskip("cryptography", reason="security-signing extra not installed")
    control = controller()
    use_controller(monkeypatch, control)
    destination = tmp_path / "out" / "state.nico-backup"

    report = create_backup(
        destination,
        passphrase="correct horse battery staple",
        config=SimpleNamespace(nico=SimpleNamespace()),
        admission_priority=P_INTERACTIVE,
    )

    assert destination.exists() is True
    assert report["entries"] == 1
    assert control.active("backup") == 0
    assert no_temporaries(tmp_path) == []


def test_a_backup_is_refused_under_critical_disk_pressure(
    home_state, tmp_path, monkeypatch
):
    control = controller(sample(disk=98.5, free_gb=0.4))
    for _ in range(3):
        control.governor.evaluate(force=True)
    use_controller(monkeypatch, control)
    destination = tmp_path / "out" / "state.nico-backup"

    with pytest.raises(NicoBackupError, match="deferred") as excinfo:
        create_backup(destination, config=SimpleNamespace(nico=SimpleNamespace()))

    assert "disk" in str(excinfo.value).lower()
    assert destination.exists() is False


# ---------------------------------------------------------------------------
# The write-time recheck
# ---------------------------------------------------------------------------


def test_space_is_rechecked_before_the_archive_is_written(
    home_state, tmp_path, monkeypatch
):
    control = controller()
    use_controller(monkeypatch, control)
    calls = {"count": 0}
    original = backup_module.check_space

    def flaky_check(destination, required, *, purpose):
        calls["count"] += 1
        if calls["count"] >= 2:
            # The volume filled up between the estimate and the write.
            raise NicoBackupError(
                "Not enough free space for the backup archive: it needs "
                "10.0 MB and 1.0 MB is free."
            )
        return original(destination, required, purpose=purpose)

    monkeypatch.setattr(backup_module, "check_space", flaky_check)
    destination = tmp_path / "out" / "state.nico-backup"

    # An explicit passphrase keeps the test on the same code path on every
    # platform: without one, Linux refuses for a missing cipher long before the
    # write-time recheck this test is about.
    with pytest.raises(NicoBackupError, match="Not enough free space"):
        create_backup(
            destination,
            passphrase="correct horse battery staple",
            config=SimpleNamespace(nico=SimpleNamespace()),
        )

    assert calls["count"] == 2
    assert destination.exists() is False
    assert no_temporaries(tmp_path) == []
    assert control.active("backup") == 0


def test_an_existing_backup_is_never_removed_to_make_room(
    home_state, tmp_path, monkeypatch
):
    control = controller()
    use_controller(monkeypatch, control)
    original = tmp_path / "older.nico-backup"
    original.write_bytes(b"an older archive")

    def refuse(*args, **kwargs):
        raise NicoBackupError("refused for this test")

    monkeypatch.setattr(backup_module, "check_space", refuse)

    with pytest.raises(NicoBackupError):
        create_backup(
            tmp_path / "new.nico-backup",
            config=SimpleNamespace(nico=SimpleNamespace()),
        )

    assert original.read_bytes() == b"an older archive"


def test_the_estimate_includes_container_overhead_and_a_margin(home_state):
    estimate = backup_module.estimate_backup_size(
        SimpleNamespace(nico=SimpleNamespace())
    )

    payload = (home_state / "config.toml").stat().st_size
    assert estimate["payload_bytes"] == payload
    assert estimate["required_bytes"] > payload
