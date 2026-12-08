#!/usr/bin/env python
"""Functions to sign packages with hardened runtime"""

import asyncio
import datetime
import logging
import os
import plistlib
import shutil
import tempfile
from glob import glob
from pathlib import Path
from shutil import copy2
from xml.parsers.expat import ExpatError

from scriptworker_client.aio import download_file, raise_future_exceptions, retry_async
from scriptworker_client.exceptions import DownloadError
from scriptworker_client.utils import get_artifact_path, run_command

from iscript.autograph import sign_langpacks
from iscript.exceptions import IScriptError
from iscript.mac import (
    copy_pkgs_to_artifact_dir,
    create_pkg_files,
    download_requirements_plist_file,
    extract_all_apps,
    get_app_paths,
    get_langpack_format,
    set_app_path_and_name,
    sign_omnija_with_autograph,
    sign_widevine_dir,
    tar_apps,
    unlock_keychain,
    update_keychain_search_path,
)
from iscript.util import get_sign_config

log = logging.getLogger(__name__)


def get_upstream_signing_resources(hardened_sign_config, task_id, work_dir):
    """Get the signing resources from the task payload for a specific upstream task"""

    resource_paths = []
    # Collect paths
    for resource_key in ("entitlements", "libconstraints"):
        for cfg in hardened_sign_config:
            if not cfg.get(resource_key, None):
                continue
            if cfg[resource_key].startswith(("http://", "https://")):
                # URL resource - skip
                continue
            if "//" in cfg[resource_key] or cfg[resource_key].startswith("/"):
                # Raise if illegal path
                raise IScriptError(f"Illegal path in signing resource: {cfg[resource_key]}")
            resource_paths.append(cfg[resource_key])

    # Map out paths to their absolute locations
    signing_resources = {}
    for resource_path in resource_paths:
        # Resolve the path relative to the work directory
        abs_path = Path(get_artifact_path(task_id, resource_path, work_dir=work_dir))
        if not abs_path.exists():
            raise IScriptError(f"Signing resource {abs_path} does not exist")
        if not abs_path.is_file():
            raise IScriptError(f"Signing resource {abs_path} is not a file")
        signing_resources[resource_path] = abs_path.resolve()
    return signing_resources


async def download_signing_resources(hardened_sign_config, folder: Path):
    """Caches all external resources needed for a signing task"""
    # Get unique entitlement/libconstraint urls
    resource_urls = set()

    # Collect urls from config
    for resource_key in ("entitlements", "libconstraints"):
        for cfg in hardened_sign_config:
            if not cfg.get(resource_key, None):
                continue
            if not cfg[resource_key].startswith(("http://", "https://")):
                # Not an URL - skip
                continue
            resource_urls.add(cfg[resource_key])

    # Async download and set url -> file location mapping
    url_map = {}
    futures = []
    file_counter = 0
    for url in resource_urls:
        filename = url.split("/")[-1]
        # Prevent overwriting files with same name
        dest = folder / f"{file_counter}-{filename}"
        file_counter += 1
        assert not dest.exists(), f"File {dest} already exists, cannot overwrite"
        url_map[url] = dest
        log.info(f"Downloading resource: {filename} from {url}")
        futures.append(
            asyncio.ensure_future(
                retry_async(
                    download_file,
                    retry_exceptions=(DownloadError, TimeoutError),
                    args=(url, dest),
                    attempts=5,
                )
            )
        )
    await raise_future_exceptions(futures)
    # Return map of url to file location
    return url_map


def check_globs(app_path, globs):
    for path_glob in globs:
        separator = ""
        if not path_glob.startswith("/"):
            separator = "/"
        joined_path = str(app_path) + separator + path_glob
        binary_paths = glob(joined_path, recursive=True)
        if len(binary_paths) == 0:
            log.warning('file pattern "%s" matches no files' % joined_path)


