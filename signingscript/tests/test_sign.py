import asyncio
import base64
import json
import os
import os.path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from contextlib import contextmanager
from hashlib import file_digest, sha256
from io import BufferedRandom, BytesIO
from unittest import mock

import aiohttp
import pytest
import winsign.sign
from conftest import BASE_DIR, SERVER_CONFIG_PATH, TEST_CERT_TYPE, TEST_DATA_DIR, die, does_not_raise, noop_async, noop_sync
from scriptworker.utils import makedirs

import signingscript.sign as sign
import signingscript.utils as utils
from signingscript.exceptions import SigningScriptError
from signingscript.script import set_up_gpg_keyring
from signingscript.utils import get_hash

# helper constants, fixtures, functions {{{1

INSTALL_DIR = os.path.dirname(sign.__file__)


def async_mock_return_value(value):
    """
    Return a value appropriate to assign to `mock.return_value` of an async function.

    Python 3.8 added asyncio support to mock, so setting `mock.return_value` to
    a `Future` cause the result of awaiting the result a future, rather than a
    value.
    """
    if sys.version_info >= (3, 8):
        return value
    else:
        future = asyncio.Future()
        future.set_result(value)
        return future


@contextmanager
def context_die(*args, **kwargs):
    raise SigningScriptError("dying")


def is_tarfile(archive):
    try:
        import tarfile

        tarfile.open(archive)
    except tarfile.ReadError:
        return False
    return True


class MockedSession:
    def __init__(self, signed_file=None, signature=None, exception=None):
        self.signed_file = signed_file
        self.exception = exception
        self.signature = signature
        self.post = mock.MagicMock(wraps=self.post)

    async def post(self, *args, **kwargs):
        resp = mock.MagicMock()
        resp.status = 200
        resp.json.return_value = asyncio.Future()
        if self.signed_file:
            resp.json.return_value.set_result([{"signed_file": self.signed_file}])
        if self.signature:
            resp.json.return_value.set_result([{"signature": self.signature}])
        if self.exception:
            resp.json.side_effect = self.exception
        return resp


async def assert_file_permissions(archive):
    with tarfile.open(archive, mode="r") as t:
        for member in t.getmembers():
            assert member.uid == 0
            assert member.gid == 0


async def helper_archive(context, filename, create_fn, extract_fn, *args):
    tmpdir = context.config["artifact_dir"]
    archive = os.path.join(context.config["work_dir"], filename)
    # Add a directory to tickle the tarfile isfile() call
    files = [__file__, SERVER_CONFIG_PATH]
    await create_fn(context, archive, [__file__, SERVER_CONFIG_PATH], *args, tmp_dir=BASE_DIR)
    # Not relevant for zip
    if is_tarfile(archive):
        await assert_file_permissions(archive)
    await extract_fn(context, archive, *args, tmp_dir=tmpdir)
    for path in files:
        target_path = os.path.join(tmpdir, os.path.relpath(path, BASE_DIR))
        assert os.path.exists(target_path)
        assert os.path.isfile(target_path)
        hash1 = get_hash(path)
        hash2 = get_hash(target_path)
        assert hash1 == hash2


async def fake_retry_async(func, args=(), kwargs=None, attempts=5, sleeptime_kwargs=None):
    kwargs = kwargs or {}
    return await func(*args, **kwargs)


# get_autograph_config {{{1
@pytest.mark.parametrize(
    "formats,expected",
    ((["autograph_marsha384"], utils.Autograph(*["https://127.0.0.3", "hawk_user", "hawk_secret", ["autograph_marsha384"]])), (["invalid"], None)),
)
def test_get_autograph_config(context, formats, expected):
    assert sign.get_autograph_config(context.autograph_configs, TEST_CERT_TYPE, formats) == expected


def test_get_autograph_config_raises_signingscript_error(context):
    with pytest.raises(SigningScriptError):
        sign.get_autograph_config(context.autograph_configs, TEST_CERT_TYPE, signing_formats=["invalid"], raise_on_empty=True)


# sign_file {{{1
@pytest.mark.asyncio
@pytest.mark.parametrize("to,expected", ((None, "from"), ("to", "to")))
async def test_sign_file_autograph(context, mocker, to, expected):
    context.autograph_configs = {
        TEST_CERT_TYPE: [
            utils.Autograph(*["https://autograph-hsm.dev.mozaws.net", "alice", "fs5wgcer9qj819kfptdlp8gm227ewxnzvsuj9ztycsx08hfhzu", ["autograph_mar"]])
        ]
    }
    mocker.patch.object(sign, "sign_file_with_autograph", new=noop_async)

    assert await sign.sign_file(context, "from", "autograph_mar", to=to) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "to,expected,format,options",
    (
        (None, "from", "autograph_mar", None),
        ("to", "to", "autograph_mar", None),
        ("to", "to", "autograph_apk_foo", {"zip": "passthrough"}),
        ("to", "to", "autograph_apk_sha1", {"pkcs7_digest": "SHA1", "zip": "passthrough"}),
    ),
)
async def test_sign_file_with_autograph(context, mocker, to, expected, format, options):
    open_mock = mocker.mock_open(read_data=b"0xdeadbeef")
    mocker.patch("builtins.open", open_mock, create=True)

    mocked_session = MockedSession(signed_file="bW96aWxsYQ==")
    mocker.patch.object(context, "session", new=mocked_session)

    context.autograph_configs = {
        TEST_CERT_TYPE: [utils.Autograph(*["https://autograph-hsm.dev.mozaws.net", "alice", "fs5wgcer9qj819kfptdlp8gm227ewxnzvsuj9ztycsx08hfhzu", [format]])]
    }
    assert await sign.sign_file_with_autograph(context, "from", format, to=to) == expected
    open_mock.assert_called()
    kwargs = {"input": "MHhkZWFkYmVlZg=="}
    if options:
        kwargs["options"] = options
    mocked_session.post.assert_called_with("https://autograph-hsm.dev.mozaws.net/sign/file", headers=mocker.ANY, data=mocker.ANY)
    data = mocked_session.post.call_args[1]["data"]
    data.seek(0)
    assert json.load(data) == [kwargs]


@pytest.mark.asyncio
@pytest.mark.parametrize("to,expected", ((None, "from"), ("to", "to")))
async def test_sign_file_with_autograph_invalid_format_errors(context, mocker, to, expected):
    context.autograph_configs = {}
    with pytest.raises(SigningScriptError):
        await sign.sign_file_with_autograph(context, "from", "mar", to=to)


@pytest.mark.asyncio
@pytest.mark.parametrize("to,expected", ((None, "from"), ("to", "to")))
async def test_sign_file_with_autograph_no_suitable_servers_errors(context, mocker, to, expected):
    context.autograph_configs = {}
    with pytest.raises(SigningScriptError):
        await sign.sign_file_with_autograph(context, "from", "autograph_mar", to=to)


@pytest.mark.asyncio
@pytest.mark.parametrize("to,expected", ((None, "from"), ("to", "to")))
async def test_sign_file_with_autograph_raises_http_error(context, mocker, to, expected):
    open_mock = mocker.mock_open(read_data=b"0xdeadbeef")
    mocker.patch("builtins.open", open_mock, create=True)

    mocked_session = MockedSession(signed_file="bW96aWxsYQ==", exception=aiohttp.ClientError)
    mocker.patch.object(context, "session", new=mocked_session)
    mocker.patch.object(sign, "retry_async", new=fake_retry_async)

    context.autograph_configs = {
        TEST_CERT_TYPE: [
            utils.Autograph(*["https://autograph-hsm.dev.mozaws.net", "alice", "fs5wgcer9qj819kfptdlp8gm227ewxnzvsuj9ztycsx08hfhzu", ["autograph_mar"]])
        ]
    }
    with pytest.raises(aiohttp.ClientError):
        await sign.sign_file_with_autograph(context, "from", "autograph_mar", to=to)
    open_mock.assert_called()


# sign_file_detached {{{1
@pytest.mark.asyncio
async def test_sign_file_detached(context, mocker):
    path = "hello.txt"
    data = b"Hello there!"

    h = sha256()
    h.update(data)
    expected_hash = base64.b64encode(h.digest()).decode("ascii")
    expected_signature = b"0" * 512

    open_mock = mocker.mock_open(read_data=data)
    # mock_open doesn't implement getbuffer or readinto
    open_mock.return_value.getbuffer.side_effect = lambda: memoryview(data)
    mocker.patch("builtins.open", open_mock, create=True)

    mocked_session = MockedSession(signature=base64.b64encode(expected_signature))
    mocker.patch.object(context, "session", new=mocked_session)

    context.autograph_configs = {
        TEST_CERT_TYPE: [
            utils.Autograph("https://autograph-hsm.dev.mozaws.net", "alice", "fs5wgcer9qj819kfptdlp8gm227ewxnzvsuj9ztycsx08hfhzu", ["autograph_rsa"])
        ]
    }

    result = await sign.sign_file_detached(context, path, "autograph_rsa")
    assert result == [path, f"{path}.sig"]

    mocked_session.post.assert_called_with("https://autograph-hsm.dev.mozaws.net/sign/hash", headers=mocker.ANY, data=mocker.ANY)
    called_with_data = mocked_session.post.call_args[1]["data"]
    assert json.loads(called_with_data.read())[0]["input"] == expected_hash

    open_mock.assert_called_with(f"{path}.sig", "wb")
    fh_mock = open_mock.return_value.__enter__.return_value
    fh_mock.write.assert_called_with(expected_signature)


