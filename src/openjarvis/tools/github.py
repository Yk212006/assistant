"""Gateway-ready GitHub tools.

Each tool maps to a single validated operation in
:mod:`openjarvis.nico.github`. Reads return bounded JSON documents. Writes are
limited to a comment, a new issue, an issue state change, labels, closing a
pull request and merging a pull request; every write requires explicit
confirmation, and merging is high risk.
"""

from __future__ import annotations

import json
from typing import Any, List, Optional

from openjarvis.connectors._stubs import Document
from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.nico.github import (
    NicoGitHub,
    NicoGitHubError,
    document_to_dict,
)
from openjarvis.tools._stubs import BaseTool, ToolSpec


def _error(tool_name: str, exc: Exception) -> ToolResult:
    return ToolResult(tool_name=tool_name, content=str(exc), success=False)


def _documents_payload(operation: str, documents: List[Document]) -> str:
    return json.dumps(
        {
            "operation": operation,
            "count": len(documents),
            "items": [
                document_to_dict(document, content_limit=1500)
                for document in documents
            ],
        },
        ensure_ascii=False,
    )


def _document_payload(
    operation: str,
    document: Document,
    *,
    content_limit: int = 12000,
) -> str:
    return json.dumps(
        {
            "operation": operation,
            "count": 1,
            "items": [document_to_dict(document, content_limit=content_limit)],
        },
        ensure_ascii=False,
    )


class _GitHubTool(BaseTool):
    """Shared service construction and error boundary."""

    is_local = False
    operation = ""

    def __init__(self, service: Optional[NicoGitHub] = None) -> None:
        self._service = service

    def _github(self) -> NicoGitHub:
        return self._service if self._service is not None else NicoGitHub()

    def _documents(self, call: Any, *, operation: str) -> ToolResult:
        try:
            documents = call()
        except (NicoGitHubError, RuntimeError, ValueError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=_documents_payload(operation, documents),
            success=True,
            metadata={"operation": operation, "count": len(documents)},
        )

    def _document(
        self,
        call: Any,
        *,
        operation: str,
        content_limit: int = 12000,
    ) -> ToolResult:
        try:
            document = call()
        except (NicoGitHubError, RuntimeError, ValueError) as exc:
            return _error(self.tool_id, exc)
        return ToolResult(
            tool_name=self.tool_id,
            content=_document_payload(
                operation, document, content_limit=content_limit
            ),
            success=True,
            metadata={"operation": operation, "count": 1},
        )


def _repo_param() -> dict:
    return {
        "type": "string",
        "description": "Repository in owner/name form.",
    }


def _number_param(what: str) -> dict:
    return {
        "type": "integer",
        "description": f"{what} number.",
    }


@ToolRegistry.register("github_list_repositories")
class GitHubListRepositoriesTool(_GitHubTool):
    """List repositories visible to the authenticated user."""

    tool_id = "github_list_repositories"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "List GitHub repositories the user owns, collaborates on or can "
                "access through an organisation. Returns names, descriptions and "
                "repository metadata."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum repositories to return (1-100).",
                        "default": 20,
                    }
                },
                "required": [],
            },
            category="development",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._documents(
            lambda: self._github().repositories(
                max_results=params.get("max_results", 20)
            ),
            operation="repo.list",
        )


@ToolRegistry.register("github_repository")
class GitHubRepositoryTool(_GitHubTool):
    """Read one repository's metadata."""

    tool_id = "github_repository"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Read metadata for one GitHub repository: description, default "
                "branch, language, stars, forks and open issue count."
            ),
            parameters={
                "type": "object",
                "properties": {"repo": _repo_param()},
                "required": ["repo"],
            },
            category="development",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._document(
            lambda: self._github().repository(str(params.get("repo", ""))),
            operation="repo.get",
        )


@ToolRegistry.register("github_list_issues")
class GitHubListIssuesTool(_GitHubTool):
    """List issues on one repository."""

    tool_id = "github_list_issues"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "List GitHub issues on one repository. Pull requests are excluded. "
                "Optionally filter by state and by comma-separated labels."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "repo": _repo_param(),
                    "state": {
                        "type": "string",
                        "enum": ["open", "closed", "all"],
                        "description": "Issue state to include.",
                        "default": "open",
                    },
                    "labels": {
                        "type": "string",
                        "description": "Comma-separated label names to require.",
                        "default": "",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum issues to return (1-100).",
                        "default": 20,
                    },
                },
                "required": ["repo"],
            },
            category="development",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._documents(
            lambda: self._github().issues(
                str(params.get("repo", "")),
                state=str(params.get("state", "open") or "open"),
                labels=params.get("labels", ""),
                max_results=params.get("max_results", 20),
            ),
            operation="issue.list",
        )