def copy_provisioning_profile(pprofile, app_path, config):
    # TODO: Eventually move this to script_config
    pprofile_source_dir = Path(config["work_dir"]).parent / "provisionprofiles"

    # Check if file exists locally
    source_file = Path(pprofile_source_dir / pprofile["profile_name"]).resolve()
    try:
        source_file.relative_to(pprofile_source_dir)
    except ValueError:
        raise IScriptError("Illegal directory traversal resolving provisioning profile source")
    if not source_file.is_file():
        raise IScriptError(f"Provisioning profile not found in worker: {pprofile['profile_name']}")

    # Adding ./ to destination as workaround for destination starting with /
    destination = Path(Path(app_path) / ("./" + pprofile["target_path"])).resolve()
    # If provided destination is a directory, then use default filename for profiles
    if destination.is_dir():
        destination = destination / "embedded.provisionprofile"
    try:
        destination.relative_to(app_path)
    except ValueError:
        raise IScriptError("Illegal directory traversal resolving provisioning profile destination")
    # If profile already exists in app, then replace
    if destination.exists():
        log.warning(f"Profile already exist. Replacing {str(destination)}")
    copy2(source_file, destination)
    log.debug(f"Copied {source_file} to {destination}")
    return destination


def get_profile_bundle(profile_path):
    """Return the bundle an embedded provisioning profile belongs to.

    macOS only reads a bundle's profile from ``<bundle>/Contents/embedded.provisionprofile``,
    so a profile copied into a nested bundle (e.g. the VPN's network extension) must be
    checked against that bundle's signature and entitlements.

    Args:
        profile_path (Path): the provisioning profile embedded in the app.

    Returns:
        Path: the bundle containing the profile.

    Raises:
        IScriptError: if the profile isn't at ``<bundle>/Contents/embedded.provisionprofile``,
            where macOS would ignore it.
    """
    profile_path = Path(profile_path)
    if profile_path.name != "embedded.provisionprofile" or profile_path.parent.name != "Contents":
        raise IScriptError(
            f"Provisioning profile {profile_path} is not at <bundle>/Contents/embedded.provisionprofile, "
            "so macOS would ignore it; check target_path in provisioning-profile-config"
        )
    return profile_path.parent.parent


def _is_restricted_entitlement(key):
    """Whether macOS honors this entitlement only if the embedded provisioning profile grants it.

    Apple's TN3125 lists the entitlements that need no profile: get-task-allow, application
    groups, and the App Sandbox and Hardened Runtime entitlements, all under ``com.apple.security.``.
    Everything else, including ``keychain-access-groups``, is restricted.
    """
    return not key.startswith("com.apple.security.")


def _value_grants(granted, wanted):
    """Whether one profile value covers one app value: either equal, or a prefix ending in ``*`` like ``TEAMID.org.mozilla.*``."""
    if granted == wanted:
        return True
    if isinstance(granted, str) and isinstance(wanted, str) and granted.endswith("*"):
        return wanted.startswith(granted[:-1])
    return False


def _profile_grants(granted, wanted):
    """Whether a provisioning profile entitlement value covers the value the app is signed with."""
    if granted == "*":
        return True
    if isinstance(granted, list) and isinstance(wanted, list):
        # Each value the app is signed with must be covered by one of the profile's values
        for wanted_value in wanted:
            if not any(_value_grants(granted_value, wanted_value) for granted_value in granted):
                return False
        return True
    return _value_grants(granted, wanted)


def check_profile_matches_app(profile, signer_cert, app_entitlements, now=None):
    """Return a list of problems that would stop macOS honoring the profile for this signed app.

    Args:
        profile (dict): the decoded provisioning profile.
        signer_cert (bytes): DER of the certificate that signed the app.
        app_entitlements (dict): the entitlements the app was signed with.
        now (datetime, optional): override the current time (naive UTC).

    Returns:
        list: human readable problems; empty if the profile is fine.
    """
    problems = []
    if signer_cert not in [bytes(c) for c in profile.get("DeveloperCertificates", [])]:
        problems.append("the signing certificate is not in the profile's DeveloperCertificates")

    expiry = profile.get("ExpirationDate")
    now = now or datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    if expiry is None:
        problems.append("the profile has no ExpirationDate")
    elif expiry.replace(tzinfo=None) <= now:
        problems.append(f"the profile expired on {expiry}")

    granted = profile.get("Entitlements", {})
    app_id_key = "com.apple.application-identifier"
    if app_id_key in app_entitlements:
        if not _profile_grants(granted.get(app_id_key, ""), app_entitlements[app_id_key]):
            problems.append(f"the app is signed with {app_id_key} {app_entitlements[app_id_key]!r} but the profile has {granted.get(app_id_key)!r}")
    for key, value in sorted(app_entitlements.items()):
        if key == app_id_key or not _is_restricted_entitlement(key):
            continue
        if key not in granted or not _profile_grants(granted[key], value):
            problems.append(
                f"the app is signed with restricted entitlement {key}={value!r} which the profile does not grant (profile has {granted.get(key)!r})"
            )
    return problems


