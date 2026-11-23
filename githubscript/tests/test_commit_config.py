import pytest
from scriptworker_client.exceptions import TaskVerificationError

from githubscript.commit_config import get_commit_config


@pytest.fixture
def inputs(tmp_path):
    source = tmp_path / "cot/task/public/version.txt"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"\xffversion\x00")
    project = {
        "contact_github": True,
        "github_owner": "owner",
        "github_repo_name": "repo",
        "allowed_branches": ["main", "release/*"],
    }
    payload = {
        "branch": "main",
        "commitMessage": "Update",
        "upstreamArtifacts": [{"taskId": "task", "paths": ["public/version.txt"]}],
        "artifactMap": [{"paths": {"public/version.txt": {"destinations": ["./version.txt"]}}}],
        "deletions": ["l10n//old.txt"],
    }
    return project, payload, {"work_dir": str(tmp_path)}, "project", ["version.txt", "l10n/*"]


def test_mapping_and_normalization(inputs):
    result = get_commit_config(*inputs)
    assert result["additions"] == {"version.txt": b"\xffversion\x00"}
    assert result["deletions"] == ["l10n/old.txt"]
    assert result["github_owner"] == "owner"


@pytest.mark.parametrize("branch, allowed", [("release/v1", True), ("feature", False), ("Main", False)])
def test_branch_allowlist(inputs, branch, allowed):
    inputs[1]["branch"] = branch
    if allowed:
        get_commit_config(*inputs)
    else:
        with pytest.raises(TaskVerificationError, match=branch):
            get_commit_config(*inputs)


@pytest.mark.parametrize("value", [None, []])
def test_empty_branch_allowlist(inputs, value):
    if value is None:
        inputs[0].pop("allowed_branches")
    else:
        inputs[0]["allowed_branches"] = value
    with pytest.raises(TaskVerificationError):
        get_commit_config(*inputs)


def test_no_path_scopes(inputs):
    with pytest.raises(TaskVerificationError, match="version.txt"):
        get_commit_config(*inputs[:4], [])


@pytest.mark.parametrize(
    "path, allowed",
    [
        ("version.txt", True),
        ("version.txt.bak", False),
        ("Version.txt", False),
        ("l10n/fr/strings.xml", True),
        ("l10n", False),
        ("l10nfoo/strings.xml", False),
    ],
)
def test_path_scopes(inputs, path, allowed):
    inputs[1]["deletions"] = [path]
    if allowed:
        assert get_commit_config(*inputs)["deletions"] == [path]
    else:
        with pytest.raises(TaskVerificationError, match="Task scopes don't allow"):
            get_commit_config(*inputs)


@pytest.mark.parametrize("deletion", [False, True])
@pytest.mark.parametrize("path", ["/absolute", "../parent", "l10n/../escape", "l10n/..", "", "."])
def test_bad_paths(inputs, deletion, path):
    if deletion:
        inputs[1]["deletions"] = [path]
    else:
        inputs[1]["artifactMap"][0]["paths"]["public/version.txt"]["destinations"] = [path]
    with pytest.raises(TaskVerificationError, match="Invalid repository path"):
        get_commit_config(*inputs)


def test_all_offending_paths(inputs):
    with pytest.raises(TaskVerificationError) as exc:
        get_commit_config(*inputs[:4], [])
    assert "version.txt" in str(exc.value)
    assert "l10n/old.txt" in str(exc.value)


@pytest.mark.parametrize("contact", [True, False])
def test_pat_ignored(inputs, contact):
    inputs[0].update(contact_github=contact, github_token="PAT")
    assert "github_token" not in get_commit_config(*inputs)


def test_project_scope_names_repo(inputs):
    inputs[1].update(githubOwner="other_owner", githubRepoName="other_repo")
    result = get_commit_config(*inputs[:3], "scope_owner/scope_repo", inputs[4])
    assert (result["github_owner"], result["github_repo_name"]) == ("scope_owner", "scope_repo")


def test_star_matches_everything(inputs):
    inputs[1]["deletions"] = ["a/b/c.txt"]
    assert get_commit_config(*inputs[:4], ["*"])["deletions"] == ["a/b/c.txt"]
