#!/usr/bin/env python3
"""Audit Fix 6 Linux verification harness.

The pytest modules under ``tests/nico`` prove the scheduling and admission
logic, but they run against injected samples and, for the whole ``tests/nico``
suite, an autouse fixture that replaces the sampler. They therefore cannot show
that *this platform's* psutil readings are sane, that a real nearly-full
filesystem refuses a backup, or that a pre-Audit-Fix-6 database migrates in
place. This script does exactly that and nothing else:

``platform``     uname, ``/proc/meminfo`` and psutil agreement, filesystem.
``sampling``     one real sample: ranges, no invented VRAM, statvfs agreement.
``hysteresis``   sustained critical (three samples) and the recovery margin.
``admission``    conversation/voice/alert admitted under pressure, background
                 deferred, per-workload budgets independent.
``migrations``   a legacy ``scheduler.db`` and ``shared_tasks`` table migrated in
                 place, idempotently, without losing queued work.
``disk_guard``   a real nearly-full filesystem refuses a backup with a reason,
                 leaves no temporary file and never removes an older archive.
``diagnostics``  the report shape, and that no secret or message text leaks.
``timing``       the costs Audit Fix 6 adds to the execution path.

Every section is a real code path; nothing is stubbed where the point is the
platform. It writes only under a temporary ``OPENJARVIS_HOME`` and exits
non-zero if a check fails.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List

#: Long enough to satisfy the 12-character minimum without being a real secret.
TEST_PASSPHRASE = "linux-verification-passphrase"


# ---------------------------------------------------------------------------
# Harness plumbing
# ---------------------------------------------------------------------------


class Context:
    """Temporary directories and options shared by the sections."""

    def __init__(self, workspace: Path, tiny_volume: Path | None) -> None:
        self.workspace = workspace
        self.root = Path(tempfile.mkdtemp(prefix="nico-fix6-"))
        self.home = self.root / "openjarvis-home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.tiny_volume = tiny_volume
        self.data: Dict[str, Any] = {}

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


class Runner:
    def __init__(self) -> None:
        self.sections: List[Dict[str, Any]] = []

    def run(
        self, name: str, function: Callable[[Context], Any], context: Context
    ) -> None:
        started = time.perf_counter()
        print(f"\n== {name} ==", flush=True)
        try:
            result = function(context) or {}
        except Exception as exc:  # noqa: BLE001 - a failed check is the output
            elapsed = time.perf_counter() - started
            print(f"FAIL {name}: {type(exc).__name__}: {exc}", flush=True)
            traceback.print_exc()
            self.sections.append(
                {
                    "name": name,
                    "status": "fail",
                    "error": f"{type(exc).__name__}: {exc}",
                    "seconds": round(elapsed, 3),
                }
            )
            return
        elapsed = time.perf_counter() - started
        status = "skipped" if result.get("skipped") else "pass"
        print(f"{status.upper():7s} {name} ({elapsed:.2f}s)", flush=True)
        for key, value in result.items():
            if key == "skipped":
                print(f"        skipped: {value}", flush=True)
            elif isinstance(value, (int, float, str, bool)):
                print(f"        {key}: {value}", flush=True)
            elif isinstance(value, dict):
                print(f"        {key}: {json.dumps(value, sort_keys=True)}", flush=True)
        self.sections.append(
            {
                "name": name,
                "status": status,
                "data": result,
                "seconds": round(elapsed, 3),
            }
        )

    @property
    def failures(self) -> List[Dict[str, Any]]:
        return [item for item in self.sections if item["status"] == "fail"]

    def report(self, context: Context) -> Dict[str, Any]:
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "python": sys.version.split()[0],
            "sections": self.sections,
            "failures": len(self.failures),
            "temp_root": str(context.root),
        }


def _timings(
    function: Callable[[], Any], count: int, warmup: int = 2
) -> Dict[str, Any]:
    """Return p50/p95/max microseconds for *count* calls of *function*."""
    for _ in range(warmup):
        function()
    values: List[float] = []
    for _ in range(count):
        started = time.perf_counter()
        function()
        values.append((time.perf_counter() - started) * 1_000_000.0)
    ordered = sorted(values)
    p95 = ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))]
    return {
        "n": count,
        "mean_us": round(statistics.fmean(values), 1),
        "p50_us": round(statistics.median(values), 1),
        "p95_us": round(p95, 1),
        "max_us": round(ordered[-1], 1),
    }


def _sample(**overrides: Any) -> Any:
    """A fixed sample for the admission and hysteresis checks."""
    from openjarvis.nico.resources import ResourceSample

    values: Dict[str, Any] = {
        "ram": 30.0,
        "cpu": 10.0,
        "disk": 40.0,
        "free_gb": 300.0,
        "total_mb": 16384.0,
    }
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


def _governor(*samples: Any, sustained: int = 3) -> Any:
    """A governor over scripted samples (the last one repeats)."""
    from openjarvis.nico.resources import ResourceGovernor, ResourceThresholds

    scripted = list(samples)
    state = {"index": 0}

    def sampler() -> Any:
        state["index"] += 1
        return scripted[min(state["index"] - 1, len(scripted) - 1)]

    return ResourceGovernor(
        sampler=sampler,
        thresholds=ResourceThresholds(
            sustained_samples=sustained, sample_interval_seconds=0
        ),
        clock=lambda: 1000.0,
    )


def _controller(*samples: Any, sustained: int = 3) -> Any:
    from openjarvis.nico.admission import AdmissionController

    return AdmissionController(
        governor=_governor(*samples, sustained=sustained),
        clock=lambda: 1000.0,
        defer_seconds=60.0,
    )


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------


def section_platform(context: Context) -> Dict[str, Any]:
    """Prove which platform this evidence comes from, and that the numbers agree."""
    import psutil

    uname = platform.uname()
    if not sys.platform.startswith("linux"):
        print(
            f"        note: running on {sys.platform}; this evidence is not Linux",
            flush=True,
        )
    memory = psutil.virtual_memory()
    meminfo_total = None
    meminfo_path = Path("/proc/meminfo")
    if meminfo_path.exists():
        for line in meminfo_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                meminfo_total = int(line.split()[1]) / 1024.0
                break
    # psutil and /proc must describe the same machine: a large disagreement
    # would make every admission decision wrong.
    if meminfo_total:
        delta = abs(memory.total / (1024 * 1024) - meminfo_total)
        assert delta < 32.0, (
            f"psutil reports {memory.total / (1024 * 1024):.0f} MB but /proc/meminfo "
            f"reports {meminfo_total:.0f} MB"
        )
    usage = shutil.disk_usage(str(Path.home()))
    return {
        "system": f"{uname.system} {uname.release} {uname.machine}",
        "python": sys.version.split()[0],
        "psutil": psutil.__version__,
        "cpu_count": psutil.cpu_count(),
        "ram_total_mb": round(memory.total / (1024 * 1024), 1),
        "meminfo_mb": round(meminfo_total, 1) if meminfo_total else "unavailable",
        "home_free_gb": round(usage.free / (1024**3), 1),
        "home_filesystem_measured": str(Path.home()),
        "nvidia_smi": bool(shutil.which("nvidia-smi")),
    }


def section_sampling(context: Context) -> Dict[str, Any]:
    """One real sample: sane ranges, no invented VRAM, statvfs agreement."""
    from openjarvis.nico import resources

    reading = resources.sample_once()
    assert 0.0 <= reading.ram_percent <= 100.0, reading.ram_percent
    assert reading.ram_total_mb > 0.0, reading.ram_total_mb
    assert reading.ram_used_mb <= reading.ram_total_mb * 1.02, (
        reading.ram_used_mb,
        reading.ram_total_mb,
    )
    assert reading.ram_available_mb >= 0.0
    assert 0.0 <= reading.disk_percent <= 100.0, reading.disk_percent
    assert reading.disk_free_gb >= 0.0
    assert 0.0 <= reading.cpu_percent <= 100.0, reading.cpu_percent

    # The target host has an integrated GPU: it must never be reported as
    # dedicated VRAM, and with no nvidia-smi nothing may be invented at all.
    if not shutil.which("nvidia-smi"):
        assert reading.vram_total_mb == 0.0, reading.vram_total_mb
        assert reading.vram_dedicated is False, reading.vram_dedicated
        assert reading.gpu_memory in {"none", "shared", "unknown"}, reading.gpu_memory

    usage = shutil.disk_usage(str(Path.home()))
    reported = usage.used / usage.total * 100.0
    assert abs(reported - reading.disk_percent) < 1.5, (
        f"statvfs says {reported:.1f}% but psutil reported {reading.disk_percent:.1f}%"
    )

    # The governor must serve the cache instead of sampling again.
    from openjarvis.nico.resources import ResourceGovernor, ResourceThresholds

    calls = {"count": 0}

    def counted() -> Any:
        calls["count"] += 1
        return reading

    governor = ResourceGovernor(
        sampler=counted,
        thresholds=ResourceThresholds(sample_interval_seconds=3600.0),
        clock=time.monotonic,
    )
    for _ in range(20):
        governor.evaluate()
    assert calls["count"] == 1, f"20 evaluations took {calls['count']} samples"

    return {
        "cpu_percent": round(reading.cpu_percent, 1),
        "ram_percent": round(reading.ram_percent, 1),
        "ram_available_mb": round(reading.ram_available_mb, 1),
        "disk_percent": round(reading.disk_percent, 1),
        "disk_free_gb": round(reading.disk_free_gb, 1),
        "gpu_memory": reading.gpu_memory,
        "vram_total_mb": reading.vram_total_mb,
        "psutil_disk_percent": round(reported, 1),
        "cached_evaluations": 20,
        "samples_taken": calls["count"],
    }


def section_hysteresis(context: Context) -> Dict[str, Any]:
    """A single spike is not critical; recovery needs the full margin."""
    current = {"value": _sample(ram=40.0, cpu=5.0, disk=30.0)}
    from openjarvis.nico.resources import ResourceGovernor, ResourceThresholds

    governor = ResourceGovernor(
        sampler=lambda: current["value"],
        thresholds=ResourceThresholds(sustained_samples=3, sample_interval_seconds=0),
        clock=lambda: 1000.0,
    )
    assert governor.evaluate().level == "ok"

    # One reading above 95 % must not be enough.
    current["value"] = _sample(ram=97.0, cpu=5.0, disk=30.0)
    first = governor.evaluate().level
    assert first == "warn", f"a single critical sample became {first}"
    second = governor.evaluate().level
    assert second == "warn", f"two critical samples became {second}"
    third = governor.evaluate().level
    assert third == "critical", f"three critical samples stayed {third}"

    # 93 % is above the threshold minus the 5-point margin: stay critical.
    current["value"] = _sample(ram=93.0, cpu=5.0, disk=30.0)
    assert governor.evaluate().level == "critical", "93% cleared a 95% critical"
    # 89 % is below 90 %: the margin is satisfied, fall to warn.
    current["value"] = _sample(ram=89.0, cpu=5.0, disk=30.0)
    assert governor.evaluate().level == "warn", "the recovery margin did not apply"
    # 79 % is below 80 % (warn minus the margin): back to ok.
    current["value"] = _sample(ram=79.0, cpu=5.0, disk=30.0)
    assert governor.evaluate().level == "ok", "the warn level did not clear"

    # A CPU spike behaves the same way, on its own thresholds.
    current["value"] = _sample(ram=40.0, cpu=99.0, disk=30.0)
    assert governor.evaluate().level != "critical", "one CPU spike became critical"
    governor.evaluate()
    assert governor.evaluate().level == "critical", "sustained CPU did not escalate"

    return {
        "single_spike_level": first,
        "sustained_samples_required": 3,
        "recovery_margin_percent": 5.0,
        "sequenced": "ok -> warn (x2) -> critical -> critical@93 -> warn@89 -> ok@79",
    }


def section_admission(context: Context) -> Dict[str, Any]:
    """The user's work is admitted; background work is deferred with a reason."""
    from openjarvis.nico.admission import Workload

    control = _controller(*[_sample(ram=97.0, cpu=60.0, disk=50.0)] * 8)
    for _ in range(4):
        control.governor.evaluate(force=True)
    assert control.governor.evaluate(force=True).level == "critical"

    conversation = control.decide(Workload.CONVERSATION, cpu_bound=False)
    assert conversation.allowed, conversation.deferred_reason
    assert conversation.degraded, "a conversation under pressure must report degraded"
    voice = control.decide(Workload.VOICE, cpu_bound=False)
    assert voice.allowed, voice.deferred_reason
    alert = control.decide(Workload.ALERT, cpu_bound=False)
    assert alert.allowed, alert.deferred_reason

    practice = control.decide(Workload.LEETCODE)
    assert not practice.allowed, "practice work ran at critical memory pressure"
    assert practice.deferred_reason, "a refusal must carry a reason"
    project = control.decide(Workload.PROJECT)
    assert not project.allowed, "project work ran at critical memory pressure"

    # Per-workload budgets: one full browser slot must not block another lane.
    free = _controller(*[_sample()] * 8)
    first_browser = free.begin(Workload.BROWSER)
    assert first_browser.allowed, first_browser.deferred_reason
    second_browser = free.begin(Workload.BROWSER)
    assert not second_browser.allowed, "a browser slot was handed out twice"
    scheduled = free.begin(Workload.SCHEDULED)
    assert scheduled.allowed, (
        f"a full browser lane blocked the scheduled lane: {scheduled.deferred_reason}"
    )
    free.end(Workload.BROWSER)
    free.end(Workload.SCHEDULED)

    # A backup is deferred while the user is in a conversation.
    talking = _controller(*[_sample()] * 8)
    with talking.conversation():
        backup = talking.decide(Workload.BACKUP, cpu_bound=False, disk_gb=0.2)
    assert not backup.allowed, "a backup ran during a conversation"
    assert "conversation" in (backup.deferred_reason or ""), backup.deferred_reason

    latency = _timings(lambda: free.decide(Workload.SCHEDULED), count=300, warmup=20)
    return {
        "critical_conversation_admitted": conversation.allowed,
        "critical_voice_admitted": voice.allowed,
        "critical_alert_admitted": alert.allowed,
        "practice_refused": practice.deferred_reason,
        "project_refused": project.deferred_reason,
        "browser_slot_exhausted": second_browser.deferred_reason,
        "scheduled_lane_admitted": scheduled.allowed,
        "backup_during_conversation": backup.deferred_reason,
        "admission_decision": latency,
    }