def load_provisioning_profile(profile_path):
    """Decode a .provisionprofile (a CMS-signed plist) without verifying its signature.

    ``security cms -D`` needs a default keychain, which the signers don't have, so
    slice the embedded XML plist out of the CMS envelope instead.
    """
    raw = Path(profile_path).read_bytes()
    start = raw.find(b"<?xml")
    end = raw.rfind(b"</plist>")
    if start == -1 or end == -1:
        raise ValueError("no plist found in provisioning profile")
    return plistlib.loads(raw[start : end + len(b"</plist>")])


async def verify_provisioning_profile(profile_path, app_path):
    """Check that the embedded provisioning profile is valid for the signed app.

    macOS kills an app that uses restricted entitlements unless its embedded
    profile lists the signing certificate, hasn't expired, matches the app id
    and grants every restricted entitlement (see bug 2100881), so fail the
    task rather than ship a broken build. This only parses data; nothing
    from the app is executed.

    Args:
        profile_path (Path): the provisioning profile embedded in the app.
        app_path (str): the signed bundle the profile is embedded in (see ``get_profile_bundle``).

    Raises:
        IScriptError: if the profile doesn't match the signed app, or on failure to inspect either.
    """
    with tempfile.TemporaryDirectory() as tmp:
        cert_prefix = os.path.join(tmp, "signer")
        await run_command(["codesign", "-d", f"--extract-certificates={cert_prefix}", str(app_path)], cwd=tmp, exception=IScriptError)
        # codesign writes the chain as <prefix>0 (leaf), <prefix>1, ...
        try:
            signer_cert = Path(cert_prefix + "0").read_bytes()
        except OSError as e:
            raise IScriptError(f"Could not read signing certificate extracted from {app_path}: {e}")

        entitlements_path = os.path.join(tmp, "entitlements.plist")
        await run_command(["codesign", "-d", "--entitlements", entitlements_path, "--xml", str(app_path)], cwd=tmp, exception=IScriptError)
        try:
            profile = load_provisioning_profile(profile_path)
            if os.path.exists(entitlements_path):
                with open(entitlements_path, "rb") as fh:
                    app_entitlements = plistlib.load(fh)
            else:
                # codesign writes no file for an app signed without entitlements
                log.info(f"{app_path} is signed without entitlements")
                app_entitlements = {}
        except (OSError, plistlib.InvalidFileException, ExpatError, ValueError) as e:
            raise IScriptError(f"Could not parse entitlements of {app_path} or provisioning profile {profile_path}: {e}")

    if problems := check_profile_matches_app(profile, signer_cert, app_entitlements):
        raise IScriptError(f"Provisioning profile {profile_path} is not valid for {app_path}: " + "; ".join(problems))
    log.info(f"Provisioning profile {profile_path} is valid for {app_path}")


def build_sign_command(app_path, identity, keychain, config, file_map):
    cmd = [
        "codesign",
        "--verbose",
        "--sign",
        identity,
        "--keychain",
        keychain,
    ]
    # Flag options
    for option in ("deep", "force"):
        if config.get(option):
            cmd.append(f"--{option}")
    # Requirements
    if config.get("requirements"):
        cmd.append("--requirements")
        cmd.append(config["requirements"])
    # --options
    if config.get("runtime"):
        cmd.append("--options")
        cmd.append("runtime")
    # Library constraints
    if config.get("libconstraints"):
        cmd.append("--enforce-constraint-validity")
        cmd.append("--library-constraint")
        cmd.append(file_map[config["libconstraints"]])
    # Entitlements
    if config.get("entitlements"):
        cmd.append("--entitlements")
        cmd.append(file_map[config["entitlements"]])
    # List globs
    for path_glob in config["globs"]:
        separator = ""
        if not path_glob.startswith("/"):
            separator = "/"
        # Join incoming glob with root of app path
        full_path_glob = str(app_path) + separator + path_glob
        for binary_path in glob(full_path_glob, recursive=True):
            cmd.append(binary_path)
    return cmd


