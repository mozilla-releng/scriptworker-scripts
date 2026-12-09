#!/usr/bin/env python
"""Signingscript task functions."""

import asyncio
import base64
import difflib
import fnmatch
import glob
import hashlib
import json
import logging
import lzma
import os
import pathlib
import re
import resource
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from functools import wraps
from io import BytesIO

import mohawk
import winsign.sign
from mardor.reader import MarReader
from mardor.writer import add_signature_block
from scriptworker.utils import get_single_item_from_sequence, makedirs, raise_future_exceptions, retry_async, rm
from winsign.crypto import load_pem_certs

from signingscript import task, utils
from signingscript.exceptions import SigningScriptError
from signingscript.rcodesign import RCodesignError, rcodesign_notarize, rcodesign_notary_wait, rcodesign_staple

log = logging.getLogger(__name__)

try:
    # NB. The widevine module needs to be deployed separately
    import widevine
except ImportError:
    log.exception("Could not import widevine")
    widevine = None

sys.path.append(os.path.abspath(os.path.join(os.path.realpath(os.path.dirname(__file__)), "vendored", "mozbuild")))  # append the mozbuild vendor

from mozpack import mozjar  # noqa  # isort:skip

# These files load the Widevine CDM and therefore need a .sig file to be
# generated.
_WIDEVINE_BLESSED_FILENAMES = (
    # On macOS, newer versions of Firefox will transition to use the
    # "* Media Plugin Helper" executable instead of plugin-container for
    # Widevine. plugin-container and plugin-container.exe will continue to
    # be used for Linux and Windows respectively.
    "Firefox Media Plugin Helper",
    "Firefox Developer Edition Media Plugin Helper",
    "Firefox Nightly Media Plugin Helper",
    "Nightly Media Plugin Helper",
    "plugin-container",
    "plugin-container.exe",
)
# These are other files that need to be widevine-signed
_WIDEVINE_NONBLESSED_FILENAMES = (
    # firefox
    "firefox",
    "firefox-bin",
    "firefox.exe",
    # xul
    "libxul.so",
    "XUL",
    "xul.dll",
    # clearkey for regression testing.
    "clearkey.dll",
    "libclearkey.dylib",
    "libclearkey.so",
)
_WIDEVINE_OPTIONALLY_BLESSED_FILENAMES = ("firefox.exe",)

# These are the keys used to verify if a keyid isn't specified
_DEFAULT_MAR_VERIFY_KEYS = {
    "autograph_stage_mar384": {"dep-signing": "autograph_stage.pem"},
    "autograph_hash_only_mar384": {"release-signing": "release_primary.pem", "nightly-signing": "nightly_aurora_level3_primary.pem", "dep-signing": "dep1.pem"},
    "stage_autograph_stage_mar384": {"dep-signing": "autograph_stage.pem"},
    "stage_autograph_hash_only_mar384": {
        "release-signing": "release_primary.pem",
        "nightly-signing": "nightly_aurora_level3_primary.pem",
        "dep-signing": "dep1.pem",
    },
    "gcp_prod_autograph_stage_mar384": {"dep-signing": "autograph_stage.pem"},
    "gcp_prod_autograph_hash_only_mar384": {
        "release-signing": "release_primary.pem",
        "nightly-signing": "nightly_aurora_level3_primary.pem",
        "dep-signing": "dep1.pem",
    },
}

# Langpacks expect the following re to match for addon id
LANGPACK_RE = re.compile(r"^langpack-[a-zA-Z]+(?:-[a-zA-Z]+){0,2}@(?:firefox|devedition).mozilla.org$")


def get_rss():
    """Return the maximum resident set size for this process."""
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss


def time_async_function(f):
    """Time an async function."""

    @wraps(f)
    async def wrapped(*args, **kwargs):
        start = time.time()
        start_rss = get_rss()
        try:
            return await f(*args, **kwargs)
        finally:
            rss = get_rss()
            log.debug("%s took %.2fs; RSS:%s (%+d)", f.__name__, time.time() - start, rss, rss - start_rss)

    return wrapped


def time_function(f):
    """Time a sync function."""

    @wraps(f)
    def wrapped(*args, **kwargs):
        start = time.time()
        start_rss = get_rss()
        try:
            return f(*args, **kwargs)
        finally:
            rss = get_rss()
            log.debug("%s took %.2fs; RSS:%s (%+d)", f.__name__, time.time() - start, rss, rss - start_rss)

    return wrapped


# get_autograph_config {{{1
def get_autograph_config(autograph_configs, cert_type, signing_formats, raise_on_empty=False):
    """Get the autograph config for given `signing_formats` and `cert_type`.

    Args:
        autograph_configs (dict of lists of lists): the contents of
            `autograph_configs`.
        cert_type (str): the certificate type - essentially signing level,
            separating release vs nightly vs dep.
        signing_formats (list): the signing formats the server needs to support
        raise_on_empty (bool): flag to raise errors. Optional. Defaults to False.

    Raises:
        SigningScriptError: when no suitable signing server is found

    Returns:
        An Autograph object

    """
    for a in autograph_configs.get(cert_type, []):
        if a and (set(a.formats) & set(signing_formats)):
            return a

    if raise_on_empty:
        raise SigningScriptError(f"No autograph config found with cert type {cert_type} and formats {signing_formats}")
    return None


# sign_file {{{1
async def sign_file(context, from_, fmt, to=None, **kwargs):
    """Send the file to autograph to be signed.

    Args:
        context (Context): the signing context
        from_ (str): the source file to sign
        fmt (str): the format to sign with
        to (str, optional): the target path to sign to. If None, overwrite
            `from_`. Defaults to None.

    Raises:
        FailedSubprocess: on subprocess error while signing.

    Returns:
        str: the path to the signed file

    """
    log.info("sign_file(): signing %s with %s... using autograph /sign/file", from_, fmt)
    await sign_file_with_autograph(context, from_, fmt, to=to)
    return to or from_


# sign_macapp {{{1
async def sign_macapp(context, from_, fmt, **kwargs):
    """Sign a macapp.

    Args:
        context (Context): the signing context
        from_ (str): the source file to sign
        fmt (str): the format to sign with

    Raises:
        SigningScriptError: if given a dmg, which is no longer supported.

    Returns:
        str: the path to the signed file

    """
    if os.path.splitext(from_)[1].lower() == ".dmg":
        raise SigningScriptError("dmg files are not supported: {}".format(from_))
    await sign_file(context, from_, fmt)
    return from_


# sign_xpi {{{1
async def sign_xpi(context, orig_path, fmt, **kwargs):
    """Sign language packs with autograph.

    This validates both the file extension and the language pack ID is sane.

    Args:
        context (Context): the signing context
        orig_path (str): the source file to sign
        fmt (str): the format to sign with

    Returns:
        str: the path to the signed xpi

    """
    file_base, file_extension = os.path.splitext(orig_path)

    if file_extension not in (".xpi", ".zip"):
        raise SigningScriptError("Expected a .xpi")

    ext_id = _extension_id(orig_path, fmt)
    log.info("Identified {} as extension id: {}".format(orig_path, ext_id))
    kwargs = {"extension_id": ext_id}
    # Sign the appropriate inner files
    await sign_file_with_autograph(context, orig_path, fmt, **kwargs)
    return orig_path


# sign_widevine {{{1
@time_async_function
async def sign_widevine(context, orig_path, fmt, *, widevine_extra_blessed=None, **kwargs):
    """Call the appropriate helper function to do widevine signing.

    Args:
        context (Context): the signing context
        orig_path (str): the source file to sign
        fmt (str): the format to sign with
        widevine_extra_blessed (list, optional): filenames from
            `_WIDEVINE_OPTIONALLY_BLESSED_FILENAMES` to sign as blessed

    Raises:
        SigningScriptError: on unknown suffix.

    Returns:
        str: the path to the signed archive

    """
    ext_to_fn = {
        ".zip": sign_widevine_zip,
        ".tar.bz2": sign_widevine_tar,
        ".tar.gz": sign_widevine_tar,
        ".tar.xz": sign_widevine_tar,
    }
    for ext, signing_func in ext_to_fn.items():
        if orig_path.endswith(ext):
            return await signing_func(context, orig_path, fmt, extra_blessed=widevine_extra_blessed)
    raise SigningScriptError("Unknown widevine file format for {}".format(orig_path))


