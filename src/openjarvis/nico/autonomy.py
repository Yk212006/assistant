"""NICO autonomy policy for unattended scheduled work.

A scheduled task runs without a human in the loop, so the permission gateway
cannot answer an approval prompt. This module turns the gateway's
``auto_approve_max_risk`` setting into an autonomy tier and decides, before a
task is created or executed, whether every tool it names is inside that tier.
Anything above the tier is refused and reported; it is never silently run and
never silently dropped.

It also owns overnight notification filtering: during quiet hours NICO holds
notifications instead of interrupting the user, and releases them afterwards.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from openjarvis.security.permission_gateway import (
    ActionRequest,
    RiskLevel,
    classify_risk,
)

#: Human-readable name for each auto-approve ceiling.
TIER_LABELS = {
    RiskLevel.READ_ONLY: "observe",
    RiskLevel.LOW: "assist",
    RiskLevel.MEDIUM: "delegate",
    RiskLevel.HIGH: "trusted",
    RiskLevel.CRITICAL: "unrestricted",
}

MAX_TASK_TOOLS = 50
MAX_PROMPT_CHARS = 4000

_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


class NicoAutonomyError(RuntimeError):
    """Raised when scheduled work falls outside NICO's autonomy policy."""


# ---------------------------------------------------------------------------
# Autonomy tiers
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BlockedTool:
    """A tool a scheduled task asked for that the current tier cannot run."""

    name: str
    risk: RiskLevel


@dataclass(frozen=True, slots=True)
class TaskAutonomyDecision:
    """The autonomy verdict for one scheduled task."""

    allowed: bool
    tier: str
    max_risk: RiskLevel
    blocked: Tuple[BlockedTool, ...] = ()
    reason: str = ""


def autonomy_tier(gateway: Any) -> Tuple[str, RiskLevel]:
    """Return ``(label, ceiling)`` for the gateway's auto-approve tier."""
    raw = getattr(gateway, "auto_approve_max_risk", RiskLevel.LOW)
    ceiling = RiskLevel.parse(raw, default=RiskLevel.LOW)
    return TIER_LABELS.get(ceiling, "assist"), ceiling


def normalise_tools(value: Any) -> List[str]:
    """Return a de-duplicated, ordered list of tool names from *value*."""
    if value is None:
        return []
    if isinstance(value, str):
        raw: Iterable[Any] = value.split(",")
    elif isinstance(value, (list, tuple, set)):
        raw = value
    else:
        raw = [value]
    names: List[str] = []
    for item in raw:
        text = str(item).strip()
        if text and text not in names:
            names.append(text)
    return names


def task_tools(task: Any) -> List[str]:
    """Return the tool names a :class:`ScheduledTask` declares."""
    return normalise_tools(getattr(task, "tools", "") or "")


def evaluate_task(task: Any, gateway: Any) -> TaskAutonomyDecision:
    """Decide whether *task* may run under the gateway's autonomy tier."""
    tier, ceiling = autonomy_tier(gateway)
    blocked = []
    for name in task_tools(task):
        risk = classify_risk(ActionRequest(tool_name=name))
        if risk > ceiling:
            blocked.append(BlockedTool(name, risk))
    if not blocked:
        return TaskAutonomyDecision(True, tier, ceiling)
    detail = ", ".join(f"{item.name} ({item.risk.label})" for item in blocked)
    task_id = getattr(task, "id", "") or "new task"
    reason = (
        f"Scheduled task '{task_id}' requests {detail}, above the current "
        f"autonomy tier '{tier}' (auto-approve through {ceiling.label} risk). "
        "Remove those tools or deliberately raise nico.auto_approve_max_risk."
    )
    return TaskAutonomyDecision(False, tier, ceiling, tuple(blocked), reason)


def ensure_task_allowed(task: Any, gateway: Any) -> TaskAutonomyDecision:
    """Return the decision for *task*, raising when it is outside the tier."""
    decision = evaluate_task(task, gateway)
    if not decision.allowed:
        raise NicoAutonomyError(decision.reason)
    return decision


# ---------------------------------------------------------------------------
# Overnight notification filtering
# ---------------------------------------------------------------------------


def parse_hhmm(value: Any, *, field: str = "quiet hours") -> int:
    """Parse ``HH:MM`` into minutes since midnight, refusing bad values."""
    text = str(value or "").strip()
    match = _HHMM.match(text)
    if match is None:
        raise NicoAutonomyError(
            f"{field} must be a 24-hour time such as '22:00', got {text!r}."
        )
    return int(match.group(1)) * 60 + int(match.group(2))