def section_migrations(context: Context) -> Dict[str, Any]:
    """A pre-Audit-Fix-6 database gains its columns without losing work."""
    from openjarvis.scheduler.store import SchedulerStore

    legacy = context.root / "legacy-scheduler.db"
    connection = sqlite3.connect(str(legacy))
    connection.executescript(
        """
        CREATE TABLE scheduled_tasks (
            id              TEXT PRIMARY KEY,
            prompt          TEXT    NOT NULL,
            schedule_type   TEXT    NOT NULL,
            schedule_value  TEXT    NOT NULL,
            context_mode    TEXT    NOT NULL DEFAULT 'isolated',
            status          TEXT    NOT NULL DEFAULT 'active',
            next_run        TEXT,
            last_run        TEXT,
            agent           TEXT    NOT NULL DEFAULT 'simple',
            tools           TEXT    NOT NULL DEFAULT '',
            metadata        TEXT    NOT NULL DEFAULT '{}'
        );
        CREATE TABLE task_run_logs (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id     TEXT    NOT NULL,
            started_at  TEXT    NOT NULL,
            finished_at TEXT,
            success     INTEGER NOT NULL DEFAULT 0,
            result      TEXT    NOT NULL DEFAULT '',
            error       TEXT    NOT NULL DEFAULT ''
        );
        """
    )
    # WAL is what the server actually uses; the migration must work in it.
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute(
        "INSERT INTO scheduled_tasks (id, prompt, schedule_type, schedule_value,"
        " status, next_run, metadata) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "queued-before-upgrade",
            "routine check written before the upgrade",
            "interval",
            "3600",
            "active",
            (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
            json.dumps({"note": "kept"}),
        ),
    )
    connection.execute(
        "INSERT INTO task_run_logs (task_id, started_at, success, result)"
        " VALUES (?, ?, ?, ?)",
        ("queued-before-upgrade", "2026-01-01T00:00:00+00:00", 1, "old run"),
    )
    connection.commit()
    connection.close()

    store = SchedulerStore(str(legacy))
    try:
        columns = {
            row[1]
            for row in sqlite3.connect(str(legacy)).execute(
                "PRAGMA table_info(scheduled_tasks)"
            )
        }
        assert "priority" in columns and "deadline" in columns, sorted(columns)

        row = store.get_task("queued-before-upgrade")
        assert row is not None, "the queued task disappeared in the migration"
        assert row["priority"] == 3, row["priority"]
        assert row["deadline"] is None, row["deadline"]
        assert row["status"] == "active", row["status"]
        assert row["metadata"] == {"note": "kept"}, row["metadata"]
        assert row["prompt"].startswith("routine check"), row["prompt"]

        due = store.get_due_tasks(datetime.now(timezone.utc).isoformat())
        assert [item["id"] for item in due] == ["queued-before-upgrade"], [
            item["id"] for item in due
        ]

        # Priority ordering applies to rows created after the upgrade.
        for task_id, priority in (("practice", 5), ("weekly", 4)):
            store.save_task(
                {
                    "id": task_id,
                    "prompt": task_id,
                    "schedule_type": "interval",
                    "schedule_value": "3600",
                    "status": "active",
                    "next_run": (
                        datetime.now(timezone.utc) - timedelta(minutes=30)
                    ).isoformat(),
                    "priority": priority,
                }
            )
        order = [
            item["id"]
            for item in store.get_due_tasks(datetime.now(timezone.utc).isoformat())
        ]
        assert order.index("weekly") < order.index("practice"), order
    finally:
        store.close()

    # Idempotence: migrating an already-migrated database changes nothing.
    reopened = SchedulerStore(str(legacy))
    try:
        again = reopened.get_task("queued-before-upgrade")
        assert again is not None and again["priority"] == 3, again
        assert len(reopened.list_tasks()) == 3, len(reopened.list_tasks())
        logs = (
            sqlite3.connect(str(legacy))
            .execute("SELECT COUNT(*) FROM task_run_logs")
            .fetchone()[0]
        )
        assert logs == 1, f"run logs were lost: {logs}"
    finally:
        reopened.close()

    # A fresh database is created with the same shape.
    fresh = context.root / "fresh-scheduler.db"
    fresh_store = SchedulerStore(str(fresh))
    try:
        fresh_store.save_task(
            {
                "id": "fresh",
                "prompt": "fresh",
                "schedule_type": "interval",
                "schedule_value": "3600",
                "status": "active",
            }
        )
        fresh_row = fresh_store.get_task("fresh")
        assert fresh_row["priority"] == 3 and fresh_row["deadline"] is None, fresh_row
    finally:
        fresh_store.close()

    # The shared multi-device registry migrates the same way.
    from openjarvis.server.multidevice import TASK_PENDING, TaskRegistry

    shared = context.root / "legacy-shared.db"
    connection = sqlite3.connect(str(shared))
    connection.executescript(
        """
        CREATE TABLE shared_tasks (
            task_id         TEXT PRIMARY KEY,
            kind            TEXT NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE,
            device_id       TEXT NOT NULL DEFAULT '',
            status          TEXT NOT NULL DEFAULT 'pending',
            payload         TEXT NOT NULL DEFAULT '{}',
            progress        TEXT NOT NULL DEFAULT '{}',
            result          TEXT NOT NULL DEFAULT '',
            error           TEXT NOT NULL DEFAULT '',
            created_at      REAL NOT NULL,
            updated_at      REAL NOT NULL
        );
        """
    )
    connection.execute(
        "INSERT INTO shared_tasks (task_id, kind, idempotency_key, status,"
        " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        ("pending-before-upgrade", "agent", "legacy", TASK_PENDING, 1.0, 1.0),
    )
    connection.commit()
    connection.close()

    registry = TaskRegistry(shared)
    try:
        recovered = registry.get("pending-before-upgrade")
        assert recovered is not None, "the pending shared task disappeared"
        assert recovered.priority == 3, recovered.priority
        assert recovered.status == TASK_PENDING, recovered.status
        assert list(registry.pending_ids()) == ["pending-before-upgrade"]
        practice_task, _ = registry.submit("leetcode", idempotency_key="p", priority=5)
        urgent_task, _ = registry.submit("alert", idempotency_key="a", priority=1)
        order = list(registry.pending_ids())
        assert order.index(urgent_task.task_id) < order.index(practice_task.task_id), (
            order
        )
    finally:
        registry.close()

    registry = TaskRegistry(shared)
    try:
        assert len(list(registry.pending_ids())) == 3, "idempotent reopen changed rows"
    finally:
        registry.close()

    return {
        "scheduler_columns": sorted(columns),
        "legacy_priority_default": 3,
        "legacy_deadline": "NULL",
        "legacy_task_preserved": True,
        "run_logs_preserved": logs,
        "idempotent_reopen": True,
        "fresh_database_default_priority": 3,
        "shared_registry_default_priority": 3,
        "order_p4_before_p5": True,
    }