# sign_widevine_zip {{{1
@time_async_function
async def sign_widevine_zip(context, orig_path, fmt, extra_blessed=None):
    """Sign the internals of a zipfile with the widevine key.

    Extract the files to sign (see `_WIDEVINE_BLESSED_FILENAMES` and
    `_WIDEVINE_UNBLESSED_FILENAMES), skipping already-signed files.
    The blessed files should be signed with the `widevine_blessed` format.
    Then append the sigfiles to the zipfile.

    Args:
        context (Context): the signing context
        orig_path (str): the source file to sign
        fmt (str): the format to sign with
        extra_blessed (list, optional): additional filenames to sign as blessed

    Returns:
        str: the path to the signed archive

    """
    # This will get cleaned up when we nuke `work_dir`. Clean up at that point
    # rather than immediately after `sign_widevine`, to optimize task runtime
    # speed over disk space.
    tmp_dir = tempfile.mkdtemp(prefix="wvzip", dir=context.config["work_dir"])
    # Get file list
    all_files = await _get_zipfile_files(orig_path)
    files_to_sign = _get_widevine_signing_files(all_files, extra_blessed)
    log.debug("Widevine files to sign: %s", files_to_sign)
    if files_to_sign:
        # Extract all files so we can create `precomplete` with the full
        # file list
        all_files = await _extract_zipfile(context, orig_path, tmp_dir=tmp_dir)
        files_to_sign = _get_widevine_signing_files(all_files, extra_blessed)
        tasks = []
        # Sign the appropriate inner files
        for from_, blessed in files_to_sign.items():
            to = f"{from_}.sig"
            tasks.append(asyncio.ensure_future(sign_widevine_with_autograph(context, from_, blessed, fmt, to=to)))
            all_files.append(to)
        await raise_future_exceptions(tasks)
        remove_extra_files(tmp_dir, all_files)
        # Update the `precomplete` file, which is used for cleanup before
        # applying a complete mar.
        _update_precomplete(context, tmp_dir)
        await _create_zipfile(context, orig_path, all_files, mode="w", tmp_dir=tmp_dir)
    return orig_path


# sign_widevine_tar {{{1
@time_async_function
async def sign_widevine_tar(context, orig_path, fmt, extra_blessed=None):
    """Sign the internals of a tarfile with the widevine key.

    Extract the entire tarball, but only sign a handful of files (see
    `_WIDEVINE_BLESSED_FILENAMES` and `_WIDEVINE_UNBLESSED_FILENAMES).
    The blessed files should be signed with the `widevine_blessed` format.
    Then recreate the tarball.

    Ideally we would be able to append the sigfiles to the original tarball,
    but that's not possible with compressed tarballs.

    Args:
        context (Context): the signing context
        orig_path (str): the source file to sign
        fmt (str): the format to sign with
        extra_blessed (list, optional): additional filenames to sign as blessed

    Returns:
        str: the path to the signed archive

    """
    _, compression = os.path.splitext(orig_path)
    # This will get cleaned up when we nuke `work_dir`. Clean up at that point
    # rather than immediately after `sign_widevine`, to optimize task runtime
    # speed over disk space.
    tmp_dir = tempfile.mkdtemp(prefix="wvtar", dir=context.config["work_dir"])
    # Get file list
    all_files = await _get_tarfile_files(orig_path, compression)
    files_to_sign = _get_widevine_signing_files(all_files, extra_blessed)
    log.debug("Widevine files to sign: %s", files_to_sign)
    if files_to_sign:
        # Extract all files so we can create `precomplete` with the full
        # file list
        all_files = await _extract_tarfile(context, orig_path, compression, tmp_dir=tmp_dir)
        files_to_sign = _get_widevine_signing_files(all_files, extra_blessed)
        tasks = []
        # Sign the appropriate inner files
        for from_, blessed in files_to_sign.items():
            # Only sign regular files
            if os.path.islink(from_) or not os.path.isfile(from_):
                continue
            # Move the sig location on mac. This should be noop on linux.
            to = _get_mac_sigpath(from_)
            log.debug("Adding %s to the sigfile paths...", to)
            makedirs(os.path.dirname(to))
            tasks.append(asyncio.ensure_future(sign_widevine_with_autograph(context, from_, blessed, fmt, to=to)))
            all_files.append(to)
        await raise_future_exceptions(tasks)
        remove_extra_files(tmp_dir, all_files)
        # Update the `precomplete` file, which is used for cleanup before
        # applying a complete mar.
        _update_precomplete(context, tmp_dir)
        await _create_tarfile(context, orig_path, all_files, compression, tmp_dir=tmp_dir)
    return orig_path


# sign_omnija {{{1
@time_async_function
async def sign_omnija(context, orig_path, fmt, **kwargs):
    """Call the appropriate helper function to do omnija signing.

    Args:
        context (Context): the signing context
        orig_path (str): the source file to sign
        fmt (str): the format to sign with

    Raises:
        SigningScriptError: on unknown suffix.

    Returns:
        str: the path to the signed archive

    """
    ext_to_fn = {
        ".zip": sign_omnija_zip,
        ".tar.bz2": sign_omnija_tar,
        ".tar.gz": sign_omnija_tar,
        ".tar.xz": sign_omnija_tar,
    }
    for ext, signing_func in ext_to_fn.items():
        if orig_path.endswith(ext):
            return await signing_func(context, orig_path, fmt)
    raise SigningScriptError("Unknown omnija file format for {}".format(orig_path))


# sign_omnija_zip {{{1
async def sign_omnija_zip(context, orig_path, fmt):
    """Sign the internals of a zipfile with the omnija key for all omni.ja files.

    Extract the files to sign, then sign them with autograph, recreating the omni.ja
    from the original to preserve performance tweeks but adding signing info,
    Then append the sigfiles to the zipfile.

    Args:
        context (Context): the signing context
        orig_path (str): the source file to sign
        fmt (str): the format to sign with

    Returns:
        str: the path to the signed archive

    """
    # This will get cleaned up when we nuke `work_dir`. Clean up at that point
    # rather than immediately after `sign_omnija`, to optimize task runtime
    # speed over disk space.
    tmp_dir = tempfile.mkdtemp(prefix="ojzip", dir=context.config["work_dir"])
    # Get file list
    all_files = await _get_zipfile_files(orig_path)
    files_to_sign = _get_omnija_signing_files(all_files)
    log.debug("Omnija files to sign: %s", files_to_sign)
    if files_to_sign:
        all_files = await _extract_zipfile(context, orig_path, tmp_dir=tmp_dir)
        files_to_sign = _get_omnija_signing_files(all_files)
        tasks = []
        # Sign the appropriate inner files
        for from_, _ in files_to_sign.items():
            tasks.append(asyncio.ensure_future(sign_omnija_with_autograph(context, from_, fmt)))
        await raise_future_exceptions(tasks)
        await _create_zipfile(context, orig_path, all_files, mode="w", tmp_dir=tmp_dir)
    return orig_path


# sign_omnija_tar {{{1
@time_async_function
async def sign_omnija_tar(context, orig_path, fmt):
    """Sign the internals of a tarfile with the omnija key for all omni.ja files.

    Extract the files to sign, then sign them with autograph, recreating the omni.ja
    from the original to preserve performance tweeks but adding signing info.
    Then recreate the tarball.

    Args:
        context (Context): the signing context
        orig_path (str): the source file to sign
        fmt (str): the format to sign with

    Returns:
        str: the path to the signed archive

    """
    _, compression = os.path.splitext(orig_path)
    # This will get cleaned up when we nuke `work_dir`. Clean up at that point
    # rather than immediately after `sign_widevine`, to optimize task runtime
    # speed over disk space.
    tmp_dir = tempfile.mkdtemp(prefix="ojtar", dir=context.config["work_dir"])
    # Get file list
    all_files = await _get_tarfile_files(orig_path, compression)
    files_to_sign = _get_omnija_signing_files(all_files)
    log.debug("Omnija files to sign: %s", files_to_sign)
    if files_to_sign:
        # Extract all files so we can create `precomplete` with the full
        # file list
        all_files = await _extract_tarfile(context, orig_path, compression, tmp_dir=tmp_dir)
        files_to_sign = _get_omnija_signing_files(all_files)
        tasks = []
        # Sign the appropriate inner files
        for from_, _ in files_to_sign.items():
            # Only sign regular files
            if os.path.islink(from_) or not os.path.isfile(from_):
                continue
            tasks.append(asyncio.ensure_future(sign_omnija_with_autograph(context, from_, fmt)))
        await raise_future_exceptions(tasks)
        await _create_tarfile(context, orig_path, all_files, compression, tmp_dir=tmp_dir)
    return orig_path


# _should_sign_windows {{{1
def _should_sign_windows(filename):
    """Return True if filename should be signed."""
    # These should already be signed by Microsoft.
    _dont_sign = ["D3DCompiler_42.dll", "d3dx9_42.dll", "D3DCompiler_43.dll", "d3dx9_43.dll", "msvc*.dll"]
    ext = os.path.splitext(filename)[1]
    b = os.path.basename(filename)
    if ext in (".dll", ".exe", ".msi", ".msix", ".bin") and not any(fnmatch.fnmatch(b, p) for p in _dont_sign):
        return True
    return False


