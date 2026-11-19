"""NICO scheduler — autonomy-tiered, recoverable scheduled work.

This is a thin NICO layer over :class:`openjarvis.scheduler.TaskScheduler`:

* a task may only name tools at or below ``nico.auto_approve_max_risk``;
* a task that would need an approval is paused with a reason instead of being
  left for an approval prompt that nobody can answer overnight;
* notifications are held during quiet hours and released afterwards;
* tasks left in the ``running`` state by a crash are recovered on restart.

The permission gateway remains the authority for every tool dispatch. The
checks here decide *whether a task is worth starting at all*, not whether an
individual tool call is allowed.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from openjarvis.nico.autonomy import (
    MAX_PROMPT_CHARS,
    MAX_TASK_TOOLS,
    NicoAutonomyError,
    TaskAutonomyDecision,
    autonomy_tier,
    evaluate_task,
    normalise_tools,
    notification_decision,
    quiet_hours,
)
from openjarvis.scheduler.scheduler import (
    SCHEDULER_TASK_END,
    SCHEDULER_TASK_START,
    ScheduledTask,
    TaskScheduler,
    _now_iso,
)
from openjarvis.scheduler.store import SchedulerStore

logger = logging.getLogger(__name__)

MAX_NOTIFICATION_CHARS = 2000
DEFAULT_TICK_LIMIT = 25

ScheduleType = str


class NicoSchedulerError(RuntimeError):
    """Raised when scheduled work cannot be created or run safely."""


@dataclass(slots=True)
class TaskOutcome:
    """The result of one tick for one task."""

    task_id: str
    status: str
    executed: bool
    success: bool
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "executed": self.executed,
            "success": self.success,
            "detail": self.detail,
        }


def scheduler_db_path(config: Any) -> str:
    """Return the scheduler database path, matching ``nico scheduler``."""
    configured = getattr(getattr(config, "scheduler", None), "db_path", "") or ""
    if configured:
        return str(configured)
    from openjarvis.core.config import DEFAULT_CONFIG_DIR

    return str(DEFAULT_CONFIG_DIR / "scheduler.db")


def resolve_gateway(config: Any, gateway: Any = None) -> Any:
    """Return *gateway*, the installed gateway, or one built from *config*."""
    if gateway is not None:
        return gateway
    from openjarvis.security.permission_gateway import (
        gateway_from_config,
        get_default_gateway,
        install_default_gateway,
    )

    existing = get_default_gateway()
    if existing is not None:
        return existing
    if config is None:
        return None
    try:
        built = gateway_from_config(config)
    except Exception as exc:
        raise NicoSchedulerError(
            "NICO cannot schedule unattended work without a permission "
            f"gateway: {exc}"
        ) from exc
    install_default_gateway(built)
    return built


def _utc_iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.astimezone()
    return moment.astimezone(timezone.utc).isoformat()


def _validate_schedule(
    schedule_type: str,
    schedule_value: str,
) -> tuple[str, str]:
    """Validate a schedule and return its normalised ``(type, value)``."""
    kind = str(schedule_type or "").strip().lower()
    value = str(schedule_value or "").strip()
    if not value:
        raise NicoSchedulerError("A schedule value is required.")

    if kind == "interval":
        try:
            seconds = float(value)
        except ValueError as exc:
            raise NicoSchedulerError(
                f"Interval schedules need a number of seconds, got {value!r}."
            ) from exc
        if seconds <= 0:
            raise NicoSchedulerError("Interval seconds must be greater than zero.")
        return kind, value

    if kind == "once":
        try:
            moment = datetime.fromisoformat(value)
        except ValueError as exc:
            raise NicoSchedulerError(
                f"Once schedules need an ISO datetime, got {value!r}."
            ) from exc
        return kind, _utc_iso(moment)

    if kind == "cron":
        try:
            from croniter import croniter
        except ImportError as exc:  # pragma: no cover - croniter ships with the base
            raise NicoSchedulerError(
                "croniter is required for cron schedules; reinstall OpenJarvis."
            ) from exc
        try:
            croniter(value, datetime.now(timezone.utc))
        except (ValueError, KeyError) as exc:
            raise NicoSchedulerError(
                f"{value!r} is not a valid cron expression: {exc}"
            ) from exc
        return kind, value

    raise NicoSchedulerError(
        "Schedule type must be one of 'cron', 'interval' or 'once', "
        f"got {schedule_type!r}."
    )


class NicoTaskScheduler(TaskScheduler):
    """Scheduled tasks that obey NICO's autonomy tier and quiet hours."""

    def __init__(
        self,
        store: SchedulerStore,
        system: Any = None,
        *,
        config: Any = None,
        gateway: Any = None,
        poll_interval: int = 60,
        bus: Any = None,
        notifier: Optional[Callable[[str, str], Any]] = None,
        clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        super().__init__(store, system, poll_interval=poll_interval, bus=bus)
        self._config = config
        self._gateway = gateway
        self._notifier = notifier
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    # -- shared state --------------------------------------------------------

    @property
    def store(self) -> SchedulerStore:
        return self._store

    @property
    def gateway(self) -> Any:
        if self._gateway is None:
            self._gateway = resolve_gateway(self._config)
        return self._gateway

    # -- creation ------------------------------------------------------------

    def create_task(
        self,
        prompt: str,
        schedule_type: str,
        schedule_value: str,
        **kwargs: Any,
    ) -> ScheduledTask:
        """Validate a task against autonomy and schedule rules, then persist it."""
        text = str(prompt or "").strip()
        if not text:
            raise NicoSchedulerError("A task prompt is required.")
        if len(text) > MAX_PROMPT_CHARS:
            raise NicoSchedulerError(
                f"The prompt is longer than {MAX_PROMPT_CHARS} characters."
            )

        tools = normalise_tools(kwargs.get("tools", ""))
        if len(tools) > MAX_TASK_TOOLS:
            raise NicoSchedulerError(
                f"A task may name at most {MAX_TASK_TOOLS} tools."
            )

        kind, value = _validate_schedule(schedule_type, schedule_value)

        gateway = self.gateway
        if gateway is None:
            raise NicoSchedulerError(
                "No permission gateway is available; NICO refuses to schedule "
                "unattended work that it cannot govern."
            )

        candidate = ScheduledTask(
            id="pending",
            prompt=text,
            schedule_type=kind,
            schedule_value=value,
            tools=",".join(tools),
        )
        decision = evaluate_task(candidate, gateway)
        if not decision.allowed:
            raise NicoAutonomyError(decision.reason)

        return super().create_task(
            text,
            kind,
            value,
            **{**kwargs, "tools": ",".join(tools)},
        )

    # -- execution -----------------------------------------------------------

    def _execute_task(self, task: ScheduledTask) -> TaskOutcome:
        """Run one due task inside the autonomy tier."""
        started_at = _now_iso()
        self._publish_start(task)

        gateway = self.gateway
        if gateway is None:
            decision = TaskAutonomyDecision(
                allowed=False,
                tier="unavailable",
                max_risk=autonomy_tier(None)[1],
                reason=(
                    "No permission gateway is installed, so NICO cannot "
                    "authorise an unattended run."
                ),
            )
        else:
            decision = evaluate_task(task, gateway)

        self._mark_running(task.id)

        if not decision.allowed:
            return self._finish_blocked(task, decision, started_at)

        success = False
        result_text = ""
        error_text = ""
        try:
            result_text = self._run_prompt(task)
            success = True
        except Exception as exc:  # noqa: BLE001 - a failed run is recorded, not raised
            error_text = str(exc)
            logger.error("Task %s failed: %s", task.id, exc)

        finished_at = _now_iso()
        with self._lock:
            self._store.log_run(
                task_id=task.id,
                started_at=started_at,
                finished_at=finished_at,
                success=success,
                result=result_text,
                error=error_text,
            )
            advanced = self._advance(task.id, finished_at)

        self._announce(task, success=success, result=result_text, error=error_text)
        self._publish_end(task, success, result_text, error_text)
        return TaskOutcome(
            task_id=task.id,
            status=(advanced or {}).get("status", "unknown"),
            executed=True,
            success=success,
            detail=error_text or result_text[:500],
        )

    def _run_prompt(self, task: ScheduledTask) -> str:
        """Execute the task's prompt, or return a dry-run marker without a system."""
        if self._system is None:
            return f"[dry-run] Would execute: {task.prompt}"
        tools_list = normalise_tools(task.tools)
        ask_kwargs: Dict[str, Any] = {
            "agent": task.agent,
            "tools": tools_list if tools_list else None,
        }
        meta = task.metadata or {}
        if meta.get("operator_id"):
            ask_kwargs["system_prompt"] = meta.get("system_prompt", "")
            ask_kwargs["operator_id"] = meta["operator_id"]
        result = self._system.ask(task.prompt, **ask_kwargs)
        # Agents may return structured results; the run log is text.
        if isinstance(result, (dict, list)):
            return json.dumps(result, default=str)
        return "" if result is None else str(result)

    def _mark_running(self, task_id: str) -> None:
        with self._lock:
            row = self._store.get_task(task_id)
            if row is None or row.get("status") != "active":
                return
            row["status"] = "running"
            self._store.update_task(row)

    def _advance(self, task_id: str, finished_at: str) -> Optional[Dict[str, Any]]:
        """Update the task after a run. The caller already holds ``_lock``."""
        row = self._store.get_task(task_id)
        if row is None:
            return None
        row["last_run"] = finished_at
        next_run = self._compute_next_run(ScheduledTask.from_dict(row))
        row["next_run"] = next_run
        if next_run is None:
            row["status"] = "completed"
        elif row["status"] == "running":
            row["status"] = "active"
        metadata = dict(row.get("metadata") or {})
        if metadata.pop("autonomy_blocked", None) is not None:
            row["metadata"] = metadata
        self._store.update_task(row)
        return row

    def _finish_blocked(
        self,
        task: ScheduledTask,
        decision: TaskAutonomyDecision,
        started_at: str,
    ) -> TaskOutcome:
        """Pause a task that the autonomy tier refuses, and report why."""
        finished_at = _now_iso()
        with self._lock:
            self._store.log_run(
                task_id=task.id,
                started_at=started_at,
                finished_at=finished_at,
                success=False,
                result="",
                error=decision.reason,
            )
            row = self._store.get_task(task.id)
            if row is not None:
                row["status"] = "paused"
                metadata = dict(row.get("metadata") or {})
                metadata["autonomy_blocked"] = {
                    "reason": decision.reason,
                    "tier": decision.tier,
                    "blocked": [
                        {"tool": item.name, "risk": item.risk.label}
                        for item in decision.blocked
                    ],
                }
                row["metadata"] = metadata
                self._store.update_task(row)

        self._announce(task, success=False, result="", error=decision.reason)
        self._publish_end(task, False, "", decision.reason)
        return TaskOutcome(
            task_id=task.id,
            status="paused",
            executed=False,
            success=False,
            detail=decision.reason,
        )

    # -- notifications -------------------------------------------------------

    def _announce(
        self,
        task: ScheduledTask,
        *,
        success: bool,
        result: str,
        error: str,
    ) -> Optional[int]:
        """Record a notification, holding it during quiet hours."""
        metadata = task.metadata or {}
        if metadata.get("notify") is False:
            return None
        title = str(
            metadata.get("notify_title")
            or f"Scheduled task: {task.prompt[:60]}"
        )[:200]
        body = (result if success else error) or (
            "completed" if success else "failed"
        )
        body = str(body)[:MAX_NOTIFICATION_CHARS]

        now = self._clock()
        decision = notification_decision(self._config, now)
        deliver_after = decision.deliver_after or now
        with self._lock:
            record_id = self._store.add_notification(
                task_id=task.id,
                title=title,
                body=body,
                deliver_after=_utc_iso(deliver_after),
                created_at=_utc_iso(now),
            )
        if decision.deliver:
            self._deliver(record_id, title, body)
        else:
            logger.info("Notification held %s: %s", decision.reason, title)
        return record_id

    def _deliver(
        self,
        notification_id: int,
        title: str,
        body: str,
        delivered_at: Optional[str] = None,
    ) -> bool:
        if self._notifier is not None:
            try:
                self._notifier(title, body)
            except Exception as exc:  # noqa: BLE001 - keep it pending for retry
                logger.error(
                    "Notification %s could not be delivered: %s",
                    notification_id,
                    exc,
                )
                return False
        else:
            logger.info("NICO notification: %s — %s", title, body)
        with self._lock:
            self._store.mark_notification_delivered(
                notification_id,
                delivered_at or _now_iso(),
            )
        return True

    def deliver_due(self, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """Deliver every held notification whose quiet window has ended."""
        moment = now or self._clock()
        delivered = []
        with self._lock:
            pending = self._store.due_notifications(_utc_iso(moment))
        for row in pending:
            if self._deliver(
                row["id"],
                row["title"],
                row["body"],
                _utc_iso(moment),
            ):
                delivered.append(row)
        return delivered

    def flush(self) -> List[Dict[str, Any]]:
        """Deliver every held notification now, ignoring quiet hours."""
        delivered = []
        with self._lock:
            pending = self._store.list_deferred_notifications()
        for row in pending:
            if self._deliver(row["id"], row["title"], row["body"]):
                delivered.append(row)
        return delivered

    # -- ticks and recovery --------------------------------------------------

    def tick(
        self,
        *,
        dry_run: bool = False,
        limit: int = DEFAULT_TICK_LIMIT,
    ) -> List[TaskOutcome]:
        """Run due tasks once (used by the CLI and external schedulers)."""
        if limit <= 0:
            raise NicoSchedulerError("A tick limit must be greater than zero.")
        if not dry_run:
            # A one-shot tick after a crash must not leave work stranded in the
            # "running" state, where the queue would never pick it up again.
            self.recover()
            self.deliver_due()
        now_iso = _utc_iso(self._clock())
        with self._lock:
            due = self._store.get_due_tasks(now_iso)[:limit]

        outcomes: List[TaskOutcome] = []
        for row in due:
            task = ScheduledTask.from_dict(row)
            if dry_run:
                gateway = self.gateway
                decision = (
                    evaluate_task(task, gateway)
                    if gateway is not None
                    else TaskAutonomyDecision(
                        False,
                        "unavailable",
                        autonomy_tier(None)[1],
                        reason="No permission gateway is installed.",
                    )
                )
                outcomes.append(
                    TaskOutcome(
                        task_id=task.id,
                        status="dry-run" if decision.allowed else "blocked",
                        executed=False,
                        success=decision.allowed,
                        detail=decision.reason or "would run",
                    )
                )
                continue
            outcomes.append(self._execute_task(task))
        return outcomes

    def recover(self, now: Optional[datetime] = None) -> List[str]:
        """Return crashed ``running`` tasks to the queue; idempotent."""
        moment = _utc_iso(now or self._clock())
        recovered: List[str] = []
        with self._lock:
            rows = self._store.list_tasks(status="running")
            for row in rows:
                task_id = row["id"]
                row["status"] = "active"
                # A run interrupted by a crash did not finish, so retry it now
                # instead of skipping a cycle silently.
                row["next_run"] = moment
                metadata = dict(row.get("metadata") or {})
                metadata["recovered_at"] = moment
                row["metadata"] = metadata
                self._store.update_task(row)
                recovered.append(task_id)
        if recovered:
            logger.warning("Recovered %d interrupted task(s)", len(recovered))
        return recovered

    # -- reporting -----------------------------------------------------------

    def status(self) -> Dict[str, Any]:
        """Return a small JSON-ready autonomy report."""
        gateway = self.gateway
        tier, ceiling = autonomy_tier(gateway)
        window = quiet_hours(self._config)
        with self._lock:
            tasks = self._store.list_tasks()
            pending = self._store.list_deferred_notifications()
            history = self._store.list_deferred_notifications(
                include_delivered=True, limit=20
            )
        blocked = [
            {
                "task_id": row["id"],
                "prompt": row["prompt"],
                "reason": (row.get("metadata") or {})
                .get("autonomy_blocked", {})
                .get("reason", ""),
            }
            for row in tasks
            if (row.get("metadata") or {}).get("autonomy_blocked")
        ]
        counts: Dict[str, int] = {}
        for row in tasks:
            counts[row["status"]] = counts.get(row["status"], 0) + 1
        return {
            "gateway_installed": gateway is not None,
            "tier": tier,
            "auto_approve_max_risk": ceiling.label,
            "quiet_hours": {
                "enabled": window.enabled,
                "window": window.describe(),
                "active_now": window.is_quiet(self._clock()),
            },
            "tasks": counts,
            "blocked_tasks": blocked,
            "pending_notifications": len(pending),
            "recent_notifications": len(history),
        }

    # -- events and lifecycle ------------------------------------------------

    def _publish_start(self, task: ScheduledTask) -> None:
        if self._bus is not None:
            self._bus.publish(
                SCHEDULER_TASK_START,
                {"task_id": task.id, "prompt": task.prompt},
            )

    def _publish_end(
        self,
        task: ScheduledTask,
        success: bool,
        result: str,
        error: str,
    ) -> None:
        if self._bus is not None:
            self._bus.publish(
                SCHEDULER_TASK_END,
                {
                    "task_id": task.id,
                    "success": success,
                    "result": result,
                    "error": error,
                },
            )


def nico_scheduler(
    config: Any,
    system: Any = None,
    *,
    gateway: Any = None,
    store: Optional[SchedulerStore] = None,
    notifier: Optional[Callable[[str, str], Any]] = None,
    bus: Any = None,
    clock: Optional[Callable[[], datetime]] = None,
    poll_interval: Optional[int] = None,
) -> NicoTaskScheduler:
    """Build a :class:`NicoTaskScheduler` from configuration."""
    owns_store = store is None
    if store is None:
        store = SchedulerStore(scheduler_db_path(config))
    interval = poll_interval
    if interval is None:
        interval = int(
            getattr(getattr(config, "scheduler", None), "poll_interval", 60) or 60
        )
    scheduler = NicoTaskScheduler(
        store,
        system,
        config=config,
        gateway=gateway,
        poll_interval=interval,
        bus=bus,
        notifier=notifier,
        clock=clock,
    )
    scheduler._owns_store = owns_store  # noqa: SLF001 - closed by close()
    return scheduler


__all__ = [
    "DEFAULT_TICK_LIMIT",
    "NicoSchedulerError",
    "NicoTaskScheduler",
    "TaskOutcome",
    "nico_scheduler",
    "resolve_gateway",
    "scheduler_db_path",
]
