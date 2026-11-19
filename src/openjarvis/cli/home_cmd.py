"""``nico home`` — Home Assistant status and gateway-gated device control."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import click


def _config() -> Any:
    from openjarvis.core.config import load_config
    from openjarvis.nico.profile import NicoConfigurationError

    try:
        return load_config()
    except NicoConfigurationError as exc:
        raise click.ClickException(str(exc)) from exc


def _tool_for(tool_name: str) -> Any:
    from openjarvis.tools import home_assistant as home_tools

    mapping = {
        "home_assistant_status": home_tools.HomeAssistantStatusTool,
        "home_assistant_control": home_tools.HomeAssistantControlTool,
        "home_assistant_lock": home_tools.HomeAssistantLockTool,
    }
    tool_class = mapping.get(tool_name)
    if tool_class is None:  # pragma: no cover - internal programming error
        raise click.ClickException(f"Unknown Home Assistant tool: {tool_name}")
    return tool_class()


def _run(tool_name: str, params: Dict[str, Any], *, agent_id: str) -> Any:
    from openjarvis.core.types import ToolCall
    from openjarvis.tools._stubs import ToolExecutor

    _config()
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
    items = payload.get("items") or []
    click.echo(
        f"{payload.get('count', len(items))} entity state(s) "
        f"from {payload.get('operation', 'home')}"
    )
    for index, item in enumerate(items, start=1):
        metadata = item.get("metadata") or {}
        click.echo(f"\n[{index}] {item.get('title') or metadata.get('entity_id')}")
        click.echo(f"    entity: {metadata.get('entity_id')}")
        click.echo(f"    state: {metadata.get('state')}")
        if item.get("timestamp"):
            click.echo(f"    changed: {item['timestamp']}")


@click.group("home")
def home() -> None:
    """Inspect and control Home Assistant devices."""


@home.command("setup")
@click.option(
    "--url",
    required=True,
    help="Home Assistant base URL, for example http://homeassistant.local:8123.",
)
@click.option(
    "--token",
    default="",
    help="Long-lived access token; prompted without echo when omitted.",
)
def setup(url: str, token: str) -> None:
    """Store and verify a Home Assistant URL and access token."""
    from openjarvis.connectors.home_assistant import HomeAssistantConnector

    secret = token or click.prompt("Access token", hide_input=True)
    connector = HomeAssistantConnector()
    try:
        connector.verify_credentials(url, secret)
    except Exception as exc:  # noqa: BLE001 - report the API failure plainly
        raise click.ClickException(
            f"Home Assistant rejected the URL or token: {exc}"
        ) from exc
    connector.set_credentials(url, secret)
    click.echo("Home Assistant connected.")


@home.command("status")
@click.option("--domain", default="", help="Filter by domain, for example light.")
@click.option("--query", default="", help="Match entity id, name or state.")
@click.option("--max-results", type=click.IntRange(1, 200), default=100)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def status(domain: str, query: str, max_results: int, as_json: bool) -> None:
    """List entity states (read-only)."""
    result = _run(
        "home_assistant_status",
        {"domain": domain, "query": query, "max_results": max_results},
        agent_id="nico.home.status",
    )
    _render(result, as_json=as_json)


@home.command("control")
@click.argument("entity_id")
@click.argument("service")
@click.option(
    "--data",
    default="{}",
    help="JSON service data, for example '{\"brightness\": 120}'.",
)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def control(entity_id: str, service: str, data: str, as_json: bool) -> None:
    """Call a routine service on one entity (requires approval)."""
    try:
        payload = json.loads(data or "{}")
    except ValueError as exc:
        raise click.ClickException(f"--data must be valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise click.ClickException("--data must be a JSON object")
    result = _run(
        "home_assistant_control",
        {"entity_id": entity_id, "service": service, "data": payload},
        agent_id="nico.home.control",
    )
    _render(result, as_json=as_json)


@home.command("lock")
@click.argument("entity_id")
@click.argument("service")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def lock(entity_id: str, service: str, as_json: bool) -> None:
    """Lock, unlock, arm or disarm (high risk; requires approval)."""
    result = _run(
        "home_assistant_lock",
        {"entity_id": entity_id, "service": service},
        agent_id="nico.home.lock",
    )
    _render(result, as_json=as_json)


@home.command("automations")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def automations(as_json: bool) -> None:
    """List automations (read-only)."""
    result = _run("home_assistant_automations", {}, agent_id="nico.home.automations")
    _render(result, as_json=as_json)


@home.command("automation-save")
@click.argument("automation_id")
@click.option(
    "--config",
    "config_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="JSON file holding the automation configuration.",
)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def automation_save(automation_id: str, config_path: str, as_json: bool) -> None:
    """Create or replace an automation from a JSON file (requires approval)."""
    try:
        payload = json.loads(Path(config_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise click.ClickException(
            f"Could not read the automation JSON: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise click.ClickException("The automation JSON must be an object")
    result = _run(
        "home_assistant_save_automation",
        {"automation_id": automation_id, "config": payload},
        agent_id="nico.home.automation_save",
    )
    _render(result, as_json=as_json)


@home.command("automation-delete")
@click.argument("automation_id")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def automation_delete(automation_id: str, as_json: bool) -> None:
    """Delete one automation (critical; requires approval)."""
    result = _run(
        "home_assistant_delete_automation",
        {"automation_id": automation_id},
        agent_id="nico.home.automation_delete",
    )
    _render(result, as_json=as_json)


__all__ = ["home"]
