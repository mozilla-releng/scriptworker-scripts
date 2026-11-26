from unittest.mock import AsyncMock, MagicMock

import pytest

import githubscript.actions.commit as commit_module


@pytest.mark.asyncio
@pytest.mark.parametrize("contact", [True, False])
async def test_commit(monkeypatch, contact, caplog):
    plan = {
        "contact_github": contact,
        "github_owner": "owner",
        "github_repo_name": "repo",
        "branch": "main",
        "message": "Update\n\nBody",
        "additions": {"version.txt": b"\xff"},
        "deletions": ["old.txt"],
    }
    client = AsyncMock()
    constructor = MagicMock(return_value=client)
    monkeypatch.setattr(commit_module, "get_github_client", constructor)
    caplog.set_level("INFO")
    await commit_module.commit({"some": "config"}, plan)
    if contact:
        constructor.assert_called_once_with({"some": "config"}, "owner", "repo", "write", {"contents": "write"})
        client.__aenter__.return_value.commit.assert_awaited_once_with("main", "Update\n\nBody", {"version.txt": b"\xff"}, ["old.txt"])
        client.__aexit__.assert_awaited_once()
    else:
        constructor.assert_not_called()
        assert "version.txt" in caplog.text