def _extension_id(filename, fmt):
    """Return a list of id's for the langpacks.

    Side effect of additionally verifying langpack manifests.
    """
    xpi = zipfile.ZipFile(filename, "r")
    manifest = {}
    for manifest_name in ("manifest.json", "webextension/manifest.json"):
        try:
            with xpi.open(manifest_name, "r") as f:
                manifest = json.load(f)
                break
        except KeyError:
            log.debug("{} doesn't exist in {}...".format(manifest_name, filename))
    # Check for "browser_specific_settings" key first. Fall back to deprecated "applications" key
    browser_specific_settings = manifest.get("browser_specific_settings", manifest.get("applications", {}))
    gecko_id = browser_specific_settings.get("gecko", {}).get("id")
    if not gecko_id:
        raise SigningScriptError("{} is not a valid xpi".format(filename))
    if "langpack" in fmt and not ("languages" in manifest and "langpack_id" in manifest and LANGPACK_RE.match(gecko_id) and filename.endswith(".xpi")):
        raise SigningScriptError("{} is not a valid langpack".format(filename))
    return gecko_id


# _get_mac_sigpath {{{1
def _get_mac_sigpath(from_):
    """For mac paths, replace the final Contents/MacOS/ with Contents/Resources/."""
    to = from_
    if "Contents/MacOS" in from_:
        parts = from_.split("/")
        parts.reverse()
        i = parts.index("MacOS")
        parts[i] = "Resources"
        parts.reverse()
        to = "/".join(parts)
        log.debug("Sigfile for {} should be {}.sig".format(from_, to))
    return "{}.sig".format(to)


# _get_widevine_signing_files {{{1
def _get_widevine_signing_files(file_list, extra_blessed=None):
    """Return a dict of path:is_blessed for each path to be signed.

    Args:
        file_list (list): the paths to consider
        extra_blessed (list, optional): additional filenames to sign as blessed

    Raises:
        SigningScriptError: if any of `extra_blessed` is not in `file_list`

    Returns:
        dict: path to whether it should be signed as blessed

    """
    extra_blessed = set(extra_blessed or ())
    if missing := extra_blessed - {os.path.basename(f) for f in file_list}:
        raise SigningScriptError(f"widevine_extra_blessed files not found in archive: {sorted(missing)}")
    files = {}
    for filename in file_list:
        base_filename = os.path.basename(filename)
        if base_filename not in _WIDEVINE_BLESSED_FILENAMES and base_filename not in _WIDEVINE_NONBLESSED_FILENAMES:
            continue

        blessed = False
        if base_filename in _WIDEVINE_BLESSED_FILENAMES or base_filename in extra_blessed:
            log.debug("_get_widevine_signing_file: Signing {} as blessed".format(filename))
            blessed = True
        else:
            log.debug("_get_widevine_signing_file: Signing {} as not blessed".format(filename))

        sigpath = _get_mac_sigpath(filename)
        if sigpath not in file_list:
            files[filename] = blessed
        else:
            log.debug("{} is already signed! Skipping...".format(filename))
    return files


# _get_omnija_signing_files {{{1
def _get_omnija_signing_files(file_list):
    """Return a dict of path:signing_format for each path to be signed."""
    files = {}
    for filename in file_list:
        fmt = None
        base_filename = os.path.basename(filename)
        if base_filename in {"omni.ja"}:
            fmt = "omnija"
        if fmt:
            log.debug("Found {} to sign {}".format(filename, fmt))
            files[filename] = fmt
    return files


# _update_precomplete {{{1
def _parse_precomplete_remove(line):
    """Return the path from a precomplete `remove "<path>"` line, or None.

    Args:
        line (str): a single line from a `precomplete` file

    Returns:
        str: the unquoted path, or None if `line` isn't a `remove` instruction

    """
    parts = line.strip().split(None, 1)
    if len(parts) != 2:
        return None
    instr, path = parts
    if instr != "remove" or len(path) < 2 or not path.startswith('"') or not path.endswith('"'):
        return None
    return path[1:-1]


# _update_precomplete {{{1
def _update_precomplete(context, tmp_dir):
    """Add `remove` instructions to `precomplete` for the widevine sig files."""
    log.info("Updating `precomplete` file...")
    precomplete = _ensure_one_precomplete(tmp_dir)
    with open(precomplete, "r") as fh:
        before = fh.readlines()

    remove_paths = []
    for line in before:
        path = _parse_precomplete_remove(line)
        if path is not None and path not in remove_paths:
            remove_paths.append(path)
    files_to_sign = _get_widevine_signing_files(remove_paths)

    emitted = set()
    with open(precomplete, "w") as fh:
        for line in before:
            fh.write(line)
            path = _parse_precomplete_remove(line)
            if path is None or path not in files_to_sign:
                continue
            sigfile = _get_mac_sigpath(path)
            if sigfile in emitted:
                continue
            emitted.add(sigfile)
            fh.write('remove "{}"\n'.format(sigfile))

    with open(precomplete, "r") as fh:
        after = fh.readlines()
    # Create diff file
    diff_path = os.path.join(context.config["work_dir"], "precomplete.diff")
    with open(diff_path, "w") as fh:
        for line in difflib.ndiff(before, after):
            fh.write(line)
    utils.copy_to_dir(diff_path, context.config["artifact_dir"], target="public/logs/precomplete.diff")


# _ensure_one_precomplete {{{1
def _ensure_one_precomplete(tmp_dir):
    """Ensure we only have one `precomplete` file in `tmp_dir`."""
    return get_single_item_from_sequence(
        glob.glob(os.path.join(tmp_dir, "**", "precomplete"), recursive=True),
        condition=lambda _: True,
        ErrorClass=SigningScriptError,
        no_item_error_message='No `precomplete` file found in "{}"'.format(tmp_dir),
        too_many_item_error_message='More than one `precomplete` file in "{}"'.format(tmp_dir),
    )


# remove_extra_files {{{1
def remove_extra_files(top_dir, file_list):
    """Find any extra files in `top_dir`, given an expected `file_list`.

    Args:
        top_dir (str): the dir to walk
        file_list (list): the list of expected files

    Returns:
        list: the list of extra files

    """
    all_files = [os.path.realpath(f) for f in glob.glob(os.path.join(top_dir, "**", "*"), recursive=True)]
    good_files = [os.path.realpath(f) for f in file_list]
    extra_files = list(set(all_files) - set(good_files))
    for f in extra_files:
        if os.path.isfile(f):
            log.warning("Extra file to clean up: {}".format(f))
            rm(f)
    return extra_files


# _validate_archive_member_names {{{1
def _validate_archive_member_names(names):
    """Ensure every archive member name is a plain relative path.

    Member names are used for bookkeeping as well as for extraction, so refuse
    anything that could resolve outside of the extraction directory rather than
    relying on the extractor to silently normalize it (bug 2065193).

    A leading `./` (and a `.` component in general) is allowed: tarballs created
    with `tar cf <archive> .` name their members that way.

    Args:
        names (iterable): the archive member names to validate

    Raises:
        SigningScriptError: if any member name isn't a plain relative path.

    """
    for name in names:
        # Directory members are stored with a trailing separator ("foo/"), which
        # would otherwise split into a trailing empty component. Strip a single
        # trailing separator so directory members validate like file members.
        candidate = name[:-1] if name[-1:] in ("/", os.sep) else name
        components = candidate.replace(os.sep, "/").split("/")
        if os.path.isabs(candidate) or candidate.startswith("/"):
            raise SigningScriptError("Illegal absolute archive member name: {}".format(name))
        if any(component in ("", os.path.pardir) for component in components):
            raise SigningScriptError("Illegal archive member name: {}".format(name))


# _validate_tar_members {{{1
def _validate_tar_members(members):
    """Only accept regular files, directories, and symlinks that stay inside the archive.

    Containment shouldn't depend on the details of the extraction filter, so
    check links ourselves before extracting: no hardlinks or special files, no
    duplicate names, no members inside a symlinked directory, and every symlink
    target must resolve, following other symlinks in the archive, to a path
    inside the archive's top directory.

    Member names must already have passed `_validate_archive_member_names`.

    Args:
        members (list): the `tarfile.TarInfo` objects for every archive member

    Raises:
        SigningScriptError: if any member fails these checks.

    """

    def split(path):
        return tuple(part for part in path.split("/") if part not in ("", "."))

    symlinks = {}
    seen = set()
    for member in members:
        key = split(member.name)
        if not (member.isreg() or member.isdir() or member.issym()) or (not key and not member.isdir()):
            raise SigningScriptError("Unsupported archive member: {}".format(member.name))
        if key in seen:
            raise SigningScriptError("Duplicate archive member: {}".format(member.name))
        seen.add(key)
        if member.issym():
            symlinks[key] = member.linkname

    for key in seen:
        if any(key[:i] in symlinks for i in range(1, len(key))):
            raise SigningScriptError("Archive member inside a symlinked directory: {}".format("/".join(key)))

    # Cap the total number of links followed, like the kernel's MAXSYMLINKS.
    def resolve(parts, followed):
        resolved = ()
        for part in parts:
            if part == "..":
                if not resolved:
                    raise SigningScriptError("Archive symlink points outside the archive")
                resolved = resolved[:-1]
                continue
            resolved += (part,)
            target = symlinks.get(resolved)
            if target is not None:
                if target.startswith("/"):
                    raise SigningScriptError("Archive symlink has an absolute target")
                followed[0] += 1
                if followed[0] > 40:
                    raise SigningScriptError("Too many levels of symlinks in archive")
                resolved = resolve(resolved[:-1] + split(target), followed)
        return resolved

    for key, target in symlinks.items():
        if not split(target):
            raise SigningScriptError("Archive symlink {} has an empty target".format("/".join(key)))
        if not resolve(key, [0]):
            raise SigningScriptError("Archive symlink {} points at the top of the archive".format("/".join(key)))


