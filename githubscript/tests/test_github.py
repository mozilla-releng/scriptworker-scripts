from contextlib import asynccontextmanager
from contextlib import nullcontext as does_not_raise
from unittest.mock import AsyncMock, MagicMock

import pytest
from scriptworker_client.exceptions import TaskError

import githubscript.github as github


@pytest.fixture
def release_config():
    return {
        "contact_github": True,
        "git_tag": "v1.0.0",
        "git_revision": "somecommithash",
        "github_owner": "some_owner",
        "github_repo_name": "some_repo",
        "github_token": "some_secret_token",
        "release_name": "SomeProduct v1.0.0",
        "is_prerelease": False,
        "release_body": None,
    }


@pytest.fixture
def release_config_with_body(release_config):
    release_config["release_body"] = "Some body"

    return release_config


def _release(**kwargs):
    return {
        "id": 1,
        "tag_name": "v1.0.0",
        "target_commitish": "some/gitbranch",
        "name": "SomeProduct v1.0.0",
        "body": "Some body",
        "prerelease": False,
        "upload_url": "https://uploads.github.com/repos/some_owner/some_repo/releases/1/assets{?name,label}",
        **kwargs,
    }


def _artifact(**kwargs):
    return {
        "id": 10,
        "content_type": "application/vnd.android.package-archive",
        "browser_download_url": "https://some.url",
        "name": "Target 1.apk",
        "size": 9000,
        **kwargs,
    }


def _create_async_mock(monkeypatch_, target, max_calls=1):
    counter = (n for n in range(0, max_calls + 1))

    async def async_mock(*args, **kwargs):
        next(counter)

    monkeypatch_.setattr(github, target, async_mock)
    return counter


@pytest.fixture
def github_client(monkeypatch):
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    constructor = MagicMock(return_value=client)
    constructor.from_config = MagicMock(return_value=client)
    monkeypatch.setattr(github, "GithubClient", constructor)
    return constructor, client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "contact_github, release_exists, expected_init_calls, expected_update_calls, expected_create_calls, expected_upload_calls",
    ((False, False, 0, 0, 0, 0), (True, False, 1, 0, 1, 1), (True, True, 1, 1, 0, 1)),
)
async def test_release(
    monkeypatch,
    github_client,
    release_config,
    contact_github,
    release_exists,
    expected_init_calls,
    expected_update_calls,
    expected_create_calls,
    expected_upload_calls,
):
    release_config["contact_github"] = contact_github
    constructor, client = github_client
    client.get_release_by_tag = AsyncMock(side_effect=[_release() if release_exists else None, _release(), _release()])
    client.create_release = AsyncMock()

    update_call_counter = _create_async_mock(monkeypatch, "_update_release_if_needed")
    upload_call_counter = _create_async_mock(monkeypatch, "_upload_artifacts_if_needed")
    _create_async_mock(monkeypatch, "_check_final_state_of_release")

    await github.release({}, release_config)
    assert constructor.from_config.call_count == expected_init_calls
    assert next(update_call_counter) == expected_update_calls
    assert client.create_release.await_count == expected_create_calls
    assert next(upload_call_counter) == expected_upload_calls
    if contact_github:
        constructor.from_config.assert_called_once_with({"token": "some_secret_token"}, "some_owner", "some_repo")
        assert "github_token" not in release_config


@pytest.mark.asyncio
async def test_release_missing_after_creation(github_client, release_config):
    _, client = github_client
    client.get_release_by_tag = AsyncMock(return_value=None)
    client.create_release = AsyncMock()
    with pytest.raises(TaskError, match='Release for tag "v1.0.0" not found'):
        await github.release({}, release_config)


@pytest.mark.parametrize("github_token", (None, ""))
def test_get_github_client_app(github_client, github_token):
    constructor, client = github_client
    config = {"taskcluster_root_url": "https://tc.example.com", "taskcluster_client_id": "worker", "taskcluster_access_token": "secret"}
    assert github._get_github_client(config, github_token, "some_owner", "some_repo") is client
    constructor.assert_called_once_with(
        "some_owner",
        "some_repo",
        "write",
        {"contents": "write"},
        {"rootUrl": "https://tc.example.com", "credentials": {"clientId": "worker", "accessToken": "secret"}},
    )
    constructor.from_config.assert_not_called()


