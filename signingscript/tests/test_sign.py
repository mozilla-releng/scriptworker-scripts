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
import time
import zipfile
from hashlib import file_digest, sha256
from io import BufferedRandom, BytesIO
from unittest import mock

import aiohttp
import pytest
import winsign.sign
from conftest import (
    ARCHIVE_MTIME,
    BASE_DIR,
    TEST_CERT_TYPE,
    TEST_DATA_DIR,
    die,
    does_not_raise,
    make_tarfile,
    make_test_tarfile,
    make_zipfile,
    noop_async,
    noop_sync,
)
from scriptworker.utils import makedirs

import signingscript.sign as sign
import signingscript.utils as utils
from signingscript.exceptions import SigningScriptError
from signingscript.script import set_up_gpg_keyring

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
def get_umask():
    umask = os.umask(0)
    os.umask(umask)
    return umask


def read_test_tarfile(path):
    """Return a list of (TarInfo, contents) for every member of a tarball."""
    with tarfile.open(path) as t:
        return [(m, t.extractfile(m).read() if m.isreg() else None) for m in t]


def make_test_zipfile(path, entries):
    """Write a zipfile at `path`.

    `entries` is a list of (name, contents, unix mode, compress type).
    """
    with zipfile.ZipFile(path, mode="w") as z:
        for name, data, mode, compress_type in entries:
            info = zipfile.ZipInfo(name, (2010, 1, 1, 0, 0, 0))
            info.external_attr = mode << 16 | (0x10 if name.endswith("/") else 0)
            info.compress_type = compress_type
            z.writestr(info, data)
    return path


def read_test_zipfile(path):
    """Return a list of (ZipInfo, contents) for every member of a zipfile."""
    with zipfile.ZipFile(path) as z:
        return [(i, z.read(i)) for i in z.infolist()]


def fake_widevine_signer(context, calls):
    """Return a fake `sign_widevine_with_autograph`, recording its calls in `calls`."""

    async def fake(context_, from_, blessed, fmt, to=None):
        with open(from_, "rb") as fh:
            data = fh.read()
        calls.append({"from": from_, "contents": data, "blessed": blessed, "fmt": fmt, "to": to})
        with open(to, "wb") as fh:
            fh.write(b"sig %d %s" % (blessed, data))
        return to

    return fake