# _relpath_in_dir {{{1
def _relpath_in_dir(path, top_dir):
    """Return `path` relative to `top_dir`, refusing paths outside of it.

    Args:
        path (str): the path to make relative
        top_dir (str): the directory `path` is expected to live in

    Raises:
        SigningScriptError: if `path` is outside of `top_dir`.

    Returns:
        str: `path`, relative to `top_dir`

    """
    relpath = os.path.relpath(path, top_dir)
    if os.path.isabs(relpath) or relpath == os.path.pardir or relpath.startswith(os.path.pardir + os.sep):
        raise SigningScriptError("{} is outside of {}!".format(path, top_dir))
    return relpath


# _get_zipfile_files {{{1
@time_async_function
async def _get_zipfile_files(from_):
    with zipfile.ZipFile(from_, mode="r") as z:
        files = z.namelist()
        # Validate here as well as in `_extract_zipfile`, so that callers which
        # select over these names before extracting are working from names that
        # are already known to be plain relative paths (bug 2065193).
        _validate_archive_member_names(files)
        return files


# _extract_zipfile {{{1
@time_async_function
async def _extract_zipfile(context, from_, files=None, tmp_dir=None):
    work_dir = context.config["work_dir"]
    tmp_dir = tmp_dir or os.path.join(work_dir, "unzipped")
    log.debug("Extracting {} from {} to {}...".format(files or "all files", from_, tmp_dir))
    try:
        extracted_files = []
        rm(tmp_dir)
        utils.mkdir(tmp_dir)
        with zipfile.ZipFile(from_, mode="r") as z:
            members = z.namelist() if files is None else list(files)
            # Validate the whole member list before writing anything, so a bad
            # archive is refused rather than half extracted.
            _validate_archive_member_names(members)
            for name in members:
                # `extract()` returns the path it actually wrote to; record that
                # instead of re-deriving it from the member name (bug 2065193).
                extracted_files.append(z.extract(name, path=tmp_dir))
        return extracted_files
    except Exception as e:
        raise SigningScriptError(e)


# _create_zipfile {{{1
@time_async_function
async def _create_zipfile(context, to, files, tmp_dir=None, mode="w"):
    work_dir = context.config["work_dir"]
    tmp_dir = tmp_dir or os.path.join(work_dir, "unzipped")
    try:
        log.info("Creating zipfile {}...".format(to))
        with zipfile.ZipFile(to, mode=mode, compression=zipfile.ZIP_DEFLATED) as z:
            for f in files:
                relpath = _relpath_in_dir(f, tmp_dir)
                z.write(f, arcname=relpath)
        return to
    except Exception as e:
        raise SigningScriptError(e)


# _get_tarfile_compression {{{1
def _get_tarfile_compression(compression):
    compression = compression.lstrip(".")
    # All compression formats accepted by tarfile module
    if compression not in ("bz2", "gz", "xz"):
        raise SigningScriptError("{} not a supported tarfile compression format!".format(compression))
    return compression


# _get_tarfile_files {{{1
@time_async_function
async def _get_tarfile_files(from_, compression):
    compression = _get_tarfile_compression(compression)
    with tarfile.open(from_, mode="r:{}".format(compression)) as t:
        files = t.getmembers()
        # Validate every member, not just the regular files we return: a bad
        # name anywhere in the archive means we refuse the archive, and callers
        # select over these names before extracting (bug 2065193).
        _validate_archive_member_names([f.name for f in files])
        _validate_tar_members(files)
        return [f.name for f in files if f.isfile()]


# _extract_tarfile {{{1
@time_async_function
async def _extract_tarfile(context, from_, compression, tmp_dir=None):
    work_dir = context.config["work_dir"]
    tmp_dir = tmp_dir or os.path.join(work_dir, "untarred")
    compression = _get_tarfile_compression(compression)
    try:
        files = []
        rm(tmp_dir)
        utils.mkdir(tmp_dir)
        with tarfile.open(from_, mode="r:{}".format(compression)) as t:
            names = t.getnames()
            # Validate the whole member list before writing anything, so a bad
            # archive is refused rather than half extracted.
            _validate_archive_member_names(names)
            _validate_tar_members(t.getmembers())
            t.extractall(path=tmp_dir, filter="data")
            for name in names:
                # Names are validated above, but check containment of the
                # recorded path as well (bug 2065193).
                path = os.path.join(tmp_dir, name)
                _relpath_in_dir(path, tmp_dir)
                os.path.isfile(path) and files.append(path)
        return files
    except Exception as e:
        raise SigningScriptError(e)


# _owner_filter {{{1
def _owner_filter(tarinfo_obj):
    """Force file ownership to be root, Bug 1473850."""
    tarinfo_obj.uid = 0
    tarinfo_obj.gid = 0
    tarinfo_obj.uname = ""
    tarinfo_obj.gname = ""
    return tarinfo_obj


def _create_xz_tarfile(to, files, rel_dir):
    """Creates an xz tarball with max compression"""
    filters = [
        {"id": lzma.FILTER_LZMA2, "preset": 9 | lzma.PRESET_EXTREME},
    ]
    with lzma.open(to, "wb", filters=filters) as dest, tarfile.open(mode="w|", fileobj=dest) as tf:
        for f in files:
            relpath = _relpath_in_dir(f, rel_dir)
            tf.add(f, arcname=relpath, filter=_owner_filter)
    return to


# _create_tarfile {{{1
@time_async_function
async def _create_tarfile(context, to, files, compression, tmp_dir=None):
    work_dir = context.config["work_dir"]
    tmp_dir = tmp_dir or os.path.join(work_dir, "untarred")
    compression = _get_tarfile_compression(compression)
    try:
        log.info("Creating tarfile {}...".format(to))
        if compression == "xz":
            return _create_xz_tarfile(to, files, tmp_dir)

        with tarfile.open(to, mode="w:{}".format(compression)) as t:
            for f in files:
                relpath = _relpath_in_dir(f, tmp_dir)
                t.add(f, arcname=relpath, filter=_owner_filter)
        return to
    except Exception as e:
        raise SigningScriptError(e)


def _encode_single_file(fp, signing_req):
    """Write signing_req for a single file to fp.

    Does proper base64 and json encoding.
    Tries not to hold onto a lot of memory.
    """
    fp.write(b"[{")
    for k, v in signing_req.items():
        fp.write(json.dumps(k).encode("utf8"))
        fp.write(b":")
        if hasattr(v, "read"):
            # Make sure we're always reading from the beginning of the file
            # Sometimes we have to retry the request
            v.seek(0)
            fp.write(b'"')
            while True:
                block = v.read(1020)
                if not block:
                    break
                e = b64encode(block).encode("utf8")
                fp.write(e)
            fp.write(b'"')
        else:
            fp.write(json.dumps(v).encode("utf8"))
        fp.write(b",")
    fp.seek(-1, 1)
    fp.write(b"}]")


def write_signing_req_to_disk(fp, signing_req):
    """Write signing_req to fp.

    Does proper base64 and json encoding.
    Tries not to hold onto a lot of memory.
    """
    if "files" in signing_req:
        _encode_multiple_files(fp, signing_req)
    else:
        _encode_single_file(fp, signing_req)


def _encode_multiple_files(fp, signing_req):
    """Write signing_req to fp.

    Does proper base64 and json encoding.
    Tries not to hold onto a lot of memory.
    """
    _signing_req = signing_req.copy()
    input_files = _signing_req.pop("files")
    fp.write(b"[{")
    for k, v in _signing_req.items():
        fp.write(json.dumps(k).encode("utf8"))
        fp.write(b":")
        fp.write(json.dumps(v).encode("utf8"))
        fp.write(b",")
    fp.write(b'"files":[')
    for i, input_file in enumerate(input_files):
        if i > 0:
            fp.write(b",")
        fp.write(b'{"name":')
        fp.write(json.dumps(os.path.basename(input_file["name"])).encode("utf8"))
        fp.write(b',"content":"')
        input_file["content"].seek(0)
        while True:
            block = input_file["content"].read(1020)
            if not block:
                break
            fp.write(base64.b64encode(block))
        fp.write(b'"}')
    fp.write(b"]}]")


def get_hawk_content_hash(request_body, content_type):
    """Generate the content hash of the given request."""
    h = hashlib.new("sha256")
    h.update(b"hawk.1.payload\n")
    h.update(content_type.encode("utf8"))
    h.update(b"\n")
    while True:
        block = request_body.read(1024)
        if not block:
            break
        h.update(block)
    h.update(b"\n")
    return b64encode(h.digest())


