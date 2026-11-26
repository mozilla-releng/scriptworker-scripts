import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
import taskcluster.aio
from scriptworker_client.client import verify_json_schema
from scriptworker_client.exceptions import TaskVerificationError
from yarl import URL

import githubscript.actions.commit
import githubscript.actions.release
from githubscript.script import main


@pytest.fixture
def project():
    return "mozilla-mobile/reference-browser"


@pytest.fixture
def config():
    return {
        "github_projects": {
            "mozilla-mobile/reference-browser": {
                "allowed_actions": ["release"],
                "github_token": "SOME_TOKEN",
                "contact_github": True,
            },
            "reference-browser": {
                "allowed_actions": ["release"],
                "github_token": "SOME_TOKEN",
                "github_owner": "mozilla-mobile",
                "github_repo_name": "reference-browser",
                "contact_github": True,
            },
        },
        "taskcluster_scope_prefixes": ["project:mobile:reference-browser:releng:github:"],
        "taskcluster_root_url": "https://taskcluster.example.com",
        "taskcluster_client_id": "worker-client",
        "taskcluster_access_token": "worker-access-token",
        "verbose": True,
    }


@pytest.fixture
def task(project):
    return {
        "dependencies": ["dependency-task-id"],
        "scopes": [f"project:mobile:reference-browser:releng:github:project:{project}", "project:mobile:reference-browser:releng:github:action:release"],
        "payload": {
            "artifactMap": [
                {
                    "paths": {
                        "public/build/arm64-v8a/geckoBeta/target.apk": {"destinations": ["firefox_preview_v5.2_arm64.apk"]},
                        "public/build/x86_64/geckoBeta/target.apk": {"destinations": ["firefox_preview_v5.2_x86_64.apk"]},
                    }
                }
            ],
            "gitTag": "v5.2.0",
            "gitRevision": "b94cfdf06be2be4b5a3c83ab4095eb2ecde7ba71",
            "isPrerelease": False,
            "releaseName": "Firefox 5.2",
            "upstreamArtifacts": [
                {
                    "paths": ["public/build/arm64-v8a/geckoBeta/target.apk", "public/build/x86_64/geckoBeta/target.apk"],
                    "taskId": "dependency-task-id",
                    "taskType": "signing",
                }
            ],
        },
    }


API_URL = "https://api.github.com/repos/mozilla-mobile/reference-browser"
RELEASE_URL = f"{API_URL}/releases/tags/v5.2.0"
ASSETS_URL = f"{API_URL}/releases/1/assets?page=1&per_page=100"
UPLOAD_URL = "https://uploads.github.com/repos/mozilla-mobile/reference-browser/releases/1/assets"
ASSET_NAMES = ("firefox_preview_v5.2_arm64.apk", "firefox_preview_v5.2_x86_64.apk")


def _release_payload(**kwargs):
    return {
        "id": 1,
        "tag_name": "v5.2.0",
        "target_commitish": "release/v5.2.0",
        "name": "Firefox 5.2",
        "body": None,
        "prerelease": False,
        "upload_url": f"{UPLOAD_URL}{{?name,label}}",
        **kwargs,
    }


def _assets_payload():
    return [
        {
            "id": i,
            "name": name,
            "content_type": "application/vnd.android.package-archive",
            "size": 9,
            "browser_download_url": f"https://github.com/download/{name}",
        }
        for i, name in enumerate(ASSET_NAMES)
    ]


def _mock_uploads(aioresponses):
    for name in ASSET_NAMES:
        aioresponses.post(f"{UPLOAD_URL}?name={name}", status=201, payload={"id": 100, "name": name})


def _requests(aioresponses, method, url):
    return aioresponses.requests.get((method, URL(url)), [])


@asynccontextmanager
async def _RetryClientMock(*args, **kwargs):
    client_mock = MagicMock()

    @asynccontextmanager
    async def get_mock(*args, **kwargs):
        response_mock = MagicMock(status=200)
        yield response_mock

    client_mock.get = get_mock
    yield client_mock


@pytest.fixture
def retry_client_mock(monkeypatch):
    monkeypatch.setattr(githubscript.actions.release, "RetryClient", _RetryClientMock)


@pytest.fixture
def scriptworker_config(tmp_path, config, task):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    config["work_dir"] = str(work_dir)

    config_path = tmp_path / "config.json"
    with open(config_path, "w") as config_file:
        json.dump(config, config_file)

    with open(work_dir / "task.json", "w") as task_file:
        json.dump(task, task_file)

    for arch in ("arm64-v8a", "x86_64"):
        dir = work_dir / "cot/dependency-task-id/public/build" / arch / "geckoBeta"
        dir.mkdir(parents=True)
        file_path = dir / "target.apk"
        with open(file_path, "wb") as f:
            f.write(b"some data")

    yield config_path