def assert_signed_in_tmp_dir(context, calls):
    """Signing only ever happens on temp files, named after nothing in the archive."""
    for call in calls:
        assert os.path.dirname(os.path.dirname(call["from"])) == context.config["work_dir"]
        assert re.fullmatch(r"member\d+", os.path.basename(call["from"]))
        if call.get("to"):
            assert os.path.dirname(call["to"]) == os.path.dirname(call["from"])
            assert re.fullmatch(r"member\d+\.sig", os.path.basename(call["to"]))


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
        ("foo.tar.xz", "autograph_widevine", False, True, None),
    ),
)
async def test_sign_widevine(context, mocker, filename, fmt, raises, should_sign, orig_files):
    if should_sign:
        files = orig_files or ["isdir/firefox/", "firefox/firefox", "y/plugin-container", "z/blah", "ignore"]
    else:
        files = orig_files or ["z/blah", "ignore"]
    files = files + ["precomplete"]
    path = os.path.join(context.config["work_dir"], filename)
    if filename.endswith(".zip"):
        make_zipfile(path, files, contents=b"contents")
    elif ".tar." in filename:
        make_test_tarfile(path, [(f, "dir", None, 0o755) if f.endswith("/") else (f, "file", b"contents", 0o644) for f in files])
    calls = []
    mocker.patch.object(sign, "sign_widevine_with_autograph", new=fake_widevine_signer(context, calls))

    if raises:
        with pytest.raises(SigningScriptError):
            await sign.sign_widevine(context, path, fmt)
        return
    with open(path, "rb") as fh:
        orig_contents = fh.read()
    assert await sign.sign_widevine(context, path, fmt) == path
    assert_signed_in_tmp_dir(context, calls)
    if not should_sign:
        assert calls == []
        with open(path, "rb") as fh:
            assert fh.read() == orig_contents
        return

    if orig_files:
        expected_sigs = {
            "foo.app/Contents/Resources/firefox.sig": False,
            "foo.app/Contents/MacOS/bar.app/Contents/Resources/plugin-container.sig": True,
        }
    else:
        expected_sigs = {"firefox/firefox.sig": False, "y/plugin-container.sig": True}
    if filename.endswith(".zip"):
        names = [info.filename for info, _ in read_test_zipfile(path)]
    else:
        names = [member.name for member, _ in read_test_tarfile(path)]
    for sig, blessed in expected_sigs.items():
        assert sig in names
    assert sorted(call["blessed"] for call in calls) == sorted(expected_sigs.values())
    assert all(call["fmt"] == fmt for call in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("compression", ("gz", "bz2", "xz"))
async def test_sign_widevine_tar_output(context, mocker, compression):
    """Check the members and metadata of the signed tarball, with each sig right after the file it signs."""
    precomplete = b'remove "firefox"\r\nremove "libxul.so"\nremove "Foo.app/Contents/MacOS/XUL"\nremove "plugin-container"\nrmdir "a/"\n'
    entries = [
        ("./", "dir", None, 0o755),
        ("./firefox/", "dir", None, 0o755),
        ("./firefox/firefox", "file", b"firefox", 0o4755),
        ("./firefox/libxul.so", "file", b"xul", 0o700),
        ("./firefox/plugin-container", "file", b"plugin-container", 0o640),
        ("./firefox/firefox-bin", "file", b"firefox-bin", 0o775),
        ("./firefox/firefox-bin.sig", "file", b"already signed", 0o644),
        ("./firefox/precomplete", "file", precomplete, 0o664),
        ("./firefox/readme.txt", "file", b"readme", 0o444),
        ("./firefox/sub/", "dir", None, 0o700),
        ("./firefox/link", "symlink", "sub/../readme.txt", 0o777),
        ("./firefox/dirlink", "symlink", "sub", 0o777),
        ("./firefox/dangling", "symlink", "missing", 0o777),
        ("./Foo.app/Contents/MacOS/XUL", "file", b"mac xul", 0o755),
    ]
    path = make_test_tarfile(os.path.join(context.config["work_dir"], f"target.tar.{compression}"), entries)
    calls = []
    mocker.patch.object(sign, "sign_widevine_with_autograph", new=fake_widevine_signer(context, calls))
    start = time.time()

    assert await sign.sign_widevine(context, path, "autograph_widevine") == path

    assert_signed_in_tmp_dir(context, calls)
    assert sorted(call["contents"] for call in calls) == [b"firefox", b"mac xul", b"plugin-container", b"xul"]
    new_mode = 0o666 & ~get_umask()
    new_precomplete = (
        b'remove "firefox"\nremove "firefox.sig"\nremove "libxul.so"\nremove "libxul.so.sig"\n'
        b'remove "Foo.app/Contents/MacOS/XUL"\nremove "Foo.app/Contents/Resources/XUL.sig"\n'
        b'remove "plugin-container"\nremove "plugin-container.sig"\nrmdir "a/"\n'
    )
    # name, type, mode, linkname, contents, whether the mtime is new
    expected = [
        ("firefox/firefox", tarfile.REGTYPE, 0o755, "", b"firefox", False),
        ("firefox/firefox.sig", tarfile.REGTYPE, new_mode, "", b"sig 0 firefox", True),
        ("firefox/libxul.so", tarfile.REGTYPE, 0o700, "", b"xul", False),
        ("firefox/libxul.so.sig", tarfile.REGTYPE, new_mode, "", b"sig 0 xul", True),
        ("firefox/plugin-container", tarfile.REGTYPE, 0o640, "", b"plugin-container", False),
        ("firefox/plugin-container.sig", tarfile.REGTYPE, new_mode, "", b"sig 1 plugin-container", True),
        ("firefox/firefox-bin", tarfile.REGTYPE, 0o755, "", b"firefox-bin", False),
        ("firefox/firefox-bin.sig", tarfile.REGTYPE, 0o644, "", b"already signed", False),
        ("firefox/precomplete", tarfile.REGTYPE, 0o644, "", new_precomplete, True),
        ("firefox/readme.txt", tarfile.REGTYPE, 0o644, "", b"readme", False),
        ("firefox/link", tarfile.SYMTYPE, 0o777, "readme.txt", None, True),
        ("Foo.app/Contents/MacOS/XUL", tarfile.REGTYPE, 0o755, "", b"mac xul", False),
        ("Foo.app/Contents/Resources/XUL.sig", tarfile.REGTYPE, new_mode, "", b"sig 0 mac xul", True),
    ]
    with open(path, "rb") as fh:
        magic = fh.read(6)
    assert magic.startswith({"gz": b"\x1f\x8b", "bz2": b"BZh", "xz": b"\xfd7zXZ\x00"}[compression])
    members = read_test_tarfile(path)
    assert [(m.name, m.type, m.mode, m.linkname, data) for m, data in members] == [e[:5] for e in expected]
    for (member, _), (*_, new_mtime) in zip(members, expected):
        assert (member.uid, member.gid, member.uname, member.gname) == (0, 0, "", "")
        if new_mtime:
            assert member.mtime >= int(start)
        else:
            assert member.mtime == ARCHIVE_MTIME
        # mtimes are written as floats, which need pax headers
        assert "mtime" in member.pax_headers
    with open(os.path.join(context.config["artifact_dir"], "public/logs/precomplete.diff")) as fh:
        diff = fh.read()
    assert '+ remove "Foo.app/Contents/Resources/XUL.sig"\n' in diff
    assert '+ remove "firefox.sig"\n' in diff


@pytest.mark.asyncio
async def test_sign_widevine_tar_gz_header(context, mocker):
    path = make_test_tarfile(os.path.join(context.config["work_dir"], "target.tar.gz"), [("firefox", "file", b"x", 0o755), ("precomplete", "file", b"", 0o644)])
    mocker.patch.object(sign, "sign_widevine_with_autograph", new=fake_widevine_signer(context, []))
    await sign.sign_widevine(context, path, "autograph_widevine")
    with open(path, "rb") as fh:
        header = fh.read(64)
    # FNAME flag, and the name of the tarball without the .gz
    assert header[3] & 8
    assert header[10:].split(b"\0")[0] == b"target.tar"


@pytest.mark.asyncio
async def test_sign_widevine_zip_output(context, mocker):
    """Check the members and metadata of the signed zipfile, with each sig right after the file it signs."""
    precomplete = b'remove "firefox.exe"\r\nremove "xul.dll"\r\nremove "plugin-container.exe"\r\n'
    entries = [
        ("./firefox/", b"", 0o40755, zipfile.ZIP_STORED),
        ("./firefox/firefox.exe", b"firefox", 0o100755, zipfile.ZIP_DEFLATED),
        ("./firefox/xul.dll", b"xul" * 100, 0o100644, zipfile.ZIP_STORED),
        ("./firefox/plugin-container.exe", b"plugin-container", 0, zipfile.ZIP_DEFLATED),
        ("./firefox/clearkey.dll", b"clearkey", 0o100644, zipfile.ZIP_DEFLATED),
        ("./firefox/clearkey.dll.sig", b"already signed", 0o100644, zipfile.ZIP_DEFLATED),
        ("./firefox/precomplete", precomplete, 0o100600, zipfile.ZIP_DEFLATED),
        ("./firefox/empty/", b"", 0o40700, zipfile.ZIP_STORED),
        ("./firefox/link", b"firefox.exe", 0o120777, zipfile.ZIP_DEFLATED),
    ]
    path = make_test_zipfile(os.path.join(context.config["work_dir"], "target.zip"), entries)
    calls = []
    mocker.patch.object(sign, "sign_widevine_with_autograph", new=fake_widevine_signer(context, calls))
    start = time.localtime(time.time() - 2)[:6]

    assert await sign.sign_widevine(context, path, "autograph_widevine") == path

    assert_signed_in_tmp_dir(context, calls)
    umask = get_umask()
    file_attr = (0o100000 | (0o666 & ~umask)) << 16
    dir_attr = (0o40000 | (0o777 & ~umask)) << 16 | 0x10
    new_precomplete = b'remove "firefox.exe"\nremove "firefox.exe.sig"\nremove "xul.dll"\nremove "xul.dll.sig"\n'
    new_precomplete += b'remove "plugin-container.exe"\nremove "plugin-container.exe.sig"\n'
    expected = [
        ("firefox/", b""),
        ("firefox/firefox.exe", b"firefox"),
        ("firefox/firefox.exe.sig", b"sig 0 firefox"),
        ("firefox/xul.dll", b"xul" * 100),
        ("firefox/xul.dll.sig", b"sig 0 " + b"xul" * 100),
        ("firefox/plugin-container.exe", b"plugin-container"),
        ("firefox/plugin-container.exe.sig", b"sig 1 plugin-container"),
        ("firefox/clearkey.dll", b"clearkey"),
        ("firefox/clearkey.dll.sig", b"already signed"),
        ("firefox/precomplete", new_precomplete),
        ("firefox/empty/", b""),
        ("firefox/link", b"firefox.exe"),
    ]
    infos = read_test_zipfile(path)
    assert [(info.filename, data) for info, data in infos] == expected
    for info, _ in infos:
        assert info.date_time >= start
        if info.is_dir():
            assert (info.compress_type, info.external_attr) == (zipfile.ZIP_STORED, dir_attr)
        else:
            assert (info.compress_type, info.external_attr) == (zipfile.ZIP_DEFLATED, file_attr)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entries",
    (
        # no precomplete
        [("firefox", b"x")],
        # two precompletes
        [("firefox", b"x"), ("precomplete", b""), ("a/precomplete", b"")],
        # precomplete is a directory
        [("firefox", b"x"), ("precomplete/", b"")],
        # the sig file would clash with a directory
        [("firefox", b"x"), ("precomplete", b""), ("firefox.sig/", b"")],
        # duplicate members
        [("firefox", b"x"), ("precomplete", b""), ("./precomplete", b"")],
        # a member inside a file
        [("firefox", b"x"), ("precomplete", b""), ("firefox/x", b"")],
    ),
)
async def test_sign_widevine_zip_refuses(context, mocker, entries):
    path = os.path.join(context.config["work_dir"], "target.zip")
    with zipfile.ZipFile(path, mode="w") as z:
        for name, data in entries:
            z.writestr(name, data)
    with open(path, "rb") as fh:
        orig_contents = fh.read()
    calls = []
    mocker.patch.object(sign, "sign_widevine_with_autograph", new=fake_widevine_signer(context, calls))
    with pytest.raises(SigningScriptError):
        await sign.sign_widevine(context, path, "autograph_widevine")
    assert calls == []
    with open(path, "rb") as fh:
        assert fh.read() == orig_contents


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entries",
    (
        # no precomplete
        [("firefox", "file", b"x", 0o755)],
        # two precompletes
        [("firefox", "file", b"x", 0o755), ("precomplete", "file", b"", 0o644), ("a/precomplete", "file", b"", 0o644)],
        # precomplete is a symlink
        [("firefox", "file", b"x", 0o755), ("x", "file", b"", 0o644), ("precomplete", "symlink", "x", 0o777)],
        # the sig file would clash with a directory
        [("firefox", "file", b"x", 0o755), ("precomplete", "file", b"", 0o644), ("firefox.sig", "dir", None, 0o755)],
        # hardlinks are refused
        [("firefox", "file", b"x", 0o755), ("precomplete", "file", b"", 0o644), ("hard", "hardlink", "firefox", 0o644)],
    ),
)
async def test_sign_widevine_tar_refuses(context, mocker, entries):
    path = os.path.join(context.config["work_dir"], "target.tar.gz")
    make_test_tarfile(path, entries)
    with open(path, "rb") as fh:
        orig_contents = fh.read()
    calls = []
    mocker.patch.object(sign, "sign_widevine_with_autograph", new=fake_widevine_signer(context, calls))
    with pytest.raises(SigningScriptError):
        await sign.sign_widevine(context, path, "autograph_widevine")
    assert calls == []
    with open(path, "rb") as fh:
        assert fh.read() == orig_contents