@ToolRegistry.register("github_get_issue")
class GitHubGetIssueTool(_GitHubTool):
    """Read one issue."""

    tool_id = "github_get_issue"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Read one GitHub issue: title, bounded body, state, labels and "
                "comment count."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "repo": _repo_param(),
                    "number": _number_param("Issue"),
                },
                "required": ["repo", "number"],
            },
            category="development",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._document(
            lambda: self._github().issue(
                str(params.get("repo", "")), params.get("number")
            ),
            operation="issue.get",
        )


@ToolRegistry.register("github_search_issues")
class GitHubSearchIssuesTool(_GitHubTool):
    """Search issues and pull requests."""

    tool_id = "github_search_issues"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Search GitHub issues and pull requests with GitHub search syntax, "
                "for example 'repo:owner/name is:open label:bug'."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "GitHub issue search query.",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum results to return (1-100).",
                        "default": 20,
                    },
                },
                "required": ["query"],
            },
            category="development",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._documents(
            lambda: self._github().search_issues(
                str(params.get("query", "")),
                max_results=params.get("max_results", 20),
            ),
            operation="issue.search",
        )


@ToolRegistry.register("github_list_pull_requests")
class GitHubListPullRequestsTool(_GitHubTool):
    """List pull requests on one repository."""

    tool_id = "github_list_pull_requests"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "List GitHub pull requests on one repository with state, draft, "
                "merge status and branch information."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "repo": _repo_param(),
                    "state": {
                        "type": "string",
                        "enum": ["open", "closed", "all"],
                        "description": "Pull request state to include.",
                        "default": "open",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum pull requests to return (1-100).",
                        "default": 20,
                    },
                },
                "required": ["repo"],
            },
            category="development",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._documents(
            lambda: self._github().pull_requests(
                str(params.get("repo", "")),
                state=str(params.get("state", "open") or "open"),
                max_results=params.get("max_results", 20),
            ),
            operation="pr.list",
        )


@ToolRegistry.register("github_get_pull_request")
class GitHubGetPullRequestTool(_GitHubTool):
    """Read one pull request."""

    tool_id = "github_get_pull_request"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Read one GitHub pull request: title, bounded body, state, draft "
                "and merged flags, branches and change counts."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "repo": _repo_param(),
                    "number": _number_param("Pull request"),
                },
                "required": ["repo", "number"],
            },
            category="development",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._document(
            lambda: self._github().pull_request(
                str(params.get("repo", "")), params.get("number")
            ),
            operation="pr.get",
        )


@ToolRegistry.register("github_pull_request_files")
class GitHubPullRequestFilesTool(_GitHubTool):
    """List the changed files of one pull request."""

    tool_id = "github_pull_request_files"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "List the files changed by one GitHub pull request with status, "
                "line counts and bounded patches."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "repo": _repo_param(),
                    "number": _number_param("Pull request"),
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum files to return (1-100).",
                        "default": 50,
                    },
                },
                "required": ["repo", "number"],
            },
            category="development",
            timeout_seconds=60.0,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._documents(
            lambda: self._github().pull_request_files(
                str(params.get("repo", "")),
                params.get("number"),
                max_results=params.get("max_results", 50),
            ),
            operation="pr.files",
        )


@ToolRegistry.register("github_list_commits")
class GitHubListCommitsTool(_GitHubTool):
    """List recent commits."""

    tool_id = "github_list_commits"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "List recent commits on a repository's default branch with SHA, "
                "message, author and date."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "repo": _repo_param(),
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum commits to return (1-100).",
                        "default": 20,
                    },
                },
                "required": ["repo"],
            },
            category="development",
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._documents(
            lambda: self._github().commits(
                str(params.get("repo", "")),
                max_results=params.get("max_results", 20),
            ),
            operation="commit.list",
        )


@ToolRegistry.register("github_comment")
class GitHubCommentTool(_GitHubTool):
    """Comment on one issue or pull request after approval."""

    tool_id = "github_comment"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Post a comment on one GitHub issue or pull request. The comment is "
                "public to everyone who can read the repository."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "repo": _repo_param(),
                    "number": _number_param("Issue or pull request"),
                    "body": {
                        "type": "string",
                        "description": "Comment body (GitHub Markdown).",
                    },
                },
                "required": ["repo", "number", "body"],
            },
            category="development",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._document(
            lambda: self._github().comment(
                str(params.get("repo", "")),
                params.get("number"),
                str(params.get("body", "")),
            ),
            operation="issue.comment",
            content_limit=4000,
        )


@ToolRegistry.register("github_create_issue")
class GitHubCreateIssueTool(_GitHubTool):
    """Create one issue after approval."""

    tool_id = "github_create_issue"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Create one GitHub issue on a repository. This creates a public "
                "issue visible to everyone who can read the repository."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "repo": _repo_param(),
                    "title": {
                        "type": "string",
                        "description": "Issue title (single line, up to 256 chars).",
                    },
                    "body": {
                        "type": "string",
                        "description": "Optional issue body (GitHub Markdown).",
                        "default": "",
                    },
                },
                "required": ["repo", "title"],
            },
            category="development",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._document(
            lambda: self._github().create_issue(
                str(params.get("repo", "")),
                str(params.get("title", "")),
                str(params.get("body", "")),
            ),
            operation="issue.create",
            content_limit=4000,
        )


