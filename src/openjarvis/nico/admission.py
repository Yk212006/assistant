"""NICO resource-aware admission control.

The scheduler, the model lifecycle manager, browser automation and backups all
ask one question before starting work: *may this run now, and if not, why?* This
module is the single answer. It is deliberately separate from the resource
monitor (:mod:`openjarvis.nico.resources`): the governor measures the machine,
the controller decides, and the decision is recorded so diagnostics can explain
it later.

Priority hierarchy (higher priority always wins the machine):

===== ================== ===================================================
P0    conversation/voice  The user is talking to NICO, or NICO is speaking.
P1    urgent alerts       Personal notifications and alerts.
P2    interactive work    User-requested automations, browser, model loads.
P3    routine work        Monitoring, scheduled tasks, backups, agents.
P4    weekly project      Autonomous project development.
P5    practice            LeetCode practice.
===== ================== ===================================================

Rules that matter more than the numbers:

* **The user is never queued behind background work.** Conversation and voice
  budgets are never exhausted by background activity, and their resource
  limits are ``none``: background pressure (a backup, a LeetCode run) can
  never defer an active conversation. When the machine is genuinely exhausted
  the decision is still admitted, and marked ``degraded`` so diagnostics can
  say the answer will be slow.
* **No global concurrency limit.** Each workload has its own budget, so a
  running browser session cannot block a WhatsApp alert, and a model load
  cannot occupy the memory an alert needs.
* **Reserved capacity.** Interactive work may hold slots that background work
  may not, so a LeetCode run queued behind a long project task cannot starve a
  notification or a user-requested automation.
* **Deferral is a decision, not an error.** A deferred workload keeps its
  place, records its reason, and is retried by the scheduler with bounded
  backoff.
* **Cooperative yielding only.** A running task is never killed: a task that
  opts in registers a :class:`TaskYieldSignal` and calls
  :func:`checkpoint` at a safe point, which raises :class:`TaskYielded` and
  lets the scheduler reschedule it.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Deque, Dict, Iterator, List, Optional

from openjarvis.nico.resources import ResourceGovernor, ResourceThresholds

# ---------------------------------------------------------------------------
# Priorities
# ---------------------------------------------------------------------------

P_CONVERSATION = 0
P_ALERT = 1
P_INTERACTIVE = 2
P_ROUTINE = 3
P_PROJECT = 4
P_PRACTICE = 5
MAX_PRIORITY = P_PRACTICE

PRIORITY_LABELS: Dict[int, str] = {
    P_CONVERSATION: "P0 conversation and voice",
    P_ALERT: "P1 urgent notifications",
    P_INTERACTIVE: "P2 user-requested interactive work",
    P_ROUTINE: "P3 routine monitoring and scheduled work",
    P_PROJECT: "P4 weekly autonomous project work",
    P_PRACTICE: "P5 LeetCode practice",
}


def priority_label(priority: int) -> str:
    """Return the human label for a priority, clamped to the known range."""
    return PRIORITY_LABELS.get(int(priority), f"P{int(priority)} unknown workload")


def normalise_priority(value: Any, default: int = P_ROUTINE) -> int:
    """Clamp an arbitrary value into ``0..5``; invalid input uses *default*."""
    if value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(0, min(MAX_PRIORITY, number))


# ---------------------------------------------------------------------------
# Workloads
# ---------------------------------------------------------------------------


class Workload(str, Enum):
    """A class of work with its own admission budget."""

    CONVERSATION = "conversation"
    VOICE = "voice"
    ALERT = "alert"
    INTERACTIVE = "interactive"
    BROWSER = "browser"
    BACKGROUND = "background"
    SCHEDULED = "scheduled"
    BACKUP = "backup"
    PROJECT = "project"
    LEETCODE = "leetcode"
    MODEL_LOAD = "model_load"
    MODEL_INFERENCE = "model_inference"

    def __str__(self) -> str:  # pragma: no cover - cosmetic
        return self.value


def coerce_workload(value: Any) -> Workload:
    """Accept a :class:`Workload`, its value, or a case-insensitive name."""
    if isinstance(value, Workload):
        return value
    text = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    try:
        return Workload(text)
    except ValueError as exc:
        known = ", ".join(item.value for item in Workload)
        raise ValueError(
            f"Unknown workload {value!r}; expected one of {known}."
        ) from exc


#: The workload a scheduled task runs under, by its persisted priority.
PRIORITY_WORKLOADS: Dict[int, Workload] = {
    P_CONVERSATION: Workload.CONVERSATION,
    P_ALERT: Workload.ALERT,
    P_INTERACTIVE: Workload.INTERACTIVE,
    P_ROUTINE: Workload.SCHEDULED,
    P_PROJECT: Workload.PROJECT,
    P_PRACTICE: Workload.LEETCODE,
}


def workload_for_priority(priority: int) -> Workload:
    """Return the workload class a task of *priority* belongs to."""
    return PRIORITY_WORKLOADS[normalise_priority(priority)]


# ---------------------------------------------------------------------------
# Budgets
# ---------------------------------------------------------------------------

#: ``None`` disables a resource check for that workload.
Limit = Optional[str]


@dataclass(slots=True)
class WorkloadBudget:
    """One workload's concurrency and resource budget.

    ``reserved`` slots may only be held by interactive work (priority
    ``<= P2``); background work is capped at ``max_concurrent - reserved``.
    """

    workload: Workload
    priority: int
    max_concurrent: int = 1
    reserved: int = 0
    ram_limit: Limit = "warn"
    cpu_limit: Limit = "warn"
    disk_limit: Limit = "warn"
    defer_on_conversation: bool = True
    #: True for the user's own work: conversation, voice and urgent alerts are
    #: admitted even while the machine is critical (marked degraded), because
    #: making the user wait is worse than answering slowly.
    interactive: bool = False
    #: True only for workloads that must never be refused: the three P0/P1
    #: lanes above. Model inference is interactive but still has real slots.
    never_deferred: bool = False

    @property
    def background_capacity(self) -> int:
        return max(1, self.max_concurrent - self.reserved)

    def capacity_for(self, priority: int) -> int:
        if priority <= P_INTERACTIVE:
            return self.max_concurrent
        return self.background_capacity

    def to_dict(self) -> Dict[str, Any]:
        return {
            "priority": self.priority,
            "priority_label": priority_label(self.priority),
            "max_concurrent": self.max_concurrent,
            "reserved": self.reserved,
            "ram_limit": self.ram_limit,
            "cpu_limit": self.cpu_limit,
            "disk_limit": self.disk_limit,
            "defer_on_conversation": self.defer_on_conversation,
        }


def default_budgets() -> Dict[Workload, WorkloadBudget]:
    """Budgets tuned for the target host (i5-1155G7, 4C/8T, 16 GB, Iris Xe).

    Every value is overridable through ``[nico]``; these are starting points,
    not laws. On a CPU-only machine inference is serialised (``model_inference``
    has two slots, one reserved for the user) because two large models paging
    against each other is slower than one running well.
    """
    return {
        Workload.CONVERSATION: WorkloadBudget(
            Workload.CONVERSATION,
            P_CONVERSATION,
            max_concurrent=4,
            reserved=4,
            ram_limit=None,
            cpu_limit=None,
            disk_limit=None,
            defer_on_conversation=False,
            interactive=True,
            never_deferred=True,
        ),
        Workload.VOICE: WorkloadBudget(
            Workload.VOICE,
            P_CONVERSATION,
            max_concurrent=2,
            reserved=2,
            ram_limit=None,
            cpu_limit=None,
            disk_limit=None,
            defer_on_conversation=False,
            interactive=True,
            never_deferred=True,
        ),
        Workload.ALERT: WorkloadBudget(
            Workload.ALERT,
            P_ALERT,
            max_concurrent=4,
            reserved=4,
            ram_limit=None,
            cpu_limit=None,
            disk_limit=None,
            defer_on_conversation=False,
            interactive=True,
            never_deferred=True,
        ),
        Workload.INTERACTIVE: WorkloadBudget(
            Workload.INTERACTIVE,
            P_INTERACTIVE,
            max_concurrent=2,
            reserved=1,
            ram_limit="warn",
            cpu_limit="warn",
            disk_limit="critical",
            defer_on_conversation=False,
            interactive=True,
        ),
        Workload.BROWSER: WorkloadBudget(
            Workload.BROWSER,
            P_INTERACTIVE,
            max_concurrent=1,
            ram_limit="warn",
            cpu_limit="warn",
            disk_limit="critical",
            defer_on_conversation=True,
        ),
        Workload.BACKGROUND: WorkloadBudget(
            Workload.BACKGROUND,
            P_ROUTINE,
            max_concurrent=2,
            ram_limit="warn",
            cpu_limit="warn",
            disk_limit="warn",
            defer_on_conversation=True,
        ),
        Workload.SCHEDULED: WorkloadBudget(
            Workload.SCHEDULED,
            P_ROUTINE,
            max_concurrent=1,
            ram_limit="warn",
            cpu_limit="warn",
            disk_limit="warn",
            defer_on_conversation=True,
        ),
        Workload.BACKUP: WorkloadBudget(
            Workload.BACKUP,
            P_ROUTINE,
            max_concurrent=1,
            # A backup is I/O bound: only sustained CPU saturation or a nearly
            # full disk should stop it, and a conversation still comes first.
            ram_limit=None,
            cpu_limit="critical",
            disk_limit="critical",
            defer_on_conversation=True,
        ),
        Workload.PROJECT: WorkloadBudget(
            Workload.PROJECT,
            P_PROJECT,
            max_concurrent=1,
            ram_limit="warn",
            cpu_limit="warn",
            disk_limit="warn",
            defer_on_conversation=True,
        ),
        Workload.LEETCODE: WorkloadBudget(
            Workload.LEETCODE,
            P_PRACTICE,
            max_concurrent=1,
            ram_limit="warn",
            cpu_limit="warn",
            disk_limit="warn",
            defer_on_conversation=True,
        ),
        Workload.MODEL_LOAD: WorkloadBudget(
            Workload.MODEL_LOAD,
            P_INTERACTIVE,
            max_concurrent=1,
            ram_limit="warn",
            cpu_limit="warn",
            disk_limit=None,
            defer_on_conversation=True,
            interactive=True,
        ),
        Workload.MODEL_INFERENCE: WorkloadBudget(
            Workload.MODEL_INFERENCE,
            P_CONVERSATION,
            max_concurrent=2,
            reserved=1,
            ram_limit=None,
            cpu_limit=None,
            disk_limit=None,
            defer_on_conversation=False,
            interactive=True,
        ),
    }


# ---------------------------------------------------------------------------
# Decisions
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class AdmissionDecision:
    """The controller's answer, with the reason for it."""

    allowed: bool
    workload: Workload
    priority: int
    level: str
    reason: str = ""
    deferred_reason: str = ""
    retry_after_seconds: float = 0.0
    active: int = 0
    capacity: int = 0
    degraded: bool = False
    memory_gb: float = 0.0
    disk_gb: float = 0.0
    checked_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "allowed": self.allowed,
            "workload": self.workload.value,
            "priority": self.priority,
            "priority_label": priority_label(self.priority),
            "level": self.level,
            "reason": self.reason,
            "deferred_reason": self.deferred_reason,
            "retry_after_seconds": round(self.retry_after_seconds, 2),
            "active": self.active,
            "capacity": self.capacity,
            "degraded": self.degraded,
            "memory_gb": round(self.memory_gb, 2),
            "disk_gb": round(self.disk_gb, 2),
            "checked_at": self.checked_at,
        }


