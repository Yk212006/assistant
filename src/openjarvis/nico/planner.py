"""NICO task planner — decompose a goal, order it, gate it, run it.

A plan is data, not code: each step names either a tool or an agent, declares
the steps it depends on, and says whether it needs an approval checkpoint. This
module validates that data, orders it, and executes it through the caller's
dispatcher — in production a :class:`openjarvis.tools.ToolExecutor`, so the
permission gateway, RBAC, taint and injection checks all still run for every
step. The planner never dispatches a tool itself and never decides that an
action is allowed.

Decomposition is the only part that involves a model: :func:`decompose` asks the
local engine for a JSON plan and then validates it with the same rules as a
hand-written one, so a malformed or over-reaching plan is refused rather than
half-executed.
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

#: A plan with more steps than this is refused: it is a runaway decomposition,
#: not a task a local 3B model can plan reliably.
MAX_STEPS = 12
#: Step detail kept in the report. Tool output can be megabytes.
MAX_DETAIL_CHARS = 4000

STEP_PENDING = "pending"
STEP_RUNNING = "running"
STEP_DONE = "done"
STEP_FAILED = "failed"
STEP_SKIPPED = "skipped"
STEP_CANCELLED = "cancelled"

PLAN_COMPLETED = "completed"
PLAN_FAILED = "failed"
PLAN_BLOCKED = "blocked"
PLAN_CANCELLED = "cancelled"

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_TEMPLATE_RE = re.compile(r"\$\{steps\.([A-Za-z0-9_-]+)\.output\}")


class NicoPlanError(ValueError):
    """Raised when a plan is malformed or cannot be ordered."""


# ---------------------------------------------------------------------------
# Plan data
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class PlanStep:
    """One unit of work in a plan."""

    id: str
    title: str
    tool: str = ""
    agent: str = ""
    params: Dict[str, Any] = field(default_factory=dict)
    depends_on: Tuple[str, ...] = ()
    approval: bool = False
    max_retries: int = 0

    def describe(self) -> str:
        target = f"tool:{self.tool}" if self.tool else f"agent:{self.agent}"
        needs = f" after {', '.join(self.depends_on)}" if self.depends_on else ""
        flag = " (needs approval)" if self.approval else ""
        return f"{self.id}: {self.title} -> {target}{needs}{flag}"

    @classmethod
    def from_dict(cls, payload: Any) -> "PlanStep":
        if not isinstance(payload, dict):
            raise NicoPlanError(
                f"Each step must be an object, got {type(payload).__name__}"
            )
        identifier = str(payload.get("id") or "").strip()
        if not _ID_RE.match(identifier):
            raise NicoPlanError(
                f"Step id {identifier!r} must be letters, digits, '-' or '_'."
            )
        title = str(payload.get("title") or "").strip() or identifier
        tool = str(payload.get("tool") or "").strip()
        agent = str(payload.get("agent") or "").strip()
        if bool(tool) == bool(agent):
            raise NicoPlanError(
                f"Step {identifier!r} must name exactly one of 'tool' or 'agent'."
            )
        params = payload.get("params") or {}
        if not isinstance(params, dict):
            raise NicoPlanError(f"Step {identifier!r}: 'params' must be an object.")
        raw_deps = payload.get("depends_on") or []
        if isinstance(raw_deps, str):
            raw_deps = [part for part in raw_deps.split(",") if part.strip()]
        if not isinstance(raw_deps, (list, tuple)):
            raise NicoPlanError(f"Step {identifier!r}: 'depends_on' must be a list.")
        deps: List[str] = []
        for item in raw_deps:
            dep = str(item).strip()
            if not dep:
                continue
            if dep == identifier:
                raise NicoPlanError(f"Step {identifier!r} cannot depend on itself.")
            if dep not in deps:
                deps.append(dep)
        try:
            retries = int(payload.get("max_retries") or 0)
        except (TypeError, ValueError) as exc:
            raise NicoPlanError(
                f"Step {identifier!r}: 'max_retries' must be an integer."
            ) from exc
        if retries < 0:
            raise NicoPlanError(
                f"Step {identifier!r}: 'max_retries' cannot be negative."
            )
        return cls(
            id=identifier,
            title=title,
            tool=tool,
            agent=agent,
            params=dict(params),
            depends_on=tuple(deps),
            approval=bool(payload.get("approval", False)),
            max_retries=retries,
        )


@dataclass(slots=True)
class Plan:
    """A validated, orderable set of steps."""

    goal: str
    steps: Tuple[PlanStep, ...]

    @classmethod
    def from_dict(cls, payload: Any) -> "Plan":
        if not isinstance(payload, dict):
            raise NicoPlanError("A plan must be a JSON object with 'steps'.")
        goal = str(payload.get("goal") or "").strip()
        if not goal:
            raise NicoPlanError("A plan needs a 'goal'.")
        raw_steps = payload.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps:
            raise NicoPlanError("A plan needs at least one step.")
        if len(raw_steps) > MAX_STEPS:
            raise NicoPlanError(
                f"A plan may have at most {MAX_STEPS} steps, got {len(raw_steps)}."
            )
        steps = tuple(PlanStep.from_dict(item) for item in raw_steps)
        known = {step.id for step in steps}
        if len(known) != len(steps):
            raise NicoPlanError("Step ids must be unique.")
        for step in steps:
            for dep in step.depends_on:
                if dep not in known:
                    raise NicoPlanError(
                        f"Step {step.id!r} depends on unknown step {dep!r}."
                    )
        plan = cls(goal=goal, steps=steps)
        plan.order()  # refuse a cycle now, not halfway through execution
        return plan

    def order(self) -> List[PlanStep]:
        """Return the steps in dependency order (input order breaks ties)."""
        by_id = {step.id: step for step in self.steps}
        remaining = {step.id: set(step.depends_on) for step in self.steps}
        ordered: List[PlanStep] = []
        while remaining:
            ready = [
                step.id
                for step in self.steps
                if step.id in remaining and not remaining[step.id]
            ]
            if not ready:
                stuck = ", ".join(sorted(remaining))
                raise NicoPlanError(f"Dependency cycle between steps: {stuck}")
            for identifier in ready:
                ordered.append(by_id[identifier])
                del remaining[identifier]
            for waiting in remaining.values():
                waiting.difference_update(ready)
        return ordered

    def dependents(self, step_id: str) -> List[str]:
        """Return the ids that depend on *step_id*, directly or transitively."""
        found: List[str] = []
        frontier = [step_id]
        while frontier:
            current = frontier.pop()
            for step in self.steps:
                if current in step.depends_on and step.id not in found:
                    found.append(step.id)
                    frontier.append(step.id)
        return found


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class StepRun:
    """What happened to one step."""

    id: str
    title: str
    target: str
    status: str = STEP_PENDING
    attempts: int = 0
    detail: str = ""
    seconds: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "target": self.target,
            "status": self.status,
            "attempts": self.attempts,
            "seconds": round(self.seconds, 3),
            "detail": self.detail,
        }


@dataclass(slots=True)
class PlanReport:
    """The outcome of running one plan."""

    goal: str
    status: str
    steps: List[StepRun]
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status == PLAN_COMPLETED

    def summary(self) -> str:
        counts: Dict[str, int] = {}
        for step in self.steps:
            counts[step.status] = counts.get(step.status, 0) + 1
        parts = ", ".join(
            f"{count} {status}" for status, count in sorted(counts.items())
        )
        text = f"{self.status}: {parts}"
        return f"{text} — {self.reason}" if self.reason else text

    def to_dict(self) -> Dict[str, Any]:
        return {
            "goal": self.goal,
            "status": self.status,
            "reason": self.reason,
            "steps": [step.to_dict() for step in self.steps],
        }


#: ``dispatch(tool_name, params) -> ToolResult``. Production passes the
#: ToolExecutor, which keeps every gateway/RBAC/taint check in the loop.
Dispatcher = Callable[[str, Dict[str, Any]], Any]
#: ``agent_runner(agent_name, title, params) -> str``.
AgentRunner = Callable[[str, str, Dict[str, Any]], str]
#: ``approve(step) -> bool``. Called only for steps that declare a checkpoint.
Approver = Callable[[PlanStep], bool]
#: ``on_progress(step_run, plan_status)`` after every transition.
ProgressHook = Callable[[StepRun, str], None]


class TaskPlanner:
    """Run a :class:`Plan` step by step, in dependency order.

    The planner owns sequencing only: retries, cancellation, dependency failure
    propagation, approval checkpoints and progress. Whether a tool may run is
    still decided by the dispatcher's gateway.
    """

    def __init__(
        self,
        *,
        dispatch: Dispatcher,
        agent_runner: Optional[AgentRunner] = None,
        approve: Optional[Approver] = None,
        on_progress: Optional[ProgressHook] = None,
        retry_delay: float = 0.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._dispatch = dispatch
        self._agent_runner = agent_runner
        self._approve = approve
        self._on_progress = on_progress
        self._retry_delay = max(0.0, float(retry_delay))
        self._sleep = sleep
        self._clock = clock
        self._cancel = threading.Event()
        self._cancel_reason = ""

    # -- cancellation -------------------------------------------------------

    def cancel(self, reason: str = "cancelled by the user") -> None:
        """Ask the run to stop at the next safe point (idempotent)."""
        self._cancel_reason = self._cancel_reason or reason
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    # -- public API ---------------------------------------------------------

    def run(self, plan: Plan) -> PlanReport:
        order = plan.order()  # raises NicoPlanError before anything executes
        runs: Dict[str, StepRun] = {}
        for step in plan.steps:
            runs[step.id] = StepRun(
                id=step.id,
                title=step.title,
                target=f"tool:{step.tool}" if step.tool else f"agent:{step.agent}",
            )

        blocked: set[str] = set()
        stopped = False
        reason = ""
        for step in order:
            run = runs[step.id]
            if stopped or self.cancelled:
                if not stopped:
                    stopped = True
                    reason = self._cancel_reason or "cancelled"
                run.status = STEP_CANCELLED
                self._report(run, PLAN_CANCELLED)
                continue

            unmet = [
                dep
                for dep in step.depends_on
                if dep in blocked or runs[dep].status != STEP_DONE
            ]
            if unmet:
                run.status = STEP_SKIPPED
                run.detail = "skipped: dependency did not finish: " + ", ".join(unmet)
                blocked.add(step.id)
                self._report(run, PLAN_BLOCKED)
                continue

            if step.approval and not self._approved(step, run):
                blocked.add(step.id)
                self._report(run, PLAN_BLOCKED)
                continue

            self._execute(step, run, runs)
            if run.status == STEP_FAILED:
                blocked.add(step.id)
            if self.cancelled and not stopped:
                stopped = True
                reason = self._cancel_reason or "cancelled"

        status = self._status(runs, stopped)
        if status == PLAN_CANCELLED:
            reason = reason or self._cancel_reason or "cancelled"
        elif status == PLAN_FAILED:
            reason = reason or "; ".join(
                f"{run.id}: {run.detail}" for run in runs.values() if run.detail
            )
        return PlanReport(
            goal=plan.goal,
            status=status,
            steps=list(runs.values()),
            reason=reason,
        )

    # -- internals ----------------------------------------------------------

    def _approved(self, step: PlanStep, run: StepRun) -> bool:
        if self._approve is None:
            # Fail closed: a checkpoint with nobody to ask is not an approval.
            run.status = STEP_SKIPPED
            run.detail = "skipped: approval required but no approver is available"
            return False
        seconds = self._clock()
        try:
            allowed = bool(self._approve(step))
        except Exception as exc:  # noqa: BLE001 - an approver failure denies
            allowed = False
            run.detail = f"approval failed: {exc}"
        run.seconds += self._clock() - seconds
        if allowed:
            return True
        run.status = STEP_SKIPPED
        run.detail = run.detail or "skipped: the user declined this step"
        return False

    def _execute(self, step: PlanStep, run: StepRun, runs: Dict[str, StepRun]) -> None:
        attempts = 0
        while True:
            attempts += 1
            run.attempts = attempts
            run.status = STEP_RUNNING
            self._report(run, STEP_RUNNING)
            started = self._clock()
            ok, detail = self._attempt(step, runs)
            run.seconds += self._clock() - started
            run.detail = detail
            if ok:
                run.status = STEP_DONE
                self._report(run, STEP_DONE)
                return
            if self.cancelled:
                run.status = STEP_CANCELLED
                self._report(run, STEP_CANCELLED)
                return
            if attempts > step.max_retries:
                run.status = STEP_FAILED
                self._report(run, STEP_FAILED)
                return
            if self._retry_delay:
                self._sleep(self._retry_delay)

    def _attempt(self, step: PlanStep, runs: Dict[str, StepRun]) -> Tuple[bool, str]:
        try:
            params = self._resolve(step.params, runs)
        except NicoPlanError as exc:
            return False, str(exc)
        if step.tool:
            try:
                result = self._dispatch(step.tool, params)
            except Exception as exc:  # noqa: BLE001 - reported, never hidden
                return False, f"dispatch failed: {exc}"
            content = getattr(result, "content", result)
            success = bool(getattr(result, "success", True))
            return success, _clip(content)
        if self._agent_runner is None:
            return False, f"no agent runner available for agent {step.agent!r}"
        try:
            output = self._agent_runner(step.agent, step.title, params)
        except Exception as exc:  # noqa: BLE001 - reported, never hidden
            return False, f"agent failed: {exc}"
        return True, _clip(output)

    def _resolve(
        self, params: Dict[str, Any], runs: Dict[str, StepRun]
    ) -> Dict[str, Any]:
        """Substitute ``${steps.<id>.output}`` with that step's detail."""

        def resolve(value: Any) -> Any:
            if isinstance(value, str):
                missing = [
                    name for name in _TEMPLATE_RE.findall(value) if name not in runs
                ]
                if missing:
                    # Passing the literal "${steps.x.output}" to a tool just
                    # produces a confusing tool error, so say what is wrong.
                    raise NicoPlanError(
                        "params reference unknown step(s): "
                        + ", ".join(sorted(set(missing)))
                    )
                return _TEMPLATE_RE.sub(
                    lambda match: runs[match.group(1)].detail, value
                )
            if isinstance(value, dict):
                return {key: resolve(item) for key, item in value.items()}
            if isinstance(value, list):
                return [resolve(item) for item in value]
            return value

        return {key: resolve(value) for key, value in params.items()}

    def _report(self, run: StepRun, phase: str) -> None:
        if self._on_progress is not None:
            try:
                self._on_progress(run, phase)
            except Exception:  # noqa: BLE001 - a UI hook must not break a plan
                pass

    @staticmethod
    def _status(runs: Dict[str, StepRun], stopped: bool) -> str:
        statuses = [run.status for run in runs.values()]
        if STEP_CANCELLED in statuses or stopped:
            return PLAN_CANCELLED
        if STEP_FAILED in statuses:
            return PLAN_FAILED
        if STEP_SKIPPED in statuses:
            return PLAN_BLOCKED
        return PLAN_COMPLETED


