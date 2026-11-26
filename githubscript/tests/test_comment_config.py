import pytest
from githubscript.comment_config import get_comment_config
from scriptworker_client.exceptions import TaskVerificationError


@pytest.fixture
def inputs():
    project = {"contact_github": True, "github_owner": "owner", "github_repo_name": "repo"}
    payload = {"issueNumber": 42, "body": "Hello"}
    return project, payload, "project"


def test_get_comment_config(inputs):
    assert get_comment_config(*inputs) == {
        "contact_github": True,
        "github_owner": "owner",
        "github_repo_name": "repo",
        "issue_number": 42,
        "body": "Hello",
    }


def test_pat_ignored(inputs):
    inputs[0]["github_token"] = "PAT"
    assert "github_token" not in get_comment_config(*inputs)


def test_project_scope_names_repo(inputs):
    inputs[1].update(githubOwner="other_owner", githubRepoName="other_repo")
    result = get_comment_config(*inputs[:2], "scope_owner/scope_repo")
    assert (result["github_owner"], result["github_repo_name"]) == ("scope_owner", "scope_repo")
