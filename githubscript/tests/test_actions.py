from unittest.mock import MagicMock

import githubscript.actions as actions


def test_get_github_client(monkeypatch):
    constructor = MagicMock()
    monkeypatch.setattr(actions, "GithubClient", constructor)
    config = {"taskcluster_root_url": "https://tc.example.com", "taskcluster_client_id": "worker", "taskcluster_access_token": "secret"}
    assert actions.get_github_client(config, "owner", "repo") is constructor.return_value
    constructor.assert_called_once_with(
        "owner",
        "repo",
        "write",
        {"contents": "write"},
        {"rootUrl": "https://tc.example.com", "credentials": {"clientId": "worker", "accessToken": "secret"}},
    )
