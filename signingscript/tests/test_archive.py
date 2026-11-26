import os
import shutil
import tarfile
import zipfile
from contextlib import contextmanager
from io import BytesIO

import pytest
from conftest import BASE_DIR, SERVER_CONFIG_PATH, TEST_DATA_DIR, make_tarfile, make_test_tarfile, make_zipfile
from scriptworker.utils import makedirs

import signingscript.archive as archive
from signingscript.exceptions import SigningScriptError
from signingscript.utils import get_hash


@contextmanager
def context_die(*args, **kwargs):
    raise SigningScriptError("dying")


def is_tarfile(archive_path):
    try:
        import tarfile

        tarfile.open(archive_path)
    except tarfile.ReadError:
        return False
    return True


async def assert_file_permissions(archive_path):
    with tarfile.open(archive_path, mode="r") as t:
        for member in t.getmembers():
            assert member.uid == 0
            assert member.gid == 0


async def helper_archive(context, filename, create_fn, extract_fn, *args):
    tmpdir = context.config["artifact_dir"]
    archive_path = os.path.join(context.config["work_dir"], filename)
    # Add a directory to tickle the tarfile isfile() call
    files = [__file__, SERVER_CONFIG_PATH]
    await create_fn(context, archive_path, [__file__, SERVER_CONFIG_PATH], *args, tmp_dir=BASE_DIR)
    # Not relevant for zip
    if is_tarfile(archive_path):
        await assert_file_permissions(archive_path)
    await extract_fn(context, archive_path, *args, tmp_dir=tmpdir)
    for path in files:
        target_path = os.path.join(tmpdir, os.path.relpath(path, BASE_DIR))
        assert os.path.exists(target_path)
        assert os.path.isfile(target_path)
        hash1 = get_hash(path)
        hash2 = get_hash(target_path)
        assert hash1 == hash2


# _create_zipfile {{{1
@pytest.mark.asyncio
async def test_get_zipfile_listing():
    listing = archive._get_zipfile_listing(os.path.join(TEST_DATA_DIR, "test.zip"))
    assert sorted(info.filename for info in listing.members) == ["a", "b", "c/", "c/d", "c/e/", "c/e/f"]
    assert sorted(listing.names.values()) == ["a", "b", "c", "c/d", "c/e", "c/e/f"]
    assert sorted(listing.files.values()) == ["a", "b", "c/d", "c/e/f"]
    assert listing.regular == listing.files
    assert listing.non_dir_names == {"a", "b", "c/d", "c/e/f"}
    assert {name: listing.members[index].filename for name, index in listing.indexes.items()} == {"a": "a", "b": "b", "c/d": "c/d", "c/e/f": "c/e/f"}


@pytest.mark.asyncio
async def test_working_zipfile(context):
    archive_path = os.path.join(context.config["work_dir"], "foo.zip")
    files = [__file__, SERVER_CONFIG_PATH]
    await archive._create_zipfile(context, archive_path, files, tmp_dir=BASE_DIR)
    with zipfile.ZipFile(archive_path) as z:
        for path in files:
            with open(path, "rb") as fh:
                assert z.read(os.path.relpath(path, BASE_DIR)) == fh.read()


@pytest.mark.asyncio
async def test_bad_create_zipfile(context, mocker):
    mocker.patch.object(zipfile, "ZipFile", new=context_die)
    with pytest.raises(SigningScriptError):
        await archive._create_zipfile(context, "foo.zip", [])


# archive member name validation {{{1
def _tarinfo(name, kind="file", linkname=""):
    info = tarfile.TarInfo(name)
    info.type = {
        "file": tarfile.REGTYPE,
        "dir": tarfile.DIRTYPE,
        "symlink": tarfile.SYMTYPE,
        "hardlink": tarfile.LNKTYPE,
        "fifo": tarfile.FIFOTYPE,
        "chr": tarfile.CHRTYPE,
    }[kind]
    info.linkname = linkname
    return info


# A typical mac bundle layout, with internal symlinks
_BUNDLE = [
    ("./", "dir"),
    ("./Foo.app/Contents/MacOS/foo", "file"),
    ("./Foo.app/Contents/Frameworks/Bar.framework/Versions/A/Bar", "file"),
    ("./Foo.app/Contents/Frameworks/Bar.framework/Versions/Current", "symlink", "A"),
    ("./Foo.app/Contents/Frameworks/Bar.framework/Bar", "symlink", "Versions/Current/Bar"),
    ("./Foo.app/Contents/Resources/link", "symlink", "../MacOS/foo"),
]


