from unittest.mock import AsyncMock, MagicMock

import githubscript.actions.comment as comment_module
import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize("contact", [True, False])
async def test_comment(monkeypatch, contact, caplog):
    comment_config = {
        "contact_github": contact,
        "github_owner": "owner",
        "github_repo_name": "repo",
        "issue_number": 42,
        "body": "Hello",
    }
    client = AsyncMock()
    get_github_client = MagicMock(return_value=client)
    monkeypatch.setattr(comment_module, "get_github_client", get_github_client)
    caplog.set_level("INFO")
    await comment_module.comment({"some": "config"}, comment_config)
    if contact:
        get_github_client.assert_called_once_with({"some": "config"}, "owner", "repo", "comment", {"issues": "write"})
        client.__aenter__.return_value.create_issue_comment.assert_awaited_once_with(42, "Hello")
        client.__aexit__.assert_awaited_once()
    else:
        get_github_client.assert_not_called()
        assert "Would comment on owner/repo#42" in caplog.text