@pytest.mark.asyncio
async def test_sign_widevine_tar_symlink_output(context, mocker):
    """A symlink with a name to sign is repacked as it is, and not signed."""
    entries = [
        ("firefox/real", "file", b"real", 0o755),
        ("firefox/firefox", "symlink", "real", 0o777),
        ("firefox/precomplete", "file", b'remove "firefox"\n', 0o644),
    ]
    path = make_test_tarfile(os.path.join(context.config["work_dir"], "target.tar.gz"), entries)
    calls = []
    mocker.patch.object(sign, "sign_widevine_with_autograph", new=fake_widevine_signer(context, calls))
    # Only a symlink has a name to sign: the archive is left alone
    with open(path, "rb") as fh:
        orig_contents = fh.read()
    await sign.sign_widevine(context, path, "autograph_widevine")
    with open(path, "rb") as fh:
        assert fh.read() == orig_contents
    assert calls == []

    entries.append(("firefox/libxul.so", "file", b"xul", 0o755))
    make_test_tarfile(path, entries)
    await sign.sign_widevine(context, path, "autograph_widevine")
    assert [(m.name, m.type, data) for m, data in read_test_tarfile(path)] == [
        ("firefox/real", tarfile.REGTYPE, b"real"),
        ("firefox/firefox", tarfile.SYMTYPE, None),
        ("firefox/precomplete", tarfile.REGTYPE, b'remove "firefox"\nremove "firefox.sig"\n'),
        ("firefox/libxul.so", tarfile.REGTYPE, b"xul"),
        ("firefox/libxul.so.sig", tarfile.REGTYPE, b"sig 0 xul"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ("target.zip", "target.tar.gz", "target.tar.xz"))
async def test_sign_widevine_refuses_corrupt_archive(context, mocker, filename):
    path = os.path.join(context.config["work_dir"], filename)
    with open(path, "wb") as fh:
        fh.write(b"not an archive")
    mocker.patch.object(sign, "sign_widevine_with_autograph", new=die)
    with pytest.raises(SigningScriptError):
        await sign.sign_widevine(context, path, "autograph_widevine")


@pytest.mark.parametrize(
    "contents,expected",
    (
        (
            b'remove "a/libclearkey.dylib"\r\nremove "a/unrelated"\r\n',
            b'remove "a/libclearkey.dylib"\nremove "a/libclearkey.dylib.sig"\nremove "a/unrelated"\n',
        ),
        (b'remove "Foo.app/Contents/MacOS/XUL"\n', b'remove "Foo.app/Contents/MacOS/XUL"\nremove "Foo.app/Contents/Resources/XUL.sig"\n'),
        (b"", b""),
    ),
)
def test_update_precomplete_contents(context, contents, expected):
    assert sign._update_precomplete_contents(context, contents) == expected
    assert os.path.exists(os.path.join(context.config["artifact_dir"], "public/logs/precomplete.diff"))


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
    files = ["a/firefox.exe", "a/xul.dll", "a/plugin-container.exe", "a/other.dll", "precomplete"]
    path = os.path.join(context.config["work_dir"], filename)
    if filename.endswith(".zip"):
        make_test_zipfile(path, [(f, f.encode(), 0o644, zipfile.ZIP_DEFLATED) for f in files])
    else:
        make_test_tarfile(path, [(f, "file", f.encode(), 0o644) for f in files])
    calls = []
    mocker.patch.object(sign, "sign_widevine_with_autograph", new=fake_widevine_signer(context, calls))

    await sign.sign_widevine(context, path, "autograph_widevine", widevine_extra_blessed=extra_blessed)
    assert {call["contents"].decode(): call["blessed"] for call in calls} == expected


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
    files = ["a/firefox", "a/libxul.so", "a/plugin-container", "precomplete"]
    path = os.path.join(context.config["work_dir"], filename)
    if filename.endswith(".zip"):
        make_test_zipfile(path, [(f, f.encode(), 0o644, zipfile.ZIP_DEFLATED) for f in files])
    else:
        make_test_tarfile(path, [(f, "file", f.encode(), 0o644) for f in files])
    calls = []
    mocker.patch.object(sign, "sign_widevine_with_autograph", new=fake_widevine_signer(context, calls))

    with pytest.raises(SigningScriptError, match=r"not found in archive: \['firefox.exe'\]"):
        await sign.sign_widevine(context, path, "autograph_widevine", widevine_extra_blessed=["firefox.exe"])
    assert calls == []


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


# sign_omnija {{{1
def fake_omnija_signer(calls):
    """Return a fake `sign_omnija_with_autograph`, recording its calls in `calls`."""

    async def fake(context, from_, fmt):
        with open(from_, "rb") as fh:
            data = fh.read()
        calls.append({"from": from_, "contents": data, "fmt": fmt})
        with open(from_, "wb") as fh:
            fh.write(b"signed " + data)
        return from_

    return fake


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filename,raises,nofiles",
    (
        ("foo.unknown", True, False),
        ("foo.dmg", True, False),
        ("foo.zip", False, False),
        ("foo.tar.bz2", False, False),
        ("foo.tar.gz", False, False),
        ("foo.tar.xz", False, False),
        ("foo.zip", False, True),
        ("foo.tar.bz2", False, True),
    ),
)
async def test_sign_omnija(context, mocker, filename, raises, nofiles):
    fmt = "autograph_omnija"
    files = ["isdir/omni.ja/", "firefox/omni.ja", "firefox/browser/omni.ja", "z/blah", "ignore"]
    if nofiles:
        # Don't have any omni.ja
        files = ["z/blah", "ignore"]
    path = os.path.join(context.config["work_dir"], filename)
    if filename.endswith(".zip"):
        make_zipfile(path, files, contents=b"contents")
    elif ".tar." in filename:
        make_test_tarfile(path, [(f, "dir", None, 0o755) if f.endswith("/") else (f, "file", b"contents", 0o644) for f in files])
    calls = []
    mocker.patch.object(sign, "sign_omnija_with_autograph", new=fake_omnija_signer(calls))

    if raises:
        with pytest.raises(SigningScriptError):
            await sign.sign_omnija(context, path, fmt)
        return
    with open(path, "rb") as fh:
        orig_contents = fh.read()
    assert await sign.sign_omnija(context, path, fmt) == path
    assert_signed_in_tmp_dir(context, calls)
    if nofiles:
        assert calls == []
        with open(path, "rb") as fh:
            assert fh.read() == orig_contents
        return
    assert len(calls) == 2
    assert all(call["fmt"] == fmt for call in calls)
    if filename.endswith(".zip"):
        contents = {info.filename: data for info, data in read_test_zipfile(path)}
    else:
        contents = {member.name: data for member, data in read_test_tarfile(path)}
    assert contents["firefox/omni.ja"] == contents["firefox/browser/omni.ja"] == b"signed contents"
    assert contents["z/blah"] == b"contents"