def _clip(value: Any) -> str:
    text = "" if value is None else str(value)
    if len(text) <= MAX_DETAIL_CHARS:
        return text
    return text[:MAX_DETAIL_CHARS] + "\n… (truncated)"


# ---------------------------------------------------------------------------
# Decomposition
# ---------------------------------------------------------------------------

DECOMPOSE_PROMPT = """Decompose the request into a short plan of at most {max_steps} \
steps for a local assistant. Reply with JSON only, no prose:

{{"goal": "<one sentence>", "steps": [
  {{"id": "step-1", "title": "<what it does>", "tool": "<tool name>",
   "params": {{}}, "depends_on": [], "approval": false, "max_retries": 0}}
]}}

Rules:
- every step names exactly one of "tool" or "agent";
- "depends_on" lists bare ids of steps that must finish first, e.g.
  ["step-1"] (never "steps.step-1");
- set "approval": true for anything that sends, deletes, spends or changes
  settings;
- use only these tools, written as their bare name (the word before any
  parentheses): {tools};
- use "${{steps.<id>.output}}" in params to pass an earlier step's result,
  spelling the id exactly as it appears above.{extra}

Request: {goal}"""


def decompose(
    goal: str,
    ask: Callable[[str], str],
    *,
    available_tools: Sequence[str] = (),
    tool_docs: str = "",
    context: str = "",
    max_steps: int = MAX_STEPS,
) -> Plan:
    """Ask the local model for a plan, then validate it like any other plan.

    ``ask(prompt) -> str`` is the model call. Validation is the same as
    :meth:`Plan.from_dict`, plus a tool allow-list check, so a hallucinated tool
    is refused instead of being dispatched.
    """
    prompt = DECOMPOSE_PROMPT.format(
        max_steps=max_steps,
        tools=tool_docs.strip()
        or ", ".join(sorted(available_tools))
        or "(none declared)",
        extra=f"\nContext the user provided: {context}" if context else "",
        goal=goal.strip(),
    )
    raw = ask(prompt)
    payload = _normalise_model_plan(_extract_json(raw))
    plan = Plan.from_dict(payload)
    if len(plan.steps) > max_steps:
        raise NicoPlanError(
            f"The model returned {len(plan.steps)} steps; the limit is {max_steps}."
        )
    if available_tools:
        allowed = set(available_tools)
        unknown = sorted({step.tool for step in plan.steps if step.tool} - allowed)
        if unknown:
            raise NicoPlanError(
                "The plan names tools that are not available: " + ", ".join(unknown)
            )
    return plan


