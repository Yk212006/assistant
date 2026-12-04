"""``nico google`` — gateway-gated Gmail, Calendar, Drive and Tasks operations."""

from __future__ import annotations

import json
from typing import Any, Dict

import click


def _google_config() -> Any:
    from openjarvis.core.config import load_config
    from openjarvis.nico.profile import NicoConfigurationError

    try:
        return load_config()
    except NicoConfigurationError as exc:
        raise click.ClickException(str(exc)) from exc


def _tool_for(tool_name: str) -> Any:
    from openjarvis.tools import google as google_tools

    mapping = {
        "google_gmail_search": google_tools.GoogleGmailSearchTool,
        "google_gmail_archive": google_tools.GoogleGmailArchiveTool,
        "google_gmail_trash": google_tools.GoogleGmailTrashTool,
        "google_calendar_upcoming": google_tools.GoogleCalendarUpcomingTool,
        "google_calendar_search": google_tools.GoogleCalendarSearchTool,
        "google_calendar_respond": google_tools.GoogleCalendarRespondTool,
        "google_drive_search": google_tools.GoogleDriveSearchTool,
        "google_drive_read": google_tools.GoogleDriveReadTool,
        "google_tasks_list": google_tools.GoogleTasksListTool,
    }
    tool_class = mapping.get(tool_name)
    if tool_class is None:  # pragma: no cover - internal programming error
        raise click.ClickException(f"Unknown Google tool: {tool_name}")
    return tool_class()


def _run(tool_name: str, params: Dict[str, Any], *, agent_id: str) -> Any:
    from openjarvis.core.types import ToolCall
    from openjarvis.tools._stubs import ToolExecutor

    _google_config()
    result = ToolExecutor([_tool_for(tool_name)], agent_id=agent_id).execute(
        ToolCall(
            id=f"nico-{tool_name}",
            name=tool_name,
            arguments=json.dumps(params, ensure_ascii=False),
        )
    )
    if not result.success:
        raise click.ClickException(result.content)
    return result


def _render(result: Any, *, as_json: bool) -> None:
    if as_json:
        click.echo(result.content)
        return
    try:
        payload = json.loads(result.content)
    except (TypeError, ValueError):
        click.echo(result.content)
        return

    items = payload.get("items")
    if isinstance(items, list):
        click.echo(
            f"{payload.get('count', len(items))} result(s) "
            f"from {payload.get('operation', 'google')}"
        )
        for index, item in enumerate(items, start=1):
            click.echo(f"\n[{index}] {item.get('title') or '(untitled)'}")
            if item.get("id"):
                click.echo(f"    id: {item['id']}")
            if item.get("author"):
                click.echo(f"    from/author: {item['author']}")
            if item.get("timestamp"):
                click.echo(f"    time: {item['timestamp']}")
            if item.get("url"):
                click.echo(f"    url: {item['url']}")
            metadata = item.get("metadata") or {}
            for key in ("task_list", "status", "due", "mime_type", "labels"):
                value = metadata.get(key)
                if value:
                    click.echo(f"    {key}: {value}")
            content = str(item.get("content") or "").strip()
            if content:
                click.echo("    content:")
                for line in content.splitlines():
                    click.echo(f"      {line}")
        return

    click.echo(
        f"{payload.get('operation', 'google')}: "
        f"{payload.get('status', 'ok')} — {payload.get('target', '')}"
    )
    if payload.get("detail"):
        click.echo(f"  {payload['detail']}")


@click.group("google")
def google() -> None:
    """Read and act on Gmail, Calendar, Drive and Tasks through the gateway."""


# -- Gmail -----------------------------------------------------------------


@google.group("gmail")
def gmail() -> None:
    """Search, archive or trash Gmail messages."""


@gmail.command("search")
@click.argument("query")
@click.option("--max-results", type=click.IntRange(1, 50), default=10)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def gmail_search(query: str, max_results: int, as_json: bool) -> None:
    """Search Gmail with the normal Gmail query syntax."""
    result = _run(
        "google_gmail_search",
        {"query": query, "max_results": max_results},
        agent_id="nico.google.gmail.search",
    )
    _render(result, as_json=as_json)