@pytest.mark.asyncio
@pytest.mark.parametrize("compression", ("gz", "bz2", "xz"))
async def test_sign_omnija_tar_output(context, mocker, compression):
    """Check the members and metadata of the signed tarball."""
    entries = [
        ("./", "dir", None, 0o755),
        ("./firefox/", "dir", None, 0o755),
        ("./firefox/omni.ja", "file", b"omni", 0o666),
        ("./firefox/firefox", "file", b"firefox", 0o4755),
        ("./firefox/browser/", "dir", None, 0o755),
        ("./firefox/browser/omni.ja", "file", b"browser omni", 0o600),
        ("./firefox/link.ja", "symlink", "omni.ja", 0o777),
        ("./firefox/dirlink", "symlink", "browser", 0o777),
        # a symlink called omni.ja is repacked as it is, and doesn't sign the file it points to
        ("./firefox/other/omni.ja", "symlink", "../real.ja", 0o777),
        ("./firefox/real.ja", "file", b"real", 0o644),
    ]
    path = make_test_tarfile(os.path.join(context.config["work_dir"], f"target.tar.{compression}"), entries)
    calls = []
    mocker.patch.object(sign, "sign_omnija_with_autograph", new=fake_omnija_signer(calls))
    start = time.time()

    assert await sign.sign_omnija(context, path, "autograph_omnija") == path

    assert_signed_in_tmp_dir(context, calls)
    assert sorted(call["contents"] for call in calls) == [b"browser omni", b"omni"]
    # name, type, mode, linkname, contents, whether the mtime is new
    expected = [
        ("firefox/omni.ja", tarfile.REGTYPE, 0o644, "", b"signed omni", True),
        ("firefox/firefox", tarfile.REGTYPE, 0o755, "", b"firefox", False),
        ("firefox/browser/omni.ja", tarfile.REGTYPE, 0o600, "", b"signed browser omni", True),
        ("firefox/link.ja", tarfile.SYMTYPE, 0o777, "omni.ja", None, True),
        ("firefox/other/omni.ja", tarfile.SYMTYPE, 0o777, "../real.ja", None, True),
        ("firefox/real.ja", tarfile.REGTYPE, 0o644, "", b"real", False),
    ]
    members = read_test_tarfile(path)
    assert [(m.name, m.type, m.mode, m.linkname, data) for m, data in members] == [e[:5] for e in expected]
    for (member, _), (*_, new_mtime) in zip(members, expected):
        assert (member.uid, member.gid, member.uname, member.gname) == (0, 0, "", "")
        if new_mtime:
            assert member.mtime >= int(start)
        else:
            assert member.mtime == ARCHIVE_MTIME


