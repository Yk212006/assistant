"""``nico web`` — gated search, fetching and citation-aware research."""

from __future__ import annotations

import json
from typing import Any

import click


def _web_config() -> Any:
    from openjarvis.core.config import load_config
    from openjarvis.nico.profile import NicoConfigurationError

    try:
        return load_config()
    except NicoConfigurationError as exc:
        raise click.ClickException(str(exc)) from exc


@click.group("web")
def web() -> None:
    """Search and read the web through the same gateway as agent tools."""


def _execute_search(query: str, max_results: int, *, agent_id: str) -> Any:
    """Run one gated ``web_search`` call and return its ToolResult."""
    from openjarvis.core.types import ToolCall
    from openjarvis.tools._stubs import ToolExecutor
    from openjarvis.tools.web_search import WebSearchTool

    _web_config()
    executor = ToolExecutor(
        [WebSearchTool(max_results=max_results)],
        agent_id=agent_id,
    )
    result = executor.execute(
        ToolCall(
            id="nico-web-command",
            name="web_search",
            arguments=json.dumps(
                {"query": query, "max_results": max_results},
                ensure_ascii=False,
            ),
        )
    )
    if not result.success:
        raise click.ClickException(result.content)
    return result


@web.command("search")
@click.argument("query")
@click.option("--max-results", type=click.IntRange(1, 10), default=5)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def web_search(query: str, max_results: int, as_json: bool) -> None:
    """Search the web and print numbered, source-labelled results."""
    result = _execute_search(query, max_results, agent_id="nico.web.search")
    if as_json:
        click.echo(
            json.dumps(
                {
                    "query": query,
                    "content": result.content,
                    "metadata": result.metadata,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return
    click.echo(result.content)


@web.command("fetch")
@click.argument("url")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def web_fetch(url: str, as_json: bool) -> None:
    """Fetch one URL through the SSRF-checked web tool."""
    result = _execute_search(url, 1, agent_id="nico.web.fetch")
    if as_json:
        click.echo(
            json.dumps(
                {
                    "url": url,
                    "content": result.content,
                    "metadata": result.metadata,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return
    click.echo(result.content)


@web.command("research")
@click.argument("query")
@click.option("--max-results", type=click.IntRange(1, 10), default=5)
@click.option(
    "--fetch",
    "fetch_sources",
    is_flag=True,
    help="Extract text from the top sources as well as their search summaries.",
)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def web_research(
    query: str,
    max_results: int,
    fetch_sources: bool,
    as_json: bool,
) -> None:
    """Produce a citation-aware report from live web search results."""
    from openjarvis.nico.research import NicoResearch, NicoResearchError

    _web_config()
    try:
        report = NicoResearch(
            max_results=max_results,
            max_sources=max_results,
        ).run(query, fetch_sources=fetch_sources)
    except NicoResearchError as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        click.echo(report.to_json())
        return
    click.echo(report.to_markdown())


__all__ = ["web"]
