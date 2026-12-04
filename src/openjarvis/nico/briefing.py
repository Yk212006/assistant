"""NICO briefings — hourly, substantive and quiet-hours aware.

The audit asked for an operating window of 08:00–00:00 with hourly briefings of
two to three minutes, delivered over WhatsApp where supported and voice where
supported, with critical notifications allowed to break quiet hours.

This module builds that briefing from the same connector data the digest tool
uses. It never invents content: if no source is connected, the briefing says so
and reports which sources are missing instead of generating filler. Delivery is
explicit — building a briefing never sends anything.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("openjarvis.nico.briefing")

DEFAULT_START = "08:00"
DEFAULT_END = "00:00"
DEFAULT_SOURCES = (
    "gmail",
    "gcalendar",
    "google_tasks",
    "github_notifications",
    "weather",
)
HOURLY_CRON = "0 8-23 * * *"


class BriefingError(RuntimeError):
    """Raised when a briefing cannot be scheduled or built."""


def _parse_hhmm(value: Any, *, default: str) -> int:
    text = str(value or default).strip()
    try:
        hours, minutes = text.split(":", 1)
        parsed = int(hours) * 60 + int(minutes)
    except (ValueError, AttributeError) as exc:
        raise BriefingError(f"Invalid time {text!r}; use HH:MM.") from exc
    if not 0 <= parsed < 24 * 60:
        raise BriefingError(f"Invalid time {text!r}; use HH:MM.")
    return parsed


def operating_window(config: Any = None) -> Tuple[int, int]:
    """Return the configured window as minutes after midnight.

    ``end == start`` means a 24-hour window; ``00:00`` as the end means
    midnight, the natural end of the requested 08:00–00:00 day.
    """
    nico = getattr(config, "nico", None)
    start = _parse_hhmm(
        getattr(nico, "briefing_start", DEFAULT_START), default=DEFAULT_START
    )
    end = _parse_hhmm(getattr(nico, "briefing_end", DEFAULT_END), default=DEFAULT_END)
    if end == 0:
        end = 24 * 60
    return start, end


def in_operating_window(config: Any = None, now: Optional[datetime] = None) -> bool:
    moment = now or datetime.now().astimezone()
    minutes = moment.hour * 60 + moment.minute
    start, end = operating_window(config)
    if start == end:
        return True
    if start < end:
        return start <= minutes < end
    # Wrapped window such as 22:00–07:00.
    return minutes >= start or minutes < end


def briefing_enabled(config: Any = None) -> bool:
    nico = getattr(config, "nico", None)
    return bool(getattr(nico, "briefing_enabled", False))


def should_send(
    config: Any = None,
    *,
    now: Optional[datetime] = None,
    last_sent_at: Optional[datetime] = None,
    critical: bool = False,
) -> bool:
    """Decide whether this hour's briefing should be delivered."""
    if critical:
        return True
    if not briefing_enabled(config):
        return False
    moment = now or datetime.now().astimezone()
    if not in_operating_window(config, moment):
        return False
    if last_sent_at is None:
        return True
    if last_sent_at.tzinfo is None:
        last_sent_at = last_sent_at.replace(tzinfo=moment.tzinfo)
    return moment - last_sent_at >= timedelta(minutes=50)


def _sources(config: Any = None) -> List[str]:
    nico = getattr(config, "nico", None)
    raw = str(getattr(nico, "briefing_sources", "") or "").strip()
    if not raw:
        return list(DEFAULT_SOURCES)
    return [item.strip() for item in raw.split(",") if item.strip()]


