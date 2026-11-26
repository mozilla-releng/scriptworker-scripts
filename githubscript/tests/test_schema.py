import json
from pathlib import Path

import pytest
from githubscript.script import get_default_config
from scriptworker_client.client import verify_json_schema
from scriptworker_client.exceptions import TaskVerificationError


@pytest.fixture
def example_task():
    example_path = Path(__file__).parent.parent / "examples" / "task.example.json"
    return json.loads(example_path.read_text())


def test_example_task(task_schema, example_task):
    verify_json_schema(example_task, task_schema)


def test_firefox_ios_task(task_schema):
    task = {
        "scopes": ["project:mobile:firefox-ios:releng:github:project:firefox-ios", "project:mobile:firefox-ios:releng:github:action:release"],
        "payload": {
            "gitTag": "v1.0",
            "gitRevision": "a" * 40,
            "isPrerelease": False,
            "releaseName": "Firefox iOS 1.0",
            "releaseBody": None,
            "artifactMap": {},
            "upstreamArtifacts": [],
        },
    }
    verify_json_schema(task, task_schema)


def test_unknown_payload_keys(task_schema, example_task):
    example_task["payload"]["futureProducerField"] = {"some": "value"}
    verify_json_schema(example_task, task_schema)


@pytest.mark.parametrize("field", ("gitTag", "gitRevision", "isPrerelease", "releaseName", "upstreamArtifacts", "artifactMap"))
def test_missing_payload_field(task_schema, example_task, field):
    del example_task["payload"][field]
    with pytest.raises(TaskVerificationError):
        verify_json_schema(example_task, task_schema)


@pytest.mark.parametrize("field", ("payload", "scopes"))
def test_missing_top_level_field(task_schema, example_task, field):
    del example_task[field]
    with pytest.raises(TaskVerificationError):
        verify_json_schema(example_task, task_schema)


@pytest.mark.parametrize(
    "field, value",
    (
        ("gitTag", ""),
        ("releaseName", ""),
        ("isPrerelease", "false"),
        ("githubOwner", "owner/repo"),
        ("githubRepoName", "repo/other"),
        ("gitRevision", "abc123"),
        ("gitRevision", "g" * 40),
        ("releaseBody", 42),
        ("upstreamArtifacts", [{"taskId": "task", "taskType": "signing", "paths": []}]),
        ("upstreamArtifacts", [{"taskId": "task", "paths": ["public/artifact"]}]),
        ("artifactMap", [{"paths": {"public/artifact": {}}}]),
        ("artifactMap", [{"paths": {"public/artifact": {"destinations": [42]}}}]),
        ("artifactMap", [{"taskId": "task"}]),
        ("artifactMap", {"public/artifact": {"destinations": ["artifact"]}}),
    ),
)
def test_invalid_payload(task_schema, example_task, field, value):
    example_task["payload"][field] = value
    with pytest.raises(TaskVerificationError):
        verify_json_schema(example_task, task_schema)


@pytest.fixture
def commit_schema():
    return json.loads(Path(get_default_config()["schema_files"]["commit"]).read_text())


@pytest.fixture
def commit_example():
    return json.loads((Path(__file__).parent.parent / "examples/commit_task.example.json").read_text())


def test_commit_example(commit_schema, commit_example):
    verify_json_schema(commit_example, commit_schema)


@pytest.mark.parametrize("field", ["branch", "commitMessage", "upstreamArtifacts", "artifactMap"])
def test_commit_required_fields(commit_schema, commit_example, field):
    del commit_example["payload"][field]
    with pytest.raises(TaskVerificationError, match=field):
        verify_json_schema(commit_example, commit_schema)


@pytest.fixture
def comment_schema():
    return json.loads(Path(get_default_config()["schema_files"]["comment"]).read_text())


@pytest.fixture
def comment_example():
    return json.loads((Path(__file__).parent.parent / "examples/comment_task.example.json").read_text())


def test_comment_example(comment_schema, comment_example):
    verify_json_schema(comment_example, comment_schema)


@pytest.mark.parametrize("field", ["issueNumber", "body"])
def test_comment_required_fields(comment_schema, comment_example, field):
    del comment_example["payload"][field]
    with pytest.raises(TaskVerificationError, match=field):
        verify_json_schema(comment_example, comment_schema)


@pytest.mark.parametrize(
    "field, value",
    (
        ("issueNumber", 0),
        ("issueNumber", "42"),
        ("body", ""),
        ("body", "x" * 65537),
        ("githubOwner", "owner/repo"),
    ),
)
def test_comment_invalid_payload(comment_schema, comment_example, field, value):
    comment_example["payload"][field] = value
    with pytest.raises(TaskVerificationError):
        verify_json_schema(comment_example, comment_schema)