@pytest.mark.asyncio
async def test_sign_omnija_zip_output(context, mocker):
    """Check the members and metadata of the signed zipfile."""
    entries = [
        ("firefox/", b"", 0o40755, zipfile.ZIP_STORED),
        ("firefox/omni.ja", b"omni" * 100, 0o100755, zipfile.ZIP_STORED),
        ("./firefox/firefox.exe", b"firefox", 0o100755, zipfile.ZIP_DEFLATED),
        ("firefox/browser/omni.ja", b"browser omni", 0o100644, zipfile.ZIP_DEFLATED),
    ]
    path = make_test_zipfile(os.path.join(context.config["work_dir"], "target.zip"), entries)
    calls = []
    mocker.patch.object(sign, "sign_omnija_with_autograph", new=fake_omnija_signer(calls))
    start = time.localtime(time.time() - 2)[:6]

    assert await sign.sign_omnija(context, path, "autograph_omnija") == path

    assert_signed_in_tmp_dir(context, calls)
    umask = get_umask()
    file_attr = (0o100000 | (0o666 & ~umask)) << 16
    dir_attr = (0o40000 | (0o777 & ~umask)) << 16 | 0x10
    infos = read_test_zipfile(path)
    assert [(info.filename, data) for info, data in infos] == [
        ("firefox/", b""),
        ("firefox/omni.ja", b"signed " + b"omni" * 100),
        ("firefox/firefox.exe", b"firefox"),
        ("firefox/browser/omni.ja", b"signed browser omni"),
    ]
    for info, _ in infos:
        assert info.date_time >= start
        if info.is_dir():
            assert (info.compress_type, info.external_attr) == (zipfile.ZIP_STORED, dir_attr)
        else:
            assert (info.compress_type, info.external_attr) == (zipfile.ZIP_DEFLATED, file_attr)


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

    with zipfile.ZipFile(test_file) as z:
        orig_contents = {name: z.read(name) for name in z.namelist()}

    async def mocked_autograph(context, from_, fmt, keyid):
        return b""

    signed = []

    async def mocked_winsign(infile, outfile, digest_algo, certs, signer, cafile, comment=None, **kwargs):
        if infile.endswith(".msi") and use_comment:
            assert comment == "Some authenticode comment"
        else:
            assert comment is None
        await signer("", "")
        with open(infile, "rb") as fh:
            signed.append((infile, fh.read()))
        with open(outfile, "wb") as fh:
            fh.write(b"signed")
        return True

    def mocked_issigned(filename):
        with open(filename, "rb") as fh:
            return fh.read() == orig_contents["signed.exe"]

    mocker.patch.object(sign, "retry_async", new=fake_retry_async)
    mocker.patch.object(winsign.sign, "sign_file", mocked_winsign)
    mocker.patch.object(winsign.osslsigncode, "is_signed", mocked_issigned)
    mocker.patch.object(sign, "sign_hash_with_autograph", mocked_autograph)

    result = await sign.sign_authenticode(context, test_file, fmt, authenticode_comment=comment)
    assert result == test_file
    # The files to sign are written to temp files that keep their extension
    assert sorted((os.path.splitext(infile)[1], contents) for infile, contents in signed) == [
        (".exe", orig_contents["helper.exe"]),
        (".msi", orig_contents["unsigned.msi"]),
    ]
    for infile, _ in signed:
        assert os.path.dirname(os.path.dirname(infile)) == context.config["work_dir"]
        assert re.fullmatch(r"member\d+\.(exe|msi)", os.path.basename(infile))
    assert [(info.filename, data) for info, data in read_test_zipfile(result)] == [
        ("helper.exe", b"signed"),
        ("unsigned.msi", b"signed"),
        ("signed.exe", orig_contents["signed.exe"]),
    ]


