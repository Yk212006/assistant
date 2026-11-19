"""Deterministic local-model selection for NICO.

The selection engine only ever chooses among models that are already installed
on the configured **local** engine. It never proposes a cloud model, never
pulls anything and never switches the running model by itself; callers use the
result to run :meth:`NicoModelManager.switch`, which stays behind the gateway.

Inputs considered, as the audit requires: task complexity, prompt size (context
need), model size and fit against available memory, whether the model is already
loaded (avoid loading two large models), current workload and explicit user
preference.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from openjarvis.nico.models import ModelStatus

TASK_COMPLEXITY: Dict[str, float] = {"low": 0.3, "medium": 0.55, "high": 0.8}
TASK_CONTEXT: Dict[str, int] = {"low": 4096, "medium": 8192, "high": 32768}
TARGET_PARAMS: Dict[str, float] = {"low": 3.0, "medium": 8.0, "high": 16.0}
DEFAULT_CONTEXT = 32768
CHARS_PER_TOKEN = 3.6
MIN_HEADROOM = 0.1


class ModelSelectionError(RuntimeError):
    """Raised when no installed model can satisfy the request."""


def required_context(task: str = "medium", prompt_chars: int = 0) -> int:
    """Context window a request needs, rounded up to 1K tokens."""
    base = TASK_CONTEXT.get(
        str(task or "medium").strip().lower(), TASK_CONTEXT["medium"]
    )
    prompt_tokens = max(0, int(prompt_chars)) / CHARS_PER_TOKEN
    needed = max(base, int(math.ceil(prompt_tokens)) + 1024)
    return int(math.ceil(needed / 1024.0) * 1024)


@dataclass(slots=True)
class Selection:
    """The chosen model and why every other candidate lost."""

    model_id: str
    score: float
    reasons: List[str] = field(default_factory=list)
    rejected: List[Dict[str, Any]] = field(default_factory=list)
    required_context: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model": self.model_id,
            "score": round(self.score, 3),
            "reasons": list(self.reasons),
            "rejected": list(self.rejected),
            "required_context": self.required_context,
        }


def _context_of(model_id: str, provided: Mapping[str, int]) -> Optional[int]:
    for key, value in provided.items():
        if key == model_id:
            return int(value)
    return None


def _quality(status: ModelStatus) -> float:
    params = float(status.parameter_count_b or 0.0)
    if params <= 0:
        # Unknown parameter count: use size as a weak proxy, capped.
        params = min(32.0, float(status.size_gb or 0.0) * 4.0)
    return min(1.0, params / 32.0)


def select(
    candidates: Sequence[ModelStatus],
    *,
    task: str = "medium",
    prompt_chars: int = 0,
    concurrent_tasks: int = 1,
    preferred: Iterable[str] = (),
    resources: Any = None,
    context_windows: Optional[Mapping[str, int]] = None,
) -> Selection:
    """Choose the best installed local model for one request.

    ``resources`` is a :class:`openjarvis.nico.resources.ResourceSample` or
    ``ResourceState``; when it reports ``critical`` the selection refuses rather
    than loading a model into an exhausted machine.
    """
    level = getattr(resources, "level", None)
    if level == "critical":
        reasons = list(getattr(resources, "reasons", []) or [])
        raise ModelSelectionError(
            "Resources are critical"
            + (f" ({'; '.join(reasons)})" if reasons else "")
            + "; NICO will not load another model."
        )

    task_key = str(task or "medium").strip().lower()
    if task_key not in TASK_COMPLEXITY:
        raise ModelSelectionError("Task complexity must be 'low', 'medium' or 'high'.")
    needed_ctx = required_context(task_key, prompt_chars)
    windows = dict(context_windows or {})
    preferred_ids = {str(item).strip() for item in preferred if str(item).strip()}
    workload = max(1, int(concurrent_tasks or 1))
    complexity = TASK_COMPLEXITY[task_key]

    scored: List[tuple[float, str, List[str]]] = []
    rejected: List[Dict[str, Any]] = []

    for status in candidates:
        model_id = str(status.model_id)
        if not status.installed:
            rejected.append({"model": model_id, "reason": "not installed"})
            continue
        available = float(status.available_gb or 0.0)
        required = float(status.required_gb or status.size_gb or 0.0)
        if not status.fits:
            rejected.append(
                {
                    "model": model_id,
                    "reason": status.fit_reason or "does not fit memory",
                }
            )
            continue
        if available and required >= available * (1.0 - MIN_HEADROOM):
            rejected.append(
                {
                    "model": model_id,
                    "reason": (
                        f"needs {required:.1f} GB of {available:.1f} GB available"
                    ),
                }
            )
            continue
        if workload > 1 and available and required >= available * 0.5:
            rejected.append(
                {
                    "model": model_id,
                    "reason": (
                        f"too large for {workload} concurrent tasks "
                        f"({required:.1f} GB of {available:.1f} GB)"
                    ),
                }
            )
            continue

        known_context = _context_of(model_id, windows)
        effective_context = known_context if known_context else DEFAULT_CONTEXT
        if needed_ctx > effective_context:
            rejected.append(
                {
                    "model": model_id,
                    "reason": (
                        f"context {effective_context} < required {needed_ctx}"
                        + ("" if known_context else " (window assumed)")
                    ),
                }
            )
            continue

        reasons: List[str] = []
        score = _quality(status) * (0.6 + 0.4 * complexity)
        reasons.append(f"quality {_quality(status):.2f} for {task_key} complexity")
        params = float(status.parameter_count_b or 0.0)
        target = TARGET_PARAMS[task_key]
        if params > target:
            oversize = min(2.0, (params - target) / target)
            score -= 0.35 * oversize
            reasons.append(f"{params:.1f}B is above the {target:.0f}B target")
        if available:
            headroom = max(0.0, (available - required) / available)
            score += 0.25 * headroom
            reasons.append(f"{required:.1f} GB of {available:.1f} GB available")
        if known_context:
            score += 0.1 * min(1.0, known_context / 32768.0)
            reasons.append(f"context window {known_context}")
        else:
            reasons.append(
                "context window assumed 32768; pass context_windows to be exact"
            )
        if status.loaded or status.active:
            score += 0.5
            reasons.append("already loaded")
        if model_id in preferred_ids:
            score += 2.0
            reasons.append("user preference")
        if workload > 1:
            score -= 0.15 * (required / available) if available else 0.0
            reasons.append(f"{workload} concurrent tasks")
        scored.append((score, model_id, reasons))

    if not scored:
        detail = "; ".join(f"{item['model']}: {item['reason']}" for item in rejected)
        raise ModelSelectionError(
            "No installed local model satisfies this request"
            + (f" ({detail})" if detail else "")
            + "."
        )

    scored.sort(key=lambda item: (-item[0], item[1]))
    best_score, best_id, reasons = scored[0]
    return Selection(
        model_id=best_id,
        score=best_score,
        reasons=reasons,
        rejected=rejected,
        required_context=needed_ctx,
    )


def explain(selection: Selection) -> str:
    """One-line-per-fact explanation suitable for the CLI."""
    lines = [
        f"Selected {selection.model_id} (score {selection.score:.2f})",
        f"Context required: {selection.required_context} tokens",
    ]
    lines.extend(f"- {reason}" for reason in selection.reasons)
    for item in selection.rejected:
        lines.append(f"rejected {item['model']}: {item['reason']}")
    return "\n".join(lines)


__all__ = [
    "CHARS_PER_TOKEN",
    "DEFAULT_CONTEXT",
    "ModelSelectionError",
    "Selection",
    "TASK_COMPLEXITY",
    "TASK_CONTEXT",
    "TARGET_PARAMS",
    "explain",
    "required_context",
    "select",
]
