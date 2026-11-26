import io
import os
import tarfile

import pytest
from scriptworker.exceptions import TaskVerificationError

from pushflatpakscript.flathub import check_and_extract_tar_archive


def _make_tar(path, members):
    with tarfile.open(path, "w:xz") as tar:
        for name, linkname in members:
            info = tarfile.TarInfo(name)
            if linkname == "dir":
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif linkname == "fifo":
                info.type = tarfile.FIFOTYPE
                tar.addfile(info)
            elif isinstance(linkname, tuple):
                info.type = tarfile.SYMTYPE
                info.linkname = linkname[1]
                tar.addfile(info)
            elif linkname is not None:
                info.type = tarfile.LNKTYPE
                info.linkname = linkname
                tar.addfile(info)
            else:
                data = b"data"
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))


@pytest.mark.parametrize(
    "topdir",
    ("repo", "other", "."),
)
def test_check_and_extract_tar_archive(tmp_path, topdir):
    tar_path = tmp_path / "flatpak.tar.xz"
    _make_tar(tar_path, [(topdir, "dir"), (f"{topdir}/config", None)])

    flatpak_path = check_and_extract_tar_archive(None, str(tar_path))

    assert flatpak_path == os.path.join(str(tmp_path), topdir)
    assert (tmp_path / topdir / "config").read_bytes() == b"data"
    assert not tar_path.exists()


@pytest.mark.parametrize("topdir", ("/abs", "..", "repo/../.."))
def test_check_and_extract_tar_archive_invalid_topdir(tmp_path, topdir):
    tar_path = tmp_path / "flatpak.tar.xz"
    _make_tar(tar_path, [(topdir, "dir"), (f"{topdir}/config", None)])

    with pytest.raises(TaskVerificationError):
        check_and_extract_tar_archive(None, str(tar_path))

    assert os.listdir(tmp_path) == ["flatpak.tar.xz"]


@pytest.mark.parametrize("linkname", ("/etc/passwd", "../../etc/passwd"))
def test_check_and_extract_tar_archive_refuses_outside_links(tmp_path, linkname):
    tar_path = tmp_path / "flatpak.tar.xz"
    _make_tar(tar_path, [("repo", "dir"), ("repo/config", None), ("repo/link", linkname)])

    with pytest.raises(TaskVerificationError):
        check_and_extract_tar_archive(None, str(tar_path))

    assert os.listdir(tmp_path) == ["flatpak.tar.xz"]


def test_check_and_extract_tar_archive_internal_symlink(tmp_path):
    tar_path = tmp_path / "flatpak.tar.xz"
    _make_tar(tar_path, [("repo", "dir"), ("repo/config", None), ("repo/alias", ("symlink", "config"))])

    flatpak_path = check_and_extract_tar_archive(None, str(tar_path))

    assert os.readlink(os.path.join(flatpak_path, "alias")) == "config"


@pytest.mark.parametrize(
    "members",
    (
        [("repo/link", "repo/config")],
        [("repo/pipe", "fifo")],
        [("repo/config", None)],
        [("repo/evil", ("symlink", "/etc"))],
        [("repo/evil", ("symlink", "../.."))],
        [("repo/evil", ("symlink", ".."))],
        [("repo/lnk", ("symlink", "objects")), ("repo/lnk/x", None)],
        [("repo/d/y", ("symlink", "../a")), ("repo/x", ("symlink", "d/y/../../../q"))],
        [("repo/a/../../evil", None)],
        [("repo/l0", ("symlink", "objects"))] + [(f"repo/l{i}", ("symlink", f"l{i - 1}/../l{i - 1}")) for i in range(1, 100)],
    ),
    ids=(
        "hardlink",
        "fifo",
        "duplicate",
        "absolute-symlink",
        "escaping-symlink",
        "symlink-to-top",
        "under-symlink",
        "symlink-chain",
        "dotdot-name",
        "symlink-doubling",
    ),
)
def test_check_and_extract_tar_archive_refuses_members(tmp_path, members):
    tar_path = tmp_path / "flatpak.tar.xz"
    _make_tar(tar_path, [("repo", "dir"), ("repo/config", None), ("repo/objects", "dir")] + members)

    with pytest.raises(TaskVerificationError):
        check_and_extract_tar_archive(None, str(tar_path))

    assert os.listdir(tmp_path) == ["flatpak.tar.xz"]
