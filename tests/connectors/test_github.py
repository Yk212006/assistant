"""Tests for GitHubConnector — bounded GitHub REST operations."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from openjarvis.connectors.github import GitHubConnector
from openjarvis.core.registry import ConnectorRegistry

_REPO = {
    "full_name": "org/repo",
    "description": "An example repository",
    "default_branch": "main",
    "stargazers_count": 12,
    "forks_count": 3,
    "open_issues_count": 4,
    "language": "Python",
    "private": False,
    "topics": ["assistant", "local-first"],
    "owner": {"login": "org"},
    "html_url": "https://github.com/org/repo",
    "pushed_at": "2026-05-01T09:00:00Z",
}

_ISSUE = {
    "number": 7,
    "title": "Fix the bug",
    "body": "Steps to reproduce",
    "state": "open",
    "labels": [{"name": "bug"}],
    "user": {"login": "alice"},
    "comments": 2,
    "author_association": "MEMBER",
    "html_url": "https://github.com/org/repo/issues/7",
    "updated_at": "2026-05-02T10:00:00Z",
}

_PULL = {
    "number": 9,
    "title": "Add caching",
    "body": "Caches responses",
    "state": "open",
    "draft": False,
    "merged": False,
    "user": {"login": "bob"},
    "base": {"ref": "main"},
    "head": {"ref": "feature/cache"},
    "commits": 1,
    "changed_files": 2,
    "additions": 20,
    "deletions": 4,
    "html_url": "https://github.com/org/repo/pull/9",
    "updated_at": "2026-05-03T11:00:00Z",
}


@pytest.fixture()
def connector(tmp_path):
    token_path = tmp_path / "github.json"
    token_path.write_text('{"token": "ghp_fake123"}', encoding="utf-8")
    return GitHubConnector(token_path=str(token_path))


def test_github_connector_is_registered():
    if not ConnectorRegistry.contains("github"):
        ConnectorRegistry.register_value("github", GitHubConnector)
    assert ConnectorRegistry.contains("github")
    assert GitHubConnector.connector_id == "github"
    assert GitHubConnector.auth_type == "token"


def test_connector_reuses_the_notifications_token_file():
    from openjarvis.connectors.github_notifications import (
        GitHubNotificationsConnector,
    )

    assert GitHubConnector()._token_path == GitHubNotificationsConnector()._token_path


def test_is_connected_and_disconnect(connector):
    assert connector.is_connected() is True
    connector.disconnect()
    assert connector.is_connected() is False


def test_list_repositories_shapes_documents(connector):
    with patch(
        "openjarvis.connectors.github._github_api_get", return_value=[_REPO]
    ) as api:
        documents = connector.list_repositories(max_results=5)

    assert api.call_args.args[1] == "/user/repos"
    assert len(documents) == 1
    document = documents[0]
    assert document.doc_id == "github:org/repo"
    assert document.doc_type == "repository"
    assert document.title == "org/repo"
    assert document.author == "org"
    assert document.metadata["language"] == "Python"
    assert document.metadata["stars"] == 12


def test_list_issues_excludes_pull_requests(connector):
    pull_as_issue = dict(_ISSUE, number=8, pull_request={"url": "x"})
    with patch(
        "openjarvis.connectors.github._github_api_get",
        return_value=[_ISSUE, pull_as_issue],
    ):
        documents = connector.list_issues("org/repo", max_results=10)

    assert [document.doc_id for document in documents] == ["github:org/repo#7"]
    assert documents[0].metadata["labels"] == ["bug"]


def test_get_issue_bounds_body_and_sets_fields(connector):
    long_body = "x" * 5000
    with patch(
        "openjarvis.connectors.github._github_api_get",
        return_value=dict(_ISSUE, body=long_body),
    ):
        document = connector.get_issue("org/repo", 7)

    assert document.title == "Fix the bug"
    assert document.author == "alice"
    assert document.content.endswith("[truncated]")
    assert len(document.content) <= 4020
    assert document.metadata["state"] == "open"


def test_search_issues_derives_repository_from_url(connector):
    item = dict(_ISSUE, repository_url="https://api.github.com/repos/org/repo")
    with patch(
        "openjarvis.connectors.github._github_api_get",
        return_value={"items": [item]},
    ) as api:
        documents = connector.search_issues("bug", max_results=5)

    assert api.call_args.args[1] == "/search/issues"
    assert api.call_args.args[2]["q"] == "bug"
    assert documents[0].metadata["repo"] == "org/repo"


def test_list_pull_requests_shapes_documents(connector):
    with patch(
        "openjarvis.connectors.github._github_api_get", return_value=[_PULL]
    ):
        documents = connector.list_pull_requests("org/repo")

    assert documents[0].doc_type == "pull_request"
    assert documents[0].metadata["base"] == "main"
    assert documents[0].metadata["head"] == "feature/cache"


def test_pull_request_files_shape_and_bound_patches(connector):
    payload = [
        {
            "filename": "src/cache.py",
            "status": "modified",
            "patch": "y" * 5000,
            "additions": 10,
            "deletions": 2,
            "changes": 12,
        }
    ]
    with patch(
        "openjarvis.connectors.github._github_api_get", return_value=payload
    ):
        documents = connector.list_pull_request_files("org/repo", 9)

    assert documents[0].doc_id == "github:org/repo#9:src/cache.py"
    assert documents[0].content.endswith("[truncated]")
    assert documents[0].metadata["status"] == "modified"


def test_create_issue_posts_the_validated_payload(connector):
    with patch(
        "openjarvis.connectors.github._github_api_send", return_value=_ISSUE
    ) as api:
        document = connector.create_issue("org/repo", "Fix the bug", "Details")

    api.assert_called_once_with(
        "ghp_fake123",
        "POST",
        "/repos/org/repo/issues",
        {"title": "Fix the bug", "body": "Details"},
    )
    assert document.doc_id == "github:org/repo#7"


def test_close_pull_request_patches_state(connector):
    with patch(
        "openjarvis.connectors.github._github_api_send",
        return_value=dict(_PULL, state="closed"),
    ) as api:
        document = connector.close_pull_request("org/repo", 9)

    api.assert_called_once_with(
        "ghp_fake123", "PATCH", "/repos/org/repo/pulls/9", {"state": "closed"}
    )
    assert document.metadata["state"] == "closed"


def test_merge_pull_request_uses_merge_endpoint(connector):
    with patch(
        "openjarvis.connectors.github._github_api_send",
        return_value={
            "merged": True,
            "sha": "abc123",
            "message": "Pull Request merged",
        },
    ) as api:
        document = connector.merge_pull_request("org/repo", 9, method="squash")

    api.assert_called_once_with(
        "ghp_fake123",
        "PUT",
        "/repos/org/repo/pulls/9/merge",
        {"merge_method": "squash"},
    )
    assert document.metadata["merged"] is True
    assert document.metadata["sha"] == "abc123"
    assert document.metadata["merge_method"] == "squash"


def test_add_labels_reports_added_names(connector):
    with patch(
        "openjarvis.connectors.github._github_api_send",
        return_value=[{"name": "bug"}, {"name": "triage"}],
    ):
        document = connector.add_labels("org/repo", 7, ["bug", "triage"])

    assert document.metadata["labels"] == ["bug", "triage"]


def test_invalid_repository_is_refused_before_network(connector):
    with patch("openjarvis.connectors.github._github_api_get") as api:
        with pytest.raises(ValueError):
            connector.get_repository("../../etc/passwd")
    api.assert_not_called()


def test_invalid_number_is_refused_before_network(connector):
    with patch("openjarvis.connectors.github._github_api_get") as api:
        with pytest.raises(ValueError):
            connector.get_issue("org/repo", 0)
    api.assert_not_called()


def test_unexpected_response_shape_is_refused(connector):
    with patch(
        "openjarvis.connectors.github._github_api_get", return_value={"message": "x"}
    ):
        with pytest.raises(ValueError):
            connector.list_issues("org/repo")