# get_mar_verification_key {{{1
@pytest.mark.parametrize(
    "format,cert_type,keyid,raises,expected",
    (
        ("autograph_stage_mar384", "dep-signing", None, False, os.path.join(INSTALL_DIR, "data", "autograph_stage.pem")),
        ("autograph_hash_only_mar384", "release-signing", None, False, os.path.join(INSTALL_DIR, "data", "release_primary.pem")),
        ("autograph_hash_only_mar384", "unknown_cert_type", None, True, None),
        ("unknown_format", "dep", None, True, None),
        ("autograph_hash_only_mar384", "release-signing", "firefox_20190321_rel", False, os.path.join(INSTALL_DIR, "data", "firefox_20190321_rel.pem")),
        ("autograph_hash_only_mar384", "release-signing", "../firefox_20190321_rel", True, None),
    ),
)
def test_get_mar_verification_key(format, cert_type, keyid, raises, expected):
    if raises:
        with pytest.raises(SigningScriptError):
            sign.get_mar_verification_key(cert_type, format, keyid)
    else:
        assert sign.get_mar_verification_key(cert_type, format, keyid) == expected


# verify_mar_signature {{{1
@pytest.mark.parametrize("raises", (True, False))
def test_verify_mar_signature(mocker, raises):
    def fake_check_call(*args, **kwargs):
        if raises:
            raise subprocess.CalledProcessError("x", "foo")

    mocker.patch.object(subprocess, "check_call", new=fake_check_call)
    if raises:
        with pytest.raises(SigningScriptError):
            sign.verify_mar_signature("dep-signing", "autograph_stage_mar384", "foo")
    else:
        sign.verify_mar_signature("dep-signing", "autograph_stage_mar384", "foo")


# sign_mar384_with_autograph_hash {{{1
@pytest.mark.asyncio
@pytest.mark.parametrize("to,expected", ((None, "from"), ("to", "to")))
async def test_sign_mar384_with_autograph_hash(context, mocker, to, expected):
    open_mock = mocker.mock_open(read_data=b"0xdeadbeef")
    mocker.patch("builtins.open", open_mock, create=True)

    mocked_session = MockedSession(signature=base64.b64encode(b"0" * 512))
    mocker.patch.object(context, "session", new=mocked_session)

    add_signature_mock = mocker.Mock()
    mocker.patch("signingscript.sign.add_signature_block", add_signature_mock, create=True)

    m_mock = mocker.MagicMock()
    m_mock.calculate_hashes.return_value = [[None, b"b64marhash"]]
    m_mock.productinfo = ("149.0a1", "firefox-mozilla-central")
    MarReader_mock = mocker.Mock()
    MarReader_mock.return_value.__enter__ = mocker.Mock(return_value=m_mock)
    MarReader_mock.return_value.__exit__ = mocker.Mock(return_value=None)
    mocker.patch("signingscript.sign.MarReader", MarReader_mock, create=True)
    mocker.patch("signingscript.sign.verify_mar_signature")

    context.autograph_configs = {
        TEST_CERT_TYPE: [
            utils.Autograph(
                "https://autograph-hsm.dev.mozaws.net", "alice", "fs5wgcer9qj819kfptdlp8gm227ewxnzvsuj9ztycsx08hfhzu", ["autograph_hash_only_mar384"]
            )
        ]
    }
    assert await sign.sign_mar384_with_autograph_hash(context, "from", "autograph_hash_only_mar384", to=to) == expected
    open_mock.assert_called()
    add_signature_mock.assert_called()
    MarReader_mock.assert_called()
    m_mock.calculate_hashes.assert_called()
    mocked_session.post.assert_called_with("https://autograph-hsm.dev.mozaws.net/sign/hash", headers=mocker.ANY, data=mocker.ANY)
    assert json.load(mocked_session.post.call_args[1]["data"]) == [{"input": "YjY0bWFyaGFzaA=="}]


@pytest.mark.asyncio
async def test_sign_mar384_with_autograph_hash_keyid(context, mocker):
    context.autograph_configs = {
        TEST_CERT_TYPE: [
            utils.Autograph(
                "https://autograph-hsm.dev.mozaws.net",
                "alice",
                "fs5wgcer9qj819kfptdlp8gm227ewxnzvsuj9ztycsx08hfhzu",
                ["autograph_hash_only_mar384"],
                "autograph",
            )
        ]
    }

    open_mock = mocker.mock_open(read_data=b"0xdeadbeef")
    mocker.patch("builtins.open", open_mock, create=True)
    mocker.patch("signingscript.sign.add_signature_block")
    mar_reader = mocker.patch("signingscript.sign.MarReader")
    mar_reader.calculate_hashes.return_value = [[None, b"b64marhash"]]
    mocker.patch("signingscript.sign.verify_mar_signature")

    async def fake_sign_hash(context, h, fmt, keyid):
        return b"#" * 512

    fake_sign_hash = mock.MagicMock(wraps=fake_sign_hash)
    mocker.patch("signingscript.sign.sign_hash_with_autograph", fake_sign_hash)

    assert await sign.sign_mar384_with_autograph_hash(context, "from", "autograph_hash_only_mar384:keyid1") == "from"
    fake_sign_hash.assert_called_with(mocker.ANY, mocker.ANY, "autograph_hash_only_mar384", "keyid1")


@pytest.mark.asyncio
@pytest.mark.parametrize("to,expected", ((None, "from"), ("to", "to")))
async def test_sign_mar384_with_autograph_hash_invalid_format_errors(context, mocker, to, expected):
    context.autograph_configs = {}
    with pytest.raises(SigningScriptError):
        await sign.sign_mar384_with_autograph_hash(context, "from", "mar", to=to)


@pytest.mark.asyncio
@pytest.mark.parametrize("to,expected", ((None, "from"), ("to", "to")))
async def test_sign_mar384_with_autograph_hash_no_suitable_servers_errors(context, mocker, to, expected):
    context.autograph_configs = {}
    with pytest.raises(SigningScriptError):
        await sign.sign_mar384_with_autograph_hash(context, "from", "autograph_hash_only_mar384", to=to)


@pytest.mark.asyncio
@pytest.mark.parametrize("to,expected", ((None, "from"), ("to", "to")))
async def test_sign_mar384_with_autograph_hash_returns_invalid_signature_length(context, mocker, to, expected):
    open_mock = mocker.mock_open(read_data=b"0xdeadbeef")
    mocker.patch("builtins.open", open_mock, create=True)

    mocked_session = MockedSession(signature=base64.b64encode(b"0"))
    mocker.patch.object(context, "session", new=mocked_session)

    add_signature_mock = mocker.Mock()
    mocker.patch("signingscript.sign.add_signature_block", add_signature_mock, create=True)

    m_mock = mocker.MagicMock()
    m_mock.calculate_hashes.return_value = [[None, b"b64marhash"]]
    MarReader_mock = mocker.Mock()
    MarReader_mock.return_value.__enter__ = mocker.Mock(return_value=m_mock)
    MarReader_mock.return_value.__exit__ = mocker.Mock(return_value=None)
    mocker.patch("signingscript.sign.MarReader", MarReader_mock, create=True)

    context.autograph_configs = {
        TEST_CERT_TYPE: [
            utils.Autograph(
                "https://autograph-hsm.dev.mozaws.net", "alice", "fs5wgcer9qj819kfptdlp8gm227ewxnzvsuj9ztycsx08hfhzu", ["autograph_hash_only_mar384"]
            )
        ]
    }
    with pytest.raises(SigningScriptError):
        assert await sign.sign_mar384_with_autograph_hash(context, "from", "autograph_hash_only_mar384", to=to) == expected

    open_mock.assert_called()
    add_signature_mock.assert_called()
    MarReader_mock.assert_called()
    m_mock.calculate_hashes.assert_called()
    mocked_session.post.assert_called_with("https://autograph-hsm.dev.mozaws.net/sign/hash", headers=mocker.ANY, data=mocker.ANY)
    assert json.load(mocked_session.post.call_args[1]["data"]) == [{"input": "YjY0bWFyaGFzaA=="}]


@pytest.mark.asyncio
@pytest.mark.parametrize("channel,raises", (("firefox-mozilla-central", False), ("firefox-nightly-pine", False), ("firefox-mozilla-beta", True), ("firefox-mozilla-release", True)))
async def test_sign_mar384_with_autograph_hash_channel(context, mocker, channel, raises):
    open_mock = mocker.mock_open(read_data=b"0xdeadbeef")
    mocker.patch("builtins.open", open_mock, create=True)

    mocked_session = MockedSession(signature=base64.b64encode(b"0" * 512))
    mocker.patch.object(context, "session", new=mocked_session)

    add_signature_mock = mocker.Mock()
    mocker.patch("signingscript.sign.add_signature_block", add_signature_mock, create=True)

    m_mock = mocker.MagicMock()
    m_mock.calculate_hashes.return_value = [[None, b"b64marhash"]]
    m_mock.productinfo = ("149.0a1", channel)
    MarReader_mock = mocker.Mock()
    MarReader_mock.return_value.__enter__ = mocker.Mock(return_value=m_mock)
    MarReader_mock.return_value.__exit__ = mocker.Mock(return_value=None)
    mocker.patch("signingscript.sign.MarReader", MarReader_mock, create=True)
    mocker.patch("signingscript.sign.verify_mar_signature")

    context.autograph_configs = {
        TEST_CERT_TYPE: [
            utils.Autograph(
                "https://autograph-hsm.dev.mozaws.net", "alice", "fs5wgcer9qj819kfptdlp8gm227ewxnzvsuj9ztycsx08hfhzu", ["autograph_hash_only_mar384"]
            )
        ]
    }
    context.mar_channels = {
        TEST_CERT_TYPE: ["firefox-mozilla-central", "firefox-nightly-*"],
    }

    if raises:
        with pytest.raises(SigningScriptError):
            await sign.sign_mar384_with_autograph_hash(context, "from", "autograph_hash_only_mar384")
    else:
        assert await sign.sign_mar384_with_autograph_hash(context, "from", "autograph_hash_only_mar384") == "from"


# sign_macapp {{{1
@pytest.mark.asyncio
@pytest.mark.parametrize("filename,raises", (("foo.tar.bz2", False), ("foo.dmg", True), ("foo.DMG", True)))
async def test_sign_macapp(context, mocker, filename, raises):
    mocker.patch.object(sign, "sign_file", new=noop_async)
    if raises:
        with pytest.raises(SigningScriptError):
            await sign.sign_macapp(context, filename, "blah")
    else:
        assert await sign.sign_macapp(context, filename, "blah") == filename