def section_disk_guard(context: Context) -> Dict[str, Any]:
    """A real filesystem with no room refuses a backup and keeps the old one."""
    from openjarvis.nico.backup import (
        NicoBackupError,
        available_ciphers,
        create_backup,
        free_bytes,
        verify_backup,
    )

    ciphers = available_ciphers()
    if not ciphers.get("aes-256-gcm"):
        return {
            "skipped": (
                "the security-signing extra is not installed, so a Linux backup "
                "cannot be encrypted (there is no DPAPI fallback here); install "
                "it with: uv sync --extra security-signing"
            )
        }

    # A minimal but real NICO home: OPENJARVIS_HOME points at it.
    config_file = context.home / "config.toml"
    if not config_file.exists():
        config_file.write_text("[nico]\nenabled = true\n", encoding="utf-8")
    database = context.home / "memory.db"
    if not database.exists():
        connection = sqlite3.connect(str(database))
        connection.execute("CREATE TABLE facts (id INTEGER PRIMARY KEY, body TEXT)")
        connection.execute("INSERT INTO facts (body) VALUES ('verified state')")
        connection.commit()
        connection.close()

    backups = context.root / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    target = backups / "linux-verification.nico"
    created = create_backup(target, passphrase=TEST_PASSPHRASE)
    verified = verify_backup(target, passphrase=TEST_PASSPHRASE)
    assert verified["verified"] is True, verified
    assert target.exists(), "no archive was written"
    assert created["bytes"] > 0

    mode = None
    if os.name == "posix":
        mode = oct(target.stat().st_mode & 0o777)
        assert mode == "0o600", f"the archive is not owner-only: {mode}"
    leftovers = [
        path.name
        for path in backups.iterdir()
        if path.name.endswith((".nico-tmp", ".nico-snapshot", ".nico-restore"))
    ]
    assert leftovers == [], f"temporary files were left behind: {leftovers}"

    # An existing archive is never silently overwritten.
    try:
        create_backup(target, passphrase=TEST_PASSPHRASE)
    except NicoBackupError as exc:
        assert "already exists" in str(exc), exc
    else:
        raise AssertionError("a second backup overwrote an existing archive")

    result: Dict[str, Any] = {
        "archive_bytes": created["bytes"],
        "entries": created["entries"],
        "verified": True,
        "mode": mode or "n/a (not POSIX)",
        "temporary_files_left": leftovers,
        "existing_archive_never_overwritten": True,
    }

    volume = context.tiny_volume
    if volume is None:
        result["tiny_volume"] = "not supplied (skipped the nearly-full filesystem)"
        return result

    volume = Path(volume)
    assert volume.is_dir(), f"{volume} is not a directory"
    total = shutil.disk_usage(str(volume)).total
    free = free_bytes(volume / "probe") or 0
    assert free is not None and free > 0, f"could not measure free space on {volume}"

    # Leave less room than any backup needs, so the guard is what refuses.
    fill = max(0, free - 4 * 1024 * 1024)
    filler = volume / "filler.bin"
    if fill:
        with open(filler, "wb") as handle:
            handle.truncate(fill)
    previous = volume / "earlier.nico"
    previous.write_text("an older backup that must survive", encoding="utf-8")
    before = previous.read_text(encoding="utf-8")
    free_now = free_bytes(volume / "probe") or 0

    refused = None
    try:
        create_backup(volume / "second.nico", passphrase=TEST_PASSPHRASE)
    except NicoBackupError as exc:
        refused = str(exc)
    assert refused is not None, "a backup was written to a filesystem with no room"
    assert "space" in refused.lower(), refused
    assert (volume / "second.nico").exists() is False, (
        "a refused backup left an archive behind"
    )
    assert previous.read_text(encoding="utf-8") == before, (
        "the older archive was modified to make room"
    )
    assert [p.name for p in volume.iterdir() if p.name.endswith(".nico-tmp")] == [], (
        "a refused backup left a temporary file"
    )

    result.update(
        {
            "tiny_volume": str(volume),
            "tiny_volume_bytes": total,
            "tiny_volume_free_before": round(free_now / (1024**2), 1),
            "refusal": refused,
            "older_archive_preserved": True,
        }
    )
    filler.unlink(missing_ok=True)
    return result