def get_hawk_header(url, user, password, content_type, content_hash):
    """Create a HAWK Authentication header."""
    r = mohawk.base.Resource(credentials={"id": user, "key": password, "algorithm": "sha256"}, url=url, method="POST", content_type=content_type)
    r._content_hash = content_hash
    mac = mohawk.util.calculate_mac("header", r, r.content_hash)
    a = mohawk.base.HawkAuthority()
    auth_header = a._make_header(r, mac)
    return auth_header


@time_async_function
async def call_autograph(session, url, user, password, sign_req):
    """Call autograph and return the json response."""
    content_type = "application/json"

    request_body = tempfile.TemporaryFile("w+b")
    write_signing_req_to_disk(request_body, sign_req)
    request_body.seek(0)

    content_hash = get_hawk_content_hash(request_body, content_type)

    auth_header = get_hawk_header(url, user, password, content_type, content_hash)

    request_body.seek(0, 2)
    req_size = request_body.tell()
    log.debug("req_size: %s", req_size)
    request_body.seek(0)

    resp = await session.post(url, data=request_body, headers={"Authorization": auth_header, "Content-Type": content_type, "Content-Length": str(req_size)})
    if resp.ok:
        log.debug("Autograph response: %s", resp.status)
    else:
        log.error("Autograph response: %s, %s", resp.status, await resp.text())
    resp.raise_for_status()
    # TODO: Write this out to temporary file. The responses can be large,
    # especially in the case of APK/omnija signing where the entire file is
    # being sent and returned.
    return await resp.json()


def b64encode(input_bytes):
    """Return a base64 encoded string."""
    return base64.b64encode(input_bytes).decode("ascii")


def _is_xpi_format(fmt):
    if "omnija" in fmt or "langpack" in fmt:
        return True
    if fmt in (
        "privileged_webextension",
        "system_addon",
        "gcp_prod_privileged_webextension",
        "gcp_prod_system_addon",
        "stage_privileged_webextension",
        "stage_system_addon",
    ):
        return True
    if fmt.startswith(("autograph_xpi", "gcp_prod_autograph_xpi", "stage_autograph_xpi")):
        return True
    return False


@time_function
def make_signing_req(input_, fmt, autograph_method, *, keyid=None, extension_id=None):
    """Make a signing request object to pass to autograph."""
    if autograph_method == "files":
        sign_req = {"files": [{"name": f.name, "content": f} for f in input_]}
    else:
        sign_req = {"input": input_}

    if keyid:
        sign_req["keyid"] = keyid

    # TODO: Is this the right place to do this?
    if utils.is_apk_autograph_signing_format(fmt):
        # We don't want APKs to have their compression changed
        sign_req["options"] = {"zip": "passthrough"}

        if utils.is_sha1_apk_autograph_signing_format(fmt):
            # We ask for a SHA1 digest from Autograph
            # https://github.com/mozilla-services/autograph/pull/166/files
            sign_req["options"]["pkcs7_digest"] = "SHA1"

    if _is_xpi_format(fmt):
        sign_req.setdefault("options", {})
        # https://bugzilla.mozilla.org/show_bug.cgi?id=1533818#c9
        sign_req["options"]["id"] = extension_id
        sign_req["options"].update(_xpi_signing_options(fmt))

    return sign_req


def _xpi_signing_options(fmt):
    if fmt.startswith("autograph_xpi_"):
        try:
            _, _, digest, algos = fmt.upper().split("_", 3)
        except ValueError:
            raise SigningScriptError(f"Unsupported format {fmt}")
        if digest not in ("SHA256", "SHA1"):
            raise SigningScriptError(f"Unsupported format {fmt}")
        cose_algorithms = algos.split("_")
        if not cose_algorithms or set(cose_algorithms) - {"PS256", "ES256", "ES384", "ES512"}:
            raise SigningScriptError(f"Unsupported format {fmt}")
    else:
        cose_algorithms = ["ES256"]
        digest = "SHA256"
    return {"cose_algorithms": cose_algorithms, "pkcs7_digest": digest}


@time_async_function
async def sign_with_autograph(session, server, input_, fmt, autograph_method, keyid=None, extension_id=None):
    """Signs data with autograph and returns the result.

    Args:
        session (aiohttp.ClientSession): client session object
        server (Autograph): the server to connect to sign
        input_: the source data to sign (a file object or a list of file objects if the method is "files")
        fmt (str): the format to sign with
        autograph_method (str): which autograph method to use to sign. must be
                                one of 'file', 'hash', 'data', or 'files'
        keyid (str): which key to use on autograph (optional)
        extension_id (str): which id to send to autograph for the extension (optional)

    Raises:
        aiohttp.ClientError: on failure
        SigningScriptError: when no suitable signing server is found for fmt

    Returns:
        bytes: the signed data

    """
    if autograph_method not in {"file", "hash", "data", "files"}:
        raise SigningScriptError(f"Unsupported autograph method: {autograph_method}")

    keyid = keyid or server.key_id
    sign_req = make_signing_req(input_, fmt, autograph_method, keyid=keyid, extension_id=extension_id)

    url = f"{server.url}/sign/{autograph_method}"

    log.debug(f"sign_with_autograph: url: {url}, keyid: {keyid}, client_id: {server.client_id}")
    sign_resp = await retry_async(
        call_autograph,
        args=(session, url, server.client_id, server.access_key, sign_req),
        attempts=3,
        # Backoff of 40-80s then 80-160s gives Autograph time to scale up (~3.5 minutes)
        # and spreads retries out to avoid a thundering herd.
        sleeptime_kwargs={"delay_factor": 20.0, "randomization_factor": 1.0, "max_delay": 180},
    )

    if autograph_method == "file":
        return sign_resp[0]["signed_file"]
    elif autograph_method == "files":
        return sign_resp[0]["signed_files"]
    else:
        return sign_resp[0]["signature"]


@time_async_function
async def sign_file_with_autograph(context, from_, fmt, to=None, extension_id=None):
    """Signs file with autograph and writes the results to a file.

    Args:
        context (Context): the signing context
        from_ (str): the source file to sign
        fmt (str): the format to sign with
        to (str, optional): the target path to sign to. If None, overwrite
                            `from_`. Defaults to None.
        extension_id (str, optional): the extension id to use when signing.

    Raises:
        aiohttp.ClientError: on failure
        SigningScriptError: when no suitable signing server is found for fmt

    Returns:
        str: the path to the signed file

    """
    cert_type = task.task_cert_type(context)
    log.debug(f"sign_file_with_autograph: cert_type: {cert_type}, fmt: {fmt}")
    a = get_autograph_config(context.autograph_configs, cert_type, [fmt], raise_on_empty=True)
    log.debug(f"got autograph config: url: {a.url}, id: {a.client_id}, formats: {a.formats}, key_id: {a.key_id}")
    to = to or from_
    input_file = open(from_, "rb")
    signed_bytes = base64.b64decode(await sign_with_autograph(context.session, a, input_file, fmt, "file", extension_id=extension_id))
    with open(to, "wb") as fout:
        fout.write(signed_bytes)
    return to


async def verify_gpg(context, from_, signature):
    keyring = os.path.join(context.config["work_dir"], "trustedkeys.gpg")
    await utils.execute_subprocess(["gpgv", "--keyring", str(keyring), str(signature), str(from_)])


@time_async_function
async def sign_gpg_with_autograph(context, from_, fmt, **kwargs):
    """Signs file with autograph and writes the results to a file.

    Args:
        context (Context): the signing context
        from_ (str): the source file to sign
        fmt (str): the format to sign with

    Raises:
        aiohttp.ClientError: on failure
        SigningScriptError: when no suitable signing server is found for fmt

    Returns:
        list: the path to the signed file, and sig.

    """
    cert_type = task.task_cert_type(context)
    a = get_autograph_config(context.autograph_configs, cert_type, [fmt], raise_on_empty=True)
    to = f"{from_}.asc"
    input_file = open(from_, "rb")
    signature = await sign_with_autograph(context.session, a, input_file, fmt, "data")
    with open(to, "w") as fout:
        fout.write(signature)
    await verify_gpg(context, from_, to)
    return [from_, to]


@time_async_function
async def sign_hash_with_autograph(context, hash_, fmt, keyid=None):
    """Signs hash with autograph and returns the result.

    Args:
        context (Context): the signing context
        hash_ (bytes): the input hash to sign
        fmt (str): the format to sign with
        keyid (str): which key to use on autograph (optional)

    Raises:
        aiohttp.ClientError: on failure
        SigningScriptError: when no suitable signing server is found for fmt

    Returns:
        bytes: the signature

    """
    cert_type = task.task_cert_type(context)
    a = get_autograph_config(context.autograph_configs, cert_type, [fmt], raise_on_empty=True)
    input_file = BytesIO(hash_)
    signature = base64.b64decode(await sign_with_autograph(context.session, a, input_file, fmt, "hash", keyid))
    return signature