@pytest.mark.parametrize("project", ("mozilla-mobile/reference-browser", "reference-browser"))
def test_main_create_release(aioresponses, retry_client_mock, scriptworker_config):
    aioresponses.get(RELEASE_URL, status=404, payload={"message": "Not Found"})
    aioresponses.post(f"{API_URL}/releases", status=201, payload=_release_payload())
    aioresponses.get(RELEASE_URL, status=200, payload=_release_payload())
    aioresponses.get(ASSETS_URL, status=200, payload=[])
    _mock_uploads(aioresponses)
    aioresponses.get(RELEASE_URL, status=200, payload=_release_payload())
    aioresponses.get(ASSETS_URL, status=200, payload=_assets_payload())

    main(config_path=scriptworker_config)

    (create_request,) = _requests(aioresponses, "POST", f"{API_URL}/releases")
    assert json.loads(create_request.kwargs["data"]) == {
        "tag_name": "v5.2.0",
        "name": "Firefox 5.2",
        "draft": False,
        "prerelease": False,
        "target_commitish": "b94cfdf06be2be4b5a3c83ab4095eb2ecde7ba71",
    }
    assert not _requests(aioresponses, "PATCH", f"{API_URL}/releases/1")
    for name in ASSET_NAMES:
        (upload_request,) = _requests(aioresponses, "POST", f"{UPLOAD_URL}?name={name}")
        assert upload_request.kwargs["headers"]["Authorization"] == "Bearer SOME_TOKEN"
        assert upload_request.kwargs["headers"]["Content-Type"] == "application/vnd.android.package-archive"


def test_main_update_release(aioresponses, retry_client_mock, scriptworker_config):
    aioresponses.get(RELEASE_URL, status=200, payload=_release_payload(name="Firefox Preview 5.2"))
    aioresponses.patch(f"{API_URL}/releases/1", status=200, payload=_release_payload())
    aioresponses.get(RELEASE_URL, status=200, payload=_release_payload())
    aioresponses.get(ASSETS_URL, status=200, payload=[])
    _mock_uploads(aioresponses)
    aioresponses.get(RELEASE_URL, status=200, payload=_release_payload())
    aioresponses.get(ASSETS_URL, status=200, payload=_assets_payload())

    main(config_path=scriptworker_config)

    assert not _requests(aioresponses, "POST", f"{API_URL}/releases")
    (update_request,) = _requests(aioresponses, "PATCH", f"{API_URL}/releases/1")
    assert json.loads(update_request.kwargs["data"]) == {"tag_name": "v5.2.0", "name": "Firefox 5.2", "draft": False, "prerelease": False}
    for name in ASSET_NAMES:
        assert len(_requests(aioresponses, "POST", f"{UPLOAD_URL}?name={name}")) == 1


def test_main_existing_release_with_assets(aioresponses, retry_client_mock, scriptworker_config):
    for _ in range(3):
        aioresponses.get(RELEASE_URL, status=200, payload=_release_payload())
    for _ in range(2):
        aioresponses.get(ASSETS_URL, status=200, payload=_assets_payload())

    main(config_path=scriptworker_config)

    assert not _requests(aioresponses, "POST", f"{API_URL}/releases")
    assert not _requests(aioresponses, "PATCH", f"{API_URL}/releases/1")
    for name in ASSET_NAMES:
        assert not _requests(aioresponses, "POST", f"{UPLOAD_URL}?name={name}")


def test_main_github_app_token(monkeypatch, aioresponses, retry_client_mock, project, config, scriptworker_config, caplog):
    config["work_dir"] = json.loads(scriptworker_config.read_text())["work_dir"]
    config["github_projects"][project].pop("github_token")
    scriptworker_config.write_text(json.dumps(config))
    expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    tc_auth = MagicMock(githubRepoToken=AsyncMock(return_value={"token": "installation-token", "expires": expires}))
    tc_auth_constructor = MagicMock(return_value=tc_auth)
    monkeypatch.setattr(taskcluster.aio, "Auth", tc_auth_constructor)
    for _ in range(3):
        aioresponses.get(RELEASE_URL, status=200, payload=_release_payload())
    aioresponses.get(ASSETS_URL, status=200, payload=[])
    _mock_uploads(aioresponses)
    aioresponses.get(ASSETS_URL, status=200, payload=_assets_payload())

    main(config_path=scriptworker_config)

    tc_auth_constructor.assert_called_once_with(
        {"rootUrl": "https://taskcluster.example.com", "credentials": {"clientId": "worker-client", "accessToken": "worker-access-token"}}
    )
    tc_auth.githubRepoToken.assert_awaited_once_with("write", "mozilla-mobile", {"repositories": ["reference-browser"], "permissions": {"contents": "write"}})
    for name in ASSET_NAMES:
        (upload_request,) = _requests(aioresponses, "POST", f"{UPLOAD_URL}?name={name}")
        assert upload_request.kwargs["headers"]["Authorization"] == "Bearer installation-token"
    assert "installation-token" not in caplog.text


