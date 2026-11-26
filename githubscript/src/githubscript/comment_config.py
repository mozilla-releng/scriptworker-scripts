"""Prepare comments on GitHub issues and pull requests."""

from githubscript.release_config import get_repo


def get_comment_config(product_config, task_payload, project):
    owner, repo = get_repo(product_config, task_payload, project)
    return {
        "contact_github": product_config["contact_github"],
        "github_owner": owner,
        "github_repo_name": repo,
        "issue_number": task_payload["issueNumber"],
        "body": task_payload["body"],
    }