def section_diagnostics(context: Context) -> Dict[str, Any]:
    """The report carries counts and reasons, never secrets or message text."""
    from openjarvis.nico.diagnostics import render, resource_diagnostics

    # A planted secret and a planted prompt: neither may appear in a report.
    marker_secret = "sk-live-" + "0" * 12 + "planted"
    marker_prompt = "PRIVATE-PROMPT-MARKER-9f3a"
    os.environ["OPENAI_API_KEY"] = marker_secret

    from openjarvis.nico.scheduler import scheduler_db_path

    scheduler_path = Path(scheduler_db_path(None))
    if scheduler_path.parent:
        scheduler_path.parent.mkdir(parents=True, exist_ok=True)
    from openjarvis.scheduler.store import SchedulerStore

    store = SchedulerStore(scheduler_path)
    try:
        store.save_task(
            {
                "id": "planted",
                "prompt": marker_prompt,
                "schedule_type": "interval",
                "schedule_value": "3600",
                "status": "active",
                "next_run": (
                    datetime.now(timezone.utc) - timedelta(minutes=5)
                ).isoformat(),
                "priority": 4,
                "metadata": {
                    "deferred": {
                        "reason": "RAM at 96% (critical)",
                        "at": time.time(),
                        "count": 2,
                        "retry_at": (datetime.now(timezone.utc)).isoformat(),
                    }
                },
            }
        )
    finally:
        store.close()

    report = resource_diagnostics(None, include_models=False, include_tasks=True)
    text = json.dumps(report)
    assert marker_secret not in text, "the diagnostics report leaked an API key"
    assert marker_prompt not in text, "the diagnostics report leaked a task prompt"
    for key in ("resources", "admission", "tasks", "storage", "generated_at"):
        assert key in report, f"the report has no {key!r} section"
    assert report["tasks"]["total"] >= 1, report["tasks"]
    assert "4" in report["tasks"]["by_priority"], report["tasks"]["by_priority"]
    assert report["tasks"]["deferred_count"] >= 1, report["tasks"]
    assert report["resources"]["thresholds"]["ram_critical_percent"] == 95.0

    rendered = render(report)
    assert rendered.strip(), "the rendered report is empty"
    assert marker_secret not in rendered and marker_prompt not in rendered

    # Asking for a report must not create state when nothing exists. A fresh
    # process is used because the home directory resolves once per process.
    fresh = context.root / "fresh-home"
    fresh.mkdir(exist_ok=True)
    environment = dict(os.environ, OPENJARVIS_HOME=str(fresh))
    environment.pop("OPENJARVIS_CONFIG", None)
    process = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [
            sys.executable,
            "-c",
            "import json;"
            "from openjarvis.nico.diagnostics import resource_diagnostics;"
            "print(json.dumps(resource_diagnostics(None, include_models=False)))",
        ],
        capture_output=True,
        text=True,
        env=environment,
        timeout=180,
    )
    assert process.returncode == 0, process.stderr[-2000:]
    empty = json.loads(process.stdout.strip().splitlines()[-1])
    assert empty.get("tasks", {}).get("total", 0) == 0, empty.get("tasks")
    assert not (fresh / "scheduler.db").exists(), (
        f"diagnostics created a scheduler database: {[p.name for p in fresh.iterdir()]}"
    )

    return {
        "sections": sorted(report),
        "tasks_total": report["tasks"]["total"],
        "deferred_listed": report["tasks"]["deferred_count"],
        "secrets_absent": True,
        "prompt_text_absent": True,
        "render_lines": len(rendered.splitlines()),
        "creates_state": False,
    }