def test_main_contact_github_disabled(aioresponses, project, config, scriptworker_config):
    config["github_projects"][project]["contact_github"] = False
    config["work_dir"] = json.loads(scriptworker_config.read_text())["work_dir"]
    scriptworker_config.write_text(json.dumps(config))

    main(config_path=scriptworker_config)

    assert not aioresponses.requests


def test_integration_task_schema(task, task_schema):
    verify_json_schema(task, task_schema)


def test_main_rejects_invalid_payload(aioresponses, scriptworker_config, caplog):
    task_path = scriptworker_config.parent / "work" / "task.json"
    task = json.loads(task_path.read_text())
    del task["payload"]["gitTag"]
    task_path.write_text(json.dumps(task))
    with pytest.raises(SystemExit) as exc:
        main(config_path=scriptworker_config)
    assert exc.value.code != 0
    assert "gitTag" in caplog.text
    assert not aioresponses.requests


def test_main_commit(monkeypatch, project, scriptworker_config, caplog):
    config = json.loads(scriptworker_config.read_text())
    config["github_projects"][project].update(allowed_actions=["commit"], allowed_branches=["main"])
    scriptworker_config.write_text(json.dumps(config))
    task_path = scriptworker_config.parent / "work/task.json"
    task = json.loads(task_path.read_text())
    task["scopes"][1] = task["scopes"][1].replace("action:release", "action:commit")
    task["scopes"] += ["project:mobile:reference-browser:releng:github:path:version.txt", "project:mobile:reference-browser:releng:github:path:l10n/*"]
    source = task["payload"]["upstreamArtifacts"][0]["paths"][0]
    task["payload"] = {
        "branch": "main",
        "commitMessage": "Update\n\nBody",
        "deletions": ["l10n/old.txt"],
        "upstreamArtifacts": [{"taskId": "dependency-task-id", "taskType": "build", "paths": [source]}],
        "artifactMap": [{"paths": {source: {"destinations": ["version.txt"]}}}],
    }
    task_path.write_text(json.dumps(task))
    client = AsyncMock()
    constructor = MagicMock(return_value=client)
    monkeypatch.setattr(githubscript.actions, "GithubClient", constructor)
    main(config_path=scriptworker_config)
    constructor.assert_called_once_with(
        "mozilla-mobile",
        "reference-browser",
        "write",
        {"contents": "write"},
        {"rootUrl": "https://taskcluster.example.com", "credentials": {"clientId": "worker-client", "accessToken": "worker-access-token"}},
    )
    client.__aenter__.return_value.commit.assert_awaited_once_with("main", "Update\n\nBody", {"version.txt": b"some data"}, ["l10n/old.txt"])


def test_main_comment(monkeypatch, project, scriptworker_config):
    config = json.loads(scriptworker_config.read_text())
    config["github_projects"][project]["allowed_actions"] = ["comment"]
    scriptworker_config.write_text(json.dumps(config))
    task_path = scriptworker_config.parent / "work/task.json"
    task = json.loads(task_path.read_text())
    task["scopes"][1] = task["scopes"][1].replace("action:release", "action:comment")
    task["payload"] = {"issueNumber": 42, "body": "Release 5.2.0 has shipped."}
    task_path.write_text(json.dumps(task))
    client = AsyncMock()
    constructor = MagicMock(return_value=client)
    monkeypatch.setattr(githubscript.actions, "GithubClient", constructor)
    main(config_path=scriptworker_config)
    constructor.assert_called_once_with(
        "mozilla-mobile",
        "reference-browser",
        "comment",
        {"issues": "write"},
        {"rootUrl": "https://taskcluster.example.com", "credentials": {"clientId": "worker-client", "accessToken": "worker-access-token"}},
    )
    client.__aenter__.return_value.create_issue_comment.assert_awaited_once_with(42, "Release 5.2.0 has shipped.")
