#!/usr/bin/env python3
"""Github main script"""

import logging
import os

from scriptworker_client.client import sync_main
from scriptworker_client.exceptions import TaskError, TaskVerificationError

from githubscript.github import release
from githubscript.release_config import get_release_config
from githubscript.task import check_action_is_allowed, extract_common_scope_prefix, get_action, get_github_project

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
    release_config = get_release_config(project_config, task["payload"], config, project)

    contact_github = bool(release_config.get("contact_github"))
    _warn_contact_github(contact_github)

    if action == "release":
        await release(config, release_config)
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
        "schema_file": os.path.join(os.path.dirname(__file__), "data", "github_task_schema.json"),
    }


def main(config_path=None):
    sync_main(async_main, config_path=config_path, default_config=get_default_config())


__name__ == "__main__" and main()