def section_timing(context: Context) -> Dict[str, Any]:
    """Measure what Audit Fix 6 adds to the execution path, on this host."""
    from types import SimpleNamespace

    from openjarvis.nico import resources
    from openjarvis.nico.admission import AdmissionController, Workload
    from openjarvis.nico.model_lifecycle import ModelLifecycleManager
    from openjarvis.nico.resources import ResourceGovernor, ResourceThresholds

    sample_cost = _timings(resources.sample_once, count=10, warmup=1)

    fixed = _sample()
    governor = ResourceGovernor(
        sampler=lambda: fixed,
        thresholds=ResourceThresholds(sample_interval_seconds=3600.0),
        clock=time.monotonic,
    )
    governor.evaluate()
    cached_cost = _timings(governor.evaluate, count=500, warmup=20)

    control = AdmissionController(governor=governor, clock=time.monotonic)
    conversation_cost = _timings(
        lambda: control.decide(Workload.CONVERSATION, cpu_bound=False),
        count=500,
        warmup=20,
    )
    background_cost = _timings(
        lambda: control.decide(Workload.SCHEDULED), count=500, warmup=20
    )

    # The guard a chat turn pays: a counter under a lock, no engine call. The
    # loader below is injected, so this measures the guard and not Ollama.
    class LocalLifecycle(ModelLifecycleManager):
        @property
        def engine_name(self) -> str:
            return "ollama"

        def _status(self, model_id: str) -> Any:
            return SimpleNamespace(
                installed=True,
                fits=True,
                required_gb=1.0,
                available_gb=8.0,
                device="cpu",
                fit_reason="",
            )

    lifecycle = LocalLifecycle(
        loader=lambda model: None,
        unloader=lambda model: None,
        residency_limit=1,
        idle_seconds=0.0,
    )
    with lifecycle.lease("verification-model"):
        pass
    assert lifecycle.is_loaded("verification-model")

    def guarded() -> None:
        with lifecycle.reference("verification-model"):
            pass

    reference_cost = _timings(guarded, count=500, warmup=20)

    # While a request holds the reference, idle eviction must leave it alone.
    with lifecycle.reference("verification-model"):
        evicted_while_serving = lifecycle.evict_idle(now=time.monotonic() + 10_000)
    evicted_when_idle = lifecycle.evict_idle(now=time.monotonic() + 10_000)
    assert evicted_while_serving == [], evicted_while_serving
    assert evicted_when_idle == ["verification-model"], evicted_when_idle

    return {
        "sample_once": sample_cost,
        "cached_evaluation": cached_cost,
        "conversation_decision": conversation_cost,
        "background_decision": background_cost,
        "model_reference_guard": reference_cost,
        "evicted_while_serving": evicted_while_serving,
        "evicted_when_idle": evicted_when_idle,
    }