class AdmissionDenied(RuntimeError):
    """Raised by :meth:`AdmissionController.require` when work must wait."""

    def __init__(self, decision: AdmissionDecision) -> None:
        super().__init__(decision.deferred_reason or "admission refused")
        self.decision = decision


# ---------------------------------------------------------------------------
# Cooperative yielding
# ---------------------------------------------------------------------------


class TaskYielded(Exception):
    """Raised at a safe checkpoint when a task should give the machine back."""

    def __init__(self, reason: str = "") -> None:
        super().__init__(reason or "a higher-priority workload needs the machine")
        self.reason = reason or "a higher-priority workload needs the machine"


class TaskYieldSignal:
    """A cooperative yield flag for one running task.

    The scheduler registers a signal per running task and passes it through a
    context variable. Any code that supports it calls :func:`checkpoint` at a
    safe point; the task then stops voluntarily and is rescheduled, instead of
    being killed mid-write.
    """

    def __init__(self, task_id: str, priority: int) -> None:
        self.task_id = str(task_id)
        self.priority = normalise_priority(priority)
        self._event = threading.Event()
        self._lock = threading.Lock()
        self.reason = ""
        self.requests = 0

    @property
    def requested(self) -> bool:
        return self._event.is_set()

    def request(self, reason: str = "") -> None:
        with self._lock:
            self.reason = reason or "a higher-priority workload needs the machine"
            self.requests += 1
            self._event.set()

    def clear(self) -> None:
        with self._lock:
            self._event.clear()
            self.reason = ""

    def checkpoint(self) -> None:
        """Raise :class:`TaskYielded` if a yield was requested."""
        if self._event.is_set():
            reason = self.reason
            self._event.clear()
            raise TaskYielded(reason)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "priority": self.priority,
            "requested": self.requested,
            "requests": self.requests,
            "reason": self.reason,
        }