@time_async_function
async def sign_file_detached(context, file_, fmt, keyid=None, **kwargs):
    """Signs the sha256 hash of a file and returns it along with a detached signature.

    Args:
        context (Context): the signing context
        hash_ (bytes): the input hash to sign
        fmt (str): the format to sign with
        keyid (str): which key to use on autograph (optional)

    Raises:
        aiohttp.ClientError: on failure
        SigningScriptError: when no suitable signing server is found for fmt

    Returns:
        list: path to the original file and its detached signature named `file.sig`.
    """
    with open(file_, "rb") as fh:
        h = hashlib.file_digest(fh, "sha256")

    signature = await sign_hash_with_autograph(context, h.digest(), fmt, keyid=keyid)
    detached_signature = f"{file_}.sig"
    with open(detached_signature, "wb") as fh:
        fh.write(signature)

    log.info(f"Wrote autograph detached signature to {detached_signature}")
    return [file_, detached_signature]


def get_mar_verification_key(cert_type, fmt, keyid):
    """Get the public key file for the format/cert_type.

    Args:
        cert_type (str): the cert scope string
        fmt (str): the signing format
        keyid (str): the key id to use (can be None)

    Raises:
        SigningScriptError: if no key is found

    Returns:
        str: the public key to use with ``-k``

    """
    # Cert types are like ...
    cert_type = cert_type.split(":")[-1]
    data_dir = os.path.join(os.path.dirname(__file__), "data")
    try:
        if keyid is None:
            return os.path.join(data_dir, _DEFAULT_MAR_VERIFY_KEYS[fmt][cert_type])
        else:
            # Make sure you can't try and read outside of the data directory
            if "/" in keyid:
                raise SigningScriptError("/ not allowed in keyids")
            keyid = os.path.basename(keyid)
            return os.path.join(data_dir, f"{keyid}.pem")
    except KeyError as err:
        raise SigningScriptError(f"Can't find mar verify key for {fmt}, {cert_type} ({keyid}):\n{err}")


def verify_mar_signature(cert_type, fmt, mar, keyid=None):
    """Verify a mar signature, via mardor.

    Args:
        cert_type (str): the cert scope string
        fmt (str): the signing format
        mar (str): the path to the mar file
        keyid (str, optional): the key id to use (can be None)

    Raises:
        SigningScriptError: if the signature doesn't verify, or the nick isn't found

    """
    mar_verify_key = get_mar_verification_key(cert_type, fmt, keyid)
    try:
        mar_path = os.path.join(os.path.dirname(sys.executable), "mar")
        cmd = [mar_path, "-k", mar_verify_key, "-v", mar]
        log.info("Running %s", cmd)
        subprocess.check_call(cmd, stdout=sys.stdout, stderr=sys.stderr)
        log.info("Verified signature.")
    except subprocess.CalledProcessError as e:
        raise SigningScriptError(e)


def validate_mar_channel(context, mar):
    """Verify the mar channel matches an authorized pattern"""
    cert_type = task.task_cert_type(context)
    try:
        channel_id = mar.productinfo[1]
    except TypeError:
        raise SigningScriptError("Can't find mar channel id")
    allowed_channels = context.mar_channels.get(cert_type, [])
    if any(fnmatch.fnmatch(channel_id, pattern) for pattern in allowed_channels):
        return
    raise SigningScriptError(f"Cannot use mar channel id {channel_id}, expected one of {allowed_channels}")


@time_async_function
async def sign_mar384_with_autograph_hash(context, from_, fmt, to=None, **kwargs):
    """Signs a hash with autograph, injects it into the file, and writes the result to arg `to` or `from_` if `to` is None.

    Args:
        context (Context): the signing context
        from_ (str): the source file to sign
        fmt (str): the format to sign with
        to (str, optional): the target path to sign to. If None, overwrite
            `from_`. Defaults to None.

    Raises:
        aiohttp.ClientError: on failure
        SigningScriptError: when no suitable signing server is found for fmt

    Returns:
        str: the path to the signed file

    """
    cert_type = task.task_cert_type(context)
    # Get any key id that the task may have specified
    fmt, keyid = utils.split_autograph_format(fmt)
    # Call to check that we have a server available
    get_autograph_config(context.autograph_configs, cert_type, [fmt], raise_on_empty=True)

    hash_algo, expected_signature_length = "sha384", 512

    # Add a dummy signature into a temporary file (TODO: dedup with mardor.cli do_hash)
    with tempfile.TemporaryFile() as tmp:
        with open(from_, "rb") as f:
            add_signature_block(f, tmp, hash_algo)

        tmp.seek(0)

        with MarReader(tmp) as m:
            validate_mar_channel(context, m)

            hashes = m.calculate_hashes()
        h = hashes[0][1]

    signature = await sign_hash_with_autograph(context, h, fmt, keyid)

    # Add a signature to the MAR file (TODO: dedup with mardor.cli do_add_signature)
    if len(signature) != expected_signature_length:
        raise SigningScriptError(
            "signed mar hash signature has invalid length for hash algo {}. Got {} expected {}.".format(hash_algo, len(signature), expected_signature_length)
        )

    # use the tmp file in case param `to` is `from_` which causes stream errors
    tmp_dst = tempfile.NamedTemporaryFile(mode="w+b", delete=False)
    with open(tmp_dst.name, "w+b") as dst:
        with open(from_, "rb") as src:
            add_signature_block(src, dst, hash_algo, signature)

    to = to or from_
    shutil.copyfile(tmp_dst.name, to)
    os.unlink(tmp_dst.name)

    verify_mar_signature(cert_type, fmt, to, keyid)

    log.info("wrote mar with autograph signed hash %s to %s", from_, to)
    return to


@time_async_function
async def sign_widevine_with_autograph(context, from_, blessed, fmt, to=None):
    """Create a widevine signature using autograph as a backend.

    Args:
        context (Context): the signing context
        from_ (str): the source file to sign
        fmt (str): the format to sign with
        blessed (bool): whether to use blessed signing or not
        to (str, optional): the target path to sign to. If None, write to
            `{from_}.sig`. Defaults to None.

    Raises:
        aiohttp.ClientError: on failure
        SigningScriptError: when no suitable signing server is found for fmt

    Returns:
        str: the path to the signature file

    """
    if not widevine:
        raise ImportError("widevine module not available")

    log.debug(f"sign_widevine_with_autograph: blessed is {blessed}")
    log.debug(f"sign_widevine_with_autograph: fmt is {fmt}")
    to = to or f"{from_}.sig"
    flags = 1 if blessed else 0

    h = widevine.generate_widevine_hash(from_, flags)

    signature = await sign_hash_with_autograph(context, h, fmt)

    with open(to, "wb") as fout:
        certificate = open(context.config["widevine_cert"], "rb").read()
        sig = widevine.generate_widevine_signature(signature, certificate, flags)
        fout.write(sig)
    return to


@time_async_function
async def sign_omnija_with_autograph(context, from_, fmt):
    """Sign the omnija file specified using autograph.

    This function overwrites from_
    rebuild it using the signed meta-data and the original omni.ja
    in order to facilitate the performance wins we do as part of the build

    Args:
        context (Context): the signing context
        from_ (str): the source file to sign (overwrites)

    Raises:
        aiohttp.ClientError: on failure
        SigningScriptError: when no suitable signing server is found for fmt

    Returns:
        str: the path to the signature file

    """
    signed_out = tempfile.mkstemp(prefix="oj_signed", suffix=".ja", dir=context.config["work_dir"])[1]
    merged_out = tempfile.mkstemp(prefix="oj_merged", suffix=".ja", dir=context.config["work_dir"])[1]

    await sign_file_with_autograph(context, from_, fmt, to=signed_out, extension_id="omni.ja@mozilla.org")
    await merge_omnija_files(orig=from_, signed=signed_out, to=merged_out)
    with open(from_, "wb") as fout:
        with open(merged_out, "rb") as fin:
            fout.write(fin.read())
    return from_


@time_async_function
async def merge_omnija_files(orig, signed, to):
    """Merge multiple omnijar files together.

    This takes the original file, and reads it in, including performance
    characteristics (e.g. jarlog ordering for preloading),
    then adds data from the "signed" copy (the META-INF folder)
    and finally writes it all out to a new omni.ja file.

    Args:
        context (Context): the signing context
        orig (str): the source file to sign
        signed (str): the signed file, without optimizations
        to (str): the output path for the merge

    Returns:
        bool: always True if function succeeded.

    """
    orig_jarreader = mozjar.JarReader(orig)
    with mozjar.JarWriter(to, compress=orig_jarreader.compression) as to_writer:
        for origjarfile in orig_jarreader:
            to_writer.add(origjarfile.filename, origjarfile, compress=origjarfile.compress)
        # Use ZipFile here because mozjar can't read the signed copies
        signed_zip = zipfile.ZipFile(signed, "r")
        for fname in signed_zip.namelist():
            if fname.startswith("META-INF"):
                to_writer.add(fname, signed_zip.open(fname, "r"))
        if orig_jarreader.last_preloaded:
            jarlog = list(orig_jarreader.entries.keys())
            preloads = jarlog[: jarlog.index(orig_jarreader.last_preloaded) + 1]
            to_writer.preload(preloads)
    return True