def section_tick(context: Context) -> Dict[str, Any]:
    """One scheduler cycle with 50 due tasks, claimed and ordered by priority."""
    from openjarvis.core.config import JarvisConfig
    from openjarvis.nico.scheduler import DEFAULT_TICK_LIMIT, NicoTaskScheduler
    from openjarvis.scheduler.store import SchedulerStore
    from openjarvis.security.permission_gateway import PermissionGateway, RiskLevel

    config = JarvisConfig()
    config.nico.quiet_hours_enabled = False
    config.nico.admission_task_defer_seconds = 60.0

    database = context.root / "tick-scheduler.db"
    store = SchedulerStore(str(database))
    gateway = PermissionGateway(
        db_path=str(context.root / "tick-approvals.db"),
        auto_approve_max_risk=RiskLevel.LOW,
        approval_ttl_seconds=60,
    )

    class System:
        def ask(self, prompt: str, **kwargs: Any) -> str:
            return f"ran {prompt}"

    scheduler = NicoTaskScheduler(
        store,
        System(),
        config=config,
        gateway=gateway,
        notifier=None,
        clock=lambda: datetime.now(timezone.utc),
    )
    due = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    for index in range(50):
        priority = 5 - (index % 6)
        store.save_task(
            {
                "id": f"due-{index:02d}",
                "prompt": f"task {index}",
                "schedule_type": "interval",
                "schedule_value": "3600",
                "status": "active",
                "next_run": due,
                "priority": priority,
            }
        )

    try:
        started = time.perf_counter()
        outcomes = scheduler.tick()
        elapsed = time.perf_counter() - started

        ran = [item for item in outcomes if getattr(item, "success", False)]
        assert len(outcomes) <= DEFAULT_TICK_LIMIT, (
            f"one cycle ran {len(outcomes)} tasks, above the {DEFAULT_TICK_LIMIT} limit"
        )
        assert len({getattr(item, "task_id", "") for item in outcomes}) == len(
            outcomes
        ), "a task was executed twice in one cycle"

        # A second batch with a slow notifier: delivery still runs inside the
        # cycle, so this measures what a slow channel costs the tick instead of
        # pretending the enumeration hid it.
        for index in range(50, 75):
            store.save_task(
                {
                    "id": f"due-{index:02d}",
                    "prompt": f"task {index}",
                    "schedule_type": "interval",
                    "schedule_value": "3600",
                    "status": "active",
                    "next_run": due,
                    "priority": 3,
                }
            )
        slow = NicoTaskScheduler(
            store,
            System(),
            config=config,
            gateway=gateway,
            notifier=lambda title, body: time.sleep(0.02),
            clock=lambda: datetime.now(timezone.utc),
        )
        started = time.perf_counter()
        slow_outcomes = slow.tick()
        slow_elapsed = time.perf_counter() - started
    finally:
        gateway.close()
        store.close()

    return {
        "due_tasks": 50,
        "executed_this_cycle": len(outcomes),
        "successful": len(ran),
        "tick_limit": DEFAULT_TICK_LIMIT,
        "seconds": round(elapsed, 3),
        "per_task_ms": round(elapsed / max(1, len(outcomes)) * 1000.0, 1),
        "slow_notifier_seconds": round(slow_elapsed, 3),
        "slow_notifier_tasks": len(slow_outcomes),
    }