@pytest.mark.parametrize(
    "extra",
    (
        [],
        [("dangling", "symlink", "does/not/exist")],
        [("a/up", "symlink", "../Foo.app")],
        # a plain chain of links is fine
        [("l0", "symlink", "Foo.app")] + [("l{}".format(i), "symlink", "l{}".format(i - 1)) for i in range(1, 20)],
    ),
)
def test_validate_tar_members(extra):
    archive._validate_tar_members([_tarinfo(*m) for m in _BUNDLE + extra])


@pytest.mark.parametrize(
    "extra",
    (
        [("hard", "hardlink", "Foo.app/Contents/MacOS/foo")],
        [("pipe", "fifo")],
        [("dev", "chr")],
        [("./Foo.app/Contents/MacOS/foo", "file")],
        [("Foo.app/Contents/MacOS/foo", "file")],
        [("evil", "symlink", "/etc")],
        [("evil", "symlink", "..")],
        [("a/evil", "symlink", "../../etc")],
        [("evil", "symlink", "")],
        [("evil", "symlink", ".")],
        [("a/evil", "symlink", "..")],
        [("lnk", "symlink", "Foo.app"), ("lnk/x", "file")],
        [("lnk/x", "file"), ("lnk", "symlink", "Foo.app")],
        # each target looks contained by itself, but following d/y escapes
        [("d/y", "symlink", "../a"), ("x", "symlink", "d/y/../../q")],
        [("loop1", "symlink", "loop2"), ("loop2", "symlink", "loop1")],
        [(".", "symlink", "Foo.app")],
        # every link resolves to Foo.app, but resolving lN follows 2^N links
        [("l0", "symlink", "Foo.app")] + [("l{}".format(i), "symlink", "l{0}/../l{0}".format(i - 1)) for i in range(1, 100)],
    ),
)
def test_validate_tar_members_refuses(extra):
    with pytest.raises(SigningScriptError):
        archive._validate_tar_members([_tarinfo(*m) for m in _BUNDLE + extra])


@pytest.mark.asyncio
async def test_extract_tarfile_refuses_hardlink(context, tmp_path):
    host_file = tmp_path / "host"
    host_file.write_bytes(b"host file")
    from_ = os.path.join(context.config["work_dir"], "evil.tar.gz")
    with tarfile.open(from_, mode="w:gz") as t:
        info = tarfile.TarInfo("ok")
        info.size = 2
        t.addfile(info, BytesIO(b"ok"))
        t.addfile(_tarinfo("link", "hardlink", str(host_file)))
    tmp_dir = os.path.join(context.config["work_dir"], "untarred")
    with pytest.raises(SigningScriptError):
        archive._get_tarfile_listing(from_, "gz")
    with pytest.raises(SigningScriptError):
        await archive._extract_tarfile(context, from_, "gz", tmp_dir=tmp_dir)
    assert os.listdir(tmp_dir) == []
    assert host_file.read_bytes() == b"host file"


@pytest.mark.parametrize(
    "names,raises",
    (
        # well formed archives
        (["a", "b", "c/", "c/d", "c/e/", "c/e/f"], False),
        ([".", "./a", "./c/", "./c/d"], False),
        (["c/e/f"], False),
        # absolute member names
        (["/etc/passwd"], True),
        (["a", "/tmp/evil"], True),
        (["/"], True),
        # parent directory traversal
        (["../evil"], True),
        (["a/../../evil"], True),
        (["a/.."], True),
        # empty components
        ([""], True),
        (["a//b"], True),
    ),
)
def test_validate_archive_member_names(names, raises):
    if raises:
        with pytest.raises(SigningScriptError):
            archive._validate_archive_member_names(names)
    else:
        archive._validate_archive_member_names(names)


@pytest.mark.parametrize(
    "path,top_dir,expected",
    (
        ("/a/b/c", "/a", "b/c"),
        ("/a/b/", "/a", "b"),
        ("/a/./b", "/a", "b"),
        ("/a", "/a", "."),
        ("/etc/passwd", "/a", None),
        ("/a/../b", "/a", None),
        ("b/c", "/a", None),
    ),
)
def test_relpath_in_dir(path, top_dir, expected):
    if expected is None:
        with pytest.raises(SigningScriptError):
            archive._relpath_in_dir(path, top_dir)
    else:
        assert archive._relpath_in_dir(path, top_dir) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ("/etc/passwd", "../evil", "a/../../evil", "a//b"))
async def test_get_zipfile_listing_illegal_member(context, name):
    """A bad archive is refused when we first read it, before anything is extracted."""
    from_ = os.path.join(context.config["work_dir"], "evil.zip")
    make_zipfile(from_, ["ok", name])
    with pytest.raises(SigningScriptError):
        archive._get_zipfile_listing(from_)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ("/etc/passwd", "../evil", "a/../../evil", "a//b"))
