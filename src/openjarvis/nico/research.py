"""Citation-aware web research for NICO.

This is a thin workflow over the existing ``web_search`` tool, not a second
search engine. Search results are parsed into stable numbered sources, and the
final report cites those numbers explicitly. Optional source fetching reuses
the same SSRF-checked fetch path as ``web_search``.

The workflow deliberately does not ask a model to invent a bibliography. A
source number always corresponds to a URL returned by search; if no results
were found the report says so instead of producing unsupported claims.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List

from openjarvis.core.types import ToolCall
from openjarvis.tools._stubs import ToolExecutor
from openjarvis.tools.web_search import WebSearchTool


class NicoResearchError(RuntimeError):
    """Raised when a research run cannot obtain search results."""


@dataclass(slots=True)
class ResearchSource:
    """One numbered source in a research report."""

    title: str
    url: str
    summary: str = ""
    excerpt: str = ""

    def to_dict(self, ref: int) -> Dict[str, Any]:
        return {
            "ref": ref,
            "title": self.title,
            "url": self.url,
            "summary": self.summary,
            "excerpt": self.excerpt,
        }


@dataclass
class ResearchReport:
    """A citation-aware report over the sources returned by search."""

    query: str
    sources: List[ResearchSource] = field(default_factory=list)
    raw_results: str = ""
    engine: str = ""
    injection_flagged: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "query": self.query,
            "engine": self.engine,
            "source_count": len(self.sources),
            "sources": [
                source.to_dict(index)
                for index, source in enumerate(self.sources, start=1)
            ],
            "injection_flagged": self.injection_flagged,
            "report": self.to_markdown(),
        }

    def to_markdown(self) -> str:
        """Render the report with citations that match the source list."""
        lines = [f"# Research: {self.query}", ""]
        if not self.sources:
            lines.extend(
                [
                    "No sources were returned by the search engine. No claims "
                    "are made in this report.",
                    "",
                ]
            )
        else:
            lines.extend(
                [
                    "Sources are numbered in the order they appear. Every "
                    "number below refers to the matching entry in the source "
                    "list at the end.",
                    "",
                ]
            )
            for index, source in enumerate(self.sources, start=1):
                lines.extend(
                    [
                        f"## [{index}] {source.title}",
                        "",
                        source.url,
                        "",
                    ]
                )
                if source.summary:
                    lines.extend([source.summary.strip(), ""])
                if source.excerpt:
                    lines.extend(
                        [
                            "**Extracted text**",
                            "",
                            source.excerpt.strip(),
                            "",
                        ]
                    )

        lines.extend(["## Sources", ""])
        if not self.sources:
            lines.append("_None._")
        else:
            for index, source in enumerate(self.sources, start=1):
                lines.append(f"{index}. [{source.title}]({source.url})")
        lines.append("")
        return "\n".join(lines)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, ensure_ascii=False)


_RESULT_BLOCK_RE = re.compile(r"\n\s*---\s*\n")
_TITLE_RE = re.compile(r"^###\s+(.+?)\s*$", re.MULTILINE)
_SOURCE_RE = re.compile(r"^Source:\s*(\S+)\s*$", re.MULTILINE)
_SUMMARY_RE = re.compile(r"^Summary:\s*(.*)$", re.MULTILINE | re.DOTALL)


def parse_search_results(text: str, *, max_sources: int = 8) -> List[ResearchSource]:
    """Parse the shared ``### title / Source: url / Summary:`` format.

    Results from every search engine use this format. Duplicate URLs are
    dropped, non-HTTP(S) sources are skipped, and the output is bounded so a
    large result set cannot flood the report.
    """
    sources: List[ResearchSource] = []
    seen: set[str] = set()
    for block in _RESULT_BLOCK_RE.split(str(text or "")):
        title_match = _TITLE_RE.search(block)
        source_match = _SOURCE_RE.search(block)
        if not title_match or not source_match:
            continue
        url = source_match.group(1).strip()
        if not url.startswith(("http://", "https://")):
            continue
        if url in seen:
            continue
        seen.add(url)
        summary_match = _SUMMARY_RE.search(block)
        summary = summary_match.group(1).strip() if summary_match else ""
        # Trim the source marker that can follow a multi-line summary.
        summary = summary.split("\n\n---", 1)[0].strip()
        sources.append(
            ResearchSource(
                title=title_match.group(1).strip(),
                url=url,
                summary=summary,
            )
        )
        if len(sources) >= max_sources:
            break
    return sources


def render_research_report(
    query: str,
    sources: List[ResearchSource],
    *,
    engine: str = "",
    injection_flagged: str = "",
) -> ResearchReport:
    """Build a report object without making any network call."""
    return ResearchReport(
        query=query,
        sources=list(sources),
        engine=engine,
        injection_flagged=injection_flagged,
    )


class NicoResearch:
    """Run search and optional extraction under the tool gateway."""

    def __init__(
        self,
        *,
        max_results: int = 5,
        max_sources: int = 5,
        max_excerpt_chars: int = 1800,
        agent_id: str = "nico.research",
    ) -> None:
        self._max_results = max(1, min(int(max_results), 10))
        self._max_sources = max(1, min(int(max_sources), 8))
        self._max_excerpt_chars = max(200, int(max_excerpt_chars))
        self._agent_id = agent_id

    def run(
        self,
        query: str,
        *,
        fetch_sources: bool = False,
    ) -> ResearchReport:
        """Search the web and optionally extract text from the top sources.

        The search call is dispatched through ``ToolExecutor`` so the
        permission gateway, capability checks and prompt-injection fencing all
        apply exactly as they do to an agent tool call. Fetching a source is
        the same low-risk network operation the search tool already performs;
        it still uses the SSRF-checked fetch helper.
        """
        cleaned = str(query or "").strip()
        if not cleaned:
            raise NicoResearchError("No research query provided.")

        search = WebSearchTool(max_results=self._max_results)
        executor = ToolExecutor([search], agent_id=self._agent_id)
        result = executor.execute(
            ToolCall(
                id="nico-web-research",
                name="web_search",
                arguments=json.dumps(
                    {"query": cleaned, "max_results": self._max_results}
                ),
            )
        )
        if not result.success:
            raise NicoResearchError(result.content)

        sources = parse_search_results(
            result.content,
            max_sources=self._max_sources,
        )
        if fetch_sources:
            for source in sources:
                try:
                    source.excerpt = search._fetch_url(
                        source.url,
                        max_chars=self._max_excerpt_chars,
                    )
                except Exception:
                    # A single inaccessible source must not discard the rest of
                    # the report; leave its URL and summary available.
                    source.excerpt = ""

        return ResearchReport(
            query=cleaned,
            sources=sources,
            raw_results=result.content,
            engine=str(result.metadata.get("engine", "")),
            injection_flagged=str(result.metadata.get("injection_flagged", "")),
        )


__all__ = [
    "NicoResearch",
    "NicoResearchError",
    "ResearchReport",
    "ResearchSource",
    "parse_search_results",
    "render_research_report",
]
