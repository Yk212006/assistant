"""Tests for GitHub repository, branch, commit and review operations."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List

import pytest

from openjarvis.connectors._stubs import Document
from openjarvis.nico.github import NicoGitHub, NicoGitHubError
from openjarvis.security.permission_gateway import (
    ActionRequest,
    RiskLevel,
    classify_risk,
)


def _document(doc_id: str, title: str = "item") -> Document:
    return Document(
        doc_id=doc_id,
        source="github",
        doc_type="repository",
        content="",
        title=title,
        author="me",
        timestamp=datetime(2026, 6, 1, tzinfo=timezone.utc),
        url="https://github.com/x/y",
        metadata={},
    )


class FakeGitHub:
    def __init__(self) -> None:
        self.repos: List[Dict[str, Any]] = []
        self.branches_created: List[Dict[str, Any]] = []
        self.files: List[Dict[str, Any]] = []
        self.prs: List[Dict[str, Any]] = []
        self.reviews: List[Dict[str, Any]] = []
        self.deleted: List[str] = []

    def is_connected(self) -> bool:
        return True

    def create_repository(self, name, *, private=True, description=""):
        self.repos.append(
            {"name": name, "private": private, "description": description}
        )
        return _document(f"github:me/{name}", name)

    def list_branches(self, repo, *, max_results=50):
        return [{"name": "main", "sha": "abc"}, {"name": "dev", "sha": "def"}]

    def create_branch(self, repo, branch, *, from_branch="main"):
        self.branches_created.append(
            {"repo": repo, "branch": branch, "from": from_branch}
        )
        return {"branch": branch, "from_branch": from_branch, "sha": "abc"}

    def put_file(self, repo, path, content, *, message, branch="main"):
        self.files.append(
            {
                "repo": repo,
                "path": path,
                "content": content,
                "message": message,
                "branch": branch,
            }
        )
        return {"path": path, "branch": branch, "sha": "newsha", "html_url": ""}

    def create_pull_request(
        self, repo, title, head, *, base="main", body="", draft=False
    ):
        self.prs.append(
            {
                "repo": repo,
                "title": title,
                "head": head,
                "base": base,
                "body": body,
                "draft": draft,
            }
        )
        return _document(f"github:{repo}#1", title)

    def review_pull_request(self, repo, number, *, event, body=""):
        self.reviews.append(
            {"repo": repo, "number": number, "event": event, "body": body}
        )
        return {"review_id": 7, "state": event, "repo": repo, "number": number}

    def delete_branch(self, repo, branch):
        self.deleted.append(branch)
        return branch


def _service() -> tuple[NicoGitHub, FakeGitHub]:
    fake = FakeGitHub()
    return NicoGitHub({"github": fake}), fake


def test_create_repository_and_branch():
    service, fake = _service()
    service.create_repository("nico-test", private=True)
    assert fake.repos[0]["name"] == "nico-test"
    assert fake.repos[0]["private"] is True

    branch = service.create_branch("me/repo", "feature/x", from_branch="main")
    assert branch["branch"] == "feature/x"
    assert fake.branches_created[0]["from"] == "main"
    assert [item["name"] for item in service.branches("me/repo")] == ["main", "dev"]


def test_put_file_and_commit_files():
    service, fake = _service()
    service.put_file(
        "me/repo", "src/app.py", "print('hi')\n", message="add app", branch="feature/x"
    )
    assert fake.files[0]["path"] == "src/app.py"
    assert fake.files[0]["content"] == "print('hi')\n"

    result = service.commit_files(
        "me/repo",
        "feature/x",
        {"a.txt": "a", "b.txt": "b"},
        message="add both",
    )
    assert len(result["files"]) == 2
    assert len(fake.files) == 3


def test_file_validation():
    service, _ = _service()
    with pytest.raises(NicoGitHubError, match="empty"):
        service.put_file("me/repo", "a.txt", "", message="x")
    with pytest.raises(NicoGitHubError, match="path"):
        service.put_file("me/repo", "../escape.txt", "x", message="x")
    with pytest.raises(NicoGitHubError, match="branch"):
        service.create_branch("me/repo", "bad..branch")
    with pytest.raises(NicoGitHubError, match="repository name"):
        service.create_repository("bad name!")


def test_pull_request_lifecycle_and_review():
    service, fake = _service()
    pr = service.create_pull_request(
        "me/repo", "Add feature", "feature/x", base="main", body="details"
    )
    assert pr.title == "Add feature"
    assert fake.prs[0]["head"] == "feature/x"

    reviewed = service.review_pull_request(
        "me/repo", 1, event="approve", body="looks good"
    )
    assert reviewed["state"] == "APPROVE"
    assert fake.reviews[0]["event"] == "APPROVE"

    with pytest.raises(NicoGitHubError, match="Review event"):
        service.review_pull_request("me/repo", 1, event="ship it")


def test_delete_branch_is_validated_and_called():
    service, fake = _service()
    service.delete_branch("me/repo", "feature/x")
    assert fake.deleted == ["feature/x"]
    with pytest.raises(NicoGitHubError):
        service.delete_branch("me/repo", "../main")


def test_commit_files_limits_the_batch():
    service, _ = _service()
    too_many = {f"f{index}.txt": "x" for index in range(21)}
    with pytest.raises(NicoGitHubError, match="20 files"):
        service.commit_files("me/repo", "main", too_many, message="x")


def test_new_write_tools_have_the_right_risk_tiers():
    expected = {
        "github_create_repository": RiskLevel.HIGH,
        "github_create_branch": RiskLevel.MEDIUM,
        "github_put_file": RiskLevel.HIGH,
        "github_commit_files": RiskLevel.HIGH,
        "github_create_pull_request": RiskLevel.HIGH,
        "github_review_pull_request": RiskLevel.MEDIUM,
        "github_delete_branch": RiskLevel.CRITICAL,
        "github_branches": RiskLevel.READ_ONLY,
    }
    for tool, risk in expected.items():
        assert (
            classify_risk(ActionRequest(tool_name=tool, params={}, agent_id="t"))
            == risk
        )

    from openjarvis.tools.github import github_tools

    tools = {tool.tool_id: tool for tool in github_tools(service=NicoGitHub({}))}
    for name in expected:
        assert name in tools
    assert tools["github_delete_branch"].spec.requires_confirmation is True
