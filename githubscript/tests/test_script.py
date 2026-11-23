import os
from contextlib import nullcontext as does_not_raise
from unittest.mock import MagicMock

import pytest
from scriptworker_client.exceptions import TaskError, TaskVerificationError

import githubscript.script as script


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action, expectation",
    (
        ("release", does_not_raise()),
        ("non-existing", pytest.raises(NotImplementedError)),
    ),
)
async def test_async_main(monkeypatch, action, expectation):
    config = {"contact_github": "true", "github_projects": {"myproject": {"allowed_actions": ["release"]}}}
    task = {"payload": {}}
    monkeypatch.setattr(script, "extract_common_scope_prefix", lambda *args: "some:prefix:")
    monkeypatch.setattr(script, "get_github_project", lambda *args: "myproject")
    release_config_mock = MagicMock(return_value={"release": "config"})
    monkeypatch.setattr(script, "get_release_config", release_config_mock)
    monkeypatch.setattr(script, "get_action", lambda *args: action)
    monkeypatch.setattr(script, "check_action_is_allowed", lambda *args: None)

    async def _dummy_release(config_, release_config):
        assert config_ is config
        assert release_config == {"release": "config"}

    monkeypatch.setattr(script, "release", _dummy_release)
    with expectation:
        await script.async_main(config, task)
    release_config_mock.assert_called_once_with(next(iter(config["github_projects"].values())), task["payload"], config, "myproject")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action, expectation",
    (
        ("release", does_not_raise()),
        ("non-existing", pytest.raises(NotImplementedError)),
    ),
)
async def test_async_main_partialmatch(monkeypatch, action, expectation):
    config = {"contact_github": "true", "github_projects": {"myproj*": {"allowed_actions": ["release"]}}}
    task = {"payload": {}}
    monkeypatch.setattr(script, "extract_common_scope_prefix", lambda *args: "some:prefix:")
    monkeypatch.setattr(script, "get_github_project", lambda *args: "myproject")
    release_config_mock = MagicMock(return_value={"release": "config"})
    monkeypatch.setattr(script, "get_release_config", release_config_mock)
    monkeypatch.setattr(script, "get_action", lambda *args: action)
    monkeypatch.setattr(script, "check_action_is_allowed", lambda *args: None)

    async def _dummy_release(config_, release_config):
        assert config_ is config
        assert release_config == {"release": "config"}

    monkeypatch.setattr(script, "release", _dummy_release)
    with expectation:
        await script.async_main(config, task)
    release_config_mock.assert_called_once_with(next(iter(config["github_projects"].values())), task["payload"], config, "myproject")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "github_projects, expectation",
    (
        ({}, pytest.raises(TaskVerificationError, match='project "myproject" does not match any config')),
        ({"otherproject": {}}, pytest.raises(TaskVerificationError, match='project "myproject" does not match any config')),
        ({"other*": {}}, pytest.raises(TaskVerificationError, match='project "myproject" does not match any config')),
        ({"my*": {}, "myproj*": {}}, pytest.raises(TaskError, match='project "myproject" matches multiple configs')),
    ),
)
async def test_async_main_project_config_errors(monkeypatch, github_projects, expectation):
    config = {"github_projects": github_projects}
    monkeypatch.setattr(script, "extract_common_scope_prefix", lambda *args: "some:prefix:")
    monkeypatch.setattr(script, "get_github_project", lambda *args: "myproject")
    with expectation:
        await script.async_main(config, {"payload": {}})


@pytest.mark.parametrize(
    "contact_github, expected_records, expected_text",
    (
        (False, 1, "This githubscript instance is not allowed to talk to Github."),
        (True, 0, None),
    ),
)
def test_warn_contact_github(caplog, monkeypatch, contact_github, expected_records, expected_text):
    script._warn_contact_github(contact_github)

    assert len(caplog.records) == expected_records
    if expected_records > 0:
        assert caplog.records[0].levelname == "WARNING"
        assert expected_text in caplog.text


def test_get_default_config():
    parent_dir = os.path.dirname(os.getcwd())
    assert script.get_default_config() == {
        "work_dir": os.path.join(parent_dir, "work_dir"),
        "verbose": False,
        "schema_file": os.path.join(os.path.dirname(script.__file__), "data", "github_task_schema.json"),
    }


def test_main(monkeypatch):
    sync_main_mock = MagicMock()
    monkeypatch.setattr(script, "sync_main", sync_main_mock)
    script.main()
    sync_main_mock.assert_called_once_with(script.async_main, config_path=None, default_config=script.get_default_config())


@pytest.mark.asyncio
@pytest.mark.parametrize("action_scopes", ([], ["github:action:forbidden"]))
async def test_async_main_checks_action_before_release_config(monkeypatch, action_scopes):
    config = {"github_projects": {"myproject": {"allowed_actions": ["release"]}}, "taskcluster_scope_prefixes": ["github:"]}
    task = {"scopes": ["github:project:myproject", *action_scopes], "payload": {}}
    release_config_mock = MagicMock()
    monkeypatch.setattr(script, "get_release_config", release_config_mock)
    with pytest.raises(TaskVerificationError):
        await script.async_main(config, task)
    release_config_mock.assert_not_called()