# sign_xpi {{{1
@pytest.mark.parametrize(
    "fmt, is_xpi", (("foo_omnija", True), ("langpack_foo", True), ("privileged_webextension", True), ("autograph_xpi", True), ("unknown", False))
)
def test_is_xpi_format(fmt, is_xpi):
    assert sign._is_xpi_format(fmt) is is_xpi


@pytest.mark.parametrize(
    "fmt, pkcs7_digest, cose_algorithms, raises",
    (
        ("foo_omnija", "SHA256", ["ES256"], does_not_raise()),
        ("langpack_foo", "SHA256", ["ES256"], does_not_raise()),
        ("autograph_xpi", "SHA256", ["ES256"], does_not_raise()),
        ("privileged_webextension", "SHA256", ["ES256"], does_not_raise()),
        ("autograph_xpi_sha1_es384_ps256", "SHA1", ["ES384", "PS256"], does_not_raise()),
        ("autograph_xpi_sha256_es256", "SHA256", ["ES256"], does_not_raise()),
        ("autograph_xpi_unknown_es256", None, None, pytest.raises(SigningScriptError)),
        ("autograph_xpi_sha256_unknown", None, None, pytest.raises(SigningScriptError)),
        ("autograph_xpi_sha1", None, None, pytest.raises(SigningScriptError)),
    ),
)
def test_xpi_signing_options(fmt, pkcs7_digest, cose_algorithms, raises):
    with raises:
        options = sign._xpi_signing_options(fmt)
        assert options["pkcs7_digest"] == pkcs7_digest
        assert options["cose_algorithms"] == cose_algorithms


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filename,id,raises",
    (
        ("foo.blah", "foo-id@firefox.mozilla.org", pytest.raises(SigningScriptError)),
        ("/path/to/foo.xpi", "foo-id@firefox.mozilla.org", does_not_raise()),
        ("foo.xpi", "foo-id@devedition.mozilla.org", does_not_raise()),
    ),
)
async def test_sign_xpi(context, mocker, filename, id, raises):
    async def mocked_signer(ctx, fname, fmt, extension_id=None):
        assert extension_id == id

    mocker.patch.object(sign, "get_autograph_config")
    mocker.patch.object(sign, "_extension_id", return_value=id)
    mocker.patch.object(sign, "_extension_id", return_value=id)
    mocker.patch.object(sign, "sign_file_with_autograph", new=mocked_signer)
    with raises:
        assert await sign.sign_xpi(context, filename, "autograph_langpack") == filename


# sign_widevine {{{1
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filename,fmt,raises,should_sign,orig_files",
    (
        ("foo.tar.gz", "widevine", False, True, None),
        ("foo.zip", "widevine_blessed", False, True, None),
        (
            "foo.tar.gz",
            "widevine",
            False,
            True,
            ["foo.app/Contents/MacOS/firefox", "foo.app/Contents/MacOS/bar.app/Contents/MacOS/plugin-container", "foo.app/ignore"],
        ),
        ("foo.unknown", "widevine", True, False, None),
        ("foo.dmg", "widevine", True, False, None),
        ("foo.zip", "widevine", False, False, None),
        ("foo.tar.bz2", "widevine", False, False, None),
        ("foo.zip", "autograph_widevine", False, True, None),
        ("foo.dmg", "autograph_widevine", True, True, None),
        ("foo.tar.bz2", "autograph_widevine", False, True, None),
    ),
)
async def test_sign_widevine(context, mocker, filename, fmt, raises, should_sign, orig_files):
    if should_sign:
        files = orig_files or ["isdir/firefox", "firefox/firefox", "y/plugin-container", "z/blah", "ignore"]
    else:
        files = orig_files or ["z/blah", "ignore"]

    async def fake_filelist(*args, **kwargs):
        return files

    async def fake_unzip(_, f, **kwargs):
        assert f.endswith(".zip")
        return files

    async def fake_untar(_, f, comp, **kwargs):
        assert f.endswith(".tar.{}".format(comp.lstrip(".")))
        return files

    async def fake_sign(_, f, fmt, **kwargs):
        if f.endswith("firefox"):
            assert fmt == "widevine"
        elif f.endswith("container"):
            assert fmt == "widevine_blessed"
        else:
            assert False, "unexpected file and format {} {}!".format(f, fmt)
        if "MacOS" in f:
            assert f not in files, "We should have renamed this file!"

    def fake_isfile(path):
        return "isdir" not in path

    mocker.patch.object(sign, "_get_tarfile_files", new=fake_filelist)
    mocker.patch.object(sign, "_extract_tarfile", new=fake_untar)
    mocker.patch.object(sign, "_get_zipfile_files", new=fake_filelist)
    mocker.patch.object(sign, "_extract_zipfile", new=fake_unzip)
    mocker.patch.object(sign, "sign_file", new=noop_async)
    mocker.patch.object(sign, "sign_widevine_with_autograph", new=noop_async)
    mocker.patch.object(sign, "makedirs", new=noop_sync)
    mocker.patch.object(sign, "_update_precomplete", new=noop_sync)
    mocker.patch.object(sign, "_create_tarfile", new=noop_async)
    mocker.patch.object(sign, "_create_zipfile", new=noop_async)
    mocker.patch.object(os.path, "isfile", new=fake_isfile)

    if raises:
        with pytest.raises(SigningScriptError):
            await sign.sign_widevine(context, filename, fmt)
    else:
        await sign.sign_widevine(context, filename, fmt)


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ("target.zip", "target.tar.xz"))
@pytest.mark.parametrize(
    "extra_blessed,expected",
    (
        (None, {"a/firefox.exe": False, "a/xul.dll": False, "a/plugin-container.exe": True}),
        (["firefox.exe"], {"a/firefox.exe": True, "a/xul.dll": False, "a/plugin-container.exe": True}),
    ),
)
async def test_sign_widevine_extra_blessed(context, mocker, filename, extra_blessed, expected):
    files = ["a/firefox.exe", "a/xul.dll", "a/plugin-container.exe", "a/other.dll"]
    signed = {}

    async def fake_filelist(*args, **kwargs):
        return list(files)

    async def fake_sign(_, from_, blessed, fmt, to=None):
        signed[from_] = blessed

    mocker.patch.object(sign, "_get_tarfile_files", new=fake_filelist)
    mocker.patch.object(sign, "_extract_tarfile", new=fake_filelist)
    mocker.patch.object(sign, "_get_zipfile_files", new=fake_filelist)
    mocker.patch.object(sign, "_extract_zipfile", new=fake_filelist)
    mocker.patch.object(sign, "sign_widevine_with_autograph", new=fake_sign)
    mocker.patch.object(sign, "makedirs", new=noop_sync)
    mocker.patch.object(sign, "remove_extra_files", new=noop_sync)
    mocker.patch.object(sign, "_update_precomplete", new=noop_sync)
    mocker.patch.object(sign, "_create_tarfile", new=noop_async)
    mocker.patch.object(sign, "_create_zipfile", new=noop_async)
    mocker.patch.object(os.path, "isfile", return_value=True)

    await sign.sign_widevine(context, filename, "autograph_widevine", widevine_extra_blessed=extra_blessed)
    assert signed == expected


@pytest.mark.parametrize(
    "file_list,expected",
    (
        (["a/firefox.exe", "a/xul.dll"], {"a/firefox.exe": True, "a/xul.dll": False}),
        (["a/firefox.exe", "a/firefox.exe.sig", "a/xul.dll"], {"a/xul.dll": False}),
    ),
)
def test_get_widevine_signing_files_extra_blessed(file_list, expected):
    assert sign._get_widevine_signing_files(file_list, ["firefox.exe"]) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ("target.zip", "target.tar.xz"))
async def test_sign_widevine_extra_blessed_missing(context, mocker, filename):
    async def fake_filelist(*args, **kwargs):
        return ["a/firefox", "a/libxul.so", "a/plugin-container"]

    mocker.patch.object(sign, "_get_tarfile_files", new=fake_filelist)
    mocker.patch.object(sign, "_get_zipfile_files", new=fake_filelist)

    with pytest.raises(SigningScriptError, match=r"not found in archive: \['firefox.exe'\]"):
        await sign.sign_widevine(context, filename, "autograph_widevine", widevine_extra_blessed=["firefox.exe"])


def test_widevine_optionally_blessed_files_are_already_signed():
    assert set(sign._WIDEVINE_OPTIONALLY_BLESSED_FILENAMES) <= set(sign._WIDEVINE_NONBLESSED_FILENAMES)


# _should_sign_windows {{{1
@pytest.mark.parametrize(
    "filenames,expected", ((("firefox", "libclearkey.dylib", "D3DCompiler_42.dll", "msvcblah.dll"), False), (("firefox.dll", "foo.exe"), True))
)
def test_should_sign_windows(filenames, expected):
    for f in filenames:
        assert sign._should_sign_windows(f) == expected


def _make_tarball_with_symlink(path, entries):
    """Write a gzipped tarball of (name, contents) files and (name, None, link target) symlinks."""
    with tarfile.open(path, mode="w:gz") as t:
        for name, data, *link in entries:
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.SYMTYPE
                info.linkname = link[0]
                t.addfile(info)
            else:
                info.size = len(data)
                t.addfile(info, BytesIO(data))
    return path


