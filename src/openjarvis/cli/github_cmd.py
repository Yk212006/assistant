"""``nico github`` — gateway-gated repository, issue and pull-request actions."""

from __future__ import annotations

import json
from typing import Any, Dict

import click


def _github_config() -> Any:
    from openjarvis.core.config import load_config
    from openjarvis.nico.profile import NicoConfigurationError

    try:
        return load_config()
    except NicoConfigurationError as exc:
        raise click.ClickException(str(exc)) from exc


def _tool_for(tool_name: str) -> Any:
    from openjarvis.tools import github as github_tools

    mapping = {
        "github_list_repositories": github_tools.GitHubListRepositoriesTool,
        "github_repository": github_tools.GitHubRepositoryTool,
        "github_list_issues": github_tools.GitHubListIssuesTool,
        "github_get_issue": github_tools.GitHubGetIssueTool,
        "github_search_issues": github_tools.GitHubSearchIssuesTool,
        "github_list_pull_requests": github_tools.GitHubListPullRequestsTool,
        "github_get_pull_request": github_tools.GitHubGetPullRequestTool,
        "github_pull_request_files": github_tools.GitHubPullRequestFilesTool,
        "github_list_commits": github_tools.GitHubListCommitsTool,
        "github_comment": github_tools.GitHubCommentTool,
        "github_create_issue": github_tools.GitHubCreateIssueTool,
        "github_set_issue_state": github_tools.GitHubSetIssueStateTool,
        "github_add_labels": github_tools.GitHubAddLabelsTool,
        "github_close_pull_request": github_tools.GitHubClosePullRequestTool,
        "github_merge_pull_request": github_tools.GitHubMergePullRequestTool,
    }
    tool_class = mapping.get(tool_name)
    if tool_class is None:  # pragma: no cover - internal programming error
        raise click.ClickException(f"Unknown GitHub tool: {tool_name}")
    return tool_class()


def _run(tool_name: str, params: Dict[str, Any], *, agent_id: str) -> Any:
    from openjarvis.core.types import ToolCall
    from openjarvis.tools._stubs import ToolExecutor

    _github_config()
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
            f"from {payload.get('operation', 'github')}"
        )
        for index, item in enumerate(items, start=1):
            click.echo(f"\n[{index}] {item.get('title') or '(untitled)'}")
            if item.get("id"):
                click.echo(f"    id: {item['id']}")
            if item.get("author"):
                click.echo(f"    author: {item['author']}")
            if item.get("timestamp"):
                click.echo(f"    time: {item['timestamp']}")
            if item.get("url"):
                click.echo(f"    url: {item['url']}")
            metadata = item.get("metadata") or {}
            for key in (
                "repo",
                "number",
                "state",
                "labels",
                "draft",
                "merged",
                "sha",
                "status",
                "language",
                "additions",
                "deletions",
            ):
                value = metadata.get(key)
                if value not in (None, "", False, []):
                    click.echo(f"    {key}: {value}")
            content = str(item.get("content") or "").strip()
            if content:
                click.echo("    content:")
                for line in content.splitlines():
                    click.echo(f"      {line}")
        return

    click.echo(
        f"{payload.get('operation', 'github')}: "
        f"{payload.get('status', 'ok')} — {payload.get('target', '')}"
    )
    if payload.get("detail"):
        click.echo(f"  {payload['detail']}")


@click.group("github")
def github() -> None:
    """Inspect and act on GitHub repositories, issues and pull requests."""


# -- Repositories ----------------------------------------------------------


@github.group("repo")
def repo() -> None:
    """List or inspect repositories."""


@repo.command("list")
@click.option("--max-results", type=click.IntRange(1, 100), default=20)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def repo_list(max_results: int, as_json: bool) -> None:
    """List repositories visible to the authenticated user."""
    result = _run(
        "github_list_repositories",
        {"max_results": max_results},
        agent_id="nico.github.repo.list",
    )
    _render(result, as_json=as_json)


