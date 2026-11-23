from contextlib import nullcontext as does_not_raise

import pytest
from scriptworker_client.exceptions import TaskVerificationError

import githubscript.release_config as release_config


PRODUCT_CONFIG = {
    "github_token": "some_secret_token",
    "contact_github": True,
}

TASK_PAYLOAD = {
    "gitRevision": "somecommithash",
    "gitTag": "v1.0.0",
    "isPrerelease": False,
    "releaseName": "SomeProduct v1.0.0",
}

ARTIFACTS = [{"content_type": "application/vnd.android.package-archive", "local_path": "/dummy/path/to.apk", "name": "somme_pretty_name.apk", "size": 9000}]


@pytest.mark.parametrize(
    "extra_payload, expected_extra",
    (
        ({}, {}),
        ({"githubOwner": "some_owner", "githubRepoName": "some_repo"}, {}),
        ({"releaseBody": "Some body"}, {"release_body": "Some body"}),
    ),
)
def test_release_config(monkeypatch, extra_payload, expected_extra):
    monkeypatch.setattr(release_config, "_get_artifacts", lambda *args, **kwargs: ARTIFACTS)

    expected = {
        "artifacts": ARTIFACTS,
        "contact_github": True,
        "git_revision": "somecommithash",
        "git_tag": "v1.0.0",
        "github_owner": "some_owner",
        "github_repo_name": "some_repo",
        "github_token": "some_secret_token",
        "is_prerelease": False,
        "release_name": "SomeProduct v1.0.0",
        "release_body": None,
        **expected_extra,
    }
    assert release_config.get_release_config(PRODUCT_CONFIG, {**TASK_PAYLOAD, **extra_payload}, {}, "some_owner/some_repo") == expected


LEGACY_CONFIG = {"github_owner": "config_owner", "github_repo_name": "config_repo"}


@pytest.mark.parametrize(
    "product_config, project, task_payload, expectation, expected_result",
    (
        ({}, "some_owner/some_repo", {}, does_not_raise(), ("some_owner", "some_repo")),
        ({}, "some_owner/some_repo", {"githubOwner": "some_owner", "githubRepoName": "some_repo"}, does_not_raise(), ("some_owner", "some_repo")),
        # The deprecated payload fields are ignored.
        ({}, "some_owner/some_repo", {"githubOwner": "other_owner", "githubRepoName": "other_repo"}, does_not_raise(), ("some_owner", "some_repo")),
        ({}, "some_owner/", {}, pytest.raises(TaskVerificationError), None),
        ({}, "/some_repo", {}, pytest.raises(TaskVerificationError), None),
        ({}, "some_owner/some_repo/extra", {}, pytest.raises(TaskVerificationError), None),
        # The config is ignored for owner/repo projects.
        (LEGACY_CONFIG, "some_owner/some_repo", {}, does_not_raise(), ("some_owner", "some_repo")),
        # Legacy projects are looked up in the config.
        (LEGACY_CONFIG, "legacy", {}, does_not_raise(), ("config_owner", "config_repo")),
        (LEGACY_CONFIG, "legacy", {"githubOwner": "config_owner", "githubRepoName": "config_repo"}, does_not_raise(), ("config_owner", "config_repo")),
        (LEGACY_CONFIG, "legacy", {"githubOwner": "other_owner", "githubRepoName": "other_repo"}, does_not_raise(), ("config_owner", "config_repo")),
        ({}, "legacy", {}, pytest.raises(TaskVerificationError), None),
        ({"github_owner": "config_owner"}, "legacy", {}, pytest.raises(TaskVerificationError), None),
        ({"github_repo_name": "config_repo"}, "legacy", {}, pytest.raises(TaskVerificationError), None),
    ),
)
def test_get_repo(product_config, project, task_payload, expectation, expected_result):
    with expectation:
        assert release_config.get_repo(product_config, task_payload, project) == expected_result


def test_get_repo_legacy_warns(caplog):
    release_config.get_repo(LEGACY_CONFIG, {}, "legacy")
    assert "deprecated" in caplog.text


