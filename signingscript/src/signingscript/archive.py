"""Archive reading, validation and rewriting helpers for signingscript."""

import logging
import lzma
import os
import shutil
import tarfile
import tempfile
import time
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from io import BytesIO

from scriptworker.utils import rm

from signingscript import utils
from signingscript.exceptions import SigningScriptError
from signingscript.utils import time_async_function, time_function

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

    Returns:
        dict: maps the path of each symlink to the path it finally resolves
            to inside the archive. Paths are tuples of path components.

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

    resolved = {}
    for key, target in symlinks.items():
        if not split(target):
            raise SigningScriptError("Archive symlink {} has an empty target".format("/".join(key)))
        resolved[key] = resolve(key, [0])
        if not resolved[key]:
            raise SigningScriptError("Archive symlink {} points at the top of the archive".format("/".join(key)))
    return resolved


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


# xz tarballs are written with max compression
_XZ_FILTERS = [
    {"id": lzma.FILTER_LZMA2, "preset": 9 | lzma.PRESET_EXTREME},
]


def _create_xz_tarfile(to, files, rel_dir):
    """Creates an xz tarball with max compression"""
    with lzma.open(to, "wb", filters=_XZ_FILTERS) as dest, tarfile.open(mode="w|", fileobj=dest) as tf:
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


# streamed archive rewriting {{{1
#
# The signing flows below rewrite an archive by streaming its members from the
# original archive into a new one, only writing the members to sign to disk.
# Those are written to temporary files named after the member's index in the
# archive, never after the member's name.


# _normalize_member_name {{{1
def _normalize_member_name(name):
    """Return the normalized name of an archive member.

    Member names must already have passed `_validate_archive_member_names`, so
    this only drops `.` components and trailing separators.

    Args:
        name (str): the archive member name

    Returns:
        str: the normalized name, or "." for the top directory

    """
    return "/".join(part for part in name.split("/") if part not in ("", ".")) or "."


# ArchiveListing {{{1
@dataclass
class ArchiveListing:
    """The validated members of an archive, identified by their index in it.

    Attributes:
        members (list): the `zipfile.ZipInfo` or `tarfile.TarInfo` for every
            member
        names (dict): index -> normalized name, for every member
        files (dict): index -> normalized name, for the members that are
            repacked as files: zipfile members that aren't directories, and
            tarball regular files and symlinks to regular files
        regular (dict): index -> normalized name, for the members that are
            regular files: zipfile members that aren't directories, and
            tarball regular files. Only these are signed.
        non_dir_names (set): the normalized names of the members that aren't
            directories
        indexes (dict): normalized name -> index, for the members in `regular`

    """

    members: list
    names: dict
    files: dict
    regular: dict
    non_dir_names: set
    indexes: dict = field(init=False, repr=False)
    _all_names: set = field(init=False, repr=False)

    def __post_init__(self):
        self.indexes = {name: index for index, name in self.regular.items()}
        self._all_names = set(self.names.values())

    def check_new_name(self, name):
        """Refuse to add a member called `name` if it clashes with an existing member.

        Args:
            name (str): the normalized name of the new member

        Raises:
            SigningScriptError: if `name` already exists, or would be inside a
                member that isn't a directory.

        """
        parts = name.split("/")
        if name in self._all_names or any("/".join(parts[:i]) in self.non_dir_names for i in range(1, len(parts))):
            raise SigningScriptError("Can't add {}: it clashes with an existing archive member".format(name))


# _replace_file {{{1
def _replace_file(new_path, orig_path):
    """Replace `orig_path` with `new_path`, keeping the permissions of `orig_path`."""
    shutil.copymode(orig_path, new_path)
    shutil.move(new_path, orig_path)


# _get_zipfile_listing {{{1
@time_function
def _get_zipfile_listing(from_):
    """Return the validated members of a zipfile.

    Args:
        from_ (str): the path of the zipfile

    Raises:
        SigningScriptError: if the zipfile can't be read, if a member name
            isn't a plain relative path, if two members have the same name, or
            if a member is inside a file.

    Returns:
        ArchiveListing: the zipfile members

    """
    try:
        with zipfile.ZipFile(from_, mode="r") as z:
            infos = z.infolist()
    except Exception as e:
        raise SigningScriptError(e)
    _validate_archive_member_names([info.filename for info in infos])
    names = {}
    seen = set()
    for index, info in enumerate(infos):
        name = _normalize_member_name(info.filename)
        if name == "." and not info.is_dir():
            raise SigningScriptError("Unsupported archive member: {}".format(info.filename))
        if name in seen:
            raise SigningScriptError("Duplicate archive member: {}".format(info.filename))
        seen.add(name)
        names[index] = name
    files = {index: name for index, name in names.items() if not infos[index].is_dir()}
    non_dir_names = set(files.values())
    for name in names.values():
        parts = name.split("/")
        if any("/".join(parts[:i]) in non_dir_names for i in range(1, len(parts))):
            raise SigningScriptError("Archive member inside a file: {}".format(name))
    return ArchiveListing(
        members=infos,
        names=names,
        files=files,
        regular=files,
        non_dir_names=non_dir_names,
    )


