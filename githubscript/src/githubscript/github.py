import logging
from asyncio import ensure_future

from aiohttp_retry import ExponentialRetry, RetryClient
from scriptworker_client.exceptions import TaskError
from scriptworker_client.github_client import GithubClient
from scriptworker_client.utils import get_single_item_from_sequence, raise_future_exceptions

log = logging.getLogger(__name__)

# The GitHub App, as registered in Taskcluster, used to create releases.
GITHUB_APP = "write"
GITHUB_APP_PERMISSIONS = {"contents": "write"}


async def release(config, release_config):
    if not release_config["contact_github"]:
        log.warning('"contact_github" is set to False. No request to Github will be made')
        return

    # The token isn't needed anymore past this point. Let's take it out in order to avoid leaking
    # it in some debug logs.
    client = _get_github_client(config, release_config.pop("github_token", None), release_config["github_owner"], release_config["github_repo_name"])
    release_name = release_config["release_name"]
    git_tag = release_config["git_tag"]

    async with client:
        existing_release = await client.get_release_by_tag(git_tag)
        if existing_release:
            log.info(f"Release {release_name} already exists. Making sure it has the latest data...")
            await _update_release_if_needed(client, existing_release, release_config)
        else:
            log.info(f"Release {release_name} does not exist. Creating it...")
            await client.create_release(**_get_github_release_kwargs(release_config))

        log.info("Making sure the latest artifacts are present...")
        existing_release = await _get_release(client, git_tag)
        await _upload_artifacts_if_needed(client, existing_release, release_config)

        log.info("All artifacts have been uploaded. Making sure everything went fine...")
        existing_release = await _get_release(client, git_tag)
        await _check_final_state_of_release(client, existing_release, release_config)
    log.info("Everything is sane!")


def _get_github_client(config, github_token, owner, repo):
    if github_token:
        log.warning("Per-project GitHub tokens are deprecated; remove `github_token` to use the GitHub App instead.")
        return GithubClient.from_config({"token": github_token}, owner, repo)
    # Use the worker's Taskcluster credentials. Tasks don't hold the scope
    # needed to request tokens, so they can only write to GitHub through
    # githubscript.
    taskcluster_options = {
        "rootUrl": config["taskcluster_root_url"],
        "credentials": {"clientId": config["taskcluster_client_id"], "accessToken": config["taskcluster_access_token"]},
    }
    return GithubClient(owner, repo, GITHUB_APP, GITHUB_APP_PERMISSIONS, taskcluster_options)


async def _get_release(client, git_tag):
    existing_release = await client.get_release_by_tag(git_tag)
    if existing_release is None:
        raise TaskError(f'Release for tag "{git_tag}" not found')
    return existing_release


def _get_github_release_kwargs(release_config, include_target_commitish=True):
    release_kwargs = dict(
        tag_name=release_config["git_tag"],
        name=release_config["release_name"],
        draft=False,
        prerelease=release_config["is_prerelease"],
    )

    if release_config["release_body"] is not None:
        release_kwargs["body"] = release_config["release_body"]

    if include_target_commitish:
        release_kwargs["target_commitish"] = release_config["git_revision"]

    return release_kwargs


async def _update_release_if_needed(client, existing_release, release_config):
    if not _does_release_need_to_be_updated(existing_release, release_config):
        log.info("Existing release already has the right data. Nothing to do.")
        return

    log.info("Existing release will be updated.")
    # XXX We don't include the `target_commitish` because we're likely dealing with a Github release which
    # likely built off git branches. See comment in _does_release_need_to_be_updated(), for more details.
    await client.update_release(existing_release["id"], **_get_github_release_kwargs(release_config, include_target_commitish=False))


def _does_release_need_to_be_updated(existing_release, release_config):
    OPTIONAL_FIELDS = ("release_body",)
    should_release_be_updated = False
    for config_field, github_field in (
        # XXX `git_revision` and `target_commitish` are ignored because a github release is usually
        # built off a git branch. Updating `target_commitish` to a revision is indeed more secure,
        # but breaks Chain of Trust. To be more explicit: Any task that runs after an updated
        # `target_commitish` won't pass CoT. There is no way to make CoT more flexible because the
        # Github API doesn't expose both the branch and the commit hash on its Github release
        # enpoint and event.
        ("git_tag", "tag_name"),
        ("release_body", "body"),
        ("release_name", "name"),
        ("is_prerelease", "prerelease"),
    ):
        target_value = release_config[config_field]
        if target_value is None and config_field in OPTIONAL_FIELDS:
            continue
        existing_value = existing_release.get(github_field)
        if target_value != existing_value:
            log.info(f'Field "{config_field}" differ. Expected: {target_value}. Got: {existing_value}')
            should_release_be_updated = True

    return should_release_be_updated