@pytest.mark.asyncio
async def test_authenticode_sign_zip_output(context, mocker):
    """Check the members and metadata of the signed zipfile."""
    entries = [
        ("firefox/", b"", 0o40755, zipfile.ZIP_STORED),
        ("./firefox/firefox.exe", b"firefox", 0o100755, zipfile.ZIP_STORED),
        ("firefox/xul.dll", b"xul", 0o100644, zipfile.ZIP_DEFLATED),
        ("firefox/msvcp140.dll", b"msvc", 0o100644, zipfile.ZIP_DEFLATED),
        ("firefox/omni.ja", b"omni", 0o100644, zipfile.ZIP_STORED),
        ("firefox/empty/", b"", 0o40700, zipfile.ZIP_STORED),
    ]
    path = make_test_zipfile(os.path.join(context.config["work_dir"], "target.zip"), entries)
    calls = []

    async def fake_sign_authenticode_file(context, orig_path, fmt, *, authenticode_comment=None):
        with open(orig_path, "rb") as fh:
            data = fh.read()
        calls.append({"from": orig_path, "contents": data, "comment": authenticode_comment})
        with open(orig_path + "-new", "wb") as fh:
            fh.write(b"signed " + data)
        os.rename(orig_path + "-new", orig_path)
        return True

    mocker.patch.object(sign, "sign_authenticode_file", new=fake_sign_authenticode_file)
    start = time.localtime(time.time() - 2)[:6]

    assert await sign.sign_authenticode(context, path, "autograph_authenticode_sha2", authenticode_comment="comment") == path

    assert sorted(call["contents"] for call in calls) == [b"firefox", b"xul"]
    assert all(call["comment"] == "comment" for call in calls)
    umask = get_umask()
    file_attr = (0o100000 | (0o666 & ~umask)) << 16
    dir_attr = (0o40000 | (0o777 & ~umask)) << 16 | 0x10
    infos = read_test_zipfile(path)
    assert [(info.filename, data) for info, data in infos] == [
        ("firefox/", b""),
        ("firefox/firefox.exe", b"signed firefox"),
        ("firefox/xul.dll", b"signed xul"),
        ("firefox/msvcp140.dll", b"msvc"),
        ("firefox/omni.ja", b"omni"),
        ("firefox/empty/", b""),
    ]
    for info, _ in infos:
        assert info.date_time >= start
        if info.is_dir():
            assert (info.compress_type, info.external_attr) == (zipfile.ZIP_STORED, dir_attr)
        else:
            assert (info.compress_type, info.external_attr) == (zipfile.ZIP_DEFLATED, file_attr)


@pytest.mark.asyncio
async def test_authenticode_sign_zip_refuses_nothing_to_sign(context, mocker):
    path = make_test_zipfile(os.path.join(context.config["work_dir"], "target.zip"), [("msvcp140.dll", b"msvc", 0o100644, zipfile.ZIP_DEFLATED)])
    with open(path, "rb") as fh:
        orig_contents = fh.read()
    mocker.patch.object(sign, "sign_authenticode_file", new=die)
    with pytest.raises(SigningScriptError):
        await sign.sign_authenticode(context, path, "autograph_authenticode_sha2")
    with open(path, "rb") as fh:
        assert fh.read() == orig_contents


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

    with zipfile.ZipFile(os.path.join(TEST_DATA_DIR, "windows.zip")) as z:
        z.extractall(tmpdir)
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

    with zipfile.ZipFile(os.path.join(TEST_DATA_DIR, "windows.zip")) as z:
        z.extractall(tmpdir)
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

    with zipfile.ZipFile(os.path.join(TEST_DATA_DIR, "windows.zip")) as z:
        z.extractall(tmpdir)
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
