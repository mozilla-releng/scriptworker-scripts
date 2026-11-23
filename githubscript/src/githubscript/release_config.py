import logging
import os
from mimetypes import guess_type

from scriptworker_client.exceptions import TaskVerificationError
from scriptworker_client.utils import get_artifact_path, get_single_item_from_sequence

log = logging.getLogger(__name__)


def get_repo(product_config, task_payload, project):
    """Return the owner and name of the repository ``project`` refers to.

    ``project`` comes from the task's project scope and should be of the form
    ``<owner>/<repo>``. The payload's ``githubOwner`` and ``githubRepoName``
    are deprecated and ignored.

    For backwards compatibility, a ``project`` without a ``/`` is looked up
    in ``product_config``'s ``github_owner`` and ``github_repo_name``. This is
    deprecated.
    """
    if "/" not in project:
        log.warning(f'Project "{project}" is deprecated; use a project scope of the form "<owner>/<repo>" instead.')
        if not product_config.get("github_owner", ""):
            raise TaskVerificationError("missing github_owner from config")
        if not product_config.get("github_repo_name", ""):
            raise TaskVerificationError("missing github_repo_name from config")
        owner = product_config["github_owner"]
        repo_name = product_config["github_repo_name"]
    else:
        owner, _, repo_name = project.partition("/")
        if not owner or not repo_name or "/" in repo_name:
            raise TaskVerificationError(f'Project "{project}" is not of the form "<owner>/<repo>"')

    if "githubOwner" in task_payload or "githubRepoName" in task_payload:
        log.warning(f"Ignoring deprecated githubOwner/githubRepoName in payload. Using {owner}/{repo_name} from the project scope instead")

    return owner, repo_name


def get_release_config(product_config, task_payload, config, project):
    owner, repo_name = get_repo(product_config, task_payload, project)

    return {
        "artifacts": _get_artifacts(task_payload, config),
        "contact_github": product_config["contact_github"],
        "git_revision": task_payload["gitRevision"],
        "git_tag": task_payload["gitTag"],
        "github_owner": owner,
        "github_repo_name": repo_name,
        "github_token": product_config.get("github_token"),
        "is_prerelease": task_payload["isPrerelease"],
        "release_name": task_payload["releaseName"],
        "release_body": task_payload.get("releaseBody"),
    }


def _get_artifacts(task_payload, config):
    artifacts = []

    for upstream_artifact_definition in task_payload["upstreamArtifacts"]:
        task_id = upstream_artifact_definition["taskId"]
        for taskcluster_path in upstream_artifact_definition["paths"]:
            local_path = get_artifact_path(task_id, taskcluster_path, work_dir=config["work_dir"])
            target_path = _find_target_path(taskcluster_path, task_payload["artifactMap"])

            artifacts.append({"content_type": guess_type(local_path)[0], "local_path": local_path, "name": target_path, "size": os.path.getsize(local_path)})

    return artifacts


def _find_target_path(taskcluster_path, artifact_map):
    target_path = None
    for map_ in artifact_map:
        if taskcluster_path in map_["paths"]:
            destinations = map_["paths"][taskcluster_path]["destinations"]
            candidate_destination = get_single_item_from_sequence(
                sequence=destinations,
                condition=lambda _: True,
                ErrorClass=TaskVerificationError,
                no_item_error_message=f'Path "{taskcluster_path}" has no destination defined',
                too_many_item_error_message=f'Path "{taskcluster_path}" has too many destinations',
            )

            if target_path is not None:
                raise TaskVerificationError(
                    f'Path "{taskcluster_path}" was already defined elsewhere in `artifactMap`. '
                    f"Previous value: {target_path}. New value: {candidate_destination}"
                )

            target_path = candidate_destination

    if target_path is None:
        raise TaskVerificationError(f'Path "{taskcluster_path}" is not present in artifactMap')

    return target_path