def _zone(name: Any) -> Optional[ZoneInfo]:
    text = str(name or "").strip()
    if not text:
        return None
    try:
        return ZoneInfo(text)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise NicoAutonomyError(
            f"Unknown timezone {text!r}; use an IANA name such as "
            "'Europe/London', or leave nico.timezone empty for system time."
        ) from exc


@dataclass(frozen=True, slots=True)
class QuietHours:
    """An overnight (or daytime) window in which notifications are held."""

    enabled: bool
    start_minutes: int
    end_minutes: int
    timezone_name: str = ""

    @property
    def active(self) -> bool:
        return self.enabled and self.start_minutes != self.end_minutes

    def local(self, now: Optional[datetime] = None) -> datetime:
        current = now or datetime.now().astimezone()
        if current.tzinfo is None:
            current = current.astimezone()
        zone = _zone(self.timezone_name)
        return current.astimezone(zone) if zone is not None else current

    def is_quiet(self, now: Optional[datetime] = None) -> bool:
        if not self.active:
            return False
        local = self.local(now)
        minutes = local.hour * 60 + local.minute
        if self.start_minutes < self.end_minutes:
            return self.start_minutes <= minutes < self.end_minutes
        # A window such as 22:00-07:00 wraps past midnight.
        return minutes >= self.start_minutes or minutes < self.end_minutes

    def next_end(self, now: Optional[datetime] = None) -> datetime:
        """Return the moment this quiet window ends, at or after *now*."""
        local = self.local(now)
        candidate = local.replace(
            hour=self.end_minutes // 60,
            minute=self.end_minutes % 60,
            second=0,
            microsecond=0,
        )
        if candidate <= local:
            candidate = candidate + timedelta(days=1)
        return candidate

    def describe(self) -> str:
        if not self.active:
            reason = "disabled" if not self.enabled else "start equals end"
            return f"quiet hours {reason}"
        suffix = self.timezone_name or "system local time"
        return (
            f"quiet hours {self.start_minutes // 60:02d}:"
            f"{self.start_minutes % 60:02d}-{self.end_minutes // 60:02d}:"
            f"{self.end_minutes % 60:02d} ({suffix})"
        )


def quiet_hours(config: Any) -> QuietHours:
    """Read and validate the quiet-hours window from *config*."""
    nico = getattr(config, "nico", None)
    if nico is None:
        # Without a NICO profile there is no window to enforce; delivering is
        # the previous behaviour and holds nothing back silently.
        return QuietHours(False, 0, 0)
    timezone_name = str(getattr(nico, "timezone", "") or "")
    # Validate the timezone now, so a bad setting is refused when the profile
    # loads rather than the first time a notification is due.
    _zone(timezone_name)
    return QuietHours(
        enabled=bool(getattr(nico, "quiet_hours_enabled", True)),
        start_minutes=parse_hhmm(
            getattr(nico, "quiet_hours_start", "22:00"),
            field="nico.quiet_hours_start",
        ),
        end_minutes=parse_hhmm(
            getattr(nico, "quiet_hours_end", "07:00"),
            field="nico.quiet_hours_end",
        ),
        timezone_name=timezone_name,
    )


@dataclass(frozen=True, slots=True)
class NotificationDecision:
    """Whether a notification may be delivered now, and when otherwise."""

    deliver: bool
    reason: str
    deliver_after: Optional[datetime] = None
    quiet: bool = False


def notification_decision(
    config: Any,
    now: Optional[datetime] = None,
) -> NotificationDecision:
    """Decide whether to deliver a notification now or hold it overnight."""
    window = quiet_hours(config)
    if not window.is_quiet(now):
        return NotificationDecision(True, f"outside {window.describe()}")
    deliver_after = window.next_end(now)
    return NotificationDecision(
        False,
        f"held until {deliver_after.isoformat()} ({window.describe()})",
        deliver_after,
        True,
    )


def validate_autonomy_config(config: Any) -> None:
    """Fail fast on an unusable quiet-hours or timezone setting."""
    quiet_hours(config)


__all__ = [
    "BlockedTool",
    "MAX_PROMPT_CHARS",
    "MAX_TASK_TOOLS",
    "NicoAutonomyError",
    "NotificationDecision",
    "QuietHours",
    "TIER_LABELS",
    "TaskAutonomyDecision",
    "autonomy_tier",
    "ensure_task_allowed",
    "evaluate_task",
    "normalise_tools",
    "notification_decision",
    "parse_hhmm",
    "quiet_hours",
    "task_tools",
    "validate_autonomy_config",
]
