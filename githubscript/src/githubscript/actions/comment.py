"""Comment on a GitHub issue or pull request."""

import logging

from githubscript.actions import get_github_client

log = logging.getLogger(__name__)

# The GitHub App, as registered in Taskcluster.
GITHUB_APP = "comment"
GITHUB_APP_PERMISSIONS = {"issues": "write"}


async def comment(config, comment_config):
    owner = comment_config["github_owner"]
    repo = comment_config["github_repo_name"]
    issue_number = comment_config["issue_number"]
    if not comment_config["contact_github"]:
        log.info("Would comment on %s/%s#%s: %r", owner, repo, issue_number, comment_config["body"])
        return
    async with get_github_client(config, owner, repo, GITHUB_APP, GITHUB_APP_PERMISSIONS) as client:
        await client.create_issue_comment(issue_number, comment_config["body"])
    log.info("Commented on %s/%s#%s", owner, repo, issue_number)