def _normalise_model_plan(payload: Any) -> Any:
    """Accept ``depends_on`` entries written with the substitution prefix.

    The prompt asks for bare ids, but a model usually reuses the
    ``${steps.<id>.output}`` shape and writes ``"steps.step-1"``. That is a
    formatting slip rather than a different plan, so the prefix is stripped
    here instead of failing the whole decomposition.
    """
    steps = payload.get("steps") if isinstance(payload, dict) else None
    if not isinstance(steps, list):
        return payload
    ids = [
        step.get("id")
        for step in steps
        if isinstance(step, dict) and isinstance(step.get("id"), str)
    ]
    for step in steps:
        if not isinstance(step, dict):
            continue
        # A model shown "calculator(expression)" sometimes copies the whole
        # signature into "tool"; the bare name is what dispatch needs.
        tool = step.get("tool")
        if isinstance(tool, str) and "(" in tool:
            step["tool"] = tool.split("(", 1)[0].strip()
        depends = step.get("depends_on")
        if not isinstance(depends, list):
            continue
        step["depends_on"] = [
            item[len("steps.") :]
            if isinstance(item, str) and item.startswith("steps.")
            else item
            for item in depends
        ]
    for step in steps:
        if isinstance(step, dict) and "params" in step:
            step["params"] = _wrap_output_refs(step["params"], ids)
    return payload