# sign_authenticode_file {{{1
async def _winsign_helper(error_message, *args, **kwargs):
    """Raise an exception if winsign.sign.sign_file returns False to enable retries."""
    # winsign.sign.sign_file signature is (infile, outfile, ...), so outfile is args[1].
    # On a prior failed attempt, osslsigncode may have already written outfile to disk;
    # leaving it there makes the next attempt fail with "Overwriting an existing file
    # is not supported." — masking the original transient error.
    outfile = args[1]
    pathlib.Path(outfile).unlink(missing_ok=True)
    if not await winsign.sign.sign_file(*args, **kwargs):
        raise SigningScriptError(error_message)


@time_async_function
async def sign_authenticode_file(context, orig_path, fmt, *, authenticode_comment=None):
    """Sign a file in-place with authenticode, using autograph as a backend.

    Args:
        context (Context): the signing context
        orig_path (str): the source file to sign
        fmt (str): the format to sign with
        comment (str): The authenticode comment to sign with, if present.
                       currently only used for msi files.
                       (Defaults to None)

    Returns:
        True on success, False otherwise

    """
    if winsign.osslsigncode.is_signed(orig_path):
        log.info("%s is already signed", orig_path)
        return True

    fmt, keyid = utils.split_autograph_format(fmt)

    async def signer(digest, digest_algo):
        try:
            return await sign_hash_with_autograph(context, digest, fmt, keyid)
        except Exception:
            log.exception("Error signing authenticode hash with autograph")
            raise

    infile = orig_path
    outfile = orig_path + "-new"
    digest_algo = "sha256"

    timestampfile = context.config["authenticode_ca_timestamp"]

    cafile_key = "authenticode_ca"
    cert_key = "authenticode_cert"

    if fmt in ("gcp_prod_autograph_authenticode_ev_202412", "stage_autograph_authenticode_ev_202412"):
        cafile_key = f"{cafile_key}_ev"
        cert_key = f"{cert_key}_ev"

    if keyid:
        # Sometimes a given keyid may chain up to a shared intermediate, and
        # sometimes it may not. Check if a ca.crt with the given keyid exists
        # and fallback to the regular one if it doesn't.
        cafile = context.config.get(f"{cafile_key}_{keyid}", context.config[cafile_key])
        certs = load_pem_certs(open(context.config[f"{cert_key}_{keyid}"], "rb").read())
    else:
        cafile = context.config[cafile_key]
        certs = load_pem_certs(open(context.config[cert_key], "rb").read())

    url = context.config["authenticode_url"]
    if fmt in (
        "autograph_authenticode_sha2_rfc3161_stub",
        "gcp_prod_autograph_authenticode_sha2_rfc3161_stub",
        "stage_autograph_authenticode_sha2_rfc3161_stub",
    ):
        fmt = fmt.removesuffix("_rfc3161_stub")
        timestamp_style = "rfc3161"
    else:
        timestamp_style = context.config["authenticode_timestamp_style"]
    timestamp_url = context.config["authenticode_timestamp_url"]
    if fmt.endswith("stub"):
        crosscert = context.config["authenticode_cross_cert"]
    else:
        crosscert = None

    if authenticode_comment and orig_path.endswith(".msi"):
        log.info("Using comment '%s' to sign %s", authenticode_comment, orig_path)
    elif authenticode_comment:
        log.info("Not using specified comment to sign %s, not yet implemented for non *.msi files.", orig_path)
        authenticode_comment = None

    winsign_kwargs = {
        "cafile": cafile,
        "timestampfile": timestampfile,
        "url": url,
        "comment": authenticode_comment,
        "crosscert": crosscert,
        "timestamp_style": timestamp_style,
        "timestamp_url": timestamp_url,
    }
    log.info(f"running winsign.sign.sign_file with kwargs {winsign_kwargs}...")
    # Retry winsign.sign.sign_file, because the timestamp server can hiccup
    await retry_async(
        _winsign_helper,
        args=(f"Couldn't sign {orig_path}", infile, outfile, digest_algo, certs, signer),
        kwargs=winsign_kwargs,
    )
    os.rename(outfile, infile)

    return True


# sign_authenticode {{{1
@time_async_function
async def sign_authenticode(context, orig_path, fmt, *, authenticode_comment=None, **kwargs):
    """Sign a file with authenticode, using autograph as a backend.

    Supported formats are a single file or a zip.

    If a zip is passed in, extract it and only sign unsigned files that don't
    match certain patterns (see `_should_sign_windows`). Then recreate the zip.

    Args:
        context (Context): the signing context
        orig_path (str): the source file to sign
        fmt (str): the format to sign with
        comment (str): The authenticode comment to sign with, if present.
                       currently only used for msi files.
                       (Defaults to None)

    Returns:
        str: the path to the signed file or re-created zip

    """
    _, file_extension = os.path.splitext(orig_path)
    # This will get cleaned up when we nuke `work_dir`. Clean up at that point
    # rather than immediately after `sign_signcode`, to optimize task runtime
    # speed over disk space.
    tmp_dir = None
    # Extract the zipfile
    if file_extension == ".zip":
        tmp_dir = tempfile.mkdtemp(prefix="zip", dir=context.config["work_dir"])
        files = await _extract_zipfile(context, orig_path, tmp_dir=tmp_dir)
    else:
        files = [orig_path]
    files_to_sign = [file for file in files if _should_sign_windows(file)]
    if not files_to_sign:
        raise SigningScriptError("Did not find any files to sign, all files: {}".format(files))

    # Sign the appropriate inner files
    tasks = [asyncio.create_task(sign_authenticode_file(context, file_, fmt, authenticode_comment=authenticode_comment)) for file_ in files_to_sign]
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
    [f.result() for f in done]
    if file_extension == ".zip":
        # Recreate the zipfile
        await _create_zipfile(context, orig_path, files, tmp_dir=tmp_dir)
    return orig_path


def _can_notarize(filename, supported_extensions):
    """
    Check if file can be notarized based on extension
    """
    _, extension = os.path.splitext(filename)
    return extension in supported_extensions


async def _notarize_single(path, creds_path, staple=True):
    """Notarizes a single app/pkg retrying if necessary"""
    ATTEMPTS = 5
    # Notarize
    submission_id = await retry_async(
        func=rcodesign_notarize,
        args=(path, creds_path),
        attempts=ATTEMPTS,
        retry_exceptions=RCodesignError,
    )
    # Wait for notary to be done
    await retry_async(
        func=rcodesign_notary_wait,
        args=(submission_id, creds_path),
        attempts=ATTEMPTS,
        retry_exceptions=RCodesignError,
    )
    if not staple:
        return
    # Staple
    await retry_async(
        func=rcodesign_staple,
        args=[path],
        attempts=ATTEMPTS,
        retry_exceptions=RCodesignError,
    )


async def _notarize_pkg(context, path, workdir):
    """Notarizes a .pkg file"""
    # Copy pkg to notarization_workdir
    pkg_path = shutil.copy2(path, workdir)
    workdir_files = os.listdir(workdir)

    # Filter supported file extensions
    supported_files = [filename for filename in workdir_files if _can_notarize(filename, (".pkg",))]
    if not supported_files:
        raise SigningScriptError("No supported files found")

    # Notarize
    for file in supported_files:
        await _notarize_single(os.path.join(workdir, file), context.apple_credentials_path)

    # Copy pkg back - returns the destination path
    return shutil.copy2(pkg_path, path)


async def _notarize_geckodriver(context, path, workdir):
    """Notarize geckodriver binary"""
    _, extension = os.path.splitext(path)
    all_file_names = await _extract_tarfile(context, path, extension, tmp_dir=workdir)
    # Zip geckodriver to notarization_workdir
    #  rCodesign doesn't know how to notarize other types of containers
    zip_path = await _create_zipfile(context, os.path.join(workdir, "geckodriver.zip"), all_file_names, workdir)
    # Notarize without stapling
    await _notarize_single(zip_path, context.apple_credentials_path, staple=False)
    # Return original signed file
    return path


async def _notarize_all(context, path, workdir):
    """
    Notarizes all files in a tarball

    @Deprecated: This function is deprecated and will be removed in the future. Use apple_notarize_stacked instead.
    """
    _, extension = os.path.splitext(path)
    # Attempt extracting
    await _extract_tarfile(context, path, extension, tmp_dir=workdir)
    workdir_files = os.listdir(workdir)

    # Filter supported file extensions
    #  We also support .pkg in case it's a tarball with .app + .pkg inside
    supported_files = [filename for filename in workdir_files if _can_notarize(filename, (".app", ".pkg"))]
    if not supported_files:
        raise SigningScriptError("No supported files found")

    # Notarize
    for file in supported_files:
        await _notarize_single(os.path.join(workdir, file), context.apple_credentials_path)

    # List all files from workdir for tarball
    all_files = []
    for root, _, files in os.walk(workdir):
        for f in files:
            all_files.append(os.path.join(root, f))

    # Compress files and return path to tarball
    return await _create_tarfile(context, path, all_files, extension, workdir)