async def test_get_tarfile_listing_illegal_member(context, name):
    """A bad archive is refused when we first read it, before anything is extracted."""
    from_ = os.path.join(context.config["work_dir"], "evil.tar.gz")
    make_tarfile(from_, ["ok", name])
    with pytest.raises(SigningScriptError):
        archive._get_tarfile_listing(from_, "gz")


@pytest.mark.asyncio
async def test_get_tarfile_listing_validates_non_file_members(context):
    """Members we don't return still have to be sane: a bad name anywhere fails the archive."""
    from_ = os.path.join(context.config["work_dir"], "evil.tar.gz")
    with tarfile.open(from_, mode="w:gz") as t:
        info = tarfile.TarInfo(name="ok")
        info.size = 0
        t.addfile(info, BytesIO(b""))
        # A directory member, so it is filtered out of the return value.
        t.addfile(tarfile.TarInfo(name="../evil"))
    with pytest.raises(SigningScriptError):
        archive._get_tarfile_listing(from_, "gz")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ("/etc/passwd", "../evil", "a/../../evil", "a//b"))
async def test_extract_tarfile_illegal_member(context, name):
    from_ = os.path.join(context.config["work_dir"], "evil.tar.gz")
    tmp_dir = os.path.join(context.config["work_dir"], "untarred")
    make_tarfile(from_, [name])
    with pytest.raises(SigningScriptError):
        await archive._extract_tarfile(context, from_, "gz", tmp_dir=tmp_dir)


@pytest.mark.asyncio
async def test_create_zipfile_refuses_path_outside_tmp_dir(context):
    """Even if a path outside of tmp_dir is handed to us, don't read it into the archive."""
    outside = os.path.join(context.config["work_dir"], "outside.txt")
    with open(outside, "w") as fh:
        fh.write("do not repack me")
    tmp_dir = os.path.join(context.config["work_dir"], "unzipped")
    makedirs(tmp_dir)
    inside = os.path.join(tmp_dir, "a")
    with open(inside, "w") as fh:
        fh.write("fine")
    to = os.path.join(context.config["work_dir"], "repacked.zip")

    with pytest.raises(SigningScriptError):
        await archive._create_zipfile(context, to, [inside, outside], tmp_dir=tmp_dir)

    assert "do not repack me" not in open(to, "rb").read().decode("latin-1")


@pytest.mark.asyncio
async def test_create_tarfile_refuses_path_outside_tmp_dir(context):
    outside = os.path.join(context.config["work_dir"], "outside.txt")
    with open(outside, "w") as fh:
        fh.write("do not repack me")
    tmp_dir = os.path.join(context.config["work_dir"], "untarred")
    makedirs(tmp_dir)
    to = os.path.join(context.config["work_dir"], "repacked.tar.gz")

    with pytest.raises(SigningScriptError):
        await archive._create_tarfile(context, to, [outside], "gz", tmp_dir=tmp_dir)


@pytest.mark.asyncio
async def test_extract_and_create_tarfile_roundtrip(context):
    names = ["./", "./top/", "./top/sub/", "./top/sub/f", "./top/g"]
    from_ = os.path.join(context.config["work_dir"], "good.tar.gz")
    tmp_dir = os.path.join(context.config["work_dir"], "untarred")
    make_tarfile(from_, names)

    extracted = await archive._extract_tarfile(context, from_, "gz", tmp_dir=tmp_dir)
    # only regular files are returned
    assert extracted == [os.path.join(tmp_dir, f) for f in ("./top/sub/f", "./top/g")]

    to = os.path.join(context.config["work_dir"], "repacked.tar.gz")
    await archive._create_tarfile(context, to, extracted, "gz", tmp_dir=tmp_dir)
    with tarfile.open(to) as t:
        assert sorted(t.getnames()) == ["top/g", "top/sub/f"]


@pytest.mark.asyncio
async def test_zipfile_append_write(context):
    top_dir = os.path.dirname(os.path.dirname(__file__))
    rel_files = ["tests/test_script.py", "tests/test_sign.py"]
    abs_files = [os.path.join(top_dir, f) for f in rel_files]
    full_rel_files = ["a", "b", "c/", "c/d", "c/e/", "c/e/f"] + rel_files
    to = os.path.join(context.config["work_dir"], "test.zip")

    # mode='w' -- zipfile should only have these two files
    shutil.copyfile(os.path.join(TEST_DATA_DIR, "test.zip"), to)
    await archive._create_zipfile(context, to, abs_files, tmp_dir=top_dir, mode="w")
    assert sorted(zipfile.ZipFile(to).namelist()) == rel_files

    # mode='a' -- zipfile should have previous files + new files
    shutil.copyfile(os.path.join(TEST_DATA_DIR, "test.zip"), to)
    await archive._create_zipfile(context, to, abs_files, tmp_dir=top_dir, mode="a")
    assert sorted(zipfile.ZipFile(to).namelist()) == full_rel_files