@repo.command("show")
@click.argument("repo_name")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def repo_show(repo_name: str, as_json: bool) -> None:
    """Show one repository's metadata."""
    result = _run(
        "github_repository",
        {"repo": repo_name},
        agent_id="nico.github.repo.show",
    )
    _render(result, as_json=as_json)


# -- Issues ----------------------------------------------------------------


@github.group("issue")
def issue() -> None:
    """List, read, search and change issues."""


@issue.command("list")
@click.argument("repo_name")
@click.option(
    "--state",
    type=click.Choice(["open", "closed", "all"]),
    default="open",
    show_default=True,
)
@click.option("--labels", default="", help="Comma-separated label names.")
@click.option("--max-results", type=click.IntRange(1, 100), default=20)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def issue_list(
    repo_name: str,
    state: str,
    labels: str,
    max_results: int,
    as_json: bool,
) -> None:
    """List issues (pull requests are excluded)."""
    result = _run(
        "github_list_issues",
        {
            "repo": repo_name,
            "state": state,
            "labels": labels,
            "max_results": max_results,
        },
        agent_id="nico.github.issue.list",
    )
    _render(result, as_json=as_json)


@issue.command("show")
@click.argument("repo_name")
@click.argument("number", type=int)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def issue_show(repo_name: str, number: int, as_json: bool) -> None:
    """Show one issue."""
    result = _run(
        "github_get_issue",
        {"repo": repo_name, "number": number},
        agent_id="nico.github.issue.show",
    )
    _render(result, as_json=as_json)


@issue.command("search")
@click.argument("query")
@click.option("--max-results", type=click.IntRange(1, 100), default=20)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def issue_search(query: str, max_results: int, as_json: bool) -> None:
    """Search issues and pull requests with GitHub search syntax."""
    result = _run(
        "github_search_issues",
        {"query": query, "max_results": max_results},
        agent_id="nico.github.issue.search",
    )
    _render(result, as_json=as_json)


@issue.command("create")
@click.argument("repo_name")
@click.option("--title", required=True)
@click.option("--body", default="")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def issue_create(
    repo_name: str,
    title: str,
    body: str,
    as_json: bool,
) -> None:
    """Create one issue (requires approval)."""
    result = _run(
        "github_create_issue",
        {"repo": repo_name, "title": title, "body": body},
        agent_id="nico.github.issue.create",
    )
    _render(result, as_json=as_json)


@issue.command("comment")
@click.argument("repo_name")
@click.argument("number", type=int)
@click.option("--body", required=True)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def issue_comment(
    repo_name: str,
    number: int,
    body: str,
    as_json: bool,
) -> None:
    """Comment on an issue or pull request (requires approval)."""
    result = _run(
        "github_comment",
        {"repo": repo_name, "number": number, "body": body},
        agent_id="nico.github.issue.comment",
    )
    _render(result, as_json=as_json)


@issue.command("close")
@click.argument("repo_name")
@click.argument("number", type=int)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def issue_close(repo_name: str, number: int, as_json: bool) -> None:
    """Close one issue (requires approval)."""
    result = _run(
        "github_set_issue_state",
        {"repo": repo_name, "number": number, "state": "closed"},
        agent_id="nico.github.issue.close",
    )
    _render(result, as_json=as_json)


@issue.command("reopen")
@click.argument("repo_name")
@click.argument("number", type=int)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def issue_reopen(repo_name: str, number: int, as_json: bool) -> None:
    """Reopen one issue (requires approval)."""
    result = _run(
        "github_set_issue_state",
        {"repo": repo_name, "number": number, "state": "open"},
        agent_id="nico.github.issue.reopen",
    )
    _render(result, as_json=as_json)


