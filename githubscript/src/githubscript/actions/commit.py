"""Commit artifact contents to a GitHub repository."""

import logging

from githubscript.actions import get_github_client

log = logging.getLogger(__name__)

# The GitHub App, as registered in Taskcluster.
GITHUB_APP = "write"
GITHUB_APP_PERMISSIONS = {"contents": "write"}


async def commit(config, commit_config):
    if not commit_config["contact_github"]:
        log.info(
            "Would commit to %s/%s on %s: message=%r additions=%s deletions=%s",
            commit_config["github_owner"],
            commit_config["github_repo_name"],
            commit_config["branch"],
            commit_config["message"],
            list(commit_config["additions"]),
            commit_config["deletions"],
        )
        return
    async with get_github_client(config, commit_config["github_owner"], commit_config["github_repo_name"], GITHUB_APP, GITHUB_APP_PERMISSIONS) as client:
        await client.commit(commit_config["branch"], commit_config["message"], commit_config["additions"], commit_config["deletions"])