_CURRENT_SIGNAL: ContextVar[Optional[TaskYieldSignal]] = ContextVar(
    "nico_task_yield_signal", default=None
)


def current_task_signal() -> Optional[TaskYieldSignal]:
    """Return the yield signal of the task running in this context, if any."""
    return _CURRENT_SIGNAL.get()


def checkpoint() -> None:
    """Yield the machine if the current task was asked to.

    A no-op outside a cooperative task, so library code can call it freely.
    """
    signal = _CURRENT_SIGNAL.get()
    if signal is not None:
        signal.checkpoint()


def activate_signal(signal: TaskYieldSignal) -> Token:
    """Make *signal* current for this context; return the reset token."""
    return _CURRENT_SIGNAL.set(signal)


def deactivate_signal(token: Token) -> None:
    """Restore the previous context signal."""
    _CURRENT_SIGNAL.reset(token)


# ---------------------------------------------------------------------------
# Controller
# ---------------------------------------------------------------------------


def _number(nico: Any, name: str, default: float) -> float:
    raw = getattr(nico, name, default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _integer(nico: Any, name: str, default: int) -> int:
    return int(_number(nico, name, default))


def _limit(raw: Any, default: Limit) -> Limit:
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if text in {"none", "off", "disabled", "false"}:
        return None
    if text in {"warn", "critical"}:
        return text
    return default


#: ``[nico]`` key suffixes for per-workload concurrency, in config order.
_CONCURRENCY_KEYS: Dict[Workload, str] = {
    Workload.CONVERSATION: "conversation",
    Workload.VOICE: "voice",
    Workload.ALERT: "alert",
    Workload.INTERACTIVE: "interactive",
    Workload.BROWSER: "browser",
    Workload.BACKGROUND: "background",
    Workload.SCHEDULED: "scheduled",
    Workload.BACKUP: "backup",
    Workload.PROJECT: "project",
    Workload.LEETCODE: "leetcode",
    Workload.MODEL_LOAD: "model_load",
    Workload.MODEL_INFERENCE: "model_inference",
}


def budgets_from_config(config: Any = None) -> Dict[Workload, WorkloadBudget]:
    """Return the default budgets with ``[nico]`` overrides applied."""
    budgets = default_budgets()
    nico = getattr(config, "nico", None)
    if nico is None:
        return budgets

    for workload, suffix in _CONCURRENCY_KEYS.items():
        budget = budgets[workload]
        budget.max_concurrent = max(
            1,
            _integer(nico, f"admission_max_concurrent_{suffix}", budget.max_concurrent),
        )
        budget.reserved = max(
            0,
            min(
                budget.max_concurrent,
                _integer(nico, f"admission_reserved_{suffix}", budget.reserved),
            ),
        )
        budget.ram_limit = _limit(
            getattr(nico, f"admission_{suffix}_ram_limit", None), budget.ram_limit
        )
        budget.cpu_limit = _limit(
            getattr(nico, f"admission_{suffix}_cpu_limit", None), budget.cpu_limit
        )
        budget.disk_limit = _limit(
            getattr(nico, f"admission_{suffix}_disk_limit", None), budget.disk_limit
        )
        budget.defer_on_conversation = bool(
            getattr(
                nico,
                f"admission_{suffix}_defer_during_conversation",
                budget.defer_on_conversation,
            )
        )
    return budgets


class AdmissionController:
    """Decide whether a workload may start, and remember why."""

    def __init__(
        self,
        config: Any = None,
        *,
        governor: Optional[ResourceGovernor] = None,
        budgets: Optional[Dict[Workload, WorkloadBudget]] = None,
        enabled: Optional[bool] = None,
        clock: Callable[[], float] = time.time,
        defer_seconds: Optional[float] = None,
        disk_safety_margin_gb: Optional[float] = None,
        decision_history: int = 100,
    ) -> None:
        self.config = config
        nico = getattr(config, "nico", None)
        self.enabled = (
            bool(getattr(nico, "admission_enabled", True))
            if enabled is None
            else bool(enabled)
        )
        self.governor = governor or ResourceGovernor(
            config, thresholds=ResourceThresholds.from_config(config)
        )
        self.limits = budgets or budgets_from_config(config)
        self._clock = clock
        self._defer_seconds = (
            float(defer_seconds)
            if defer_seconds is not None
            else max(1.0, _number(nico, "admission_task_defer_seconds", 60.0))
        )
        self._disk_margin_gb = (
            float(disk_safety_margin_gb)
            if disk_safety_margin_gb is not None
            else max(0.0, _number(nico, "resource_disk_safety_margin_gb", 1.0))
        )
        self._lock = threading.RLock()
        self._active: Dict[Workload, int] = {item: 0 for item in Workload}
        self._deferred: Dict[Workload, Dict[str, Any]] = {}
        self._conversation_active = 0
        self._decisions: Deque[Dict[str, Any]] = deque(maxlen=max(1, decision_history))
        self._failures: Deque[Dict[str, Any]] = deque(maxlen=max(1, decision_history))
        self._signals: Dict[str, TaskYieldSignal] = {}

    # -- state -------------------------------------------------------------

    @property
    def conversation_active(self) -> int:
        return self._conversation_active

    def conversation_running(self) -> bool:
        return self._conversation_active > 0

    def active(self, workload: Any) -> int:
        with self._lock:
            return self._active.get(coerce_workload(workload), 0)

    def total_active(self) -> int:
        with self._lock:
            return sum(self._active.values())

    def deferred_reasons(self) -> Dict[str, Dict[str, Any]]:
        """Return the currently deferred workloads and why."""
        with self._lock:
            return {key.value: dict(value) for key, value in self._deferred.items()}

    # -- decisions ---------------------------------------------------------

    def decide(
        self,
        workload: Any,
        *,
        priority: Optional[int] = None,
        memory_gb: float = 0.0,
        disk_gb: float = 0.0,
        cpu_bound: bool = True,
        overdue: bool = False,
        reason: str = "",
    ) -> AdmissionDecision:
        """Return the decision without taking a slot (diagnostics, previews)."""
        with self._lock:
            return self._decide(
                coerce_workload(workload),
                priority=priority,
                memory_gb=memory_gb,
                disk_gb=disk_gb,
                cpu_bound=cpu_bound,
                overdue=overdue,
                reason=reason,
                take_slot=False,
            )

    def begin(
        self,
        workload: Any,
        *,
        priority: Optional[int] = None,
        memory_gb: float = 0.0,
        disk_gb: float = 0.0,
        cpu_bound: bool = True,
        overdue: bool = False,
        reason: str = "",
    ) -> AdmissionDecision:
        """Decide and, when allowed, atomically take a slot."""
        with self._lock:
            return self._decide(
                coerce_workload(workload),
                priority=priority,
                memory_gb=memory_gb,
                disk_gb=disk_gb,
                cpu_bound=cpu_bound,
                overdue=overdue,
                reason=reason,
                take_slot=True,
            )

    def end(self, workload: Any) -> None:
        """Release a slot taken by :meth:`begin`."""
        item = coerce_workload(workload)
        with self._lock:
            self._active[item] = max(0, self._active.get(item, 0) - 1)

    @contextmanager
    def lease(
        self,
        workload: Any,
        *,
        priority: Optional[int] = None,
        memory_gb: float = 0.0,
        disk_gb: float = 0.0,
        cpu_bound: bool = True,
        overdue: bool = False,
        reason: str = "",
    ) -> Iterator[AdmissionDecision]:
        """Take a slot for the duration of the block.

        The decision is always yielded: a caller that needs the block to run
        checks ``decision.allowed``; one that cannot proceed calls
        :meth:`require` instead.
        """
        item = coerce_workload(workload)
        decision = self.begin(
            item,
            priority=priority,
            memory_gb=memory_gb,
            disk_gb=disk_gb,
            cpu_bound=cpu_bound,
            overdue=overdue,
            reason=reason,
        )
        try:
            yield decision
        finally:
            if decision.allowed:
                self.end(item)

    def require(self, workload: Any, **kwargs: Any) -> AdmissionDecision:
        """Take a slot or raise :class:`AdmissionDenied` with the reason."""
        decision = self.begin(workload, **kwargs)
        if not decision.allowed:
            raise AdmissionDenied(decision)
        return decision

    @contextmanager
    def conversation(self, *, voice: bool = False) -> Iterator[AdmissionDecision]:
        """Mark an active user conversation and yield its decision."""
        workload = Workload.VOICE if voice else Workload.CONVERSATION
        decision = self.begin(
            workload,
            memory_gb=0.0,
            cpu_bound=False,
            reason="active conversation" if not voice else "active voice session",
        )
        with self._lock:
            self._conversation_active += 1
            if not voice:
                self.request_background_yield("the user started a conversation")
        try:
            yield decision
        finally:
            with self._lock:
                self._conversation_active = max(0, self._conversation_active - 1)
            if decision.allowed:
                self.end(workload)

    # -- cooperative yielding ---------------------------------------------

    def register_yield(self, task_id: str, priority: int) -> TaskYieldSignal:
        signal = TaskYieldSignal(task_id, priority)
        with self._lock:
            self._signals[str(task_id)] = signal
        return signal

    def unregister_yield(self, task_id: str) -> None:
        with self._lock:
            self._signals.pop(str(task_id), None)

    def request_background_yield(self, reason: str = "") -> List[str]:
        """Ask every running background task to yield at its next checkpoint."""
        requested: List[str] = []
        with self._lock:
            for task_id, signal in self._signals.items():
                if signal.priority <= P_ALERT:
                    continue
                signal.request(reason)
                requested.append(task_id)
        return requested

    def running_signals(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [signal.to_dict() for signal in self._signals.values()]

    # -- diagnostics -------------------------------------------------------

    def note_failure(self, workload: Any, failure: str) -> None:
        """Record a resource-related failure for diagnostics."""
        item = coerce_workload(workload)
        with self._lock:
            self._failures.append(
                {
                    "at": self._clock(),
                    "workload": item.value,
                    "failure": str(failure)[:300],
                }
            )

    def recent_decisions(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._decisions)[-max(1, limit) :]

    def recent_failures(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._failures)[-max(1, limit) :]

    def diagnostics(self) -> Dict[str, Any]:
        """Return a JSON-ready view; never contains content or credentials."""
        resources = self.governor.summary()
        with self._lock:
            active = {
                item.value: count for item, count in self._active.items() if count
            }
            deferred = {
                item.value: dict(record) for item, record in self._deferred.items()
            }
            decisions = list(self._decisions)
            failures = list(self._failures)
            conversation = self._conversation_active
            signals = [signal.to_dict() for signal in self._signals.values()]
        return {
            "enabled": self.enabled,
            "level": resources["level"],
            "resources": resources,
            "conversation_active": conversation,
            "active": active,
            "total_active": sum(active.values()),
            "deferred": deferred,
            "limits": {
                item.value: budget.to_dict() for item, budget in self.limits.items()
            },
            "decisions": decisions[-20:],
            "failures": failures[-20:],
            "running_tasks": signals,
            "checked_at": self._clock(),
        }

    def reset(self) -> None:
        """Forget all runtime state (tests and a fresh configuration)."""
        with self._lock:
            self._active = {item: 0 for item in Workload}
            self._deferred.clear()
            self._conversation_active = 0
            self._decisions.clear()
            self._failures.clear()
            self._signals.clear()
        self.governor.reset()

    # -- internals ---------------------------------------------------------

    def _decide(
        self,
        workload: Workload,
        *,
        priority: Optional[int],
        memory_gb: float,
        disk_gb: float,
        cpu_bound: bool,
        overdue: bool,
        reason: str,
        take_slot: bool,
    ) -> AdmissionDecision:
        budget = self.limits[workload]
        prio = budget.priority if priority is None else normalise_priority(priority)
        active = self._active.get(workload, 0)
        capacity = budget.capacity_for(prio)
        state = self.governor.evaluate()

        def refuse(why: str, *, degraded: bool = False) -> AdmissionDecision:
            decision = AdmissionDecision(
                allowed=False,
                workload=workload,
                priority=prio,
                level=state.level,
                reason=reason or why,
                deferred_reason=why,
                retry_after_seconds=self._defer_seconds,
                active=active,
                capacity=capacity,
                degraded=degraded,
                memory_gb=memory_gb,
                disk_gb=disk_gb,
            )
            self._record(decision, deferred=True)
            return decision

        def allow(note: str = "", *, degraded: bool = False) -> AdmissionDecision:
            decision = AdmissionDecision(
                allowed=True,
                workload=workload,
                priority=prio,
                level=state.level,
                reason=note or reason or "admitted",
                active=active + (1 if take_slot else 0),
                capacity=capacity,
                degraded=degraded,
                memory_gb=memory_gb,
                disk_gb=disk_gb,
            )
            if take_slot:
                self._active[workload] = active + 1
            self._record(decision, deferred=False)
            return decision

        if not self.enabled:
            return allow("admission control disabled")

        # The user always wins. Conversation, voice and alerts are never
        # deferred by background pressure; they are reported as degraded so a
        # slow answer is explained rather than hidden.
        if budget.never_deferred:
            degraded = state.level == "critical"
            note = (
                "admitted while resources are critical; the reply may be slow"
                if degraded
                else "admitted"
            )
            return allow(note, degraded=degraded)

        pressure = self._pressure_reasons(
            budget, state, memory_gb=memory_gb, disk_gb=disk_gb, cpu_bound=cpu_bound
        )
        if pressure:
            return refuse("; ".join(pressure))

        if budget.defer_on_conversation and self._conversation_active and not overdue:
            return refuse("an active conversation reserves the machine for the user")

        if active >= capacity:
            return refuse(
                f"{workload.value} already has {active} of {capacity} slot(s) in use"
            )

        if state.level == "critical" and not budget.interactive:
            # A non-interactive workload that passed its own limits is still
            # refused when a *different* resource is critical: the machine is
            # needed for the user and for recovery.
            return refuse(
                "resources are critical ("
                + "; ".join(state.reasons or ["threshold exceeded"])
                + ")"
            )

        return allow()

    def _pressure_reasons(
        self,
        budget: WorkloadBudget,
        state: Any,
        *,
        memory_gb: float,
        disk_gb: float,
        cpu_bound: bool,
    ) -> List[str]:
        reasons: List[str] = []
        levels = state.levels
        sample = state.sample

        def breached(limit: Limit, key: str) -> bool:
            if limit is None:
                return False
            level = levels.get(key, "ok")
            if level == "critical":
                return True
            return limit == "warn" and level == "warn"

        def describe(key: str, label: str) -> str:
            details = [item for item in state.reasons if label in item]
            detail = f" ({'; '.join(details)})" if details else ""
            return f"{label.lower()} pressure {levels.get(key, 'ok')}{detail}"

        if breached(budget.ram_limit, "ram"):
            reasons.append(describe("ram", "RAM"))
        if cpu_bound and breached(budget.cpu_limit, "cpu"):
            reasons.append(describe("cpu", "CPU"))
        if breached(budget.disk_limit, "disk"):
            reasons.append(describe("disk", "Disk"))
        if sample is not None:
            if memory_gb > 0:
                available_gb = sample.ram_available_mb / 1024.0
                if available_gb < memory_gb:
                    reasons.append(
                        f"needs about {memory_gb:.1f} GB of RAM but "
                        f"{available_gb:.1f} GB is available"
                    )
            if disk_gb > 0:
                needed = disk_gb + self._disk_margin_gb
                if sample.disk_free_gb < needed:
                    reasons.append(
                        f"needs about {needed:.1f} GB of disk but "
                        f"{sample.disk_free_gb:.1f} GB is free"
                    )
        return reasons

    def _record(self, decision: AdmissionDecision, *, deferred: bool) -> None:
        entry = decision.to_dict()
        self._decisions.append(entry)
        if deferred:
            previous = self._deferred.get(decision.workload, {})
            self._deferred[decision.workload] = {
                "reason": decision.deferred_reason,
                "since": previous.get("since") or decision.checked_at,
                "attempts": int(previous.get("attempts") or 0) + 1,
                "retry_after_seconds": decision.retry_after_seconds,
                "priority": decision.priority,
            }
        else:
            self._deferred.pop(decision.workload, None)


# ---------------------------------------------------------------------------
# Process-wide controller
# ---------------------------------------------------------------------------

_CONTROLLER: Optional[AdmissionController] = None
_CONTROLLER_LOCK = threading.Lock()


def get_admission_controller(config: Any = None) -> AdmissionController:
    """Return the process-wide controller, creating it on first use.

    One controller per process is what keeps the budgets meaningful: two
    controllers would each believe they owned the machine.
    """
    global _CONTROLLER
    with _CONTROLLER_LOCK:
        if _CONTROLLER is None:
            _CONTROLLER = AdmissionController(config)
        elif config is not None and _CONTROLLER.config is None:
            _CONTROLLER = AdmissionController(config)
        return _CONTROLLER


def reset_admission_controller() -> None:
    """Drop the process-wide controller (tests, shutdown)."""
    global _CONTROLLER
    with _CONTROLLER_LOCK:
        _CONTROLLER = None


@contextmanager
def conversation_scope(config: Any = None, *, voice: bool = False) -> Iterator[Any]:
    """Mark an active user conversation for admission control.

    A no-op when NICO is not the active profile, so the OpenJarvis foundation
    behaves exactly as before. While the block runs, background workloads see
    an active conversation: they do not start, and cooperative tasks are asked
    to yield at their next checkpoint. The conversation itself is never
    deferred.
    """
    controller: Optional[AdmissionController] = None
    try:
        from openjarvis.nico.profile import nico_active

        if config is None or nico_active(config):
            controller = get_admission_controller(config)
    except Exception:  # noqa: BLE001 - admission never breaks a chat request
        controller = None
    if controller is None:
        yield None
        return
    with controller.conversation(voice=voice) as decision:
        yield decision


__all__ = [
    "AdmissionController",
    "AdmissionDecision",
    "AdmissionDenied",
    "MAX_PRIORITY",
    "PRIORITY_LABELS",
    "PRIORITY_WORKLOADS",
    "P_ALERT",
    "P_CONVERSATION",
    "P_INTERACTIVE",
    "P_PRACTICE",
    "P_PROJECT",
    "P_ROUTINE",
    "TaskYieldSignal",
    "TaskYielded",
    "Workload",
    "WorkloadBudget",
    "activate_signal",
    "budgets_from_config",
    "checkpoint",
    "coerce_workload",
    "conversation_scope",
    "current_task_signal",
    "deactivate_signal",
    "default_budgets",
    "get_admission_controller",
    "normalise_priority",
    "priority_label",
    "reset_admission_controller",
    "workload_for_priority",
]
