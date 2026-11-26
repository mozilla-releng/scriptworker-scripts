#!/usr/bin/env python3
"""Github main script"""

import logging
import os

from scriptworker_client.client import sync_main, verify_task_schema
from scriptworker_client.exceptions import TaskError, TaskVerificationError

from githubscript.actions.comment import comment
from githubscript.actions.commit import commit
from githubscript.actions.release import release
from githubscript.comment_config import get_comment_config
from githubscript.commit_config import get_commit_config
from githubscript.release_config import get_release_config
from githubscript.task import check_action_is_allowed, extract_common_scope_prefix, get_action, get_allowed_paths, get_github_project

log = logging.getLogger(__name__)


async def async_main(config, task):
    prefix = extract_common_scope_prefix(config, task)
    project = get_github_project(task, prefix)

    projects = config["github_projects"].keys()
    if project in projects:
        project_config = config["github_projects"][project]
    else:
        project_config = None
        for p in projects:
            if not p.endswith("*"):
                continue
            cleaned = p.rstrip("*")
            if project.startswith(cleaned):
                if project_config is not None:
                    raise TaskError(f'project "{project}" matches multiple configs in "{list(projects)}"')
                project_config = config["github_projects"][p]

        if project_config is None:
            raise TaskVerificationError(f'project "{project}" does not match any config in "{list(projects)}"')

    action = get_action(task, prefix)
    check_action_is_allowed(project_config, action)
    verify_task_schema(config, task, schema_key=f"schema_files.{action}")

    if action == "release":
        release_config = get_release_config(project_config, task["payload"], config, project)
        _warn_contact_github(bool(release_config.get("contact_github")))
        await release(config, release_config)
    elif action == "commit":
        commit_config = get_commit_config(project_config, task["payload"], config, project, get_allowed_paths(task, prefix))
        _warn_contact_github(bool(commit_config.get("contact_github")))
        await commit(config, commit_config)
    elif action == "comment":
        comment_config = get_comment_config(project_config, task["payload"], project)
        _warn_contact_github(bool(comment_config.get("contact_github")))
        await comment(config, comment_config)
    else:
        raise NotImplementedError(f'Action "{action}" is not supported')

    log.info("Done!")


def _warn_contact_github(contact_github):
    if not contact_github:
        log.warning("This githubscript instance is not allowed to talk to Github.")


def get_default_config():
    cwd = os.getcwd()
    parent_dir = os.path.dirname(cwd)

    return {
        "work_dir": os.path.join(parent_dir, "work_dir"),
        "verbose": False,
        "schema_files": {action: os.path.join(os.path.dirname(__file__), "data", f"{action}_task_schema.json") for action in ("release", "commit", "comment")},
    }


def main(config_path=None):
    sync_main(async_main, config_path=config_path, default_config=get_default_config(), should_verify_task=False)


__name__ == "__main__" and main()