@pytest.mark.asyncio
async def test_sign_widevine_tar_skips_symlinks(context, mocker):
    """Symlinks are repacked as they are, and never signed."""
    path = _make_tarball_with_symlink(
        os.path.join(context.config["work_dir"], "target.tar.gz"),
        [
            ("firefox/real", b"real"),
            ("firefox/plugin-container", None, "real"),
            ("firefox/libxul.so", b"xul"),
            ("firefox/precomplete", b'remove "libxul.so"\nremove "plugin-container"\n'),
        ],
    )
    signed = []

    async def fake_sign(context, from_, blessed, fmt, to=None):
        with open(from_, "rb") as fh:
            data = fh.read()
        signed.append(data)
        with open(to, "wb") as fh:
            fh.write(b"sig " + data)

    mocker.patch.object(sign, "sign_widevine_with_autograph", new=fake_sign)

    await sign.sign_widevine(context, path, "autograph_widevine")

    assert signed == [b"xul"]
    with tarfile.open(path) as t:
        members = {m.name: (m.type, m.linkname) for m in t}
    assert members["firefox/plugin-container"] == (tarfile.SYMTYPE, "real")
    assert "firefox/plugin-container.sig" not in members
    assert "firefox/libxul.so.sig" in members


@pytest.mark.asyncio
async def test_sign_widevine_tar_extra_blessed_symlink(context, mocker):
    """`widevine_extra_blessed` files must be regular files."""
    path = _make_tarball_with_symlink(
        os.path.join(context.config["work_dir"], "target.tar.gz"),
        [
            ("a/real.exe", b"real"),
            ("a/firefox.exe", None, "real.exe"),
            ("a/xul.dll", b"xul"),
            ("precomplete", b""),
        ],
    )
    mocker.patch.object(sign, "sign_widevine_with_autograph", new=noop_async)

    with pytest.raises(SigningScriptError, match=r"not found in archive: \['firefox.exe'\]"):
        await sign.sign_widevine(context, path, "autograph_widevine", widevine_extra_blessed=["firefox.exe"])


# _update_precomplete {{{1
@pytest.mark.parametrize("num_precomplete,raises", ((1, False), (0, True), (2, True)))
def test_update_precomplete(context, num_precomplete, raises, mocker):
    work_dir = context.config["work_dir"]
    for i in range(0, num_precomplete):
        path = os.path.join(work_dir, "foo", str(i))
        makedirs(path)
        with open(os.path.join(path, "precomplete"), "w") as fh:
            fh.write('remove "blah"\n')
    if raises:
        with pytest.raises(SigningScriptError):
            sign._update_precomplete(context, work_dir)
    else:
        sign._update_precomplete(context, work_dir)


def test_update_precomplete_adds_sig_instructions(context):
    work_dir = context.config["work_dir"]
    path = os.path.join(work_dir, "foo")
    makedirs(path)
    precomplete = os.path.join(path, "precomplete")
    with open(precomplete, "w") as fh:
        fh.write('remove "a/libclearkey.dylib"\n')
        fh.write('remove "a/unrelated"\n')
        fh.write('rmdir "a/"\n')
    sign._update_precomplete(context, work_dir)
    with open(precomplete) as fh:
        assert fh.readlines() == [
            'remove "a/libclearkey.dylib"\n',
            'remove "a/libclearkey.dylib.sig"\n',
            'remove "a/unrelated"\n',
            'rmdir "a/"\n',
        ]


def test_update_precomplete_is_idempotent(context):
    """Signing an already-signed build must not add a second `remove` for the sig file."""
    work_dir = context.config["work_dir"]
    path = os.path.join(work_dir, "foo")
    makedirs(path)
    precomplete = os.path.join(path, "precomplete")
    with open(precomplete, "w") as fh:
        fh.write('remove "a/libclearkey.dylib"\n')
        fh.write('remove "a/unrelated"\n')
    sign._update_precomplete(context, work_dir)
    with open(precomplete) as fh:
        once = fh.read()
    sign._update_precomplete(context, work_dir)
    with open(precomplete) as fh:
        assert fh.read() == once


# remove_extra_files {{{1
def test_remove_extra_files(context):
    extra = ["a", "b/c"]
    good = ["d", "e/f"]
    work_dir = context.config["work_dir"]
    all_files = []
    for f in extra + good:
        path = os.path.join(work_dir, f)
        makedirs(os.path.dirname(path))
        with open(path, "w") as fh:
            fh.write("x")
        if f in good:
            all_files.append(path)
    for f in good:
        assert os.path.exists(os.path.join(work_dir, f))
    output = sign.remove_extra_files(work_dir, all_files)
    for f in extra:
        path = os.path.realpath(os.path.join(work_dir, f))
        assert path in output
        assert not os.path.exists(path)
    for f in good:
        assert os.path.exists(os.path.join(work_dir, f))


# _extract_zipfile _create_zipfile {{{1
@pytest.mark.asyncio
async def test_get_zipfile_files():
    assert sorted(await sign._get_zipfile_files(os.path.join(TEST_DATA_DIR, "test.zip"))) == ["a", "b", "c/", "c/d", "c/e/", "c/e/f"]


@pytest.mark.asyncio
async def test_working_zipfile(context):
    await helper_archive(context, "foo.zip", sign._create_zipfile, sign._extract_zipfile)
    files = ["c/d", "c/e/f"]
    tmp_dir = os.path.join(context.config["work_dir"], "foo")
    expected = [os.path.join(tmp_dir, f) for f in files]
    assert await sign._extract_zipfile(context, os.path.join(TEST_DATA_DIR, "test.zip"), files=files, tmp_dir=tmp_dir) == expected
    for f in expected:
        assert os.path.exists(f)


@pytest.mark.asyncio
async def test_bad_create_zipfile(context, mocker):
    mocker.patch.object(zipfile, "ZipFile", new=context_die)
    with pytest.raises(SigningScriptError):
        await sign._create_zipfile(context, "foo.zip", [])


@pytest.mark.asyncio
async def test_bad_extract_zipfile(context, mocker):
    mocker.patch.object(sign, "rm", new=die)
    with pytest.raises(SigningScriptError):
        await sign._extract_zipfile(context, "foo.zip")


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
    sign._validate_tar_members([_tarinfo(*m) for m in _BUNDLE + extra])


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
        sign._validate_tar_members([_tarinfo(*m) for m in _BUNDLE + extra])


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
        await sign._get_tarfile_files(from_, "gz")
    with pytest.raises(SigningScriptError):
        await sign._extract_tarfile(context, from_, "gz", tmp_dir=tmp_dir)
    assert os.listdir(tmp_dir) == []
    assert host_file.read_bytes() == b"host file"


def make_zipfile(path, names, contents=b"hello"):
    """Write a zipfile at `path` containing a member for each name in `names`."""
    with zipfile.ZipFile(path, mode="w") as z:
        for name in names:
            z.writestr(name, b"" if name.endswith("/") else contents)
    return path


def make_tarfile(path, names, contents=b"hello"):
    """Write a gzipped tarball at `path` containing a member for each name in `names`."""
    with tarfile.open(path, mode="w:gz") as t:
        for name in names:
            info = tarfile.TarInfo(name=name)
            if name.endswith("/"):
                info.type = tarfile.DIRTYPE
                t.addfile(info)
            else:
                info.size = len(contents)
                t.addfile(info, BytesIO(contents))
    return path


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
            sign._validate_archive_member_names(names)
    else:
        sign._validate_archive_member_names(names)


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
            sign._relpath_in_dir(path, top_dir)
    else:
        assert sign._relpath_in_dir(path, top_dir) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ("/etc/passwd", "../evil", "a/../../evil", "a//b"))
async def test_get_zipfile_files_illegal_member(context, name):
    """A bad archive is refused when we first read it, before anything is extracted."""
    from_ = os.path.join(context.config["work_dir"], "evil.zip")
    make_zipfile(from_, ["ok", name])
    with pytest.raises(SigningScriptError):
        await sign._get_zipfile_files(from_)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ("/etc/passwd", "../evil", "a/../../evil", "a//b"))
async def test_get_tarfile_files_illegal_member(context, name):
    """A bad archive is refused when we first read it, before anything is extracted."""
    from_ = os.path.join(context.config["work_dir"], "evil.tar.gz")
    make_tarfile(from_, ["ok", name])
    with pytest.raises(SigningScriptError):
        await sign._get_tarfile_files(from_, "gz")


@pytest.mark.asyncio
async def test_get_tarfile_files_validates_non_file_members(context):
    """Members we don't return still have to be sane: a bad name anywhere fails the archive."""
    from_ = os.path.join(context.config["work_dir"], "evil.tar.gz")
    with tarfile.open(from_, mode="w:gz") as t:
        info = tarfile.TarInfo(name="ok")
        info.size = 0
        t.addfile(info, BytesIO(b""))
        # A directory member, so it is filtered out of the return value.
        t.addfile(tarfile.TarInfo(name="../evil"))
    with pytest.raises(SigningScriptError):
        await sign._get_tarfile_files(from_, "gz")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ("/etc/passwd", "../evil", "a/../../evil", "a//b"))
async def test_extract_zipfile_illegal_member(context, name):
    from_ = os.path.join(context.config["work_dir"], "evil.zip")
    tmp_dir = os.path.join(context.config["work_dir"], "unzipped")
    make_zipfile(from_, [name])
    with pytest.raises(SigningScriptError):
        await sign._extract_zipfile(context, from_, tmp_dir=tmp_dir)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ("/etc/passwd", "../evil", "a/../../evil", "a//b"))
async def test_extract_tarfile_illegal_member(context, name):
    from_ = os.path.join(context.config["work_dir"], "evil.tar.gz")
    tmp_dir = os.path.join(context.config["work_dir"], "untarred")
    make_tarfile(from_, [name])
    with pytest.raises(SigningScriptError):
        await sign._extract_tarfile(context, from_, "gz", tmp_dir=tmp_dir)