def test_get_github_client_token(github_client, caplog):
    constructor, client = github_client
    assert github._get_github_client({}, "some_secret_token", "some_owner", "some_repo") is client
    constructor.from_config.assert_called_once_with({"token": "some_secret_token"}, "some_owner", "some_repo")
    constructor.assert_not_called()
    assert "deprecated" in caplog.text
    assert "some_secret_token" not in caplog.text


@pytest.mark.parametrize(
    "include_target_commitish, expected_result",
    (
        (
            True,
            {
                "tag_name": "v1.0.0",
                "target_commitish": "somecommithash",
                "name": "SomeProduct v1.0.0",
                "draft": False,
                "prerelease": False,
            },
        ),
        (
            False,
            {
                "tag_name": "v1.0.0",
                "name": "SomeProduct v1.0.0",
                "draft": False,
                "prerelease": False,
            },
        ),
    ),
)
def test_get_github_release_kwargs(release_config, include_target_commitish, expected_result):
    assert github._get_github_release_kwargs(release_config, include_target_commitish) == expected_result


@pytest.mark.parametrize("release, expects_body", (("release_config", False), ("release_config_with_body", True)))
def test_get_github_release_kwargs_body(release, expects_body, request):
    kwargs = github._get_github_release_kwargs(request.getfixturevalue(release))
    assert ("body" in kwargs) == expects_body


@pytest.mark.asyncio
@pytest.mark.parametrize("update_release, expected_edit_calls", ((False, 0), (True, 1)))
async def test_update_release_if_needed(monkeypatch, release_config_with_body, update_release, expected_edit_calls):
    client = MagicMock(update_release=AsyncMock())
    monkeypatch.setattr(github, "_does_release_need_to_be_updated", lambda *args: update_release)

    await github._update_release_if_needed(client, _release(id=42), release_config_with_body)
    assert client.update_release.await_count == expected_edit_calls
    if update_release:
        client.update_release.assert_awaited_once_with(42, tag_name="v1.0.0", name="SomeProduct v1.0.0", draft=False, prerelease=False, body="Some body")


@pytest.mark.parametrize(
    "existing_release, expected_result",
    (
        (_release(), False),
        (_release(tag_name="v1.0.1"), True),
        (_release(name="AnotherProduct v1.0.0"), True),
        (_release(prerelease=True), True),
        # We don't want to update target_commitish otherwise it breaks CoT
        (_release(target_commitish="somegithash"), False),
        (_release(body="once told me"), True),
    ),
)
def test_does_release_need_to_be_updated(release_config_with_body, existing_release, expected_result):
    assert github._does_release_need_to_be_updated(existing_release, release_config_with_body) == expected_result


@pytest.mark.asyncio
async def test_upload_artifacts_if_needed(monkeypatch):
    client = MagicMock(get_release_assets=AsyncMock(return_value=[_artifact(), _artifact(name="Target 2.apk")]))
    release_config = {"artifacts": [{"name": "Target 1.apk"}, {"name": "Target 2.apk"}]}
    upload_call_counter = _create_async_mock(monkeypatch, "_upload_artifact_if_needed", max_calls=2)

    await github._upload_artifacts_if_needed(client, _release(id=42), release_config)
    client.get_release_assets.assert_awaited_once_with(42)
    assert next(upload_call_counter) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "artifact_exists, update_artifact, expected_delete_calls, expected_upload_calls",
    ((False, False, 0, 1), (False, True, 0, 1), (True, False, 0, 0), (True, True, 1, 1)),
)
async def test_upload_artifact_if_needed(monkeypatch, artifact_exists, update_artifact, expected_delete_calls, expected_upload_calls):
    client = MagicMock(delete_release_asset=AsyncMock(), upload_release_asset=AsyncMock())
    existing_release = _release()
    artifact = {"name": "Target 1.apk", "local_path": "/some/path/target.apk", "content_type": "application/vnd.android.package-archive"}

    def _dummy_get_artifact(*args):
        if artifact_exists:
            return _artifact(id=11)
        raise ValueError("")

    monkeypatch.setattr(github, "_get_existing_artifact", _dummy_get_artifact)

    async def _dummy_artifact_reupload(*args):
        return update_artifact

    monkeypatch.setattr(github, "_does_existing_artifact_need_to_be_reuploaded", _dummy_artifact_reupload)

    await github._upload_artifact_if_needed(client, existing_release, [_artifact()], artifact)
    assert client.delete_release_asset.await_count == expected_delete_calls
    assert client.upload_release_asset.await_count == expected_upload_calls
    if expected_delete_calls:
        client.delete_release_asset.assert_awaited_once_with(11)
    if expected_upload_calls:
        client.upload_release_asset.assert_awaited_once_with(
            existing_release, "Target 1.apk", "/some/path/target.apk", "application/vnd.android.package-archive"
        )