@gmail.command("archive")
@click.argument("message_id")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def gmail_archive(message_id: str, as_json: bool) -> None:
    """Archive one message (requires approval)."""
    result = _run(
        "google_gmail_archive",
        {"message_id": message_id},
        agent_id="nico.google.gmail.archive",
    )
    _render(result, as_json=as_json)


@gmail.command("trash")
@click.argument("message_id")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def gmail_trash(message_id: str, as_json: bool) -> None:
    """Move one message to Trash (requires approval)."""
    result = _run(
        "google_gmail_trash",
        {"message_id": message_id},
        agent_id="nico.google.gmail.trash",
    )
    _render(result, as_json=as_json)


# -- Calendar --------------------------------------------------------------


@google.group("calendar")
def calendar() -> None:
    """Read events or accept/decline an invitation."""


@calendar.command("upcoming")
@click.option("--days", type=click.IntRange(1, 30), default=1, show_default=True)
@click.option("--calendar-id", default="primary", show_default=True)
@click.option("--max-results", type=click.IntRange(1, 100), default=20)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def calendar_upcoming(
    days: int,
    calendar_id: str,
    max_results: int,
    as_json: bool,
) -> None:
    """List upcoming events from now through the next DAYS days."""
    result = _run(
        "google_calendar_upcoming",
        {
            "days": days,
            "calendar_id": calendar_id,
            "max_results": max_results,
        },
        agent_id="nico.google.calendar.upcoming",
    )
    _render(result, as_json=as_json)


@calendar.command("search")
@click.argument("query")
@click.option("--calendar-id", default="primary", show_default=True)
@click.option("--max-results", type=click.IntRange(1, 100), default=20)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def calendar_search(
    query: str,
    calendar_id: str,
    max_results: int,
    as_json: bool,
) -> None:
    """Search events by text."""
    result = _run(
        "google_calendar_search",
        {
            "query": query,
            "calendar_id": calendar_id,
            "max_results": max_results,
        },
        agent_id="nico.google.calendar.search",
    )
    _render(result, as_json=as_json)


@calendar.command("respond")
@click.argument("event_id")
@click.argument("response", type=click.Choice(["accept", "decline"]))
@click.option("--calendar-id", default="primary", show_default=True)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def calendar_respond(
    event_id: str,
    response: str,
    calendar_id: str,
    as_json: bool,
) -> None:
    """Accept or decline one calendar invitation (requires approval)."""
    result = _run(
        "google_calendar_respond",
        {
            "event_id": event_id,
            "response": response,
            "calendar_id": calendar_id,
        },
        agent_id="nico.google.calendar.respond",
    )
    _render(result, as_json=as_json)


# -- Drive -----------------------------------------------------------------


@google.group("drive")
def drive() -> None:
    """Search Google Drive or read a text-like file."""


@drive.command("search")
@click.argument("query")
@click.option("--max-results", type=click.IntRange(1, 50), default=10)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def drive_search(query: str, max_results: int, as_json: bool) -> None:
    """Search Drive by plain text or a Drive search expression."""
    result = _run(
        "google_drive_search",
        {"query": query, "max_results": max_results},
        agent_id="nico.google.drive.search",
    )
    _render(result, as_json=as_json)


@drive.command("read")
@click.argument("file_id")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def drive_read(file_id: str, as_json: bool) -> None:
    """Read one Google Doc, Sheet, Slide or small text-like file."""
    result = _run(
        "google_drive_read",
        {"file_id": file_id},
        agent_id="nico.google.drive.read",
    )
    _render(result, as_json=as_json)


# -- Tasks -----------------------------------------------------------------


@google.group("tasks")
def tasks() -> None:
    """Read Google Tasks."""


@tasks.command("list")
@click.option("--max-results", type=click.IntRange(1, 50), default=20)
@click.option("--include-completed", is_flag=True, default=False)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def tasks_list(max_results: int, include_completed: bool, as_json: bool) -> None:
    """List tasks across every Google Tasks list."""
    result = _run(
        "google_tasks_list",
        {
            "max_results": max_results,
            "include_completed": include_completed,
        },
        agent_id="nico.google.tasks.list",
    )
    _render(result, as_json=as_json)


__all__ = ["google"]
