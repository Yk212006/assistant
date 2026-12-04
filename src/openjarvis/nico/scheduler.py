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
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from openjarvis.nico.admission import (
    P_INTERACTIVE,
    PRIORITY_LABELS,
    AdmissionController,
    AdmissionDecision,
    TaskYielded,
    Workload,
    activate_signal,
    coerce_workload,
    deactivate_signal,
    get_admission_controller,
    normalise_priority,
    priority_label,
    workload_for_priority,
)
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
    DEFAULT_TASK_PRIORITY,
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
#: A deferred task is retried after this long by default. Short enough that a
#: conversation ending does not leave work waiting a whole poll interval, long
#: enough that a machine under pressure is not re-evaluated every second.
DEFAULT_DEFER_SECONDS = 60.0
MAX_DEFER_SECONDS = 900.0
#: Deferrals needed before a task's effective priority is raised one step. It
#: can never rise above P2, so aging protects against starvation without ever
#: letting background work outrank the user or an urgent alert.
DEFERRALS_PER_PRIORITY_STEP = 3
#: Concurrent background executions the scheduler will start. Admission control
#: decides what each workload may actually run; this only bounds the threads.
MAX_SCHEDULER_WORKERS = 4

#: Delivery attempts before a retryable failure is reported as failed. The row
#: is never deleted, so the notification stays inspectable and can be flushed.
DEFAULT_MAX_DELIVERY_ATTEMPTS = 5
#: Bounded exponential backoff between delivery attempts.
DEFAULT_RETRY_BASE_SECONDS = 60.0
MAX_RETRY_SECONDS = 3600.0
#: A send still marked ``sending`` after this long is treated as crashed.
INFLIGHT_STALE_SECONDS = 300
#: How long an unavailable channel defers a notification before retrying.
DEFERRED_RETRY_SECONDS = 900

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
    priority: int = DEFAULT_TASK_PRIORITY
    deferred_reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "executed": self.executed,
            "success": self.success,
            "detail": self.detail,
            "priority": self.priority,
            "priority_label": priority_label(self.priority),
            "deferred_reason": self.deferred_reason,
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
            f"NICO cannot schedule unattended work without a permission gateway: {exc}"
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


def _validate_deadline(raw: Any) -> Optional[str]:
    """Validate an optional ISO deadline and return it in UTC."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise NicoSchedulerError(
            f"A deadline must be an ISO datetime, got {text!r}."
        ) from exc
    return _utc_iso(moment)


def _deferral_history(metadata: Dict[str, Any]) -> int:
    """Deferrals this task has accumulated, across a restart.

    ``deferred`` is the current wait; ``resumed_from_defer`` is what a restart
    preserved. Taking the larger keeps starvation aging monotonic instead of
    resetting every time NICO is restarted.
    """
    current = int((metadata.get("deferred") or {}).get("count") or 0)
    resumed = int((metadata.get("resumed_from_defer") or {}).get("count") or 0)
    return max(current, resumed)


def _parse_deadline(raw: Any) -> Optional[datetime]:
    """Parse a stored deadline; an unreadable one is treated as absent."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def _resolve_priority(raw: Any, workload: Any = None) -> int:
    """Return the persisted priority, optionally derived from a workload name."""
    if raw is not None and str(raw).strip() != "":
        try:
            return normalise_priority(int(raw))
        except (TypeError, ValueError) as exc:
            raise NicoSchedulerError(
                f"A task priority must be an integer from 0 to 5, got {raw!r}."
            ) from exc
    if workload is not None and str(workload).strip():
        try:
            return _WORKLOAD_PRIORITY[coerce_workload(workload).value]
        except (KeyError, ValueError) as exc:
            raise NicoSchedulerError(
                f"Unknown workload {workload!r} for a scheduled task."
            ) from exc
    return DEFAULT_TASK_PRIORITY