# tarfile {{{1
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,compression",
    (
        (os.path.join(TEST_DATA_DIR, "test.tar.bz2"), "bz2"),
        (os.path.join(TEST_DATA_DIR, "test.tar.gz"), "gz"),
        (os.path.join(TEST_DATA_DIR, "test.tar.xz"), "xz"),
    ),
)
async def test_get_tarfile_listing(path, compression):
    listing = archive._get_tarfile_listing(path, compression)
    assert sorted(member.name for member in listing.members if member.isfile()) == ["./a", "./b", "./c/d", "./c/e/f"]
    assert sorted(listing.files.values()) == ["a", "b", "c/d", "c/e/f"]
    assert listing.regular == listing.files
    assert sorted(listing.names.values()) == [".", "a", "b", "c", "c/d", "c/e", "c/e/f"]
    assert listing.non_dir_names == {"a", "b", "c/d", "c/e/f"}


@pytest.mark.asyncio
async def test_get_tarfile_listing_symlinks(context):
    """Symlinks to regular files are repacked, but aren't regular files."""
    path = make_test_tarfile(
        os.path.join(context.config["work_dir"], "links.tar.gz"),
        [
            ("d/", "dir", None, 0o755),
            ("d/f", "file", b"f", 0o644),
            ("d/link", "symlink", "f", 0o777),
            ("dirlink", "symlink", "d", 0o777),
        ],
    )
    listing = archive._get_tarfile_listing(path, "gz")
    assert listing.files == {1: "d/f", 2: "d/link"}
    assert listing.regular == {1: "d/f"}
    assert listing.indexes == {"d/f": 1}
    assert listing.non_dir_names == {"d/f", "d/link", "dirlink"}


@pytest.mark.parametrize(
    "name,raises",
    (
        ("d/new", False),
        ("new", False),
        ("d/f", True),
        ("d", True),
        ("d/f/new", True),
        ("link/new", True),
    ),
)
def test_check_new_name(name, raises):
    listing = archive.ArchiveListing(
        members=[],
        names={0: "d", 1: "d/f", 2: "link"},
        files={1: "d/f"},
        regular={1: "d/f"},
        non_dir_names={"d/f", "link"},
    )
    if raises:
        with pytest.raises(SigningScriptError):
            listing.check_new_name(name)
    else:
        listing.check_new_name(name)


@pytest.mark.parametrize(
    "compression,expected,raises",
    (
        (".gz", "gz", False),
        ("bz2", "bz2", False),
        (".xz", "xz", False),
        ("superstrong_compression!!!", None, True),
    ),
)
def test_get_tarfile_compression(compression, expected, raises):
    if raises:
        with pytest.raises(SigningScriptError):
            archive._get_tarfile_compression(compression)
    else:
        assert archive._get_tarfile_compression(compression) == expected


@pytest.mark.asyncio
async def test_working_tarfile(context):
    await helper_archive(context, "foo.tar.gz", archive._create_tarfile, archive._extract_tarfile, "gz")


@pytest.mark.asyncio
async def test_bad_create_tarfile(context, mocker):
    mocker.patch.object(tarfile, "open", new=context_die)
    with pytest.raises(SigningScriptError):
        await archive._create_tarfile(context, "foo.tar.gz", [], ".bz2")


@pytest.mark.asyncio
async def test_bad_extract_tarfile(context, mocker):
    mocker.patch.object(tarfile, "open", new=context_die)
    with pytest.raises(SigningScriptError):
        await archive._extract_tarfile(context, "foo.tar.gz", "gz")


@pytest.mark.asyncio
async def test_tarfile_append_write(context):
    top_dir = os.path.dirname(os.path.dirname(__file__))
    rel_files = ["tests/test_script.py", "tests/test_sign.py"]
    abs_files = [os.path.join(top_dir, f) for f in rel_files]
    to = os.path.join(context.config["work_dir"], "test.tar.bz2")

    # mode='w' -- tarfile should only have these two files
    shutil.copyfile(os.path.join(TEST_DATA_DIR, "test.tar.bz2"), to)
    await archive._create_tarfile(context, to, abs_files, "bz2", tmp_dir=top_dir)
    with tarfile.open(to) as t:
        assert sorted(t.getnames()) == rel_files
