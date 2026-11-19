"""NICO GitHub operations — validated inspection and explicitly gated writes.

The :class:`openjarvis.connectors.github.GitHubConnector` owns the REST access
and reuses the token stored by the notifications connector. This module is the
policy and shaping layer the NICO tools and CLI share:

* repository names and issue/PR numbers are validated before they become REST
  path segments;
* reads are bounded (result count, query length, labels);
* writes are limited to a comment, a new issue, an issue state change, labels,
  closing a pull request and merging a pull request;
* no operation deletes a repository, branch, issue or pull request.

The permission gateway is still the authority for whether a tool body runs.
This layer validates the action that was already approved.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, List, Mapping, Optional

import httpx

from openjarvis.connectors._stubs import Document
from openjarvis.nico.google import document_to_dict

_MAX_REPO_CHARS = 201
_MAX_QUERY_CHARS = 500
_MAX_TITLE_CHARS = 256
_MAX_BODY_CHARS = 20000
_MAX_LABELS = 20
_MAX_LABEL_CHARS = 50
_MAX_NUMBER = 10_000_000
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_REPO_CHARS = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_LIST_STATES = frozenset({"open", "closed", "all"})
_SET_STATES = frozenset({"open", "closed"})
_MERGE_METHODS = frozenset({"merge", "squash", "rebase"})


class NicoGitHubError(RuntimeError):
    """Raised when a GitHub operation is invalid or cannot run."""


class GitHubNotConnectedError(NicoGitHubError):
    """Raised when the GitHub connector has no usable token."""


def _bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(parsed, maximum))


def _clean_number(number: Any, *, what: str) -> int:
    if isinstance(number, bool):
        raise NicoGitHubError(f"A {what} must be a positive integer.")
    try:
        parsed = int(number)
    except (TypeError, ValueError) as exc:
        raise NicoGitHubError(f"A {what} must be a positive integer.") from exc
    if parsed < 1 or parsed > _MAX_NUMBER:
        raise NicoGitHubError(f"The {what} must be between 1 and {_MAX_NUMBER}.")
    return parsed


def _clean_repo(value: Any) -> str:
    text = str(value or "").strip()
    if text.lower().startswith("github:"):
        text = text[len("github:") :]
    if not text:
        raise NicoGitHubError("A repository in owner/name form is required.")
    if len(text) > _MAX_REPO_CHARS:
        raise NicoGitHubError("The repository name is too long.")
    if not _REPO_CHARS.fullmatch(text):
        raise NicoGitHubError(
            "The repository must be in owner/name form using letters, digits, "
            "'.', '_' or '-'."
        )
    owner, name = text.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise NicoGitHubError("The repository name contains an invalid segment.")
    return text


def _clean_query(value: Any, *, what: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise NicoGitHubError(f"A {what} is required.")
    if len(text) > _MAX_QUERY_CHARS:
        raise NicoGitHubError(
            f"The {what} is too long ({len(text)} > {_MAX_QUERY_CHARS} characters)."
        )
    if _CONTROL_CHARS.search(text):
        raise NicoGitHubError(f"The {what} contains control characters.")
    return text


def _clean_title(value: Any) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        raise NicoGitHubError("An issue title is required.")
    if len(text) > _MAX_TITLE_CHARS:
        raise NicoGitHubError(
            "The issue title is too long "
            f"({len(text)} > {_MAX_TITLE_CHARS} characters)."
        )
    if _CONTROL_CHARS.search(text):
        raise NicoGitHubError("The issue title contains control characters.")
    return text


def _clean_body(value: Any, *, what: str = "body") -> str:
    text = str(value or "").strip()
    if not text:
        raise NicoGitHubError(f"A {what} is required.")
    if len(text) > _MAX_BODY_CHARS:
        raise NicoGitHubError(
            f"The {what} is too long ({len(text)} > {_MAX_BODY_CHARS} characters)."
        )
    if _CONTROL_CHARS.search(text):
        raise NicoGitHubError(f"The {what} contains control characters.")
    return text


def _clean_optional_body(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) > _MAX_BODY_CHARS:
        raise NicoGitHubError(
            f"The issue body is too long ({len(text)} > {_MAX_BODY_CHARS} characters)."
        )
    if _CONTROL_CHARS.search(text):
        raise NicoGitHubError("The issue body contains control characters.")
    return text


def _clean_labels(values: Any) -> List[str]:
    if isinstance(values, str):
        candidates: Iterable[Any] = values.split(",")
    elif isinstance(values, (list, tuple)):
        candidates = values
    else:
        candidates = [values]
    labels: List[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        label = str(candidate or "").strip()
        if not label:
            continue
        if len(label) > _MAX_LABEL_CHARS:
            raise NicoGitHubError(
                f"A label is too long ({len(label)} > {_MAX_LABEL_CHARS} characters)."
            )
        if _CONTROL_CHARS.search(label):
            raise NicoGitHubError("A label contains control characters.")
        if label not in seen:
            seen.add(label)
            labels.append(label)
    if not labels:
        raise NicoGitHubError("At least one label is required.")
    if len(labels) > _MAX_LABELS:
        raise NicoGitHubError(f"At most {_MAX_LABELS} labels may be added at once.")
    return labels


def _clean_list_state(value: Any) -> str:
    state = str(value or "open").strip().lower()
    if state not in _LIST_STATES:
        raise NicoGitHubError("State must be 'open', 'closed' or 'all'.")
    return state


def _clean_set_state(value: Any) -> str:
    state = str(value or "").strip().lower()
    if state not in _SET_STATES:
        raise NicoGitHubError("Issue state must be 'open' or 'closed'.")
    return state


def _clean_merge_method(value: Any) -> str:
    method = str(value or "merge").strip().lower()
    if method not in _MERGE_METHODS:
        raise NicoGitHubError("Merge method must be 'merge', 'squash' or 'rebase'.")
    return method


def _error_message(response: httpx.Response) -> str:
    """Return a bounded GitHub error message without echoing credentials."""
    try:
        payload = response.json()
    except ValueError:
        return "request failed"
    message = payload.get("message") if isinstance(payload, dict) else None
    text = str(message or "request failed").strip()
    if len(text) > 300:
        text = text[:300].rstrip() + "..."
    return text


class NicoGitHub:
    """Validated GitHub reads and the six supported write actions."""

    def __init__(self, connectors: Optional[Mapping[str, Any]] = None) -> None:
        self._connectors = dict(connectors or {})

    def _connector(self) -> Any:
        connector = self._connectors.get("github")
        if connector is None:
            from openjarvis.connectors.github import GitHubConnector

            connector = GitHubConnector()
        if not connector.is_connected():
            raise GitHubNotConnectedError(
                "github is not connected. Run `nico connect github` first."
            )
        return connector

    @staticmethod
    def _guard(call: Any) -> Any:
        try:
            return call()
        except NicoGitHubError:
            raise
        except httpx.HTTPStatusError as exc:
            raise NicoGitHubError(
                f"GitHub API error {exc.response.status_code}: "
                f"{_error_message(exc.response)}"
            ) from exc
        except httpx.HTTPError as exc:
            raise NicoGitHubError(
                f"GitHub request failed: {type(exc).__name__}"
            ) from exc
        except ValueError as exc:
            raise NicoGitHubError(str(exc)) from exc

    # -- repositories ------------------------------------------------------

    def repositories(self, *, max_results: int = 20) -> List[Document]:
        """List repositories visible to the authenticated user."""
        return self._guard(
            lambda: self._connector().list_repositories(
                max_results=_bounded_int(max_results, 20, 1, 100)
            )
        )

    def repository(self, repo: str) -> Document:
        """Read one repository's metadata."""
        cleaned = _clean_repo(repo)
        return self._guard(lambda: self._connector().get_repository(cleaned))

    # -- issues ------------------------------------------------------------

    def issues(
        self,
        repo: str,
        *,
        state: str = "open",
        labels: Any = "",
        max_results: int = 20,
    ) -> List[Document]:
        """List issues on one repository, excluding pull requests."""
        cleaned_repo = _clean_repo(repo)
        label_text = ",".join(_clean_labels(labels)) if labels else ""
        cleaned_state = _clean_list_state(state)
        return self._guard(
            lambda: self._connector().list_issues(
                cleaned_repo,
                state=cleaned_state,
                labels=label_text,
                max_results=_bounded_int(max_results, 20, 1, 100),
            )
        )

    def issue(self, repo: str, number: Any) -> Document:
        """Read one issue."""
        return self._guard(
            lambda: self._connector().get_issue(
                _clean_repo(repo),
                _clean_number(number, what="issue number"),
            )
        )

    def search_issues(self, query: str, *, max_results: int = 20) -> List[Document]:
        """Search issues and pull requests with the GitHub search syntax."""
        cleaned = _clean_query(query, what="GitHub search query")
        return self._guard(
            lambda: self._connector().search_issues(
                cleaned,
                max_results=_bounded_int(max_results, 20, 1, 100),
            )
        )

    def create_issue(self, repo: str, title: str, body: str = "") -> Document:
        """Create one issue."""
        return self._guard(
            lambda: self._connector().create_issue(
                _clean_repo(repo),
                _clean_title(title),
                _clean_optional_body(body),
            )
        )

    def set_issue_state(self, repo: str, number: Any, state: str) -> Document:
        """Close or reopen one issue."""
        return self._guard(
            lambda: self._connector().set_issue_state(
                _clean_repo(repo),
                _clean_number(number, what="issue number"),
                _clean_set_state(state),
            )
        )

    def add_labels(self, repo: str, number: Any, labels: Any) -> Document:
        """Add labels to one issue or pull request."""
        return self._guard(
            lambda: self._connector().add_labels(
                _clean_repo(repo),
                _clean_number(number, what="issue number"),
                _clean_labels(labels),
            )
        )

    def comment(self, repo: str, number: Any, body: str) -> Document:
        """Comment on one issue or pull request."""
        return self._guard(
            lambda: self._connector().comment(
                _clean_repo(repo),
                _clean_number(number, what="issue number"),
                _clean_body(body, what="comment body"),
            )
        )

    # -- pull requests -----------------------------------------------------

    def pull_requests(
        self,
        repo: str,
        *,
        state: str = "open",
        max_results: int = 20,
    ) -> List[Document]:
        """List pull requests on one repository."""
        cleaned_repo = _clean_repo(repo)
        cleaned_state = _clean_list_state(state)
        return self._guard(
            lambda: self._connector().list_pull_requests(
                cleaned_repo,
                state=cleaned_state,
                max_results=_bounded_int(max_results, 20, 1, 100),
            )
        )

    def pull_request(self, repo: str, number: Any) -> Document:
        """Read one pull request."""
        return self._guard(
            lambda: self._connector().get_pull_request(
                _clean_repo(repo),
                _clean_number(number, what="pull request number"),
            )
        )

    def pull_request_files(
        self,
        repo: str,
        number: Any,
        *,
        max_results: int = 50,
    ) -> List[Document]:
        """List the changed files of one pull request."""
        return self._guard(
            lambda: self._connector().list_pull_request_files(
                _clean_repo(repo),
                _clean_number(number, what="pull request number"),
                max_results=_bounded_int(max_results, 50, 1, 100),
            )
        )

    def close_pull_request(self, repo: str, number: Any) -> Document:
        """Close one pull request without merging it."""
        return self._guard(
            lambda: self._connector().close_pull_request(
                _clean_repo(repo),
                _clean_number(number, what="pull request number"),
            )
        )

    def merge_pull_request(
        self,
        repo: str,
        number: Any,
        *,
        method: str = "merge",
    ) -> Document:
        """Merge one pull request with an allowed merge method."""
        return self._guard(
            lambda: self._connector().merge_pull_request(
                _clean_repo(repo),
                _clean_number(number, what="pull request number"),
                method=_clean_merge_method(method),
            )
        )

    # -- commits -----------------------------------------------------------

    def commits(self, repo: str, *, max_results: int = 20) -> List[Document]:
        """List recent commits on the default branch."""
        return self._guard(
            lambda: self._connector().list_commits(
                _clean_repo(repo),
                max_results=_bounded_int(max_results, 20, 1, 100),
            )
        )


__all__ = [
    "GitHubNotConnectedError",
    "NicoGitHub",
    "NicoGitHubError",
    "document_to_dict",
]