def collect(
    config: Any = None,
    *,
    hours_back: float = 1.0,
    critical: bool = False,
) -> Dict[str, Any]:
    """Collect briefing material from the connected sources only."""
    from openjarvis.security.internal_dispatch import execute_tool
    from openjarvis.tools.digest_collect import DigestCollectTool

    sources = _sources(config)
    tool = DigestCollectTool()
    # Through the executor so capability checks and audit still apply.
    result = execute_tool(
        tool,
        {
            "sources": sources,
            "hours_back": max(0.5, float(hours_back if not critical else 12.0)),
            "unacted_only": True,
        },
        agent_id="nico-briefing",
    )
    metadata = dict(getattr(result, "metadata", {}) or {})
    text = str(getattr(result, "content", "") or "").strip()
    return {
        "sources": sources,
        "ok": bool(getattr(result, "success", False)),
        "content": text,
        "errors": list(metadata.get("errors", []) or []),
        "item_count": int(metadata.get("count", 0) or 0),
        "collected_at": datetime.now(timezone.utc).isoformat(),
    }


def render(
    collected: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
    critical: bool = False,
) -> str:
    """Turn collected material into a briefing that never pads empty hours."""
    moment = now or datetime.now().astimezone()
    header = moment.strftime("%A %d %B, %H:%M")
    prefix = "Critical alert" if critical else "Briefing"
    lines = [f"{prefix} — {header}"]
    content = str(collected.get("content", "") or "").strip()
    errors = list(collected.get("errors", []) or [])
    if content:
        lines.append(content)
    else:
        lines.append(
            "Nothing new needs your attention this hour. No connected source "
            "reported an unread message, upcoming event or due task."
        )
    if errors:
        lines.append("Unavailable sources:")
        lines.extend(f"- {error}" for error in errors)
    if not collected.get("ok", True) and not content:
        lines.append(
            "NICO could not read any source; this is a configuration problem, "
            "not an empty hour."
        )
    return "\n".join(lines)


def build(
    config: Any = None,
    *,
    now: Optional[datetime] = None,
    hours_back: float = 1.0,
    critical: bool = False,
) -> Dict[str, Any]:
    """Collect and render one briefing without sending it."""
    collected = collect(config, hours_back=hours_back, critical=critical)
    text = render(collected, now=now, critical=critical)
    return {
        "text": text,
        "sources": collected["sources"],
        "errors": collected["errors"],
        "item_count": collected["item_count"],
        "critical": bool(critical),
        "delivered": False,
    }


def deliver_whatsapp(
    briefing: Dict[str, Any],
    config: Any = None,
    *,
    account_id: str = "default",
) -> Dict[str, Any]:
    """Deliver a built briefing to the first allow-listed WhatsApp contact."""
    from openjarvis.nico.whatsapp import NicoWhatsApp, NicoWhatsAppError

    service = NicoWhatsApp()
    allowlist = service.allowlist
    if not allowlist:
        raise BriefingError(
            "No WhatsApp contact is allow-listed, so the briefing was not sent. "
            "Set nico.whatsapp_allowlist first."
        )
    try:
        result = service.send(account_id, allowlist[0], briefing["text"])
    except NicoWhatsAppError as exc:
        raise BriefingError(f"WhatsApp delivery failed: {exc}") from exc
    return {**briefing, "delivered": True, "delivery": result}


def schedule(
    config: Any = None,
    *,
    scheduler: Any = None,
    prompt: str = "",
) -> Any:
    """Register the hourly briefing task with NICO's scheduler."""
    from openjarvis.nico.scheduler import nico_scheduler

    engine = scheduler or nico_scheduler(config)
    text = prompt or (
        "Build and deliver the hourly NICO briefing from the connected "
        "sources. Report real items only; if nothing is new, say so briefly. "
        "Respect quiet hours and deliver critical alerts immediately."
    )
    return engine.create_task(
        text,
        "cron",
        HOURLY_CRON,
        tools="digest_collect",
    )


__all__ = [
    "BriefingError",
    "DEFAULT_SOURCES",
    "DEFAULT_END",
    "DEFAULT_START",
    "HOURLY_CRON",
    "briefing_enabled",
    "build",
    "collect",
    "deliver_whatsapp",
    "in_operating_window",
    "operating_window",
    "render",
    "schedule",
    "should_send",
]
