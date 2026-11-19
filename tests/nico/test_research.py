"""Phase 7 citation-aware research tests."""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from openjarvis.core.types import ToolResult
from openjarvis.nico.research import (
    NicoResearch,
    NicoResearchError,
    parse_search_results,
    render_research_report,
)

SEARCH_TEXT = """### First result
Source: https://example.com/first
Summary: The first summary.

---

### Second result
Source: https://example.com/second
Summary: The second summary.

---

### Duplicate
Source: https://example.com/first
Summary: duplicate should be dropped.

---

### Unsafe
Source: javascript:alert(1)
Summary: unsafe should be dropped.
"""


def test_parse_results_numbers_and_deduplicates_sources():
    sources = parse_search_results(SEARCH_TEXT)
    assert [source.title for source in sources] == ["First result", "Second result"]
    assert sources[0].url == "https://example.com/first"


def test_report_has_stable_citation_numbers():
    report = render_research_report(
        "example query",
        parse_search_results(SEARCH_TEXT),
        engine="test",
    )
    text = report.to_markdown()
    assert "## [1] First result" in text
    assert "## [2] Second result" in text
    assert "1. [First result](https://example.com/first)" in text
    assert report.to_dict()["source_count"] == 2
    assert report.to_dict()["engine"] == "test"


def test_empty_report_does_not_invent_claims():
    report = render_research_report("nothing", [])
    text = report.to_markdown()
    assert "No sources were returned" in text
    assert "_None._" in text


def test_research_runs_through_the_gated_tool(monkeypatch):
    captured = {}

    def fake_execute(_self, **params):
        captured.update(params)
        return ToolResult(
            tool_name="web_search",
            content=SEARCH_TEXT,
            success=True,
            metadata={"engine": "fake"},
        )

    monkeypatch.setattr(
        "openjarvis.tools.web_search.WebSearchTool.execute",
        fake_execute,
    )
    report = NicoResearch(max_results=4, max_sources=2).run("query")
    assert captured["query"] == "query"
    assert report.engine == "fake"
    assert len(report.sources) == 2
    assert "## [1]" in report.to_markdown()


def test_research_can_fetch_source_excerpts(monkeypatch):
    def fake_execute(_self, **_params):
        return ToolResult(
            tool_name="web_search",
            content=SEARCH_TEXT,
            success=True,
            metadata={"engine": "fake"},
        )

    monkeypatch.setattr(
        "openjarvis.tools.web_search.WebSearchTool.execute",
        fake_execute,
    )
    monkeypatch.setattr(
        "openjarvis.tools.web_search.WebSearchTool._fetch_url",
        lambda _self, _url, max_chars=1800: "extracted page text",
    )
    report = NicoResearch(max_results=2, max_sources=2).run(
        "query", fetch_sources=True
    )
    assert [source.excerpt for source in report.sources] == [
        "extracted page text",
        "extracted page text",
    ]
    assert "Extracted text" in report.to_markdown()


def test_empty_research_query_is_refused():
    with pytest.raises(NicoResearchError, match="No research query"):
        NicoResearch().run("   ")


def test_cli_web_research_prints_markdown(monkeypatch):
    from openjarvis.cli import cli

    fake_report = render_research_report(
        "query",
        parse_search_results(SEARCH_TEXT),
        engine="fake",
    )

    class FakeResearch:
        def __init__(self, **_kwargs):
            pass

        def run(self, _query, *, fetch_sources=False):
            return fake_report

    monkeypatch.setattr("openjarvis.nico.research.NicoResearch", FakeResearch)
    result = CliRunner().invoke(cli, ["web", "research", "query"])

    assert result.exit_code == 0, result.output
    assert "## [1] First result" in result.output


def test_cli_web_research_json(monkeypatch):
    from openjarvis.cli import cli

    fake_report = render_research_report(
        "query",
        parse_search_results(SEARCH_TEXT),
        engine="fake",
    )

    class FakeResearch:
        def __init__(self, **_kwargs):
            pass

        def run(self, _query, *, fetch_sources=False):
            return fake_report

    monkeypatch.setattr("openjarvis.nico.research.NicoResearch", FakeResearch)
    result = CliRunner().invoke(cli, ["web", "research", "query", "--json"])

    assert result.exit_code == 0, result.output
    assert '"source_count": 2' in result.output