@pytest.mark.asyncio
async def test_extract_zipfile_records_extracted_paths(context):
    """An absolute member name must never be recorded as a path outside of tmp_dir."""
    outside = os.path.join(context.config["work_dir"], "outside.txt")
    with open(outside, "w") as fh:
        fh.write("do not repack me")
    from_ = os.path.join(context.config["work_dir"], "evil.zip")
    tmp_dir = os.path.join(context.config["work_dir"], "unzipped")
    make_zipfile(from_, ["ok", outside])

    with pytest.raises(SigningScriptError):
        await sign._extract_zipfile(context, from_, tmp_dir=tmp_dir)

    # The file outside of tmp_dir is untouched, and nothing was recorded for it.
    with open(outside) as fh:
        assert fh.read() == "do not repack me"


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
        await sign._create_zipfile(context, to, [inside, outside], tmp_dir=tmp_dir)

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
        await sign._create_tarfile(context, to, [outside], "gz", tmp_dir=tmp_dir)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "names,expected_files",
    (
        # explicit directory entries and nested dirs
        (["top/", "top/sub/", "top/sub/f", "top/g"], ["top", "top/sub", "top/sub/f", "top/g"]),
        # no directory entries at all
        (["a", "b/c/d"], ["a", "b/c/d"]),
    ),
)
async def test_extract_and_create_zipfile_roundtrip(context, names, expected_files):
    from_ = os.path.join(context.config["work_dir"], "good.zip")
    tmp_dir = os.path.join(context.config["work_dir"], "unzipped")
    make_zipfile(from_, names)

    extracted = await sign._extract_zipfile(context, from_, tmp_dir=tmp_dir)
    assert extracted == [os.path.normpath(os.path.join(tmp_dir, f)) for f in expected_files]
    for path in extracted:
        assert os.path.exists(path)

    to = os.path.join(context.config["work_dir"], "repacked.zip")
    await sign._create_zipfile(context, to, extracted, tmp_dir=tmp_dir, mode="w")
    assert sorted(await sign._get_zipfile_files(to)) == sorted(names)


@pytest.mark.asyncio
async def test_extract_and_create_tarfile_roundtrip(context):
    names = ["./", "./top/", "./top/sub/", "./top/sub/f", "./top/g"]
    from_ = os.path.join(context.config["work_dir"], "good.tar.gz")
    tmp_dir = os.path.join(context.config["work_dir"], "untarred")
    make_tarfile(from_, names)

    extracted = await sign._extract_tarfile(context, from_, "gz", tmp_dir=tmp_dir)
    # only regular files are returned
    assert extracted == [os.path.join(tmp_dir, f) for f in ("./top/sub/f", "./top/g")]

    to = os.path.join(context.config["work_dir"], "repacked.tar.gz")
    await sign._create_tarfile(context, to, extracted, "gz", tmp_dir=tmp_dir)
    assert sorted(await sign._get_tarfile_files(to, "gz")) == ["top/g", "top/sub/f"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "signing_func, fmt, archive_name, names",
    (
        (sign.sign_authenticode, "autograph_authenticode_sha2", "evil.zip", ("setup.exe", "{host_dir}/host.dll")),
        (sign.sign_widevine, "autograph_widevine", "evil.zip", ("precomplete", "plugin-container", "{host_dir}/plugin-container")),
        (sign.sign_widevine, "autograph_widevine", "evil.tar.gz", ("precomplete", "plugin-container", "{host_dir}/plugin-container")),
        (sign.sign_omnija, "autograph_omnija", "evil.zip", ("omni.ja", "{host_dir}/omni.ja")),
        (sign.sign_omnija, "autograph_omnija", "evil.tar.gz", ("omni.ja", "{host_dir}/omni.ja")),
    ),
)
async def test_signing_refuses_absolute_member_names(context, mocker, tmp_path, signing_func, fmt, archive_name, names):
    """An absolute member name must not make a signing flow touch the host file it names."""
    host_dir = tmp_path / "host"
    host_dir.mkdir()
    names = [name.format(host_dir=host_dir) for name in names]
    host_file = names[-1]
    with open(host_file, "wb") as fh:
        fh.write(b"host file")

    archive = os.path.join(context.config["work_dir"], archive_name)
    if archive_name.endswith(".zip"):
        make_zipfile(archive, names)
    else:
        make_tarfile(archive, names)
    with open(archive, "rb") as fh:
        archive_contents = fh.read()

    signed = []

    async def fake_signer(context, from_, *args, **kwargs):
        signed.append(from_)

    mocker.patch.object(sign, "sign_authenticode_file", fake_signer)
    mocker.patch.object(sign, "sign_widevine_with_autograph", fake_signer)
    mocker.patch.object(sign, "sign_omnija_with_autograph", fake_signer)

    with pytest.raises(SigningScriptError):
        await signing_func(context, archive, fmt)

    assert signed == []
    with open(host_file, "rb") as fh:
        assert fh.read() == b"host file"
    assert sorted(os.listdir(host_dir)) == [os.path.basename(host_file)]
    with open(archive, "rb") as fh:
        assert fh.read() == archive_contents


@pytest.mark.asyncio
async def test_zipfile_append_write(context):
    top_dir = os.path.dirname(os.path.dirname(__file__))
    rel_files = ["tests/test_script.py", "tests/test_sign.py"]
    abs_files = [os.path.join(top_dir, f) for f in rel_files]
    full_rel_files = ["a", "b", "c/", "c/d", "c/e/", "c/e/f"] + rel_files
    to = os.path.join(context.config["work_dir"], "test.zip")

    # mode='w' -- zipfile should only have these two files
    shutil.copyfile(os.path.join(TEST_DATA_DIR, "test.zip"), to)
    await sign._create_zipfile(context, to, abs_files, tmp_dir=top_dir, mode="w")
    assert sorted(await sign._get_zipfile_files(to)) == rel_files

    # mode='a' -- zipfile should have previous files + new files
    shutil.copyfile(os.path.join(TEST_DATA_DIR, "test.zip"), to)
    await sign._create_zipfile(context, to, abs_files, tmp_dir=top_dir, mode="a")
    assert sorted(await sign._get_zipfile_files(to)) == full_rel_files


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
async def test_get_tarfile_files(path, compression):
    assert sorted(await sign._get_tarfile_files(path, compression)) == ["./a", "./b", "./c/d", "./c/e/f"]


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
            sign._get_tarfile_compression(compression)
    else:
        assert sign._get_tarfile_compression(compression) == expected


@pytest.mark.asyncio
async def test_working_tarfile(context):
    await helper_archive(context, "foo.tar.gz", sign._create_tarfile, sign._extract_tarfile, "gz")


@pytest.mark.asyncio
async def test_bad_create_tarfile(context, mocker):
    mocker.patch.object(tarfile, "open", new=context_die)
    with pytest.raises(SigningScriptError):
        await sign._create_tarfile(context, "foo.tar.gz", [], ".bz2")


@pytest.mark.asyncio
async def test_bad_extract_tarfile(context, mocker):
    mocker.patch.object(tarfile, "open", new=context_die)
    with pytest.raises(SigningScriptError):
        await sign._extract_tarfile(context, "foo.tar.gz", "gz")


@pytest.mark.asyncio
async def test_tarfile_append_write(context):
    top_dir = os.path.dirname(os.path.dirname(__file__))
    rel_files = ["tests/test_script.py", "tests/test_sign.py"]
    abs_files = [os.path.join(top_dir, f) for f in rel_files]
    to = os.path.join(context.config["work_dir"], "test.tar.bz2")

    # mode='w' -- tarfile should only have these two files
    shutil.copyfile(os.path.join(TEST_DATA_DIR, "test.tar.bz2"), to)
    await sign._create_tarfile(context, to, abs_files, "bz2", tmp_dir=top_dir)
    assert sorted(await sign._get_tarfile_files(to, "bz2")) == rel_files


def test_signreq_task_keyid():
    fmt = "autograph_hash_only_mar384"
    req = sign.make_signing_req(None, fmt, "hash", keyid="newkeyid")

    assert req["keyid"] == "newkeyid"
    assert req["input"] is None


def test_signreq_task_omnija():
    fmt = "autograph_omnija"
    req = sign.make_signing_req(None, fmt, "file", keyid="newkeyid", extension_id="omni.ja@mozilla.org")

    assert req["keyid"] == "newkeyid"
    assert req["input"] is None
    assert req["options"]["id"] == "omni.ja@mozilla.org"
    assert isinstance(req["options"]["cose_algorithms"], type([]))
    assert len(req["options"]["cose_algorithms"]) == 1
    assert req["options"]["cose_algorithms"][0] == "ES256"
    assert req["options"]["pkcs7_digest"] == "SHA256"


def test_signreq_task_langpack():
    fmt = "autograph_langpack"
    req = sign.make_signing_req(None, fmt, "file", keyid="newkeyid", extension_id="langpack-en-CA@firefox.mozilla.org")

    assert req["keyid"] == "newkeyid"
    assert req["input"] is None
    assert req["options"]["id"] == "langpack-en-CA@firefox.mozilla.org"
    assert isinstance(req["options"]["cose_algorithms"], type([]))
    assert len(req["options"]["cose_algorithms"]) == 1
    assert req["options"]["cose_algorithms"][0] == "ES256"
    assert req["options"]["pkcs7_digest"] == "SHA256"


@pytest.mark.asyncio
async def test_bad_autograph_method():
    with pytest.raises(SigningScriptError):
        await sign.sign_with_autograph(None, None, None, None, "gpg")


@pytest.mark.asyncio
async def test_bad_autograph_format(context):
    with pytest.raises(SigningScriptError):
        await sign.sign_file_with_autograph(context, "", "gpg")

    with pytest.raises(SigningScriptError):
        await sign.sign_hash_with_autograph(context, "", "gpg")


@pytest.mark.asyncio
@pytest.mark.parametrize("blessed", (True, False))
async def test_widevine_autograph(context, mocker, tmp_path, blessed):
    wv = mocker.patch("signingscript.sign.widevine")
    wv.generate_widevine_hash.return_value = b"hashhashash"
    wv.generate_widevine_signature.return_value = b"sigwidevinesig"
    called_format = None

    async def fake_sign_hash(context, h, fmt):
        nonlocal called_format
        called_format = fmt
        return b"sigautographsig"

    mocker.patch("signingscript.sign.sign_hash_with_autograph", fake_sign_hash)

    cert = tmp_path / "widevine.crt"
    cert.write_bytes(b"TMPCERT")
    context.config["widevine_cert"] = cert

    to = tmp_path / "signed.sig"
    to = await sign.sign_widevine_with_autograph(context, "from", blessed, "autograph_widevine", to=to)

    assert b"sigwidevinesig" == to.read_bytes()
    assert called_format == "autograph_widevine"


