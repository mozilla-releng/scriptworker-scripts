"""Archive reading, validation and rewriting helpers for signingscript."""

import logging
import lzma
import os
import tarfile
import zipfile

from scriptworker.utils import rm

from signingscript import utils
from signingscript.exceptions import SigningScriptError
from signingscript.utils import time_async_function

log = logging.getLogger(__name__)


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