# _extract_zipfile_members {{{1
@time_function
def _extract_zipfile_members(from_, listing, to_extract, in_memory=()):
    """Write some zipfile members to new files, and read others.

    Args:
        from_ (str): the path of the zipfile
        listing (ArchiveListing): the zipfile members
        to_extract (dict): index -> path to write that member to
        in_memory (iterable, optional): the indexes of members to read

    Returns:
        dict: index -> contents, for the members in `in_memory`

    """
    contents = {}
    try:
        with zipfile.ZipFile(from_, mode="r") as z:
            for index, path in to_extract.items():
                with z.open(listing.members[index]) as src, open(path, "xb") as dst:
                    shutil.copyfileobj(src, dst)
            for index in in_memory:
                contents[index] = z.read(listing.members[index])
    except Exception as e:
        raise SigningScriptError(e)
    return contents


# _repack_zipfile {{{1
@time_function
def _repack_zipfile(from_, listing, tmp_dir, replacements=None, additions=None):
    """Rewrite zipfile `from_`, replacing and adding some members.

    Entries keep their order and normalized names, files are deflated, and
    every entry gets the time it is written and the permissions of a newly
    created file or directory.

    Args:
        from_ (str): the path of the zipfile
        listing (ArchiveListing): the zipfile members
        tmp_dir (str): a temporary directory to work in
        replacements (dict, optional): index -> new contents for that member,
            as bytes or as the path of a file
        additions (dict, optional): index -> list of (name, path) for the new
            files to add right after that member

    Raises:
        SigningScriptError: on failure

    """
    replacements = replacements or {}
    additions = additions or {}
    # Give entries the permissions of a newly created file or directory
    probe = os.path.join(tmp_dir, "probe")
    os.mkdir(probe)
    open(os.path.join(probe, "file"), "xb").close()
    file_attr = (os.stat(os.path.join(probe, "file")).st_mode & 0xFFFF) << 16
    dir_attr = ((os.stat(probe).st_mode & 0xFFFF) << 16) | 0x10
    to = os.path.join(tmp_dir, "repacked")
    log.info("Rewriting zipfile {}...".format(from_))
    try:
        with zipfile.ZipFile(from_, mode="r") as z, zipfile.ZipFile(to, mode="x", compression=zipfile.ZIP_DEFLATED) as out:
            for index, info in enumerate(listing.members):
                name = listing.names[index]
                contents = replacements.get(index)
                if info.is_dir():
                    zinfo = zipfile.ZipInfo(name + "/", time.localtime()[:6])
                    zinfo.external_attr = dir_attr
                    zinfo.file_size = zinfo.compress_size = zinfo.CRC = 0
                    out.mkdir(zinfo)
                elif isinstance(contents, str):
                    out.write(contents, arcname=name)
                else:
                    zinfo = zipfile.ZipInfo(name, time.localtime()[:6])
                    zinfo.external_attr = file_attr
                    zinfo.compress_type = zipfile.ZIP_DEFLATED
                    if contents is None:
                        zinfo.file_size = info.file_size
                        src = z.open(info)
                    else:
                        zinfo.file_size = len(contents)
                        src = BytesIO(contents)
                    with src, out.open(zinfo, mode="w") as dst:
                        shutil.copyfileobj(src, dst, 1024 * 8)
                for new_name, path in additions.get(index, ()):
                    out.write(path, arcname=new_name)
    except Exception as e:
        raise SigningScriptError(e)
    _replace_file(to, from_)


# _get_tarfile_listing {{{1
@time_function
def _get_tarfile_listing(from_, compression):
    """Return the validated members of a tarball.

    Args:
        from_ (str): the path of the tarball
        compression (str): the tarball compression format

    Raises:
        SigningScriptError: if the tarball can't be read, or if any member
            fails validation.

    Returns:
        ArchiveListing: the tarball members

    """
    try:
        with tarfile.open(from_, mode="r|{}".format(compression)) as t:
            members = t.getmembers()
    except Exception as e:
        raise SigningScriptError(e)
    _validate_archive_member_names([member.name for member in members])
    resolved = _validate_tar_members(members)
    names = {index: _normalize_member_name(member.name) for index, member in enumerate(members)}
    keys = {index: tuple(name.split("/")) for index, name in names.items()}
    regular = {index: names[index] for index, member in enumerate(members) if member.isreg()}
    regular_keys = {keys[index] for index in regular}
    files = {index: name for index, name in names.items() if index in regular or (members[index].issym() and resolved[keys[index]] in regular_keys)}
    return ArchiveListing(
        members=members,
        names=names,
        files=files,
        regular=regular,
        non_dir_names={name for index, name in names.items() if not members[index].isdir()},
    )