@ToolRegistry.register("github_set_issue_state")
class GitHubSetIssueStateTool(_GitHubTool):
    """Close or reopen one issue after approval."""

    tool_id = "github_set_issue_state"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Close or reopen one GitHub issue. Closing an issue changes its "
                "state for everyone who can see the repository."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "repo": _repo_param(),
                    "number": _number_param("Issue"),
                    "state": {
                        "type": "string",
                        "enum": ["open", "closed"],
                        "description": "New issue state.",
                    },
                },
                "required": ["repo", "number", "state"],
            },
            category="development",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._document(
            lambda: self._github().set_issue_state(
                str(params.get("repo", "")),
                params.get("number"),
                str(params.get("state", "")),
            ),
            operation="issue.state",
            content_limit=4000,
        )


@ToolRegistry.register("github_add_labels")
class GitHubAddLabelsTool(_GitHubTool):
    """Add labels to one issue or pull request after approval."""

    tool_id = "github_add_labels"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Add labels to one GitHub issue or pull request. Existing labels "
                "are kept; labels must already exist on the repository."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "repo": _repo_param(),
                    "number": _number_param("Issue or pull request"),
                    "labels": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Label names to add (1-20).",
                    },
                },
                "required": ["repo", "number", "labels"],
            },
            category="development",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._document(
            lambda: self._github().add_labels(
                str(params.get("repo", "")),
                params.get("number"),
                params.get("labels", []),
            ),
            operation="issue.labels",
            content_limit=4000,
        )


@ToolRegistry.register("github_close_pull_request")
class GitHubClosePullRequestTool(_GitHubTool):
    """Close one pull request without merging it, after approval."""

    tool_id = "github_close_pull_request"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Close one GitHub pull request without merging it. The branch is "
                "not deleted and the pull request can be reopened."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "repo": _repo_param(),
                    "number": _number_param("Pull request"),
                },
                "required": ["repo", "number"],
            },
            category="development",
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._document(
            lambda: self._github().close_pull_request(
                str(params.get("repo", "")), params.get("number")
            ),
            operation="pr.close",
            content_limit=4000,
        )


@ToolRegistry.register("github_merge_pull_request")
class GitHubMergePullRequestTool(_GitHubTool):
    """Merge one pull request after explicit approval."""

    tool_id = "github_merge_pull_request"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.tool_id,
            description=(
                "Merge one GitHub pull request into its base branch. This is a "
                "high-risk, hard-to-reverse action; the repository may require "
                "checks or reviews to pass first."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "repo": _repo_param(),
                    "number": _number_param("Pull request"),
                    "method": {
                        "type": "string",
                        "enum": ["merge", "squash", "rebase"],
                        "description": "Merge method.",
                        "default": "merge",
                    },
                },
                "required": ["repo", "number"],
            },
            category="development",
            timeout_seconds=60.0,
            requires_confirmation=True,
            required_capabilities=["network:fetch"],
        )

    def execute(self, **params: Any) -> ToolResult:
        return self._document(
            lambda: self._github().merge_pull_request(
                str(params.get("repo", "")),
                params.get("number"),
                method=str(params.get("method", "merge") or "merge"),
            ),
            operation="pr.merge",
            content_limit=4000,
        )


# Explicit list makes import-time registration obvious to tests and reviewers.
GITHUB_TOOL_CLASSES = (
    GitHubListRepositoriesTool,
    GitHubRepositoryTool,
    GitHubListIssuesTool,
    GitHubGetIssueTool,
    GitHubSearchIssuesTool,
    GitHubListPullRequestsTool,
    GitHubGetPullRequestTool,
    GitHubPullRequestFilesTool,
    GitHubListCommitsTool,
    GitHubCommentTool,
    GitHubCreateIssueTool,
    GitHubSetIssueStateTool,
    GitHubAddLabelsTool,
    GitHubClosePullRequestTool,
    GitHubMergePullRequestTool,
)


def github_tools(service: Optional[NicoGitHub] = None) -> List[BaseTool]:
    """Return one instance of every GitHub tool."""
    return [tool_class(service=service) for tool_class in GITHUB_TOOL_CLASSES]


__all__ = [
    "GITHUB_TOOL_CLASSES",
    "GitHubAddLabelsTool",
    "GitHubClosePullRequestTool",
    "GitHubCommentTool",
    "GitHubCreateIssueTool",
    "GitHubGetIssueTool",
    "GitHubGetPullRequestTool",
    "GitHubListCommitsTool",
    "GitHubListIssuesTool",
    "GitHubListPullRequestsTool",
    "GitHubListRepositoriesTool",
    "GitHubMergePullRequestTool",
    "GitHubPullRequestFilesTool",
    "GitHubRepositoryTool",
    "GitHubSearchIssuesTool",
    "GitHubSetIssueStateTool",
    "github_tools",
]
