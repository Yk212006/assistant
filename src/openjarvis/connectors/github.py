"""GitHub connector — bounded repository, issue and pull-request access.

The existing :mod:`openjarvis.connectors.github_notifications` connector keeps
owning notification sync and the shared ``connectors/github.json`` token file.
This connector reuses that token storage and adds the bounded inspection and
explicitly-scoped write operations NICO's GitHub tools expose.

Every network call is a module-level function so tests can patch them. No
operation deletes a repository, branch, issue or pull request.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, List, Optional

import httpx

from openjarvis.connectors._stubs import Document
from openjarvis.connectors.github_notifications import GitHubNotificationsConnector
from openjarvis.core.registry import ConnectorRegistry
from openjarvis.tools._stubs import ToolSpec

_API_BASE = "https://api.github.com"
_API_VERSION = "2022-11-28"
_USER_AGENT = "NICO-OpenJarvis"
_BODY_LIMIT = 4000
_PATCH_LIMIT = 4000
_LABEL_LIMIT = 20
_REPO_SEGMENT = re.compile(r"^[A-Za-z0-9_.-]+$")


def _headers(token: str) -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": _API_VERSION,
        "User-Agent": _USER_AGENT,
    }


def _github_request(
    token: str,
    method: str,
    path: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    body: Optional[Dict[str, Any]] = None,
) -> Any:
    """Perform one GitHub REST request and return its JSON body."""
    resp = httpx.request(
        method,
        f"{_API_BASE}{path}",
        headers=_headers(token),
        params=params or {},
        json=body,
        timeout=30.0,
    )
    resp.raise_for_status()
    if resp.status_code == 204 or not resp.content:
        return None
    return resp.json()


def _github_api_get(
    token: str,
    path: str,
    params: Optional[Dict[str, Any]] = None,
) -> Any:
    """Read one GitHub REST resource (module-level for easy mocking)."""
    return _github_request(token, "GET", path, params=params)


def _github_api_send(
    token: str,
    method: str,
    path: str,
    body: Optional[Dict[str, Any]] = None,
) -> Any:
    """Create or change one GitHub resource (module-level for easy mocking)."""
    return _github_request(token, method, path, body=body)


def _validated_repo(repo: str) -> str:
    """Refuse anything that could escape or alter the REST path."""
    text = str(repo or "").strip()
    parts = text.split("/")
    if len(parts) != 2:
        raise ValueError("Repository must be in owner/name form")
    for part in parts:
        if part in {"", ".", ".."} or not _REPO_SEGMENT.fullmatch(part):
            raise ValueError("Repository must be in owner/name form")
    return text


def _validated_number(number: Any) -> int:
    if isinstance(number, bool):
        raise ValueError("Issue and pull request numbers must be positive integers")
    try:
        parsed = int(number)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "Issue and pull request numbers must be positive integers"
        ) from exc
    if parsed < 1:
        raise ValueError("Issue and pull request numbers must be positive integers")
    return parsed


def _payload_list(payload: Any) -> List[Dict[str, Any]]:
    if not isinstance(payload, list):
        raise ValueError("Unexpected GitHub response: expected a list")
    return [item for item in payload if isinstance(item, dict)]


def _bounded_text(value: Any, limit: int = _BODY_LIMIT) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n[truncated]"


def _parse_time(value: Any) -> datetime:
    if value:
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            pass
    return datetime.now()


def _login(value: Any) -> str:
    return str((value or {}).get("login") or "") if isinstance(value, dict) else ""


def _labels(item: Dict[str, Any]) -> List[str]:
    names: List[str] = []
    for label in item.get("labels") or []:
        name = label.get("name") if isinstance(label, dict) else label
        if name:
            names.append(str(name))
    return names[:_LABEL_LIMIT]


def _repo_from_search_item(item: Dict[str, Any]) -> str:
    url = str(item.get("repository_url") or "")
    return url.rsplit("/repos/", 1)[-1] if "/repos/" in url else ""


def _repo_document(item: Dict[str, Any]) -> Document:
    full_name = str(item.get("full_name") or "")
    description = _bounded_text(item.get("description"), 1000)
    topics = [str(topic) for topic in (item.get("topics") or [])][:10]
    stats = (
        f"default branch: {item.get('default_branch') or 'unknown'}; "
        f"stars: {item.get('stargazers_count', 0)}; "
        f"forks: {item.get('forks_count', 0)}; "
        f"open issues: {item.get('open_issues_count', 0)}"
    )
    content = "\n".join(part for part in (description, stats) if part)
    return Document(
        doc_id=f"github:{full_name}",
        source="github",
        doc_type="repository",
        content=content,
        title=full_name,
        author=_login(item.get("owner")),
        timestamp=_parse_time(item.get("pushed_at") or item.get("updated_at")),
        url=item.get("html_url"),
        metadata={
            "private": bool(item.get("private", False)),
            "language": item.get("language") or "",
            "default_branch": item.get("default_branch") or "",
            "stars": item.get("stargazers_count", 0),
            "forks": item.get("forks_count", 0),
            "open_issues": item.get("open_issues_count", 0),
            "topics": topics,
        },
    )


def _issue_document(repo: str, item: Dict[str, Any]) -> Document:
    number = item.get("number")
    is_pull = "pull_request" in item
    state = str(item.get("state") or "")
    labels = _labels(item)
    body = _bounded_text(item.get("body"))
    content = body or f"state: {state}; comments: {item.get('comments', 0)}"
    return Document(
        doc_id=f"github:{repo}#{number}",
        source="github",
        doc_type="pull_request" if is_pull else "issue",
        content=content,
        title=str(item.get("title") or ""),
        author=_login(item.get("user")),
        timestamp=_parse_time(item.get("updated_at") or item.get("created_at")),
        url=item.get("html_url"),
        metadata={
            "repo": repo,
            "number": number,
            "state": state,
            "labels": labels,
            "comments": item.get("comments", 0),
            "author_association": item.get("author_association") or "",
        },
    )


def _pull_request_document(repo: str, item: Dict[str, Any]) -> Document:
    number = item.get("number")
    base = str((item.get("base") or {}).get("ref") or "")
    head = str((item.get("head") or {}).get("ref") or "")
    body = _bounded_text(item.get("body"))
    state = str(item.get("state") or "")
    if not body:
        body = f"state: {state}; draft: {bool(item.get('draft', False))}"
    content = "\n".join(
        part
        for part in (
            body,
            f"base: {base or 'unknown'} <- head: {head or 'unknown'}",
            f"commits: {item.get('commits', 0)}; "
            f"changed files: {item.get('changed_files', 0)}; "
            f"+{item.get('additions', 0)} / -{item.get('deletions', 0)}",
        )
        if part
    )
    return Document(
        doc_id=f"github:{repo}#{number}",
        source="github",
        doc_type="pull_request",
        content=content,
        title=str(item.get("title") or ""),
        author=_login(item.get("user")),
        timestamp=_parse_time(item.get("updated_at") or item.get("created_at")),
        url=item.get("html_url"),
        metadata={
            "repo": repo,
            "number": number,
            "state": state,
            "draft": bool(item.get("draft", False)),
            "merged": bool(item.get("merged", False)),
            "mergeable": item.get("mergeable"),
            "base": base,
            "head": head,
            "labels": _labels(item),
        },
    )


def _pull_file_document(repo: str, number: int, item: Dict[str, Any]) -> Document:
    filename = str(item.get("filename") or "")
    patch = _bounded_text(item.get("patch"), _PATCH_LIMIT)
    content = "\n".join(
        part
        for part in (
            f"status: {item.get('status') or 'unknown'}",
            patch,
        )
        if part
    )
    return Document(
        doc_id=f"github:{repo}#{number}:{filename}",
        source="github",
        doc_type="pull_request_file",
        content=content,
        title=filename,
        timestamp=datetime.now(),
        url=item.get("blob_url"),
        metadata={
            "repo": repo,
            "number": number,
            "status": item.get("status") or "",
            "additions": item.get("additions", 0),
            "deletions": item.get("deletions", 0),
            "changes": item.get("changes", 0),
        },
    )


def _commit_document(repo: str, item: Dict[str, Any]) -> Document:
    sha = str(item.get("sha") or "")
    commit = item.get("commit") or {}
    message = _bounded_text(commit.get("message"))
    author = commit.get("author") or {}
    timestamp = author.get("date") or (item.get("committer") or {}).get("date")
    return Document(
        doc_id=f"github:{repo}@{sha[:12]}",
        source="github",
        doc_type="commit",
        content=message,
        title=message.splitlines()[0] if message else sha[:12],
        author=str(author.get("name") or _login(item.get("author"))),
        timestamp=_parse_time(timestamp),
        url=item.get("html_url"),
        metadata={
            "repo": repo,
            "sha": sha,
            "author_login": _login(item.get("author")),
        },
    )


def _comment_document(repo: str, number: int, item: Dict[str, Any]) -> Document:
    comment_id = item.get("id")
    return Document(
        doc_id=f"github:{repo}#{number}#comment-{comment_id}",
        source="github",
        doc_type="comment",
        content=_bounded_text(item.get("body")),
        title=f"Comment on #{number}",
        author=_login(item.get("user")),
        timestamp=_parse_time(item.get("created_at")),
        url=item.get("html_url"),
        metadata={"repo": repo, "number": number, "comment_id": comment_id},
    )


@ConnectorRegistry.register("github")
class GitHubConnector(GitHubNotificationsConnector):
    """Bounded GitHub repository, issue and pull-request operations."""

    connector_id = "github"
    display_name = "GitHub"
    auth_type = "token"

    # -- repositories ------------------------------------------------------

    def list_repositories(self, *, max_results: int = 20) -> List[Document]:
        token = self._load_token()
        payload = _github_api_get(
            token,
            "/user/repos",
            {
                "per_page": max(1, min(int(max_results), 100)),
                "sort": "updated",
                "affiliation": "owner,collaborator,organization_member",
            },
        )
        return [_repo_document(item) for item in _payload_list(payload)][:max_results]

    def get_repository(self, repo: str) -> Document:
        repo = _validated_repo(repo)
        token = self._load_token()
        payload = _github_api_get(token, f"/repos/{repo}")
        if not isinstance(payload, dict):
            raise ValueError("Unexpected GitHub response: expected an object")
        return _repo_document(payload)

    # -- issues ------------------------------------------------------------

    def list_issues(
        self,
        repo: str,
        *,
        state: str = "open",
        labels: str = "",
        max_results: int = 20,
    ) -> List[Document]:
        repo = _validated_repo(repo)
        token = self._load_token()
        params: Dict[str, Any] = {
            "state": state,
            "per_page": max(1, min(int(max_results) * 2, 100)),
        }
        if labels:
            params["labels"] = labels
        payload = _github_api_get(token, f"/repos/{repo}/issues", params)
        documents = [
            _issue_document(repo, item)
            for item in _payload_list(payload)
            if "pull_request" not in item
        ]
        return documents[:max_results]

    def get_issue(self, repo: str, number: int) -> Document:
        repo = _validated_repo(repo)
        number = _validated_number(number)
        token = self._load_token()
        payload = _github_api_get(token, f"/repos/{repo}/issues/{number}")
        if not isinstance(payload, dict):
            raise ValueError("Unexpected GitHub response: expected an object")
        return _issue_document(repo, payload)

    def search_issues(self, query: str, *, max_results: int = 20) -> List[Document]:
        token = self._load_token()
        payload = _github_api_get(
            token,
            "/search/issues",
            {
                "q": query,
                "per_page": max(1, min(int(max_results), 100)),
                "sort": "updated",
                "order": "desc",
            },
        )
        if not isinstance(payload, dict):
            raise ValueError("Unexpected GitHub response: expected an object")
        documents = [
            _issue_document(_repo_from_search_item(item), item)
            for item in _payload_list(payload.get("items"))
        ]
        return documents[:max_results]

    def create_issue(self, repo: str, title: str, body: str = "") -> Document:
        repo = _validated_repo(repo)
        token = self._load_token()
        payload = _github_api_send(
            token,
            "POST",
            f"/repos/{repo}/issues",
            {"title": title, "body": body},
        )
        if not isinstance(payload, dict):
            raise ValueError("Unexpected GitHub response: expected an object")
        return _issue_document(repo, payload)

    def set_issue_state(self, repo: str, number: int, state: str) -> Document:
        repo = _validated_repo(repo)
        number = _validated_number(number)
        token = self._load_token()
        payload = _github_api_send(
            token,
            "PATCH",
            f"/repos/{repo}/issues/{number}",
            {"state": state},
        )
        if not isinstance(payload, dict):
            raise ValueError("Unexpected GitHub response: expected an object")
        return _issue_document(repo, payload)

    def add_labels(self, repo: str, number: int, labels: List[str]) -> Document:
        repo = _validated_repo(repo)
        number = _validated_number(number)
        token = self._load_token()
        payload = _github_api_send(
            token,
            "POST",
            f"/repos/{repo}/issues/{number}/labels",
            {"labels": list(labels)},
        )
        names = _labels({"labels": _payload_list(payload)})
        return Document(
            doc_id=f"github:{repo}#{number}",
            source="github",
            doc_type="issue",
            content="labels added: " + ", ".join(names),
            title=f"Labels for #{number}",
            timestamp=datetime.now(),
            metadata={"repo": repo, "number": number, "labels": names},
        )

    def comment(self, repo: str, number: int, body: str) -> Document:
        repo = _validated_repo(repo)
        number = _validated_number(number)
        token = self._load_token()
        payload = _github_api_send(
            token,
            "POST",
            f"/repos/{repo}/issues/{number}/comments",
            {"body": body},
        )
        if not isinstance(payload, dict):
            raise ValueError("Unexpected GitHub response: expected an object")
        return _comment_document(repo, number, payload)

    # -- pull requests -----------------------------------------------------

    def list_pull_requests(
        self,
        repo: str,
        *,
        state: str = "open",
        max_results: int = 20,
    ) -> List[Document]:
        repo = _validated_repo(repo)
        token = self._load_token()
        payload = _github_api_get(
            token,
            f"/repos/{repo}/pulls",
            {
                "state": state,
                "per_page": max(1, min(int(max_results), 100)),
                "sort": "updated",
                "direction": "desc",
            },
        )
        return [_pull_request_document(repo, item) for item in _payload_list(payload)][
            :max_results
        ]

    def get_pull_request(self, repo: str, number: int) -> Document:
        repo = _validated_repo(repo)
        number = _validated_number(number)
        token = self._load_token()
        payload = _github_api_get(token, f"/repos/{repo}/pulls/{number}")
        if not isinstance(payload, dict):
            raise ValueError("Unexpected GitHub response: expected an object")
        return _pull_request_document(repo, payload)

    def list_pull_request_files(
        self,
        repo: str,
        number: int,
        *,
        max_results: int = 50,
    ) -> List[Document]:
        repo = _validated_repo(repo)
        number = _validated_number(number)
        token = self._load_token()
        payload = _github_api_get(
            token,
            f"/repos/{repo}/pulls/{number}/files",
            {"per_page": max(1, min(int(max_results), 100))},
        )
        return [
            _pull_file_document(repo, number, item) for item in _payload_list(payload)
        ][:max_results]

    def close_pull_request(self, repo: str, number: int) -> Document:
        repo = _validated_repo(repo)
        number = _validated_number(number)
        token = self._load_token()
        payload = _github_api_send(
            token,
            "PATCH",
            f"/repos/{repo}/pulls/{number}",
            {"state": "closed"},
        )
        if not isinstance(payload, dict):
            raise ValueError("Unexpected GitHub response: expected an object")
        return _pull_request_document(repo, payload)

    def merge_pull_request(
        self,
        repo: str,
        number: int,
        *,
        method: str = "merge",
    ) -> Document:
        repo = _validated_repo(repo)
        number = _validated_number(number)
        token = self._load_token()
        payload = _github_api_send(
            token,
            "PUT",
            f"/repos/{repo}/pulls/{number}/merge",
            {"merge_method": method},
        )
        if not isinstance(payload, dict):
            raise ValueError("Unexpected GitHub response: expected an object")
        merged = bool(payload.get("merged", False))
        return Document(
            doc_id=f"github:{repo}#{number}",
            source="github",
            doc_type="pull_request",
            content=str(
                payload.get("message") or ("merged" if merged else "not merged")
            ),
            title=f"Pull request #{number}",
            timestamp=datetime.now(),
            url=f"https://github.com/{repo}/pull/{number}",
            metadata={
                "repo": repo,
                "number": number,
                "merged": merged,
                "sha": payload.get("sha") or "",
                "merge_method": method,
            },
        )

    # -- commits -----------------------------------------------------------

    def list_commits(self, repo: str, *, max_results: int = 20) -> List[Document]:
        repo = _validated_repo(repo)
        token = self._load_token()
        payload = _github_api_get(
            token,
            f"/repos/{repo}/commits",
            {"per_page": max(1, min(int(max_results), 100))},
        )
        return [_commit_document(repo, item) for item in _payload_list(payload)][
            :max_results
        ]

    def mcp_tools(self) -> List[ToolSpec]:
        """GitHub operations are exposed as gateway tools, not MCP specs."""
        return []

    # -- repository and code changes --------------------------------------

    def create_repository(
        self,
        name: str,
        *,
        private: bool = True,
        description: str = "",
        auto_init: bool = True,
    ) -> Document:
        """Create one repository for the authenticated user."""
        token = self._load_token()
        payload = _github_api_send(
            token,
            "POST",
            "/user/repos",
            {
                "name": name,
                "private": bool(private),
                "description": description,
                "auto_init": bool(auto_init),
            },
        )
        return _repo_document(payload or {})

    def list_branches(
        self, repo: str, *, max_results: int = 50
    ) -> List[Dict[str, Any]]:
        """List branch names in one repository."""
        repo = _validated_repo(repo)
        token = self._load_token()
        payload = _github_api_get(
            token,
            f"/repos/{repo}/branches",
            {"per_page": max(1, min(int(max_results), 100))},
        )
        return [
            {
                "name": str(item.get("name", "")),
                "sha": str((item.get("commit") or {}).get("sha", "")),
            }
            for item in _payload_list(payload)
            if item.get("name")
        ]

    def create_branch(
        self, repo: str, branch: str, *, from_branch: str = "main"
    ) -> Dict[str, Any]:
        """Create a branch pointing at *from_branch*'s head commit."""
        repo = _validated_repo(repo)
        token = self._load_token()
        reference = _github_api_get(token, f"/repos/{repo}/git/ref/heads/{from_branch}")
        sha = str(((reference or {}).get("object") or {}).get("sha", ""))
        if not sha:
            raise ValueError(f"Branch {from_branch!r} has no head commit")
        created = _github_api_send(
            token,
            "POST",
            f"/repos/{repo}/git/refs",
            {"ref": f"refs/heads/{branch}", "sha": sha},
        )
        return {
            "branch": branch,
            "from_branch": from_branch,
            "sha": str(((created or {}).get("object") or {}).get("sha", sha)),
        }

    def put_file(
        self,
        repo: str,
        path: str,
        content: str | bytes,
        *,
        message: str,
        branch: str = "main",
        sha: str = "",
    ) -> Dict[str, Any]:
        """Create or update one file on a branch via the Contents API."""
        import base64
        from urllib.parse import quote

        repo = _validated_repo(repo)
        cleaned_path = str(path or "").strip().lstrip("/")
        segments = cleaned_path.split("/")
        if not cleaned_path or any(segment in {"", ".", ".."} for segment in segments):
            raise ValueError("A safe repository file path is required")
        data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        token = self._load_token()
        if not sha:
            try:
                existing = _github_api_get(
                    token,
                    f"/repos/{repo}/contents/{quote(cleaned_path)}",
                    {"ref": branch},
                )
                if isinstance(existing, dict):
                    sha = str(existing.get("sha", ""))
            except Exception:
                sha = ""
        body: Dict[str, Any] = {
            "message": message,
            "content": base64.b64encode(data).decode("ascii"),
            "branch": branch,
        }
        if sha:
            body["sha"] = sha
        payload = (
            _github_api_send(
                token, "PUT", f"/repos/{repo}/contents/{quote(cleaned_path)}", body
            )
            or {}
        )
        commit = payload.get("commit") or {}
        return {
            "path": cleaned_path,
            "branch": branch,
            "sha": str(commit.get("sha", "")),
            "html_url": str(commit.get("html_url", "")),
        }

    def create_pull_request(
        self,
        repo: str,
        title: str,
        head: str,
        *,
        base: str = "main",
        body: str = "",
        draft: bool = False,
    ) -> Document:
        """Open a pull request from *head* into *base*."""
        repo = _validated_repo(repo)
        token = self._load_token()
        payload = _github_api_send(
            token,
            "POST",
            f"/repos/{repo}/pulls",
            {
                "title": title,
                "head": head,
                "base": base,
                "body": body,
                "draft": bool(draft),
            },
        )
        number = int((payload or {}).get("number", 0) or 0)
        return _pull_request_document(repo, number, payload or {})

    def review_pull_request(
        self,
        repo: str,
        number: int,
        *,
        event: str,
        body: str = "",
    ) -> Dict[str, Any]:
        """Submit an approving, change-requesting or comment review."""
        repo = _validated_repo(repo)
        token = self._load_token()
        payload = (
            _github_api_send(
                token,
                "POST",
                f"/repos/{repo}/pulls/{int(number)}/reviews",
                {"event": event, "body": body},
            )
            or {}
        )
        return {
            "review_id": payload.get("id"),
            "state": str(payload.get("state", event)),
            "repo": repo,
            "number": int(number),
        }

    def delete_branch(self, repo: str, branch: str) -> str:
        """Delete one branch (the default branch is refused by GitHub)."""
        repo = _validated_repo(repo)
        token = self._load_token()
        _github_api_send(token, "DELETE", f"/repos/{repo}/git/refs/heads/{branch}")
        return branch


__all__ = [
    "GitHubConnector",
    "_github_api_get",
    "_github_api_send",
    "_validated_repo",
]