async def _upload_artifacts_if_needed(client, existing_release, release_config):
    existing_artifacts = await client.get_release_assets(existing_release["id"])
    log.debug(f"Existing release has the following artifacts attached: {[artifact['name'] for artifact in existing_artifacts]}")

    coroutines = [ensure_future(_upload_artifact_if_needed(client, existing_release, existing_artifacts, artifact)) for artifact in release_config["artifacts"]]
    await raise_future_exceptions(coroutines)


async def _upload_artifact_if_needed(client, existing_release, existing_artifacts, artifact):
    artifact_name = artifact["name"]
    try:
        existing_artifact = _get_existing_artifact(existing_artifacts, artifact)
        if await _does_existing_artifact_need_to_be_reuploaded(existing_artifact, artifact):
            # XXX Updating releases only changes the metadata
            # https://developer.github.com/v3/repos/releases/#update-a-release-asset
            log.info(f'Artifact "{artifact_name}" exists but needs to be deleted and reuploaded. Doing so...')
            await client.delete_release_asset(existing_artifact["id"])
        else:
            log.info(f'Artifact "{artifact_name}" has already been correctly uploaded to this Github release. Nothing to do.')
            return
    except ValueError:
        log.info(f'Artifact "{artifact_name}" does not exist on Github. Uploading...')

    log.debug(f'Uploading artifact "{artifact_name}"...')
    await client.upload_release_asset(existing_release, artifact_name, artifact["local_path"], artifact["content_type"])


def _get_existing_artifact(existing_artifacts, target_artifact):
    return get_single_item_from_sequence(sequence=existing_artifacts, condition=lambda github_asset: github_asset["name"] == target_artifact["name"])


async def _does_existing_artifact_need_to_be_reuploaded(existing_artifact, target_artifact, retry_on_404=False):
    should_artifact_be_reuploaded = False

    artifact_name = target_artifact["name"]

    for field in ("size", "content_type"):
        target_value = target_artifact[field]
        existing_value = existing_artifact.get(field)
        if existing_value != target_value:
            log.info(f'Artifact "{artifact_name}" has its "{field}" differing. Expected: {target_value}. Got: {existing_value}')
            should_artifact_be_reuploaded = True

    # XXX For an unknown reason, Github sometimes fails to upload assets correctly. In this case:
    # the API does tell the artifact exists and has the expected size + content-type, but nothing
    # is displayed on the Web UI. Trying to download the URL exposed on the Web UI enables us to
    # catch this very issue.
    download_url = existing_artifact["browser_download_url"]
    # XXX A given release may be temporarilly 404 when it just got created
    retry_for_statuses = {404} if retry_on_404 else {}
    retry_options = ExponentialRetry(statuses=retry_for_statuses)
    async with RetryClient() as http_client:
        # XXX We cannot do simple HEAD requests because Github uses AWS and they forbid them.
        # https://github.com/cavaliercoder/grab/issues/43#issuecomment-431076499
        async with http_client.get(download_url, retry_options=retry_options) as response:
            response_status = response.status
            if response_status != 200:
                log.warning(
                    f'Got an unexpected HTTP code when trying to download the existing artifact "{artifact_name}". Expected: 200. Got: {response_status}'
                )
                should_artifact_be_reuploaded = True

    return should_artifact_be_reuploaded


async def _check_final_state_of_release(client, existing_release, release_config):
    if _does_release_need_to_be_updated(existing_release, release_config):
        raise TaskError("Release still needs to be updated!")

    existing_artifacts = await client.get_release_assets(existing_release["id"])
    for artifact in release_config["artifacts"]:
        existing_artifact = _get_existing_artifact(existing_artifacts, artifact)
        if await _does_existing_artifact_need_to_be_reuploaded(existing_artifact, artifact, retry_on_404=True):
            raise TaskError(f'Artifact "{artifact["name"]}" needs to be reuploaded')
