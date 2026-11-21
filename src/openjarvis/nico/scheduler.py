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
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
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
        metadata = dict(kwargs.get("metadata") or {})
        if kind == "cron" and not metadata.get("timezone"):
            zone = str(getattr(getattr(self._config, "nico", None), "timezone", ""))
            if zone.strip():
                metadata["timezone"] = zone.strip()

        return super().create_task(
            text,
            kind,
            value,
            **{**kwargs, "tools": ",".join(tools), "metadata": metadata},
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
    ) -> List[TaskOutcome]:
        """Run due tasks once (used by the CLI and external schedulers)."""
        if limit <= 0:
            raise NicoSchedulerError("A tick limit must be greater than zero.")
        if not dry_run:
            # A one-shot tick after a crash must not leave work stranded in the
            # "running" state, where the queue would never pick it up again.
            self.recover()
            self.deliver_due()
            self._run_daily_maintenance(self._clock())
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
        """Run due tasks and deliver held notifications until stopped."""
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - one bad cycle must not stop it
                logger.exception("NICO scheduler cycle failed")
            self._stop_event.wait(timeout=self._poll_interval)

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
        with self._lock:
            stranded = self._store.recover_inflight_notifications(moment, stale_before)
        if stranded:
            logger.warning("Returned %d interrupted send(s) to retry", stranded)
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
            "delivery": {
                "notifier": self._notifier_description(),
                "statuses": delivery_counts,
                "last_error": last_error,
            },
        }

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