@pytest.mark.asyncio
async def test_no_widevine(context, mocker, tmp_path):
    async def fake_sign_hash(*args, **kwargs):
        return b"sigautographsig"

    mocker.patch("signingscript.sign.sign_hash_with_autograph", fake_sign_hash)

    with pytest.raises(ImportError):
        to = tmp_path / "signed.sig"
        to = await sign.sign_widevine_with_autograph(context, "from", True, "autograph_widevine", to=to)


@pytest.mark.asyncio
async def test_gpg_autograph(context, mocker, tmp_path):
    tmp = tmp_path / "file.txt"
    tmp.write_text("hello world")

    context.autograph_configs = {
        TEST_CERT_TYPE: [
            utils.Autograph("https://autograph-hsm.dev.mozaws.net", "alice", "fs5wgcer9qj819kfptdlp8gm227ewxnzvsuj9ztycsx08hfhzu", ["autograph_gpg"])
        ]
    }

    mocker.patch.object(sign, "verify_gpg")

    mocked_sign = mocker.patch.object(sign, "sign_with_autograph")
    mocked_sign.return_value = async_mock_return_value("--- FAKE SIG ---")

    result = await sign.sign_gpg_with_autograph(context, tmp, "autograph_gpg")

    assert result == [tmp, f"{tmp}.asc"]
    sign.verify_gpg.assert_called_once_with(context, tmp, f"{tmp}.asc")

    with pytest.raises(SigningScriptError):
        result = await sign.sign_gpg_with_autograph(context, tmp, "gpg")


# sign_omnija {{{1  -- 537
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filename,raises,nofiles",
    (
        ("foo.unknown", True, False),
        ("foo.dmg", True, False),
        ("foo.zip", False, False),
        ("foo.tar.bz2", False, False),
        ("foo.zip", False, True),
        ("foo.tar.bz2", False, True),
    ),
)
async def test_sign_omnija(context, mocker, filename, raises, nofiles):
    fmt = "autograph_omnija"
    files = ["isdir/omni.ja", "firefox/omni.ja", "firefox/browser/omni.ja", "z/blah", "ignore"]
    if nofiles:
        # Don't have any omni.ja
        files = ["z/blah", "ignore"]

    async def fake_filelist(*args, **kwargs):
        return files

    async def fake_unzip(_, f, **kwargs):
        assert f.endswith(".zip")
        return files

    async def fake_untar(_, f, comp, **kwargs):
        assert f.endswith(".tar.{}".format(comp.lstrip(".")))
        return files

    def fake_isfile(path):
        return "isdir" not in path

    mocker.patch.object(sign, "_get_tarfile_files", new=fake_filelist)
    mocker.patch.object(sign, "_extract_tarfile", new=fake_untar)
    mocker.patch.object(sign, "_get_zipfile_files", new=fake_filelist)
    mocker.patch.object(sign, "_extract_zipfile", new=fake_unzip)
    mocker.patch.object(sign, "sign_omnija_with_autograph", new=noop_async)
    mocker.patch.object(sign, "_create_tarfile", new=noop_async)
    mocker.patch.object(sign, "_create_zipfile", new=noop_async)
    mocker.patch.object(os.path, "isfile", new=fake_isfile)

    if raises:
        with pytest.raises(SigningScriptError):
            await sign.sign_omnija(context, filename, fmt)
    else:
        await sign.sign_omnija(context, filename, fmt)


@pytest.mark.asyncio
async def test_sign_omnija_tar_skips_symlinks(context, mocker):
    """A symlink called omni.ja is repacked as it is: the file it points at is only signed for its own name."""
    path = _make_tarball_with_symlink(
        os.path.join(context.config["work_dir"], "target.tar.gz"),
        [
            ("a/omni.ja", b"omni"),
            ("b/omni.ja", None, "../a/omni.ja"),
            ("c/real.ja", b"real"),
            ("d/omni.ja", None, "../c/real.ja"),
        ],
    )
    signed = []

    async def fake_sign(context, from_, fmt):
        with open(from_, "rb") as fh:
            data = fh.read()
        signed.append(data)
        with open(from_, "wb") as fh:
            fh.write(b"signed " + data)

    mocker.patch.object(sign, "sign_omnija_with_autograph", new=fake_sign)

    await sign.sign_omnija(context, path, "autograph_omnija")

    assert signed == [b"omni"]
    with tarfile.open(path) as t:
        members = {m.name: (m.type, m.linkname, t.extractfile(m).read() if m.isreg() else None) for m in t}
    assert members == {
        "a/omni.ja": (tarfile.REGTYPE, "", b"signed omni"),
        "b/omni.ja": (tarfile.SYMTYPE, "../a/omni.ja", None),
        "c/real.ja": (tarfile.REGTYPE, "", b"real"),
        "d/omni.ja": (tarfile.SYMTYPE, "../c/real.ja", None),
    }


# _get_omnija_signing_files {{{1  -- 621
@pytest.mark.parametrize(
    "filenames,expected",
    (
        (["firefox.dll", "XUL.so", "firefox.bin", "blah"], {}),
        (("firefox", "blah/omni.ja", "foo/bar/libclearkey.dylib", "baz/omni.ja", "ignore"), {"blah/omni.ja": "omnija", "baz/omni.ja": "omnija"}),
    ),
)
def test_get_omnija_signing_files(filenames, expected):
    assert sign._get_omnija_signing_files(filenames) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("orig", ("no_preload_unsigned_omni.ja", "preload_unsigned_omni.ja"))
async def test_omnija_same(mocker, tmpdir, orig):
    copy_from = os.path.join(tmpdir, "omni.ja")
    shutil.copyfile(os.path.join(TEST_DATA_DIR, orig), copy_from)
    copy_to = os.path.join(tmpdir, "new_omni.ja")

    class mockedZipFile(object):
        def __init__(self, name, mode, *args, **kwargs):
            assert name == "signed.ja"
            assert mode == "r"

        def namelist(self):
            return ["foobar", "baseball"]

    mocker.patch.object(sign.zipfile, "ZipFile", mockedZipFile)
    await sign.merge_omnija_files(copy_from, "signed.ja", copy_to)
    assert open(copy_from, "rb").read() == open(copy_to, "rb").read()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "orig,signed,sha256_expected",
    (
        ("no_preload_unsigned_omni.ja", "no_preload_signed_omni.ja", "9b05478ca8774d13c9a5f1699b90a10ffd283b9a21b8ebe4653cd63f052cf107"),
        ("preload_unsigned_omni.ja", "preload_signed_omni.ja", "c353145c32cb3b251d65f85bcdba0c96d361292dad932b85d30f1dfe0b073e3f"),
    ),
)
async def test_omnija_sign(tmpdir, mocker, context, orig, signed, sha256_expected):
    copy_from = os.path.join(tmpdir, "omni.ja")
    shutil.copyfile(os.path.join(TEST_DATA_DIR, orig), copy_from)

    async def mocked_autograph(context, from_, fmt, to, extension_id):
        assert fmt == "autograph_omnija"
        shutil.copyfile(os.path.join(TEST_DATA_DIR, signed), to)

    mocker.patch.object(sign, "sign_file_with_autograph", mocked_autograph)
    await sign.sign_omnija_with_autograph(context, copy_from, "autograph_omnija")
    sha256_actual = file_digest(open(copy_from, "rb"), "sha256").hexdigest()
    assert sha256_actual == sha256_expected


def test_langpack_id_regex():
    assert sign.LANGPACK_RE.match("langpack-en-CA@firefox.mozilla.org") is not None
    assert sign.LANGPACK_RE.match("langpack-ja-JP-mac@devedition.mozilla.org") is not None
    assert sign.LANGPACK_RE.match("invalid-langpack-id@example.com") is None


def test_extension_id():
    filename = os.path.join(TEST_DATA_DIR, "en-CA.xpi")
    assert sign._extension_id(filename, "autograph_langpack") == "langpack-en-CA@firefox.mozilla.org"


def test_extension_id_missing_manifest():
    filename = os.path.join(TEST_DATA_DIR, "test.zip")
    with pytest.raises(SigningScriptError):
        sign._extension_id(filename, "autograph_langpack")