async def sign_hardened_behavior(config, task, create_pkg=False, **kwargs):
    """Sign all mac apps for this task with hardened runtime

    Args:
        config (dict): the running configuration
        task (dict): the running task
        create_pkg (bool): if it should create pkg installer for each app

    Raises:
        IScriptError: on fatal error.
    """
    sign_config = get_sign_config(config, task, base_key="mac_config")

    # Setup folder for downloaded files
    tempdir = Path(config["work_dir"]) / "tmp_resources"
    if tempdir.exists():
        shutil.rmtree(tempdir, ignore_errors=True)
    os.mkdir(tempdir)

    hardened_sign_config = task["payload"]["hardened-sign-config"]
    external_config_files = await download_signing_resources(hardened_sign_config, tempdir)

    non_langpack_apps = []
    for app in get_app_paths(config, task):
        if fmt := get_langpack_format(app):
            await sign_langpacks(config, sign_config, [app], fmt)
        else:
            non_langpack_apps.append(app)
    await extract_all_apps(config, non_langpack_apps)
    await unlock_keychain(sign_config["signing_keychain"], sign_config["keychain_password"])
    await update_keychain_search_path(config, sign_config["signing_keychain"])
    for app in non_langpack_apps:
        set_app_path_and_name(app)

    # sign omni.ja
    futures = []
    for app in non_langpack_apps:
        fmt = next((f for f in app.formats if "omnija" in f), None)
        if fmt:
            futures.append(asyncio.ensure_future(sign_omnija_with_autograph(config, sign_config, app.app_path, fmt)))
    await raise_future_exceptions(futures)

    # sign widevine
    futures = []
    for app in non_langpack_apps:
        fmt = next((f for f in app.formats if "widevine" in f), None)
        if fmt:
            futures.append(asyncio.ensure_future(sign_widevine_dir(config, sign_config, app.app_path, fmt)))
    await raise_future_exceptions(futures)
    await unlock_keychain(sign_config["signing_keychain"], sign_config["keychain_password"])
    futures = []

    pprofile_configs = task["payload"].get("provisioning-profile-config", [])

    # sign apps concurrently
    for app in non_langpack_apps:
        # Handle provisioning profile if provided
        embedded_profiles = [copy_provisioning_profile(pprofile, app.app_path, config) for pprofile in pprofile_configs]
        # Find each profile's bundle before signing, so a misplaced profile fails the task early
        profile_bundles = [(profile_path, get_profile_bundle(profile_path)) for profile_path in embedded_profiles]
        # Upstream config files need to be fetched for each app
        #  as we could have multiple upstream signable builds from different tasks
        upstream_config_files = get_upstream_signing_resources(hardened_sign_config, app.upstream_task_id, config["work_dir"])
        sign_config_files = {**external_config_files, **upstream_config_files}
        for config_settings in hardened_sign_config:
            check_globs(app.app_path, config_settings["globs"])
            command = build_sign_command(
                app_path=app.app_path,
                identity=sign_config["identity"],
                keychain=sign_config["signing_keychain"],
                config=config_settings,
                file_map=sign_config_files,
            )
            await retry_async(
                run_command,
                kwargs={
                    "cmd": command,
                    "cwd": app.parent_dir,
                    "exception": IScriptError,
                },
                attempts=5,
                retry_exceptions=IScriptError,
            )
        for profile_path, bundle_path in profile_bundles:
            await verify_provisioning_profile(profile_path, bundle_path)

    await tar_apps(config, non_langpack_apps)
    log.info("Done signing apps.")

    if create_pkg:
        requirements_plist_path = await download_requirements_plist_file(config, task)
        await create_pkg_files(config, sign_config, non_langpack_apps, requirements_plist_path)
        await copy_pkgs_to_artifact_dir(config, non_langpack_apps)
        log.info("Done creating pkgs.")

    return non_langpack_apps