def test_get_repo_payload_fields_warn(caplog):
    release_config.get_repo({}, {"githubOwner": "some_owner"}, "some_owner/some_repo")
    assert "Ignoring deprecated githubOwner/githubRepoName" in caplog.text


def test_get_repo_no_warning(caplog):
    release_config.get_repo({}, {}, "some_owner/some_repo")
    assert caplog.text == ""


def test_get_artifacts(monkeypatch):
    config = {
        "work_dir": "/some/work/dir",
    }

    task_payload = {
        "artifactMap": "",
        "upstreamArtifacts": [
            {"paths": ["public/build/target.apk", "public/build/target2.apk"], "taskId": "someTaskId"},
            {"paths": ["public/build/target3.apk"], "taskId": "someOtherTaskId"},
        ],
    }

    def _dummy_find_target_path(taskcluster_path, _):
        if taskcluster_path.endswith("target.apk"):
            return "Target 1.apk"
        elif taskcluster_path.endswith("target2.apk"):
            return "Target 2.apk"
        elif taskcluster_path.endswith("target3.apk"):
            return "Target 3.apk"
        else:
            raise ValueError(f'Unsupported path "{taskcluster_path}"')

    monkeypatch.setattr(release_config, "_find_target_path", _dummy_find_target_path)
    monkeypatch.setattr("os.path.getsize", lambda _: 9000)

    assert release_config._get_artifacts(task_payload, config) == [
        {
            "content_type": "application/vnd.android.package-archive",
            "local_path": "/some/work/dir/cot/someTaskId/public/build/target.apk",
            "name": "Target 1.apk",
            "size": 9000,
        },
        {
            "content_type": "application/vnd.android.package-archive",
            "local_path": "/some/work/dir/cot/someTaskId/public/build/target2.apk",
            "name": "Target 2.apk",
            "size": 9000,
        },
        {
            "content_type": "application/vnd.android.package-archive",
            "local_path": "/some/work/dir/cot/someOtherTaskId/public/build/target3.apk",
            "name": "Target 3.apk",
            "size": 9000,
        },
    ]


@pytest.mark.parametrize(
    "taskcluster_path, artifact_map, expectation, expected_result",
    (
        (
            "public/build/target.apk",
            [{"paths": {"public/build/target.apk": {"destinations": ["Target 1.apk"]}}}],
            does_not_raise(),
            "Target 1.apk",
        ),
        (
            "public/build/target.apk",
            [
                {"paths": {"public/build/target2.apk": {"destinations": ["Target 2.apk"]}}},
                {"paths": {"public/build/target.apk": {"destinations": ["Target 1.apk"]}}},
            ],
            does_not_raise(),
            "Target 1.apk",
        ),
        (
            "public/build/target.apk",
            [{"paths": {"public/build/target.apk": {"destinations": []}}}],
            pytest.raises(TaskVerificationError),
            None,
        ),
        (
            "public/build/target.apk",
            [{"paths": {"public/build/target.apk": {"destinations": ["Target 1.apk", "Another target 1.apk"]}}}],
            pytest.raises(TaskVerificationError),
            None,
        ),
        (
            "public/build/target.apk",
            [
                {"paths": {"public/build/target.apk": {"destinations": ["Target 1.apk"]}}},
                {"paths": {"public/build/target.apk": {"destinations": ["Another target 1.apk"]}}},
            ],
            pytest.raises(TaskVerificationError),
            None,
        ),
        (
            "public/build/target.apk",
            [],
            pytest.raises(TaskVerificationError),
            None,
        ),
    ),
)
def test_find_target_path(taskcluster_path, artifact_map, expectation, expected_result):
    with expectation:
        assert release_config._find_target_path(taskcluster_path, artifact_map) == expected_result


def test_find_target_path_duplicate_error():
    artifact_map = [{"paths": {"public/build/target.apk": {"destinations": [destination]}}} for destination in ("first.apk", "second.apk")]
    with pytest.raises(TaskVerificationError, match="Previous value: first.apk. New value: second.apk"):
        release_config._find_target_path("public/build/target.apk", artifact_map)