@pytest.mark.parametrize(
    "json_,raises",
    (
        ({}, pytest.raises(SigningScriptError)),
        ({"languages": {}}, pytest.raises(SigningScriptError)),
        ({"languages": {}, "langpack_id": "en-CA"}, pytest.raises(SigningScriptError)),
        # run the test with the deprecated xpi manifest "applications" key
        ({"languages": {}, "langpack_id": "en-CA", "applications": {}}, pytest.raises(SigningScriptError)),
        ({"languages": {}, "langpack_id": "en-CA", "applications": {"gecko": {}}}, pytest.raises(SigningScriptError)),
        ({"languages": {}, "langpack_id": "en-CA", "applications": {"gecko": {}}}, pytest.raises(SigningScriptError)),
        ({"languages": {}, "langpack_id": "en-CA", "applications": {"gecko": {"id": ""}}}, pytest.raises(SigningScriptError)),
        ({"languages": {}, "langpack_id": "en-CA", "applications": {"gecko": {"id": "invalid-langpack-id@example.com"}}}, pytest.raises(SigningScriptError)),
        ({"languages": {}, "langpack_id": "en-CA", "applications": {"gecko": {"id": "langpack-en-CA@firefox.mozilla.org"}}}, does_not_raise()),
        ({"languages": {}, "langpack_id": "en-CA", "applications": {"gecko": {"id": "langpack-de@devedition.mozilla.org"}}}, does_not_raise()),
        ({"languages": {}, "langpack_id": "en-CA", "applications": {"gecko": {"id": "langpack-ja-JP-mac@devedition.mozilla.org"}}}, does_not_raise()),
        ({"langpack_id": "en-CA", "applications": {"gecko": {"id": "langpack-en-CA@firefox.mozilla.org"}}}, pytest.raises(SigningScriptError)),
        # run the test with the supported xpi manifest "browser_specific_settings" key
        ({"languages": {}, "langpack_id": "en-CA", "browser_specific_settings": {}}, pytest.raises(SigningScriptError)),
        ({"languages": {}, "langpack_id": "en-CA", "browser_specific_settings": {"gecko": {}}}, pytest.raises(SigningScriptError)),
        ({"languages": {}, "langpack_id": "en-CA", "browser_specific_settings": {"gecko": {}}}, pytest.raises(SigningScriptError)),
        ({"languages": {}, "langpack_id": "en-CA", "browser_specific_settings": {"gecko": {"id": ""}}}, pytest.raises(SigningScriptError)),
        (
            {"languages": {}, "langpack_id": "en-CA", "browser_specific_settings": {"gecko": {"id": "invalid-langpack-id@example.com"}}},
            pytest.raises(SigningScriptError),
        ),
        ({"languages": {}, "langpack_id": "en-CA", "browser_specific_settings": {"gecko": {"id": "langpack-en-CA@firefox.mozilla.org"}}}, does_not_raise()),
        ({"languages": {}, "langpack_id": "en-CA", "browser_specific_settings": {"gecko": {"id": "langpack-de@devedition.mozilla.org"}}}, does_not_raise()),
        (
            {"languages": {}, "langpack_id": "en-CA", "browser_specific_settings": {"gecko": {"id": "langpack-ja-JP-mac@devedition.mozilla.org"}}},
            does_not_raise(),
        ),
        ({"langpack_id": "en-CA", "browser_specific_settings": {"gecko": {"id": "langpack-en-CA@firefox.mozilla.org"}}}, pytest.raises(SigningScriptError)),
    ),
)
def test_extension_id_raises(json_, raises, mocker):
    filename = os.path.join(TEST_DATA_DIR, "en-CA.xpi")

    def load_manifest(*args, **kwargs):
        return json_

    # Mock ZipFile so we don't actually read the xpi data
    mocker.patch.object(sign.zipfile, "ZipFile", autospec=True)

    mocker.patch.object(sign.json, "load", load_manifest)
    with raises:
        id = sign._extension_id(filename, "autograph_langpack")
        browser_specific_settings = json_.get("browser_specific_settings", json_.get("applications", {}))
        gecko_id = browser_specific_settings.get("gecko", {}).get("id")
        assert id == gecko_id


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ("autograph_authenticode_sha2", "autograph_authenticode_sha2_stub"))
@pytest.mark.parametrize("use_comment", (True, False))
async def test_authenticode_sign_zip(tmpdir, mocker, context, fmt, use_comment):
    context.config["authenticode_cert"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_ca"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_ca_timestamp"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_cross_cert"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_url"] = "https://example.com"
    context.config["authenticode_timestamp_style"] = None
    context.config["authenticode_timestamp_url"] = None
    comment = None
    if use_comment:
        comment = "Some authenticode comment"

    test_file = os.path.join(tmpdir, "windows.zip")
    shutil.copyfile(os.path.join(TEST_DATA_DIR, "windows.zip"), test_file)

    async def mocked_autograph(context, from_, fmt, keyid):
        return b""

    async def mocked_winsign(infile, outfile, digest_algo, certs, signer, cafile, comment=None, **kwargs):
        if infile.endswith(".msi") and use_comment:
            assert comment == "Some authenticode comment"
        else:
            assert comment is None
        await signer("", "")
        shutil.copyfile(infile, outfile)
        return True

    def mocked_issigned(filename):
        if filename.endswith("signed.exe"):
            return True

    mocker.patch.object(sign, "retry_async", new=fake_retry_async)
    mocker.patch.object(winsign.sign, "sign_file", mocked_winsign)
    mocker.patch.object(winsign.osslsigncode, "is_signed", mocked_issigned)
    mocker.patch.object(sign, "sign_hash_with_autograph", mocked_autograph)

    result = await sign.sign_authenticode(context, test_file, fmt, authenticode_comment=comment)
    assert result == test_file
    assert os.path.exists(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ("autograph_authenticode_sha2", "autograph_authenticode_sha2_stub"))
@pytest.mark.parametrize("use_comment", (True, False))
async def test_authenticode_sign_msi(tmpdir, mocker, context, fmt, use_comment):
    context.config["authenticode_cert"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_ca"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_ca_timestamp"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_cross_cert"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_url"] = "https://example.com"
    context.config["authenticode_timestamp_style"] = None
    context.config["authenticode_timestamp_url"] = None
    comment = None
    if use_comment:
        comment = "Some authenticode comment"

    test_file = os.path.join(tmpdir, "windows.msi")
    shutil.copyfile(os.path.join(TEST_DATA_DIR, "windows.zip"), test_file)

    async def mocked_autograph(context, from_, fmt, keyid):
        return b""

    async def mocked_winsign(infile, outfile, digest_algo, certs, signer, cafile, comment=None, **kwargs):
        assert digest_algo == "sha256"
        if not use_comment:
            assert comment is None
        else:
            assert comment == "Some authenticode comment"
        await signer("", "")
        shutil.copyfile(infile, outfile)
        return True

    def mocked_issigned(filename):
        if filename.endswith("signed.exe"):
            return True

    mocker.patch.object(sign, "retry_async", new=fake_retry_async)
    mocker.patch.object(winsign.sign, "sign_file", mocked_winsign)
    mocker.patch.object(winsign.osslsigncode, "is_signed", mocked_issigned)
    mocker.patch.object(sign, "sign_hash_with_autograph", mocked_autograph)

    result = await sign.sign_authenticode(context, test_file, fmt, authenticode_comment=comment)
    assert result == test_file
    assert os.path.exists(result)