def _wrap_output_refs(value: Any, ids: Sequence[str]) -> Any:
    """Rewrite a bare ``<id>.output`` reference as ``${steps.<id>.output}``.

    Small local models often drop the ``${steps.…}`` wrapper and write
    ``"step-1.output + 1"``. Rewriting it here keeps that a formatting fix
    rather than a failed plan; only ids declared by this plan are touched, and
    a string that already uses the real syntax is left exactly as it is.
    """
    if isinstance(value, dict):
        return {key: _wrap_output_refs(item, ids) for key, item in value.items()}
    if isinstance(value, list):
        return [_wrap_output_refs(item, ids) for item in value]
    if not isinstance(value, str) or "${steps." in value:
        return value
    text = re.sub(r"(?<![\w.$])steps\.", "", value)
    for ident in ids:
        text = re.sub(
            rf"\b{re.escape(ident)}\.output\b",
            lambda _match, name=ident: f"${{steps.{name}.output}}",
            text,
        )
    return text


def _extract_json(raw: Any) -> Any:
    """Return the first JSON object in *raw*, tolerating fences and prose."""
    text = str(raw or "").strip()
    if not text:
        raise NicoPlanError("The model returned an empty plan.")
    start = text.find("{")
    if start < 0:
        raise NicoPlanError("The model did not return a JSON plan.")
    try:
        payload, _ = json.JSONDecoder().raw_decode(text[start:])
    except ValueError as exc:
        raise NicoPlanError(f"The model returned invalid JSON: {exc}") from exc
    return payload


def iter_targets(plan: Plan) -> Iterable[str]:
    """Yield every tool and agent name a plan would touch."""
    for step in plan.steps:
        yield step.tool or step.agent


__all__ = [
    "DECOMPOSE_PROMPT",
    "MAX_DETAIL_CHARS",
    "MAX_STEPS",
    "NicoPlanError",
    "PLAN_BLOCKED",
    "PLAN_CANCELLED",
    "PLAN_COMPLETED",
    "PLAN_FAILED",
    "Plan",
    "PlanReport",
    "PlanStep",
    "STEP_CANCELLED",
    "STEP_DONE",
    "STEP_FAILED",
    "STEP_PENDING",
    "STEP_RUNNING",
    "STEP_SKIPPED",
    "StepRun",
    "TaskPlanner",
    "decompose",
    "iter_targets",
]
