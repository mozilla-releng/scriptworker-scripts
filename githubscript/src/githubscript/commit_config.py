"""Validate and prepare repository commits from upstream artifacts."""

import posixpath
from fnmatch import fnmatchcase
from pathlib import Path

from scriptworker_client.exceptions import TaskVerificationError
from scriptworker_client.utils import get_artifact_path

from githubscript.release_config import _find_target_path, get_repo


def _normalize_path(path):
    if posixpath.isabs(path) or ".." in path.split("/"):
        raise TaskVerificationError(f"Invalid repository path: {path}")
    normalized = posixpath.normpath(path)
    if normalized == ".":
        raise TaskVerificationError(f"Invalid repository path: {path}")
    return normalized


def _path_matches(path, pattern):
    if pattern.endswith("*"):
        return path.startswith(pattern[:-1])
    return path == pattern


def get_commit_config(product_config, task_payload, config, project, allowed_paths):
    owner, repo = get_repo(product_config, task_payload, project)

    branch = task_payload["branch"]
    if not any(fnmatchcase(branch, pattern) for pattern in product_config.get("allowed_branches", [])):
        raise TaskVerificationError(f"Branch is not allowed: {branch}")

    sources = {}
    for artifact in task_payload["upstreamArtifacts"]:
        for path in artifact["paths"]:
            destination = _normalize_path(_find_target_path(path, task_payload["artifactMap"]))
            sources[destination] = get_artifact_path(artifact["taskId"], path, work_dir=config["work_dir"])
    deletions = [_normalize_path(path) for path in task_payload.get("deletions", [])]
    offending = sorted({path for path in [*sources, *deletions] if not any(_path_matches(path, pattern) for pattern in allowed_paths)})
    if offending:
        raise TaskVerificationError(f"Task scopes don't allow modifying repository paths: {', '.join(offending)}")

    return {
        "contact_github": product_config["contact_github"],
        "github_owner": owner,
        "github_repo_name": repo,
        "branch": branch,
        "message": task_payload["commitMessage"],
        "additions": {destination: Path(source).read_bytes() for destination, source in sources.items()},
        "deletions": deletions,
    }