@pytest.mark.asyncio
async def test_authenticode_sign_zip_nofiles(tmpdir, mocker, context):
    context.config["authenticode_cert"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_ca"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_ca_timestamp"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_url"] = "https://example.com"
    context.config["authenticode_timestamp_style"] = None
    context.config["authenticode_timestamp_url"] = None

    test_file = os.path.join(tmpdir, "partial1.mar")
    shutil.copyfile(os.path.join(TEST_DATA_DIR, "partial1.mar"), test_file)

    async def mocked_winsign(infile, outfile, *args, **kwargs):
        shutil.copyfile(infile, outfile)
        return True

    mocker.patch.object(winsign.sign, "sign_file", mocked_winsign)
    with pytest.raises(SigningScriptError):
        await sign.sign_authenticode(context, test_file, "autograph_authenticode_sha2")


@pytest.mark.asyncio
async def test_authenticode_sign_zip_error(tmpdir, mocker, context):
    context.config["authenticode_cert"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_ca"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_ca_timestamp"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_url"] = "https://example.com"
    context.config["authenticode_timestamp_style"] = None
    context.config["authenticode_timestamp_url"] = None

    test_file = os.path.join(tmpdir, "windows.zip")
    shutil.copyfile(os.path.join(TEST_DATA_DIR, "windows.zip"), test_file)

    async def mocked_winsign(infile, outfile, *args, **kwargs):
        return False

    mocker.patch.object(sign, "retry_async", new=fake_retry_async)
    mocker.patch.object(winsign.sign, "sign_file", mocked_winsign)
    with pytest.raises(SigningScriptError):
        await sign.sign_authenticode(context, test_file, "autograph_authenticode_sha2")


@pytest.mark.asyncio
async def test_authenticode_sign_authenticode_permanent_error(tmpdir, mocker, context, caplog):
    context.config["authenticode_cert"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_ca"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_ca_timestamp"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_url"] = "https://example.com"
    context.config["authenticode_timestamp_style"] = None
    context.config["authenticode_timestamp_url"] = None

    test_file = os.path.join(tmpdir, "windows.zip")
    shutil.copyfile(os.path.join(TEST_DATA_DIR, "windows.zip"), test_file)

    async def mocked_authenticode_sign(infile, outfile, *args, **kwargs):
        raise Exception("BAD!")

    async def mocked_winsign(infile, outfile, digest_algo, certs, signer, cafile, **kwargs):
        await signer("", "")
        shutil.copyfile(infile, outfile)
        return True

    mocker.patch.object(sign, "retry_async", new=fake_retry_async)
    mocker.patch.object(sign, "sign_hash_with_autograph", mocked_authenticode_sign)
    mocker.patch.object(winsign.sign, "sign_file", mocked_winsign)

    with pytest.raises(Exception):
        await sign.sign_authenticode(context, test_file, "autograph_authenticode_sha2")

    assert "BAD!" in caplog.text


@pytest.mark.asyncio
async def test_winsign_helper_clears_stale_outfile_between_retries(tmpdir, mocker):
    """_winsign_helper must remove the stale -new outfile before each retry, so
    osslsigncode doesn't bail with "Overwriting an existing file is not supported."
    after a transient first-attempt failure.
    """
    infile = os.path.join(tmpdir, "helper.exe")
    outfile = infile + "-new"
    with open(infile, "wb") as f:
        f.write(b"unsigned")

    calls = {"n": 0}

    async def mocked_winsign(_infile, _outfile, *args, **kwargs):
        calls["n"] += 1
        # Real osslsigncode bails out if -out already exists, so mirror that here:
        # if the helper didn't clear the stale outfile, surface it as a test failure.
        if os.path.exists(_outfile):
            raise AssertionError("Overwriting an existing file is not supported.")
        # Simulate osslsigncode writing the -new file on every invocation — including
        # the failing one (winsign returns False for transient post-sign hiccups).
        with open(_outfile, "wb") as f:
            f.write(b"signed")
        if calls["n"] == 1:
            return False
        return True

    mocker.patch.object(winsign.sign, "sign_file", mocked_winsign)

    # First attempt: winsign returns False -> helper raises. outfile is left behind.
    with pytest.raises(SigningScriptError):
        await sign._winsign_helper("boom", infile, outfile, "sha256", [], None)
    assert os.path.exists(outfile)

    # Second attempt: helper must unlink the stale outfile before calling sign_file.
    await sign._winsign_helper("boom", infile, outfile, "sha256", [], None)
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_sign_gpg_temporary_error(tmpdir, mocker, context, caplog):
    context.autograph_configs = {
        TEST_CERT_TYPE: [
            utils.Autograph(*["https://autograph-hsm.dev.mozaws.net", "alice", "fs5wgcer9qj819kfptdlp8gm227ewxnzvsuj9ztycsx08hfhzu", ["autograph_gpg"]])
        ]
    }
    mocked_session = MockedSession(signature="GPG SIGNATURE HERE")
    mocked_session.count = 0
    real_post = mocked_session.post

    async def flaky_post(self, *args, **kwargs):
        self.count += 1
        if self.count < 2:
            raise Exception("BAD!")
        return await real_post(*args, **kwargs)

    mocked_session.post = flaky_post.__get__(mocked_session, MockedSession)
    mocked_session.post = mock.MagicMock(wraps=mocked_session.post)

    mocker.patch.object(context, "session", new=mocked_session)
    mocker.patch.object(sign, "verify_gpg")

    test_file = tmpdir / "file.txt"
    test_file.write(b"hello world")

    await sign.sign_gpg_with_autograph(context, test_file, "autograph_gpg")
    sign.verify_gpg.assert_called_once_with(context, f"{test_file}", f"{test_file}.asc")
    hashes = []
    for call in mocked_session.post.call_args_list:
        auth = call[1]["headers"]["Authorization"]
        h = re.search(r"hash=\"(\S+)\",", auth)
        if h:
            hashes.append(h[1])
    assert len(hashes) == 2
    # Make sure that the hash of our request is always the same
    assert all(h == hashes[0] for h in hashes)


@pytest.mark.asyncio
async def test_authenticode_sign_single_file(tmpdir, mocker, context):
    context.config["authenticode_cert"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_ca"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_ca_timestamp"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_cross_cert"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_url"] = "https://example.com"
    context.config["authenticode_timestamp_style"] = None
    context.config["authenticode_timestamp_url"] = None

    await sign._extract_zipfile(context, os.path.join(TEST_DATA_DIR, "windows.zip"), tmp_dir=tmpdir)
    test_file = os.path.join(tmpdir, "helper.exe")

    async def mocked_autograph(context, from_, fmt, keyid):
        return b""

    async def mocked_winsign(infile, outfile, digest_algo, certs, signer, cafile, **kwargs):
        await signer("", "")
        shutil.copyfile(infile, outfile)
        return True

    mocker.patch.object(winsign.sign, "sign_file", mocked_winsign)
    mocker.patch.object(sign, "sign_hash_with_autograph", mocked_autograph)

    result = await sign.sign_authenticode(context, test_file, "autograph_authenticode_sha2")
    assert result == test_file
    assert os.path.exists(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("keyid", ("202404", "foo"))
async def test_authenticode_sign_keyids(tmpdir, mocker, context, keyid):
    context.config["authenticode_cert"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_cert_202404"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_cert_foo"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_ca"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_ca_foo"] = os.path.join(TEST_DATA_DIR, "windows_foo.crt")
    context.config["authenticode_ca_timestamp"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_cross_cert"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_url"] = "https://example.com"
    context.config["authenticode_timestamp_style"] = None
    context.config["authenticode_timestamp_url"] = None

    await sign._extract_zipfile(context, os.path.join(TEST_DATA_DIR, "windows.zip"), tmp_dir=tmpdir)
    test_file = os.path.join(tmpdir, "helper.exe")

    async def mocked_autograph(context, from_, fmt, k_id):
        assert k_id == keyid
        return k_id

    async def mocked_winsign(infile, outfile, digest_algo, certs, signer, cafile, **kwargs):
        if keyid == "foo":
            assert cafile.endswith("windows_foo.crt")
        else:
            assert cafile.endswith("windows.crt")

        await signer("", "")
        shutil.copyfile(infile, outfile)
        return True

    mocker.patch.object(winsign.sign, "sign_file", mocked_winsign)
    mocker.patch.object(sign, "sign_hash_with_autograph", mocked_autograph)

    result = await sign.sign_authenticode(context, test_file, f"autograph_authenticode_sha2:{keyid}")
    assert result == test_file
    assert os.path.exists(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("keyid", (None, "foo"))
async def test_authenticode_sign_ev(tmpdir, mocker, context, keyid):
    context.config["authenticode_cert_ev"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_cert_ev_foo"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_ca_ev"] = os.path.join(TEST_DATA_DIR, "windows_ev.crt")
    context.config["authenticode_ca_ev_foo"] = os.path.join(TEST_DATA_DIR, "windows_ev_foo.crt")
    context.config["authenticode_ca_timestamp"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_cross_cert"] = os.path.join(TEST_DATA_DIR, "windows.crt")
    context.config["authenticode_url"] = "https://example.com"
    context.config["authenticode_timestamp_style"] = None
    context.config["authenticode_timestamp_url"] = None

    await sign._extract_zipfile(context, os.path.join(TEST_DATA_DIR, "windows.zip"), tmp_dir=tmpdir)
    test_file = os.path.join(tmpdir, "helper.exe")

    async def mocked_autograph(context, from_, fmt, k_id):
        assert k_id == keyid
        return k_id

    async def mocked_winsign(infile, outfile, digest_algo, certs, signer, cafile, **kwargs):
        if keyid == "foo":
            assert cafile.endswith("windows_ev_foo.crt")
        else:
            assert cafile.endswith("windows_ev.crt")

        await signer("", "")
        shutil.copyfile(infile, outfile)
        return True

    mocker.patch.object(winsign.sign, "sign_file", mocked_winsign)
    mocker.patch.object(sign, "sign_hash_with_autograph", mocked_autograph)

    fmt = "gcp_prod_autograph_authenticode_ev_202412"
    if keyid:
        fmt = f"{fmt}:{keyid}"
    result = await sign.sign_authenticode(context, test_file, fmt)
    assert result == test_file
    assert os.path.exists(result)


def test_encode_single_file(tmpdir, mocker, context):
    output_file = tempfile.TemporaryFile("w+b")
    signing_req = {"keyid": "rvkgu", "options": {"zip": "passthrough"}, "input": BufferedRandom(BytesIO(b"RmUOX3AesiyzSlh"))}
    sign.write_signing_req_to_disk(output_file, signing_req)
    output_file.seek(0)
    result = json.loads(output_file.read().decode())
    expected = [{"keyid": "rvkgu", "options": {"zip": "passthrough"}, "input": "Um1VT1gzQWVzaXl6U2xo"}]
    assert result == expected


class MockedFilesSession:
    def __init__(self, signed_files):
        self.signed_files = signed_files

    async def post(self, *args, **kwargs):
        resp = mock.MagicMock()
        resp.status = 200
        resp.ok = True
        future = asyncio.Future()
        future.set_result([{"signed_files": self.signed_files}])
        resp.json.return_value = future
        return resp


@pytest.mark.asyncio
async def test_sign_rpm_pkg(mocker, context):
    context.task = {"scopes": ["project:releng:signing:cert:dep-signing"]}
    context.autograph_configs = {
        "project:releng:signing:cert:dep-signing": [utils.Autograph("https://autograph.example.com", "user", "secret", ["autograph_rpmsign"], "keyid")]
    }

    signed_content = b"signed-rpm-content"

    with tempfile.NamedTemporaryFile(suffix=".rpm", dir=context.config["work_dir"]) as f:
        f.write(b"original-rpm-content")
        f.flush()
        rpm_path = f.name

        session = MockedFilesSession([{"name": os.path.basename(rpm_path), "content": base64.b64encode(signed_content).decode()}])
        mocker.patch.object(context, "session", session)

        result = await sign.sign_rpm_pkg(context, rpm_path, "autograph_rpmsign")
        assert result == rpm_path
        with open(rpm_path, "rb") as rf:
            assert rf.read() == signed_content


@pytest.mark.asyncio
async def test_sign_rpm_pkg_wrong_extension(context):
    with pytest.raises(SigningScriptError, match="Expected a .rpm file"):
        await sign.sign_rpm_pkg(context, "/path/to/file.txt", "autograph_rpmsign")


def test_encode_multiple_files():
    output_file = tempfile.TemporaryFile("w+b")
    input_files = [
        {"name": "file1.rpm", "content": BufferedRandom(BytesIO(b"content1"))},
        {"name": "file2.rpm", "content": BufferedRandom(BytesIO(b"content2"))},
    ]
    signing_req = {"keyid": "testkey", "files": input_files}
    sign._encode_multiple_files(output_file, signing_req)
    output_file.seek(0)
    result = json.loads(output_file.read().decode())
    expected = [
        {
            "keyid": "testkey",
            "files": [
                {"name": "file1.rpm", "content": "Y29udGVudDE="},
                {"name": "file2.rpm", "content": "Y29udGVudDI="},
            ],
        }
    ]
    assert result == expected


@pytest.mark.asyncio
async def test_verify_gpg(context):
    context.task = {"scopes": ["project:releng:signing:cert:dep-signing"]}
    context.config["gpg_pubkey"] = os.path.join(BASE_DIR, "src/signingscript/data/gpg_pubkey_dep.asc")
    await set_up_gpg_keyring(context)
    from_ = os.path.join(TEST_DATA_DIR, "SHA256SUMS")
    to = os.path.join(TEST_DATA_DIR, "SHA256SUMS.asc")
    await sign.verify_gpg(context, from_, to)