@pytest.mark.parametrize(
    "existing_artifacts, target_artifact, expectation, expected_result",
    (
        ([_artifact()], {"name": "Target 1.apk"}, does_not_raise(), _artifact()),
        ([_artifact(), _artifact(name="Target 2.apk")], {"name": "Target 2.apk"}, does_not_raise(), _artifact(name="Target 2.apk")),
        ([_artifact()], {"name": "Target 2.apk"}, pytest.raises(ValueError), None),
        ([_artifact(), _artifact()], {"name": "Target 1.apk"}, pytest.raises(ValueError), None),
    ),
)
def test_get_existing_artifact(existing_artifacts, target_artifact, expectation, expected_result):
    with expectation:
        assert github._get_existing_artifact(existing_artifacts, target_artifact) == expected_result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "existing_artifact, target_artifact, artifact_exists, expected_result",
    (
        (_artifact(), {"content_type": "application/vnd.android.package-archive", "name": "Target 1.apk", "size": 9000}, True, False),
        (_artifact(content_type="text/plain"), {"content_type": "application/vnd.android.package-archive", "name": "Target 1.apk", "size": 9000}, True, True),
        (_artifact(size=1), {"content_type": "application/vnd.android.package-archive", "name": "Target 1.apk", "size": 9000}, True, True),
        (_artifact(), {"content_type": "application/vnd.android.package-archive", "name": "Target 1.apk", "size": 9000}, False, True),
    ),
)
async def test_does_existing_artifact_need_to_be_reuploaded(monkeypatch, existing_artifact, target_artifact, artifact_exists, expected_result):
    http_response = MagicMock()
    http_response.status = 200 if artifact_exists else 404

    @asynccontextmanager
    async def _dummy_http_get(*args, **kwargs):
        yield http_response

    @asynccontextmanager
    async def _dummy_http_client(*args, **kwargs):
        client_dummy = MagicMock()
        client_dummy.get = _dummy_http_get
        yield client_dummy

    monkeypatch.setattr(github, "RetryClient", _dummy_http_client)
    assert await github._does_existing_artifact_need_to_be_reuploaded(existing_artifact, target_artifact) == expected_result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "update_release, update_artifact, expectation",
    (
        (False, False, does_not_raise()),
        (True, False, pytest.raises(TaskError)),
        (False, True, pytest.raises(TaskError)),
    ),
)
async def test_check_final_state_of_release(monkeypatch, update_release, update_artifact, expectation):
    client = MagicMock(get_release_assets=AsyncMock(return_value=[]))
    monkeypatch.setattr(github, "_does_release_need_to_be_updated", lambda *args: update_release)
    monkeypatch.setattr(github, "_get_existing_artifact", lambda *args: {})

    async def _dummy_artifact_reupload(*args, **kwargs):
        return update_artifact

    monkeypatch.setattr(github, "_does_existing_artifact_need_to_be_reuploaded", _dummy_artifact_reupload)

    release_config = {"artifacts": [{"name": "some_artifact"}]}
    with expectation:
        await github._check_final_state_of_release(client, _release(), release_config)
