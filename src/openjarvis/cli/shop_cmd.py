"""``nico shop`` — read-only Amazon and Flipkart catalogue search."""

from __future__ import annotations

import json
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
    from openjarvis.tools import shopping as shopping_tools

    mapping = {
        "shopping_search": shopping_tools.ShoppingSearchTool,
        "shopping_product": shopping_tools.ShoppingProductTool,
    }
    tool_class = mapping.get(tool_name)
    if tool_class is None:  # pragma: no cover - internal programming error
        raise click.ClickException(f"Unknown shopping tool: {tool_name}")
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
        f"{payload.get('count', len(items))} product(s) "
        f"from {payload.get('operation', 'shopping')}"
    )
    for index, item in enumerate(items, start=1):
        metadata = item.get("metadata") or {}
        price = metadata.get("price")
        currency = metadata.get("currency") or ""
        click.echo(f"\n[{index}] {item.get('title') or '(untitled)'}")
        click.echo(f"    id: {metadata.get('item_id')}")
        click.echo(f"    provider: {metadata.get('provider')}")
        if price is not None:
            click.echo(f"    price: {price} {currency}".rstrip())
        if metadata.get("brand"):
            click.echo(f"    brand: {metadata['brand']}")
        click.echo(f"    in stock: {metadata.get('in_stock')}")
        if item.get("url"):
            click.echo(f"    url: {item['url']}")


@click.group("shop")
def shop() -> None:
    """Search Amazon and Flipkart (read-only; checkout stays manual)."""


@shop.command("search")
@click.argument("query")
@click.option(
    "--provider",
    type=click.Choice(["amazon", "flipkart"]),
    default=None,
    help="Catalogue to search; defaults to the first configured provider.",
)
@click.option("--max-results", type=click.IntRange(1, 50), default=10)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def search(
    query: str,
    provider: str | None,
    max_results: int,
    as_json: bool,
) -> None:
    """Search product listings."""
    result = _run(
        "shopping_search",
        {
            "query": query,
            "provider": provider or "",
            "max_results": max_results,
        },
        agent_id="nico.shop.search",
    )
    _render(result, as_json=as_json)


@shop.command("show")
@click.argument("item_id")
@click.option(
    "--provider",
    type=click.Choice(["amazon", "flipkart"]),
    default=None,
    help="Catalogue to query; defaults to the first configured provider.",
)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def show(item_id: str, provider: str | None, as_json: bool) -> None:
    """Show one product's details."""
    result = _run(
        "shopping_product",
        {"item_id": item_id, "provider": provider or ""},
        agent_id="nico.shop.show",
    )
    _render(result, as_json=as_json)


__all__ = ["shop"]