@issue.command("label")
@click.argument("repo_name")
@click.argument("number", type=int)
@click.argument("labels", nargs=-1, required=True)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def issue_label(
    repo_name: str,
    number: int,
    labels: tuple[str, ...],
    as_json: bool,
) -> None:
    """Add labels to an issue or pull request (requires approval)."""
    result = _run(
        "github_add_labels",
        {"repo": repo_name, "number": number, "labels": list(labels)},
        agent_id="nico.github.issue.label",
    )
    _render(result, as_json=as_json)


# -- Pull requests ---------------------------------------------------------


@github.group("pr")
def pr() -> None:
    """List, read, close or merge pull requests."""


@pr.command("list")
@click.argument("repo_name")
@click.option(
    "--state",
    type=click.Choice(["open", "closed", "all"]),
    default="open",
    show_default=True,
)
@click.option("--max-results", type=click.IntRange(1, 100), default=20)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def pr_list(
    repo_name: str,
    state: str,
    max_results: int,
    as_json: bool,
) -> None:
    """List pull requests."""
    result = _run(
        "github_list_pull_requests",
        {"repo": repo_name, "state": state, "max_results": max_results},
        agent_id="nico.github.pr.list",
    )
    _render(result, as_json=as_json)


@pr.command("show")
@click.argument("repo_name")
@click.argument("number", type=int)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def pr_show(repo_name: str, number: int, as_json: bool) -> None:
    """Show one pull request."""
    result = _run(
        "github_get_pull_request",
        {"repo": repo_name, "number": number},
        agent_id="nico.github.pr.show",
    )
    _render(result, as_json=as_json)


@pr.command("files")
@click.argument("repo_name")
@click.argument("number", type=int)
@click.option("--max-results", type=click.IntRange(1, 100), default=50)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def pr_files(
    repo_name: str,
    number: int,
    max_results: int,
    as_json: bool,
) -> None:
    """List the files changed by a pull request."""
    result = _run(
        "github_pull_request_files",
        {"repo": repo_name, "number": number, "max_results": max_results},
        agent_id="nico.github.pr.files",
    )
    _render(result, as_json=as_json)


@pr.command("comment")
@click.argument("repo_name")
@click.argument("number", type=int)
@click.option("--body", required=True)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def pr_comment(
    repo_name: str,
    number: int,
    body: str,
    as_json: bool,
) -> None:
    """Comment on a pull request (requires approval)."""
    result = _run(
        "github_comment",
        {"repo": repo_name, "number": number, "body": body},
        agent_id="nico.github.pr.comment",
    )
    _render(result, as_json=as_json)


@pr.command("close")
@click.argument("repo_name")
@click.argument("number", type=int)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def pr_close(repo_name: str, number: int, as_json: bool) -> None:
    """Close a pull request without merging (requires approval)."""
    result = _run(
        "github_close_pull_request",
        {"repo": repo_name, "number": number},
        agent_id="nico.github.pr.close",
    )
    _render(result, as_json=as_json)


@pr.command("merge")
@click.argument("repo_name")
@click.argument("number", type=int)
@click.option(
    "--method",
    type=click.Choice(["merge", "squash", "rebase"]),
    default="merge",
    show_default=True,
)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def pr_merge(
    repo_name: str,
    number: int,
    method: str,
    as_json: bool,
) -> None:
    """Merge a pull request (high risk; requires approval)."""
    result = _run(
        "github_merge_pull_request",
        {"repo": repo_name, "number": number, "method": method},
        agent_id="nico.github.pr.merge",
    )
    _render(result, as_json=as_json)


# -- Commits ---------------------------------------------------------------


@github.group("commit")
def commit() -> None:
    """Inspect recent commits."""


@commit.command("list")
@click.argument("repo_name")
@click.option("--max-results", type=click.IntRange(1, 100), default=20)
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def commit_list(repo_name: str, max_results: int, as_json: bool) -> None:
    """List recent commits on the default branch."""
    result = _run(
        "github_list_commits",
        {"repo": repo_name, "max_results": max_results},
        agent_id="nico.github.commit.list",
    )
    _render(result, as_json=as_json)


__all__ = ["github"]