@time_async_function
async def apple_notarize(context, path, *args, **kwargs):
    """
    Notarizes given package(s) using rcodesign.

    @Deprecated: This function is deprecated and will be removed in the future. Use apple_notarize_stacked instead.
    """
    # Setup workdir
    notarization_workdir = os.path.join(context.config["work_dir"], "apple_notarize")
    utils.mkdir(notarization_workdir)

    _, extension = os.path.splitext(path)
    if extension == ".pkg":
        return await _notarize_pkg(context, path, notarization_workdir)
    else:
        return await _notarize_all(context, path, notarization_workdir)


@time_async_function
async def apple_notarize_geckodriver(context, path, *args, **kwargs):
    """
    Notarizes given geckodriver package using rcodesign.
    """
    # Setup workdir
    notarization_workdir = os.path.join(context.config["work_dir"], "apple_notarize")
    shutil.rmtree(notarization_workdir, ignore_errors=True)
    utils.mkdir(notarization_workdir)

    return await _notarize_geckodriver(context, path, notarization_workdir)


@time_async_function
async def apple_notarize_openh264_plugin(context, path, *args, **kwargs):
    """
    Notarizes given openh264 plugin using rcodesign.
    """
    # Setup workdir.
    notarization_workdir = os.path.join(context.config["work_dir"], "apple_notarize")
    shutil.rmtree(notarization_workdir, ignore_errors=True)
    utils.mkdir(notarization_workdir)
    # The artifact from the openh264 plugin build task is already a .zip file.
    await _notarize_single(path, context.apple_credentials_path, staple=False)
    return path


@time_async_function
async def sign_rpm_pkg(context, path, fmt, **kwargs):
    """Sign an RPM package using autograph

    Args:
        context (Context): the signing context
        path (str): the path of the RPM file to sign
        fmt (str): the format to sign with

    Returns:
        str: the path to the signed RPM file
    """
    if not path.endswith(".rpm"):
        raise SigningScriptError(f"Expected a .rpm file, got: {path}")

    cert_type = task.task_cert_type(context)
    autograph_config = get_autograph_config(context.autograph_configs, cert_type, [fmt], raise_on_empty=True)

    with open(path, "rb") as f:
        signed_files = await sign_with_autograph(context.session, autograph_config, [f], fmt, "files")

    signed_file = signed_files[0]
    signed_content = base64.b64decode(signed_file["content"])
    with open(path, "wb") as f:
        f.write(signed_content)

    return path


async def _notarize_wait_staple_batch(context, paths, attempts):
    """Serial notarize-submit, notary-wait, then staple for a list of paths.

    No-op on empty list. Each step wraps the rcodesign call in retry_async
    with the given attempt budget, raising RCodesignError on exhaustion.
    """
    if not paths:
        return
    submissions_map = {}
    for path in paths:
        submissions_map[path] = await retry_async(
            func=rcodesign_notarize,
            args=(path, context.apple_credentials_path),
            attempts=attempts,
            retry_exceptions=RCodesignError,
        )
    for path, submission_id in submissions_map.items():
        await retry_async(
            func=rcodesign_notary_wait,
            args=(submission_id, context.apple_credentials_path),
            attempts=attempts,
            retry_exceptions=RCodesignError,
        )
    for path in submissions_map.keys():
        await retry_async(
            func=rcodesign_staple,
            args=[path],
            attempts=attempts,
            retry_exceptions=RCodesignError,
        )


async def _probe_staple_collect_failures(paths, probe_kwargs):
    """Staple-probe each path; return the subset whose probe raised RCodesignError.

    A successful probe means the notarization ticket already exists server-side
    (transitively via a parent .pkg, a prior run, or a sibling task), so the path
    needs no fresh notarization. ``probe_kwargs`` is forwarded to retry_async.
    """
    needs_notarization = []
    for path in paths:
        try:
            await retry_async(
                func=rcodesign_staple,
                args=[path],
                retry_exceptions=RCodesignError,
                **probe_kwargs,
            )
        except RCodesignError:
            needs_notarization.append(path)
    return needs_notarization


@time_async_function
async def apple_notarize_stacked(context, filelist_dict):
    """
    Notarizes multiple packages using rcodesign.

    Fully notarizes and staples .pkg paths first, then probes each .app with
    a short-retry staple attempt. .apps that fail the probe fall back to the
    full notarize/wait/staple pipeline. This avoids redundant notarization
    requests for .apps that become valid transitively via their parent .pkg.

    On a rerun (RUN_ID != 0) the .pkgs were likely already submitted to Apple by
    a prior run, so their notarization tickets already exist server-side; we
    probe-staple each .pkg first and only re-notarize the ones whose probe fails.
    """
    ATTEMPTS = 5
    STAPLE_PROBE_RETRY_KWARGS = {"attempts": 3, "sleeptime_kwargs": {"delay_factor": 15}}

    # Cast RUN_ID
    run_id = int(os.environ.get("RUN_ID") or 0)
    log.info(f"apple_notarize_stacked run_id={run_id}")

    relpath_index_map = {}
    paths_to_notarize = []
    task_index = 0

    # Create list of files to be notarized + check for potential problems
    for relpath, path_dict in filelist_dict.items():
        task_index += 1
        relpath_index_map[relpath] = task_index
        notarization_workdir = os.path.join(context.config["work_dir"], f"apple_notarize-{task_index}")
        shutil.rmtree(notarization_workdir, ignore_errors=True)
        utils.mkdir(notarization_workdir)
        _, extension = os.path.splitext(relpath)
        if extension == ".pkg":
            path = os.path.join(notarization_workdir, relpath)
            utils.copy_to_dir(path_dict["full_path"], notarization_workdir, target=relpath)
            paths_to_notarize.append(path)
        elif extension == ".gz":
            await _extract_tarfile(context, path_dict["full_path"], extension, notarization_workdir)
            workdir_files = os.listdir(notarization_workdir)
            supported_files = [filename for filename in workdir_files if _can_notarize(filename, (".app", ".pkg"))]
            if not supported_files:
                raise SigningScriptError(f"No supported files found for file {relpath}")
            for file in supported_files:
                path = os.path.join(notarization_workdir, file)
                paths_to_notarize.append(path)
        else:
            raise SigningScriptError(f"Unsupported file extension: {extension} for file {relpath}")

    pkg_paths = [p for p in paths_to_notarize if p.endswith(".pkg")]
    app_paths = [p for p in paths_to_notarize if p.endswith(".app")]

    # Phase A: full notarize/wait/staple pipeline for every .pkg. On a rerun the
    # .pkgs were likely already submitted to Apple by a prior run, so probe-staple
    # each one first (single attempt — a prior-run ticket is already propagated)
    # and only re-notarize the ones whose probe fails.
    # The probe only succeeds for submissions Apple has already finished
    # processing (Accepted); a .pkg still in flight from the prior run can't be
    # stapled yet, so it falls through and gets re-submitted. In order to fix this
    # corner case we'd need to persist submission ids across runs.
    if run_id != 0:
        pkgs_needing_notarization = await _probe_staple_collect_failures(pkg_paths, {"attempts": 1})
        await _notarize_wait_staple_batch(context, pkgs_needing_notarization, ATTEMPTS)
    else:
        await _notarize_wait_staple_batch(context, pkg_paths, ATTEMPTS)

    # Phase B: staple probe per .app; success means the .app was transitively
    # validated by its parent .pkg in Phase A. When no .pkg ran in Phase A,
    # there's no parent ticket to wait for, so probe just once (no retry).
    # The single-attempt probe also covers the split-task case: .apps and
    # .pkgs can be notarized in separate tasks with an app->pkg dependency
    # in CI, so by the time the .app task runs its parent .pkg is already
    # stapled and the probe succeeds on the first try.
    # NOTE: gate on pkg_paths (not the post-probe failure list) — on a rerun
    # where every .pkg probe succeeds, the apps still have a parent ticket and
    # so still warrant the longer retry budget.
    probe_kwargs = STAPLE_PROBE_RETRY_KWARGS if pkg_paths else {"attempts": 1}
    apps_needing_notarization = await _probe_staple_collect_failures(app_paths, probe_kwargs)

    # Phase C: full pipeline fallback for .apps that failed the probe
    await _notarize_wait_staple_batch(context, apps_needing_notarization, ATTEMPTS)

    # Wrap up
    stapled_files = []
    for relpath, path_dict in filelist_dict.items():
        task_index = relpath_index_map[relpath]
        notarization_workdir = os.path.join(context.config["work_dir"], f"apple_notarize-{task_index}")
        target_path = os.path.join(context.config["work_dir"], relpath)
        if not os.path.exists(os.path.dirname(target_path)):
            utils.mkdir(os.path.dirname(target_path))
        _, extension = os.path.splitext(relpath)
        # Pkgs don't need to be tarred
        if extension == ".pkg":
            utils.copy_to_dir(os.path.join(notarization_workdir, relpath), os.path.dirname(target_path))
        else:
            all_files = []
            for root, _, files in os.walk(notarization_workdir):
                for f in files:
                    all_files.append(os.path.join(root, f))
            await _create_tarfile(context, target_path, all_files, extension, notarization_workdir)
        stapled_files.append(target_path)
    return stapled_files