_WORKLOAD_PRIORITY: Dict[str, int] = {
    Workload.CONVERSATION.value: 0,
    Workload.VOICE.value: 0,
    Workload.ALERT.value: 1,
    Workload.INTERACTIVE.value: 2,
    Workload.BROWSER.value: 2,
    Workload.BACKGROUND.value: 3,
    Workload.SCHEDULED.value: 3,
    Workload.BACKUP.value: 3,
    Workload.PROJECT.value: 4,
    Workload.LEETCODE.value: 5,
}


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
        max_delivery_attempts: int = DEFAULT_MAX_DELIVERY_ATTEMPTS,
        retry_base_seconds: float = DEFAULT_RETRY_BASE_SECONDS,
        admission: Optional[AdmissionController] = None,
        lifecycle: Any = None,
        defer_seconds: Optional[float] = None,
    ) -> None:
        super().__init__(store, system, poll_interval=poll_interval, bus=bus)
        self._config = config
        self._gateway = gateway
        self._notifier = notifier
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._max_delivery_attempts = max(1, int(max_delivery_attempts))
        self._retry_base = max(1.0, float(retry_base_seconds))
        self._maintenance_day: Optional[str] = None
        self._maintenance_retry_at: Optional[datetime] = None
        self._admission = admission
        self._lifecycle = lifecycle
        self._defer_seconds = max(
            1.0,
            float(
                defer_seconds
                if defer_seconds is not None
                else getattr(
                    getattr(config, "nico", None), "admission_task_defer_seconds", 60.0
                )
                or DEFAULT_DEFER_SECONDS
            ),
        )
        self._workers: Dict[str, threading.Thread] = {}
        self._last_eviction: Optional[float] = None
        #: Deferred work is resumed once per process, not once per poll cycle:
        #: a deferral's own ``next_run`` decides when it is due again, and
        #: clearing the state on every tick would also erase the deferral count
        #: that protects a task from starvation.
        self._recovered_deferred = False

    # -- collaborators -------------------------------------------------------

    @property
    def admission(self) -> Any:
        """The shared admission controller (created once for the process)."""
        if self._admission is None:
            self._admission = get_admission_controller(self._config)
        return self._admission

    @property
    def lifecycle(self) -> Any:
        """The shared model lifecycle manager (created once for the process)."""
        if self._lifecycle is None:
            from openjarvis.nico.model_lifecycle import get_model_lifecycle

            self._lifecycle = get_model_lifecycle(self._config)
        return self._lifecycle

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
            raise NicoSchedulerError(f"A task may name at most {MAX_TASK_TOOLS} tools.")

        kind, value = _validate_schedule(schedule_type, schedule_value)

        # Priority and deadline are persisted with the task, so the queue order
        # survives a restart and two schedulers over one database agree.
        priority = _resolve_priority(kwargs.get("priority"), kwargs.get("workload"))
        deadline = _validate_deadline(kwargs.get("deadline"))
        metadata = dict(kwargs.get("metadata") or {})
        if deadline:
            metadata.setdefault("deadline", deadline)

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

        # A cron expression is wall-clock time: evaluate it in NICO's own
        # timezone so "0 8-23 * * *" means 08:00–23:00 local, not UTC.
        if kind == "cron" and not metadata.get("timezone"):
            zone = str(getattr(getattr(self._config, "nico", None), "timezone", ""))
            if zone.strip():
                metadata["timezone"] = zone.strip()

        return super().create_task(
            text,
            kind,
            value,
            **{
                **kwargs,
                "tools": ",".join(tools),
                "metadata": metadata,
                "priority": priority,
                "deadline": deadline,
            },
        )

    # -- execution -----------------------------------------------------------

    def _execute_task(self, task: ScheduledTask) -> TaskOutcome:
        """Run one due task inside its priority lane and the autonomy tier.

        Admission is decided *before* the claim, so a deferred task keeps its
        queue position and is retried later instead of being marked failed. The
        claim then makes execution single-owner: two schedulers over one
        database cannot both run one occurrence, and a task that is no longer
        due is not run at all.
        """
        workload = self._workload_for(task)
        admission = self.admission.begin(
            workload,
            priority=self._effective_priority(task),
            memory_gb=self._declared(task, "memory_gb"),
            disk_gb=self._declared(task, "disk_gb"),
            cpu_bound=bool((task.metadata or {}).get("cpu_bound", True)),
            overdue=self._is_overdue(task),
            reason=f"scheduled task {task.id}",
        )
        if not admission.allowed:
            return self._defer(task, admission)

        try:
            started_at = _utc_iso(self._clock())
            if not self._store.claim_task(task.id, started_at):
                return TaskOutcome(
                    task_id=task.id,
                    status="skipped",
                    executed=False,
                    success=False,
                    detail="another runner claimed this task, or it is no longer due",
                    priority=task.priority,
                )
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

            if not decision.allowed:
                return self._finish_blocked(task, decision, started_at)

            signal = self._register_yield(task)
            token = activate_signal(signal) if signal is not None else None
            success = False
            result_text = ""
            error_text = ""
            try:
                result_text = self._run_prompt(task)
                success = True
            except TaskYielded as yielded:
                return self._yield_task(task, str(yielded), started_at)
            except Exception as exc:  # noqa: BLE001 - a failed run is recorded
                error_text = str(exc)
                logger.error("Task %s failed: %s", task.id, exc)
            finally:
                if token is not None:
                    deactivate_signal(token)
                if signal is not None:
                    self.admission.unregister_yield(task.id)

            finished_at = _utc_iso(self._clock())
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
                priority=task.priority,
            )
        finally:
            self.admission.end(workload)

    # -- priority lane helpers -----------------------------------------------

    def _workload_for(self, task: ScheduledTask) -> Workload:
        """Return the workload class the task runs under.

        A task may name its workload (``metadata["workload"]``); otherwise the
        persisted priority decides. The mapping is why a weekly project task
        can never share a budget with LeetCode practice.
        """
        named = (task.metadata or {}).get("workload")
        if named:
            try:
                return coerce_workload(named)
            except ValueError:
                logger.warning(
                    "Task %s names an unknown workload %r; using its priority",
                    task.id,
                    named,
                )
        return workload_for_priority(task.priority)

    @staticmethod
    def _declared(task: ScheduledTask, key: str) -> float:
        """Return a resource figure the task declared (``memory_gb``/``disk_gb``)."""
        raw = (task.metadata or {}).get(key)
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            return 0.0

    def _is_overdue(self, task: ScheduledTask) -> bool:
        deadline = _parse_deadline(
            task.deadline or (task.metadata or {}).get("deadline")
        )
        if deadline is None:
            return False
        return self._clock() > deadline

    def _effective_priority(self, task: ScheduledTask) -> int:
        """Raise a repeatedly deferred task's priority, never above P2.

        This is the anti-starvation rule: the machine may keep deferring
        practice work while the user is active, but a task deferred nine times
        competes with user-requested work rather than losing forever. It can
        never reach P0 or P1, so urgent work is never displaced.
        """
        priority = normalise_priority(task.priority)
        deferred = _deferral_history(task.metadata or {})
        steps = deferred // DEFERRALS_PER_PRIORITY_STEP
        return max(P_INTERACTIVE, priority - steps)

    def _order_key(self, task: ScheduledTask) -> tuple:
        """Queue order: effective priority, then overdue, then due time."""
        return (
            self._effective_priority(task),
            0 if self._is_overdue(task) else 1,
            task.next_run or "",
        )

    def _register_yield(self, task: ScheduledTask) -> Any:
        """Register a cooperative yield signal where the task supports it."""
        metadata = task.metadata or {}
        cooperative = metadata.get("cooperative")
        if cooperative is False:
            return None
        if not cooperative and normalise_priority(task.priority) < P_INTERACTIVE:
            return None
        return self.admission.register_yield(task.id, task.priority)

    def _yield_task(
        self, task: ScheduledTask, reason: str, started_at: str
    ) -> TaskOutcome:
        """Reschedule a task that voluntarily gave the machine back.

        Nothing is killed and nothing is lost: the task recorded its own
        progress before its checkpoint, its status stays ``active`` and it is
        retried shortly.
        """
        now = self._clock()
        retry = min(MAX_DEFER_SECONDS, max(1.0, self._defer_seconds))
        with self._lock:
            row = self._store.get_task(task.id)
            if row is not None:
                metadata = dict(row.get("metadata") or {})
                previous = dict(metadata.get("yielded") or {})
                metadata["yielded"] = {
                    "reason": reason,
                    "at": _utc_iso(now),
                    "count": int(previous.get("count") or 0) + 1,
                }
                row["metadata"] = metadata
                row["status"] = "active"
                row["next_run"] = _utc_iso(now + timedelta(seconds=retry))
                self._store.update_task(row)
        logger.info("Task %s yielded: %s", task.id, reason)
        self._publish_end(task, False, "", f"yielded: {reason}")
        return TaskOutcome(
            task_id=task.id,
            status="yielded",
            executed=False,
            success=False,
            detail=f"yielded: {reason}",
            priority=task.priority,
            deferred_reason=reason,
        )

    def _defer(self, task: ScheduledTask, decision: AdmissionDecision) -> TaskOutcome:
        """Keep a task queued because it may not run now, and say why."""
        now = self._clock()
        retry = min(
            MAX_DEFER_SECONDS,
            max(1.0, float(decision.retry_after_seconds or self._defer_seconds)),
        )
        reason = decision.deferred_reason or "resources are not available"
        with self._lock:
            row = self._store.get_task(task.id)
            if row is not None:
                metadata = dict(row.get("metadata") or {})
                metadata["deferred"] = {
                    "reason": reason,
                    "at": _utc_iso(now),
                    "count": _deferral_history(metadata) + 1,
                    "retry_at": _utc_iso(now + timedelta(seconds=retry)),
                    "workload": decision.workload.value,
                    "priority": decision.priority,
                }
                row["metadata"] = metadata
                row["status"] = "active"
                row["next_run"] = _utc_iso(now + timedelta(seconds=retry))
                self._store.update_task(row)
        logger.info("Task %s deferred: %s", task.id, reason)
        return TaskOutcome(
            task_id=task.id,
            status="deferred",
            executed=False,
            success=False,
            detail=reason,
            priority=task.priority,
            deferred_reason=reason,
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
        # A task that names its model keeps it resident for the duration of the
        # run: an idle sweep may not evict the model this task is using.
        reference = getattr(self.lifecycle, "reference", None)
        if callable(reference):
            with reference(str(meta.get("model") or ""), purpose="scheduled task"):
                result = self._system.ask(task.prompt, **ask_kwargs)
        else:  # pragma: no cover - a lifecycle double without reference()
            result = self._system.ask(task.prompt, **ask_kwargs)
        # Agents may return structured results; the run log is text.
        if isinstance(result, (dict, list)):
            return json.dumps(result, default=str)
        return "" if result is None else str(result)

    def _mark_running(self, task_id: str) -> None:
        """Claim a task if it is still due (kept for callers of the old API)."""
        self._store.claim_task(task_id, _utc_iso(self._clock()))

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
        # A run that happened is no longer blocked, deferred or yielded. The
        # history kept in ``resumed_from_defer`` stays, so a restart cannot
        # erase the deferral count that protects the task from starvation.
        changed = False
        for key in ("autonomy_blocked", "deferred", "yielded"):
            if metadata.pop(key, None) is not None:
                changed = True
        if changed:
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
            priority=task.priority,
        )

    # -- notifications -------------------------------------------------------

    def _delivery_route(self) -> Dict[str, str]:
        """Describe where notifications go, for the stored row and diagnostics."""
        describe = getattr(self._notifier, "describe", None)
        if callable(describe):
            try:
                info = describe() or {}
            except Exception:  # noqa: BLE001 - routing info is best effort
                info = {}
            return {
                "channel": str(info.get("channel") or "custom"),
                "recipient": str(info.get("recipient") or ""),
                "account": str(info.get("account") or ""),
            }
        channel = str(getattr(self._notifier, "channel", "") or "custom")
        return {"channel": channel, "recipient": "", "account": ""}

    def _announce(
        self,
        task: ScheduledTask,
        *,
        success: bool,
        result: str,
        error: str,
    ) -> Optional[int]:
        """Record a notification once per scheduled occurrence, then deliver."""
        metadata = task.metadata or {}
        if metadata.get("notify") is False:
            return None
        title = str(
            metadata.get("notify_title") or f"Scheduled task: {task.prompt[:60]}"
        )[:200]
        body = (result if success else error) or ("completed" if success else "failed")
        body = str(body)[:MAX_NOTIFICATION_CHARS]

        now = self._clock()
        decision = notification_decision(self._config, now)
        deliver_after = decision.deliver_after or now
        # One row per task *and* scheduled occurrence: a restart, a retried
        # tick or two overlapping cycles cannot notify twice for the same run.
        slot = str(task.next_run or "").strip()
        if not slot:
            slot = _utc_iso(now.replace(minute=0, second=0, microsecond=0))
        route = self._delivery_route()
        with self._lock:
            record_id = self._store.add_notification(
                task_id=task.id,
                title=title,
                body=body,
                deliver_after=_utc_iso(deliver_after),
                created_at=_utc_iso(now),
                dedupe_key=f"{task.id}:{slot}",
                channel=route["channel"],
                recipient=route["recipient"],
                account=route["account"],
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
        *,
        force: bool = False,
        moment: Optional[datetime] = None,
    ) -> bool:
        """Attempt one delivery, recording exactly what happened.

        The row is claimed atomically first, so overlapping cycles cannot both
        send it. A provider *acceptance* is stored as ``sent``; only an explicit
        receipt is stored as ``delivered``.
        """
        from openjarvis.nico.notifier import (
            APPROVAL_REQUIRED,
            DELIVERED,
            UNCERTAIN,
            _as_outcome,
        )

        moment = moment or self._clock()
        now_iso = _utc_iso(moment)

        # No channel exists yet (WhatsApp off, no account or no allow-listed
        # contact). Defer without claiming, so no delivery attempt is consumed
        # and configuring the channel later still delivers the notification.
        if getattr(self._notifier, "configured", None) is False:
            with self._lock:
                self._store.defer_notification(
                    notification_id,
                    _utc_iso(moment + timedelta(seconds=DEFERRED_RETRY_SECONDS)),
                    "delivery channel is not configured",
                )
            return False

        with self._lock:
            claimed = self._store.claim_notification(
                notification_id,
                now_iso,
                respect_backoff=not force,
                allow_uncertain=force,
            )
            row = self._store.get_notification(notification_id) if claimed else None
        if not claimed:
            return False

        attempts = int((row or {}).get("attempts") or 1)
        # The idempotency key is persisted *before* transmission. A retry of the
        # same notification (after a crash, a restart or an ambiguous timeout)
        # then reuses it, so the bridge can recognise the repeat instead of
        # delivering a duplicate.
        client_id = str((row or {}).get("client_id") or "").strip()
        if not client_id:
            client_id = f"nico-{notification_id}-{uuid.uuid4().hex[:16]}"
            with self._lock:
                self._store.set_notification_client_id(notification_id, client_id)

        if self._notifier is None:
            outcome = _as_outcome(False)
        else:
            try:
                if getattr(self._notifier, "supports_client_id", False):
                    outcome = _as_outcome(
                        self._notifier(title, body, client_id=client_id)
                    )
                else:
                    outcome = _as_outcome(self._notifier(title, body))
            except Exception as exc:  # noqa: BLE001 - a fault is retried, not lost
                logger.error(
                    "Notification %s notifier raised %s",
                    notification_id,
                    type(exc).__name__,
                )
                outcome = _as_outcome(False)

        # Persist the gateway's verdict and its context before acting on the
        # delivery outcome. Authorization is a fact about the attempt: a send
        # that times out still happened *because* it was allowed, and the row
        # must survive a restart with that decision intact.
        if outcome.auth_decision:
            with self._lock:
                self._store.set_notification_auth_decision(
                    notification_id,
                    outcome.auth_decision,
                    actor=outcome.auth_actor,
                    reason=outcome.auth_reason,
                    correlation_id=outcome.correlation_id,
                    decided_at=now_iso,
                )

        if outcome.ok:
            with self._lock:
                if outcome.status == DELIVERED:
                    self._store.mark_notification_delivered(
                        notification_id, delivered_at or now_iso
                    )
                else:
                    self._store.mark_notification_sent(
                        notification_id,
                        now_iso,
                        outcome.message_id,
                        ack_at=now_iso,
                    )
            logger.info(
                "Notification %s %s via %s",
                notification_id,
                outcome.status,
                self._delivery_route()["channel"],
            )
            return True

        if outcome.status == APPROVAL_REQUIRED:
            # A high-risk send needs an operator decision. Keep the notification
            # and stop here: it is not a delivery attempt, so waiting must not
            # consume the retry budget.
            with self._lock:
                self._store.mark_notification_awaiting_approval(
                    notification_id,
                    outcome.approval_id,
                    outcome.detail or "waiting for approval",
                    next_attempt_at=_utc_iso(
                        moment + timedelta(seconds=DEFERRED_RETRY_SECONDS)
                    ),
                )
            logger.info(
                "Notification %s is waiting for approval %s",
                notification_id,
                outcome.approval_id or "?",
            )
            return False

        if outcome.status == UNCERTAIN:
            # The bridge never acknowledged. The message may already have been
            # delivered, so it is held for inspection rather than retried.
            with self._lock:
                self._store.mark_notification_uncertain(
                    notification_id,
                    outcome.detail or "the send was not acknowledged",
                    at=now_iso,
                )
            logger.warning(
                "Notification %s has an uncertain outcome and is held, not retried",
                notification_id,
            )
            return False

        if outcome.deferred:
            with self._lock:
                self._store.defer_notification(
                    notification_id,
                    _utc_iso(moment + timedelta(seconds=DEFERRED_RETRY_SECONDS)),
                    outcome.detail or "delivery channel is not configured",
                )
            logger.info("Notification %s deferred: %s", notification_id, outcome.status)
            return False

        retryable = bool(outcome.retryable) and attempts < self._max_delivery_attempts
        next_attempt = None
        if retryable:
            delay = min(self._retry_base * (2 ** (attempts - 1)), MAX_RETRY_SECONDS)
            next_attempt = _utc_iso(moment + timedelta(seconds=delay))
        with self._lock:
            self._store.mark_notification_failed(
                notification_id,
                outcome.detail or outcome.status,
                next_attempt_at=next_attempt,
                permanent=not retryable,
            )
        logger.warning(
            "Notification %s not delivered (attempt %d/%d, %s): %s",
            notification_id,
            attempts,
            self._max_delivery_attempts,
            "retrying" if retryable else "giving up",
            outcome.status,
        )
        return False

    def deliver_due(self, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """Deliver every notification whose quiet window and backoff ended."""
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
                moment=moment,
            ):
                delivered.append(row)
        return delivered

    def flush(self) -> List[Dict[str, Any]]:
        """Deliver every held notification now, ignoring quiet hours and backoff."""
        delivered = []
        with self._lock:
            pending = self._store.list_deferred_notifications()
        for row in pending:
            if self._deliver(row["id"], row["title"], row["body"], force=True):
                delivered.append(row)
        return delivered

    # -- ticks and recovery --------------------------------------------------

    def tick(
        self,
        *,
        dry_run: bool = False,
        limit: int = DEFAULT_TICK_LIMIT,
        background: bool = False,
    ) -> List[TaskOutcome]:
        """Run due tasks once (used by the CLI, the poll loop and timers).

        With ``background`` each admitted task runs in its own worker thread so
        one slow task cannot delay the next poll cycle (and therefore another
        task's reminder). The CLI keeps the synchronous form: a one-shot tick
        returns once the work it started is finished.
        """
        if limit <= 0:
            raise NicoSchedulerError("A tick limit must be greater than zero.")
        moment = self._clock()
        if not dry_run:
            # A one-shot tick after a crash must not leave work stranded in the
            # "running" state, where the queue would never pick it up again.
            self.recover(now=moment)
            self.deliver_due()
            self._run_daily_maintenance(moment)
            self._maybe_evict_models(moment)
        now_iso = _utc_iso(moment)
        with self._lock:
            rows = self._store.get_due_tasks(now_iso)[:limit]
        # The store orders by persisted priority; NICO re-orders by *effective*
        # priority so a task that has been deferred for a long time is not
        # starved behind fresher work of the same lane.
        tasks = sorted(
            (ScheduledTask.from_dict(row) for row in rows), key=self._order_key
        )

        outcomes: List[TaskOutcome] = []
        for task in tasks:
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
                admission = self.admission.decide(
                    self._workload_for(task),
                    priority=self._effective_priority(task),
                    memory_gb=self._declared(task, "memory_gb"),
                    disk_gb=self._declared(task, "disk_gb"),
                    overdue=self._is_overdue(task),
                )
                if not admission.allowed:
                    status = "would-defer"
                else:
                    status = "dry-run" if decision.allowed else "blocked"
                outcomes.append(
                    TaskOutcome(
                        task_id=task.id,
                        status=status,
                        executed=False,
                        success=decision.allowed and admission.allowed,
                        detail=admission.deferred_reason
                        or decision.reason
                        or "would run",
                        priority=task.priority,
                        deferred_reason=admission.deferred_reason,
                    )
                )
                continue
            if background:
                outcomes.append(self._spawn(task))
                continue
            outcomes.append(self._execute_task(task))
        return outcomes

    def _spawn(self, task: ScheduledTask) -> TaskOutcome:
        """Start one due task in a daemon worker thread (bounded threads)."""
        with self._lock:
            alive = {
                task_id: worker
                for task_id, worker in self._workers.items()
                if worker.is_alive()
            }
            self._workers = alive
            if task.id in alive:
                return TaskOutcome(
                    task_id=task.id,
                    status="running",
                    executed=False,
                    success=True,
                    detail="already running in this process",
                    priority=task.priority,
                )
            if len(alive) >= MAX_SCHEDULER_WORKERS:
                return TaskOutcome(
                    task_id=task.id,
                    status="deferred",
                    executed=False,
                    success=False,
                    detail=(
                        f"{len(alive)} task worker(s) are already running; "
                        "the next poll cycle will retry"
                    ),
                    priority=task.priority,
                    deferred_reason="scheduler worker limit reached",
                )
            worker = threading.Thread(
                target=self._run_worker,
                args=(task,),
                name=f"nico-sched-{task.id[:8]}",
                daemon=True,
            )
            self._workers[task.id] = worker
            worker.start()
        return TaskOutcome(
            task_id=task.id,
            status="started",
            executed=False,
            success=True,
            detail="started in a worker thread",
            priority=task.priority,
        )

    def _run_worker(self, task: ScheduledTask) -> None:
        try:
            self._execute_task(task)
        except Exception:  # noqa: BLE001 - one task must not kill its worker
            logger.exception("Scheduled task %s crashed its worker", task.id)
        finally:
            with self._lock:
                self._workers.pop(task.id, None)

    def _maybe_evict_models(self, moment: datetime) -> None:
        """Evict idle models during the poll cycle, not in a timer of its own."""
        nico = getattr(self._config, "nico", None)
        idle = float(getattr(nico, "model_idle_seconds", 300.0) or 0.0)
        interval = max(30.0, idle / 2.0)
        now = moment.timestamp()
        if self._last_eviction is not None and (now - self._last_eviction) < interval:
            return
        self._last_eviction = now
        try:
            self.lifecycle.evict_idle()
        except Exception:  # noqa: BLE001 - eviction is best effort
            logger.debug("Idle model eviction failed", exc_info=True)

    def _run_daily_maintenance(self, moment: datetime) -> None:
        """Run housekeeping at most once a day, without stopping the loop.

        A supervised NICO polls every minute, so an unguarded call would open
        the audit database on every cycle. The in-process day key avoids that;
        :func:`openjarvis.nico.maintenance.maybe_prune_audit` additionally
        consults the audit database so a restart cannot prune twice.
        """
        if self._config is None:
            return
        day = moment.date().isoformat()
        if self._maintenance_day == day:
            return
        if self._maintenance_retry_at and moment < self._maintenance_retry_at:
            # A failed prune is retried soon, not a day later: a locked or full
            # disk is usually transient, and skipping a whole day would let the
            # audit log grow unattended.
            return
        try:
            from openjarvis.nico.maintenance import (
                MAINTENANCE_RETRY_SECONDS,
                maybe_prune_audit,
            )

            result = maybe_prune_audit(self._config, now=moment.timestamp())
        except Exception:  # noqa: BLE001 - housekeeping must not stop ticks
            logger.exception("NICO daily maintenance failed")
            self._maintenance_retry_at = moment + timedelta(
                seconds=MAINTENANCE_RETRY_SECONDS
            )
            return
        if result.get("reason") == "error":
            self._maintenance_retry_at = moment + timedelta(
                seconds=MAINTENANCE_RETRY_SECONDS
            )
            return
        self._maintenance_day = day
        self._maintenance_retry_at = None
        if result.get("pruned"):
            logger.info(
                "Archived %s audit row(s); retention window is %s day(s)",
                result["pruned"],
                result.get("retention_days", "configured"),
            )

    def start(self) -> None:
        """Recover interrupted work, then start the NICO polling loop."""
        try:
            self.recover()
        except Exception:  # noqa: BLE001 - a lock must not block startup
            logger.exception("NICO scheduler recovery before start failed")
        super().start()

    def _poll_loop(self) -> None:
        """Run due tasks and deliver held notifications until stopped.

        Tasks are started in worker threads, so the loop keeps polling while a
        slow task runs: a long weekly-project task never delays the reminder
        that is due ten seconds later.
        """
        while not self._stop_event.is_set():
            try:
                self.tick(background=True)
            except Exception:  # noqa: BLE001 - one bad cycle must not stop it
                logger.exception("NICO scheduler cycle failed")
            self._stop_event.wait(timeout=self._poll_interval)

    def stop(self) -> None:
        """Stop polling and give running workers a moment to finish their step."""
        super().stop()
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        for worker in workers:
            worker.join(timeout=2.0)

    def recover(self, now: Optional[datetime] = None) -> List[str]:
        """Return crashed ``running`` tasks to the queue; idempotent."""
        moment_dt = now or self._clock()
        moment = _utc_iso(moment_dt)
        stale_before = _utc_iso(moment_dt - timedelta(seconds=INFLIGHT_STALE_SECONDS))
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
        # Work that was deferred when the server stopped is due again now: a
        # restart is a fresh capacity decision, and leaving the stored retry
        # time in place would keep a task asleep for the rest of the window.
        resumed: List[str] = []
        with self._lock:
            rows = [] if self._recovered_deferred else self._store.list_tasks()
            self._recovered_deferred = True
            for row in rows:
                metadata = dict(row.get("metadata") or {})
                deferred = metadata.get("deferred")
                if not deferred or row.get("status") != "active":
                    continue
                metadata.pop("deferred", None)
                metadata["resumed_from_defer"] = {
                    "at": moment,
                    "reason": str(deferred.get("reason") or ""),
                    "count": int(deferred.get("count") or 0),
                }
                row["metadata"] = metadata
                row["next_run"] = moment
                self._store.update_task(row)
                resumed.append(row["id"])
        if resumed:
            logger.info("Resumed %d deferred task(s) after a restart", len(resumed))
        with self._lock:
            stranded = self._store.recover_inflight_notifications(moment, stale_before)
        if stranded:
            logger.warning("Returned %d interrupted send(s) to retry", stranded)
        return recovered + resumed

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
            delivery_counts = self._store.notification_status_counts()
            last_error = self._store.last_delivery_error()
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
        by_priority = self._store.count_by_priority()
        priority_totals = {
            str(priority): sum(
                statuses.get(str(priority), 0) for statuses in by_priority.values()
            )
            for priority in range(6)
        }
        deferred_tasks = []
        for row in tasks:
            metadata = row.get("metadata") or {}
            deferred = metadata.get("deferred") or {}
            if not deferred:
                continue
            deferred_tasks.append(
                {
                    "task_id": row["id"],
                    "prompt": str(row["prompt"])[:200],
                    "priority": int(row.get("priority", DEFAULT_TASK_PRIORITY)),
                    "reason": str(deferred.get("reason") or ""),
                    "retry_at": str(deferred.get("retry_at") or ""),
                    "deferrals": int(deferred.get("count") or 0),
                }
            )
        admission = self.admission.diagnostics()
        report: Dict[str, Any] = {
            "gateway_installed": gateway is not None,
            "tier": tier,
            "auto_approve_max_risk": ceiling.label,
            "quiet_hours": {
                "enabled": window.enabled,
                "window": window.describe(),
                "active_now": window.is_quiet(self._clock()),
            },
            "tasks": counts,
            "task_priorities": priority_totals,
            "priority_labels": {
                str(key): value for key, value in PRIORITY_LABELS.items()
            },
            "deferred_tasks": deferred_tasks,
            "blocked_tasks": blocked,
            "pending_notifications": len(pending),
            "recent_notifications": len(history),
            "resources": admission["resources"],
            "admission": {
                "enabled": admission["enabled"],
                "level": admission["level"],
                "conversation_active": admission["conversation_active"],
                "active": admission["active"],
                "deferred": admission["deferred"],
                "failures": admission["failures"],
            },
            "delivery": {
                "notifier": self._notifier_description(),
                "statuses": delivery_counts,
                "last_error": last_error,
            },
        }
        if self._lifecycle is not None:
            try:
                report["models"] = self._lifecycle.diagnostics()
            except Exception:  # noqa: BLE001 - diagnostics never fail the report
                report["models"] = {"error": "model lifecycle diagnostics unavailable"}
        return report

    def _notifier_description(self) -> Dict[str, Any]:
        describe = getattr(self._notifier, "describe", None)
        if callable(describe):
            try:
                return dict(describe() or {})
            except Exception:  # noqa: BLE001 - diagnostics never raise
                return {"configured": False, "reason": "unreadable notifier"}
        return {
            "channel": "custom" if self._notifier is not None else "",
            "configured": self._notifier is not None,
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
    """Build a :class:`NicoTaskScheduler` from configuration.

    Without an explicit *notifier* the real WhatsApp notifier is used, so a
    scheduler that finds work due can actually deliver it.
    """
    owns_store = store is None
    if store is None:
        store = SchedulerStore(scheduler_db_path(config))
    interval = poll_interval
    if interval is None:
        interval = int(
            getattr(getattr(config, "scheduler", None), "poll_interval", 60) or 60
        )
    if notifier is None:
        from openjarvis.nico.notifier import build_notifier

        notifier = build_notifier(config)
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
    "DEFAULT_MAX_DELIVERY_ATTEMPTS",
    "DEFERRED_RETRY_SECONDS",
    "DEFAULT_RETRY_BASE_SECONDS",
    "DEFAULT_TICK_LIMIT",
    "MAX_RETRY_SECONDS",
    "NicoSchedulerError",
    "NicoTaskScheduler",
    "TaskOutcome",
    "nico_scheduler",
    "resolve_gateway",
    "scheduler_db_path",
]
