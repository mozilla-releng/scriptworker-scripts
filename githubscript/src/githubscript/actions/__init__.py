"""Actions githubscript can perform."""

from scriptworker_client.github_client import GithubClient

# The GitHub App, as registered in Taskcluster, used by all actions.
GITHUB_APP = "write"
GITHUB_APP_PERMISSIONS = {"contents": "write"}


def get_github_client(config, owner, repo):
    """Return a client authenticated with tokens requested using the worker's
    Taskcluster credentials. Tasks don't hold the scope needed to request
    tokens, so they can only write to GitHub through githubscript."""
    taskcluster_options = {
        "rootUrl": config["taskcluster_root_url"],
        "credentials": {"clientId": config["taskcluster_client_id"], "accessToken": config["taskcluster_access_token"]},
    }
    return GithubClient(owner, repo, GITHUB_APP, GITHUB_APP_PERMISSIONS, taskcluster_options)
