"""Actions githubscript can perform."""

from scriptworker_client.github_client import GithubClient


def get_github_client(config, owner, repo, app, permissions):
    """Return a client authenticated as ``app``, a GitHub App registered in
    Taskcluster, with tokens requested using the worker's Taskcluster
    credentials. Tasks don't hold the scope needed to request tokens, so they
    can only write to GitHub through githubscript."""
    taskcluster_options = {
        "rootUrl": config["taskcluster_root_url"],
        "credentials": {"clientId": config["taskcluster_client_id"], "accessToken": config["taskcluster_access_token"]},
    }
    return GithubClient(owner, repo, app, permissions, taskcluster_options)