# _extract_tarfile_members {{{1
@time_function
def _extract_tarfile_members(from_, compression, to_extract, in_memory=()):
    """Write some regular file members of a tarball to new files, and read others.

    Args:
        from_ (str): the path of the tarball
        compression (str): the tarball compression format
        to_extract (dict): index -> path to write that member to
        in_memory (iterable, optional): the indexes of members to read

    Returns:
        dict: index -> contents, for the members in `in_memory`

    """
    contents = {}
    try:
        with tarfile.open(from_, mode="r|{}".format(compression)) as t:
            for index, member in enumerate(t):
                if index in to_extract:
                    with t.extractfile(member) as src, open(to_extract[index], "xb") as dst:
                        shutil.copyfileobj(src, dst)
                elif index in in_memory:
                    with t.extractfile(member) as src:
                        contents[index] = src.read()
    except Exception as e:
        raise SigningScriptError(e)
    return contents


# _repacked_tarinfo {{{1
def _repacked_tarinfo(member, name, filter_dir):
    """Return the header for `member` in a repacked tarball.

    `member` goes through the `data` filter and its owner is reset with
    `_owner_filter`. Symlinks get mode 0o777 and the current time; files keep
    their filtered mode and their mtime.

    Args:
        member (tarfile.TarInfo): a regular file or symlink member
        name (str): the normalized member name
        filter_dir (str): an empty directory, to check `member` against

    Returns:
        tarfile.TarInfo: the new header

    """
    member = tarfile.data_filter(member, filter_dir)
    tarinfo = tarfile.TarInfo(name)
    if member.issym():
        # Symlinks get default permissions and the current time
        tarinfo.type = tarfile.SYMTYPE
        tarinfo.linkname = member.linkname
        tarinfo.mode = 0o777
        tarinfo.mtime = time.time()
    else:
        # Files keep their filtered mode, and their mtime as a float, which
        # also records it in a pax header.
        tarinfo.type = tarfile.REGTYPE
        tarinfo.mode = member.mode
        tarinfo.size = member.size
        tarinfo.mtime = float(member.mtime)
    return _owner_filter(tarinfo)


# _open_tarfile_for_writing {{{1
@contextmanager
def _open_tarfile_for_writing(name, compression, fileobj):
    """Open a new tarball writing to `fileobj`, compressed like `_create_tarfile` does.

    `name` is the file name recorded in gzip headers.
    """
    if compression == "xz":
        with lzma.open(fileobj, "wb", filters=_XZ_FILTERS) as dest, tarfile.open(mode="w|", fileobj=dest) as t:
            yield t
    else:
        with tarfile.open(name=name, mode="w:{}".format(compression), fileobj=fileobj) as t:
            yield t


# _repack_tarfile {{{1
@time_function
def _repack_tarfile(from_, compression, listing, tmp_dir, replacements=None, additions=None):
    """Rewrite tarball `from_`, replacing and adding some members.

    Only regular files and symlinks to regular files are written: directories
    and other symlinks are dropped. Names are normalized, modes go through the
    `data` filter and owners are reset.

    Args:
        from_ (str): the path of the tarball
        compression (str): the tarball compression format
        listing (ArchiveListing): the tarball members. Only the members in
            `listing.files` are written.
        tmp_dir (str): a temporary directory to work in
        replacements (dict, optional): index -> new contents for that regular
            file member, as bytes or as the path of a file
        additions (dict, optional): index -> list of (name, path) for the new
            files to add right after that member

    Raises:
        SigningScriptError: on failure

    """
    replacements = replacements or {}
    additions = additions or {}
    filter_dir = tempfile.mkdtemp(prefix="filter", dir=tmp_dir)
    to = os.path.join(tmp_dir, "repacked")
    log.info("Rewriting tarfile {}...".format(from_))
    try:
        with (
            open(to, "xb") as fileobj,
            _open_tarfile_for_writing(from_, compression, fileobj) as out,
            tarfile.open(from_, mode="r|{}".format(compression)) as t,
        ):
            for index, member in enumerate(t):
                if index not in listing.files:
                    continue
                tarinfo = _repacked_tarinfo(member, listing.files[index], filter_dir)
                contents = replacements.get(index)
                if isinstance(contents, str):
                    stat = os.stat(contents)
                    tarinfo.size = stat.st_size
                    tarinfo.mtime = stat.st_mtime
                    with open(contents, "rb") as fh:
                        out.addfile(tarinfo, fh)
                elif contents is not None:
                    tarinfo.size = len(contents)
                    tarinfo.mtime = time.time()
                    out.addfile(tarinfo, BytesIO(contents))
                elif member.isreg():
                    with t.extractfile(member) as fh:
                        out.addfile(tarinfo, fh)
                else:
                    out.addfile(tarinfo)
                for new_name, path in additions.get(index, ()):
                    tarinfo = _owner_filter(out.gettarinfo(path, arcname=new_name))
                    with open(path, "rb") as fh:
                        out.addfile(tarinfo, fh)
    except Exception as e:
        raise SigningScriptError(e)
    _replace_file(to, from_)