# ---------------------------------------------------------------------------
# Seeding and checking the database a systemd service uses
# ---------------------------------------------------------------------------

#: The scheduler schema from before Audit Fix 6. A service that is upgraded
#: finds exactly this on disk, so that is what the systemd check seeds.
LEGACY_TASK_SCHEMA = """
CREATE TABLE scheduled_tasks (
    id              TEXT PRIMARY KEY,
    prompt          TEXT    NOT NULL,
    schedule_type   TEXT    NOT NULL,
    schedule_value  TEXT    NOT NULL,
    context_mode    TEXT    NOT NULL DEFAULT 'isolated',
    status          TEXT    NOT NULL DEFAULT 'active',
    next_run        TEXT,
    last_run        TEXT,
    agent           TEXT    NOT NULL DEFAULT 'simple',
    tools           TEXT    NOT NULL DEFAULT '',
    metadata        TEXT    NOT NULL DEFAULT '{}'
);
CREATE TABLE task_run_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT    NOT NULL,
    started_at  TEXT    NOT NULL,
    finished_at TEXT,
    success     INTEGER NOT NULL DEFAULT 0,
    result      TEXT    NOT NULL DEFAULT '',
    error       TEXT    NOT NULL DEFAULT ''
);
"""


def seed_legacy_scheduler(directory: Path) -> Dict[str, Any]:
    """Write a pre-upgrade ``scheduler.db`` with queued work in it."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "scheduler.db"
    if path.exists():
        path.unlink()
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(LEGACY_TASK_SCHEMA)
        connection.execute(
            "INSERT INTO scheduled_tasks (id, prompt, schedule_type,"
            " schedule_value, status, next_run, metadata)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "queued-before-upgrade",
                "routine check queued before the upgrade",
                "interval",
                "3600",
                "active",
                (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
                json.dumps({"note": "kept by the service"}),
            ),
        )
        connection.execute(
            "INSERT INTO task_run_logs (task_id, started_at, success, result)"
            " VALUES (?, ?, ?, ?)",
            ("queued-before-upgrade", "2026-01-01T00:00:00+00:00", 1, "old run"),
        )
        connection.commit()
    finally:
        connection.close()
    return {"path": str(path), "schema": "pre-audit-fix-6", "tasks": 1}


def verify_migrated_scheduler(directory: Path) -> Dict[str, Any]:
    """Check the migration the service performed, without performing it here.

    Every read is raw ``sqlite3``: opening ``SchedulerStore`` would run the
    migration itself and prove nothing about the service's run.
    """
    path = directory / "scheduler.db"
    assert path.exists(), f"the service left no scheduler database at {path}"
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        columns = [
            row[1] for row in connection.execute("PRAGMA table_info(scheduled_tasks)")
        ]
        assert "priority" in columns, f"priority was not added: {columns}"
        assert "deadline" in columns, f"deadline was not added: {columns}"
        row = connection.execute(
            "SELECT id, status, priority, deadline, prompt, metadata"
            "  FROM scheduled_tasks WHERE id = ?",
            ("queued-before-upgrade",),
        ).fetchone()
        assert row is not None, "the queued task was lost by the migration"
        task_id, status, priority, deadline, prompt, metadata = row
        assert priority == 3, f"the default priority is {priority}, not 3"
        assert deadline is None, f"the deadline is {deadline!r}, not NULL"
        assert status == "active", status
        assert prompt.startswith("routine check"), prompt
        assert json.loads(metadata) == {"note": "kept by the service"}, metadata
        logs = connection.execute(
            "SELECT COUNT(*) FROM task_run_logs WHERE task_id = ?", (task_id,)
        ).fetchone()[0]
        assert logs == 1, f"run logs were lost: {logs}"
        total = connection.execute("SELECT COUNT(*) FROM scheduled_tasks").fetchone()[0]
    finally:
        connection.close()
    return {
        "database": str(path),
        "columns": columns,
        "priority": priority,
        "deadline": "NULL",
        "task_preserved": True,
        "run_logs": logs,
        "tasks": total,
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--tiny-volume",
        default="",
        help="A small mounted filesystem (e.g. a tmpfs) for the disk-guard check.",
    )
    parser.add_argument("--json-out", default="", help="Write the report here.")
    parser.add_argument(
        "--only",
        default="",
        help="Comma-separated section names to run (default: all).",
    )
    parser.add_argument(
        "--seed-legacy-scheduler",
        default="",
        help="Write a pre-Audit-Fix-6 scheduler.db into this directory and exit.",
    )
    parser.add_argument(
        "--verify-migrated-scheduler",
        default="",
        help=(
            "Check the scheduler.db in this directory was migrated; "
            "exit non-zero if it was not."
        ),
    )
    arguments = parser.parse_args()

    if arguments.seed_legacy_scheduler:
        print(
            json.dumps(
                seed_legacy_scheduler(Path(arguments.seed_legacy_scheduler)), indent=2
            )
        )
        return 0
    if arguments.verify_migrated_scheduler:
        try:
            result = verify_migrated_scheduler(
                Path(arguments.verify_migrated_scheduler)
            )
        except AssertionError as exc:
            print(f"FAIL migration verification: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, indent=2))
        return 0

    workspace = Path(__file__).resolve().parents[2]
    context = Context(
        workspace, Path(arguments.tiny_volume) if arguments.tiny_volume else None
    )
    # Isolate NICO state before anything imports the config layer.
    os.environ["OPENJARVIS_HOME"] = str(context.home)
    os.environ.pop("OPENJARVIS_CONFIG", None)
    os.environ.pop("OPENJARVIS_IDENTITY", None)

    sections: List[tuple[str, Callable[[Context], Any]]] = [
        ("platform", section_platform),
        ("sampling", section_sampling),
        ("hysteresis", section_hysteresis),
        ("admission", section_admission),
        ("migrations", section_migrations),
        ("disk_guard", section_disk_guard),
        ("diagnostics", section_diagnostics),
        ("timing", section_timing),
        ("tick", section_tick),
    ]
    wanted = {item.strip() for item in arguments.only.split(",") if item.strip()}
    if wanted:
        sections = [item for item in sections if item[0] in wanted]

    runner = Runner()
    try:
        for name, function in sections:
            runner.run(name, function, context)
        report = runner.report(context)
    finally:
        context.cleanup()

    print("\n== summary ==", flush=True)
    for section in report["sections"]:
        print(f"  {section['status']:7s} {section['name']}", flush=True)
    print(f"\nfailures: {report['failures']}", flush=True)

    if arguments.json_out:
        Path(arguments.json_out).write_text(
            json.dumps(report, indent=2, sort_keys=True), encoding="utf-8"
        )
        print(f"report: {arguments.json_out}", flush=True)

    return 1 if report["failures"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
