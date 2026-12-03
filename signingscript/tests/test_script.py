import builtins
import os
import subprocess
from unittest.mock import MagicMock, mock_open

import mock
import pytest
import scriptworker.client
from conftest import APPLE_CONFIG_PATH, BASE_DIR, TEST_CERT_TYPE, noop_sync

from signingscript import script
from signingscript.exceptions import SigningScriptError
from signingscript.utils import AppleNotarization

# helper constants, fixtures, functions {{{1
EXAMPLE_CONFIG = os.path.join(BASE_DIR, "config_example.json")


# async_main {{{1
async def async_main_helper(tmpdir, mocker, formats, extra_config={}, server_type="signing_server", use_comment=None, widevine_extra_blessed=None):
    expected_widevine_extra_blessed = widevine_extra_blessed

    def fake_filelist_dict(*args, **kwargs):
        ret = {"path1": {"full_path": "full_path1", "formats": formats}}
        if use_comment:
            ret["path1"]["comment"] = "Some authenticode comment"
        if widevine_extra_blessed:
            ret["path1"]["widevine_extra_blessed"] = widevine_extra_blessed
        return ret

    async def fake_sign(_, val, *args, authenticode_comment=None, widevine_extra_blessed=None):
        if not use_comment:
            assert authenticode_comment is None
        else:
            assert authenticode_comment == "Some authenticode comment"
        assert widevine_extra_blessed == expected_widevine_extra_blessed
        return [val]

    async def fake_notarize_stacked(_, filelist_dict, *args, **kwargs):
        return filelist_dict.keys()

    mocker.patch.object(script, "load_autograph_configs", new=noop_sync)
    mocker.patch.object(script, "load_apple_notarization_configs", new=noop_sync)
    mocker.patch.object(script, "setup_apple_notarization_credentials", new=noop_sync)
    # mocker.patch.object(script, "task_cert_type", new=noop_sync)
    mocker.patch.object(script, "task_signing_formats", return_value=formats)
    mocker.patch.object(script, "build_filelist_dict", new=fake_filelist_dict)
    mocker.patch.object(script, "sign", new=fake_sign)
    mocker.patch.object(script, "apple_notarize_stacked", new=fake_notarize_stacked)
    context = mock.MagicMock()
    context.config = {"work_dir": tmpdir, "artifact_dir": tmpdir, "autograph_configs": {}, "apple_notarization_configs": "fake"}
    context.config.update(extra_config)
    await script.async_main(context)


@pytest.mark.asyncio
async def test_async_main_gpg(tmpdir, tmpfile, mocker):
    formats = ["autograph_gpg"]
    fake_gpg_pubkey = tmpfile
    mocked_copy_to_dir = mocker.Mock()
    mocker.patch.object(script, "copy_to_dir", new=mocked_copy_to_dir)
    mocker.patch.object(script, "set_up_gpg_keyring")

    await async_main_helper(tmpdir, mocker, formats, {"gpg_pubkey": fake_gpg_pubkey})
    for call in mocked_copy_to_dir.call_args_list:
        if call[1].get("target") == "public/build/KEY":
            break
    else:
        assert False, "couldn't find copy_to_dir call that created KEY"

    script.set_up_gpg_keyring.assert_called_once()


@pytest.mark.asyncio
async def test_async_main_gpg_no_pubkey_defined(tmpdir, mocker):
    formats = ["autograph_gpg"]

    try:
        await async_main_helper(tmpdir, mocker, formats)
    except Exception as e:
        assert e.args[0] == "GPG format is enabled but gpg_pubkey is not defined"


@pytest.mark.asyncio
async def test_async_main_gpg_pubkey_doesnt_exist(tmpdir, mocker):
    formats = ["autograph_gpg"]

    try:
        await async_main_helper(tmpdir, mocker, formats, {"gpg_pubkey": "faaaaaaake"})
    except Exception as e:
        assert e.args[0] == "gpg_pubkey (faaaaaaake) doesn't exist!"


@pytest.mark.asyncio
async def test_async_main_rpm(tmpdir, tmpfile, mocker):
    formats = ["autograph_rpmsign"]
    mocked_copy_to_dir = mocker.Mock()
    mocker.patch.object(script, "copy_to_dir", new=mocked_copy_to_dir)
    mocker.patch.object(script, "export_pubkey_without_revoked_subkeys")

    await async_main_helper(tmpdir, mocker, formats, {"gpg_pubkey": tmpfile})
    for call in mocked_copy_to_dir.call_args_list:
        if call[1].get("target") == "public/build/RPM-KEY":
            break
    else:
        assert False, "couldn't find copy_to_dir call that created RPM-KEY"

    script.export_pubkey_without_revoked_subkeys.assert_called_once_with(mock.ANY, os.path.join(tmpdir, "RPM-KEY"))


@pytest.mark.asyncio
async def test_async_main_rpm_no_pubkey_defined(tmpdir, mocker):
    formats = ["autograph_rpmsign"]

    with pytest.raises(Exception) as exc:
        await async_main_helper(tmpdir, mocker, formats)
    assert exc.value.args[0] == "RPM format is enabled but gpg_pubkey is not defined"


@pytest.mark.asyncio
async def test_async_main_rpm_pubkey_doesnt_exist(tmpdir, mocker):
    formats = ["autograph_rpmsign"]

    with pytest.raises(Exception) as exc:
        await async_main_helper(tmpdir, mocker, formats, {"gpg_pubkey": "faaaaaaake"})
    assert exc.value.args[0] == "gpg_pubkey (faaaaaaake) doesn't exist!"


@pytest.mark.asyncio
@pytest.mark.parametrize("pubkey", ("gpg_pubkey_dep.asc", "gpg_pubkey_prod.asc"))
async def test_export_pubkey_without_revoked_subkeys(tmpdir, mocker, pubkey):
    context = mock.MagicMock()
    context.config = {"work_dir": str(tmpdir), "gpg_pubkey": os.path.join(BASE_DIR, "src/signingscript/data", pubkey)}
    dest = os.path.join(str(tmpdir), "RPM-KEY")

    await script.export_pubkey_without_revoked_subkeys(context, dest)

    exported = _key_validities(dest, str(tmpdir))
    original = _key_validities(context.config["gpg_pubkey"], str(tmpdir))
    assert exported == [validity for validity in original if validity != ("sub", "r")]
    # the primary key and at least one usable subkey survived the filtering
    assert ("pub", "-") in exported
    assert ("sub", "-") in exported


def _key_validities(path, homedir):
    """List the (record type, validity) of each key/subkey in an exported pubkey."""
    output = subprocess.run(
        ["gpg", "--homedir", homedir, "--batch", "--no-tty", "--no-autostart", "--with-colons", "--show-keys", path],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    records = (line.split(":") for line in output.splitlines())
    return [(record[0], record[1]) for record in records if record[0] in ("pub", "sub")]


@pytest.mark.asyncio
async def test_export_pubkey_without_revoked_subkeys_failure(tmpdir, mocker):
    context = mock.MagicMock()
    context.config = {"work_dir": str(tmpdir), "gpg_pubkey": os.path.join(BASE_DIR, "tests", "data", "SHA256SUMS")}

    with pytest.raises(SigningScriptError):
        await script.export_pubkey_without_revoked_subkeys(context, os.path.join(str(tmpdir), "RPM-KEY"))


@pytest.mark.asyncio
async def test_async_main_multiple_formats(tmpdir, mocker):
    formats = ["mar", "jar"]
    mocker.patch.object(script, "copy_to_dir", new=noop_sync)
    await async_main_helper(tmpdir, mocker, formats)


@pytest.mark.asyncio
async def test_async_main_autograph(tmpdir, mocker):
    formats = ["autograph_mar"]
    mocker.patch.object(script, "copy_to_dir", new=noop_sync)
    await async_main_helper(tmpdir, mocker, formats, {})


@pytest.mark.asyncio
async def test_async_main_apple_notarization(tmpdir, mocker):
    formats = ["apple_notarization"]
    mocker.patch.object(script, "copy_to_dir", new=noop_sync)
    await async_main_helper(tmpdir, mocker, formats)


@pytest.mark.asyncio
async def test_async_main_apple_notarization_stacked(tmpdir, mocker):
    formats = ["apple_notarization_stacked"]
    mocker.patch.object(script, "copy_to_dir", new=noop_sync)
    await async_main_helper(tmpdir, mocker, formats)


@pytest.mark.asyncio
async def test_async_main_apple_notarization_stacked_mixed_fail(tmpdir, mocker):
    formats = ["autograph_mar", "apple_notarization_stacked"]
    mocker.patch.object(script, "copy_to_dir", new=noop_sync)
    with pytest.raises(SigningScriptError):
        await async_main_helper(tmpdir, mocker, formats)


@pytest.mark.asyncio
async def test_async_main_apple_notarization_no_config(tmpdir, mocker):
    formats = ["apple_notarization"]
    try:
        await async_main_helper(tmpdir, mocker, formats, {"apple_notarization_configs": None})
    except Exception as e:
        assert e.args[0] == "Apple notarization is enabled but apple_notarization_configs is not defined"


@pytest.mark.asyncio
@pytest.mark.parametrize("use_comment", (True, False))
async def test_async_main_autograph_authenticode(tmpdir, mocker, use_comment):
    formats = ["autograph_authenticode_sha2"]
    mocker.patch.object(script, "copy_to_dir", new=noop_sync)
    await async_main_helper(tmpdir, mocker, formats, {}, "autograph", use_comment=use_comment)


def test_get_default_config():
    parent_dir = os.path.dirname(os.getcwd())
    c = script.get_default_config()
    assert c["work_dir"] == os.path.join(parent_dir, "work_dir")


def test_main(monkeypatch):
    sync_main_mock = MagicMock()
    monkeypatch.setattr(scriptworker.client, "sync_main", sync_main_mock)
    script.main()
    sync_main_mock.assert_called_once_with(script.async_main, default_config=script.get_default_config())


@pytest.mark.asyncio
async def test_async_main_widevine_no_cert_defined(tmpdir, mocker):
    formats = ["autograph_widevine"]
    with pytest.raises(Exception) as e:
        await async_main_helper(tmpdir, mocker, formats)
        assert e.args[0] == "Widevine format is enabled, but widevine_cert is not defined"


@pytest.mark.asyncio
@pytest.mark.parametrize("widevine_extra_blessed", (None, ["firefox.exe"]))
async def test_async_main_widevine(tmp_path, mocker, widevine_extra_blessed):
    mocker.patch.object(script, "copy_to_dir")
    tmp_cert = tmp_path / "widevine.crt"
    formats = ["autograph_widevine"]
    await async_main_helper(tmp_path, mocker, formats, {"widevine_cert": tmp_cert}, widevine_extra_blessed=widevine_extra_blessed)


def test_setup_apple_notarization_credentials_fail_scope(context, mocker):
    mocker.patch.object(script, "load_apple_notarization_configs", lambda _: {"invalidscope": "foobar"})
    with pytest.raises(SigningScriptError, match=r"Credentials not found for scope.*"):
        script.setup_apple_notarization_credentials(context)

    mocker.patch.object(script, "load_apple_notarization_configs", lambda _: {TEST_CERT_TYPE: ["one", "too many"]})
    with pytest.raises(SigningScriptError, match=r"There should only be 1 scope credential.*"):
        script.setup_apple_notarization_credentials(context)


def test_setup_apple_notarization_credentials_exit_early(context, mocker):
    mocker.patch.object(os.path, "exists", lambda _: True)
    script.setup_apple_notarization_credentials(context)


def test_setup_apple_notarization_credentials(context, mocker):
    mocker.patch.object(builtins, "open", lambda *_: MagicMock())
    fake_key = AppleNotarization("1", "2", "3")
    mocker.patch.object(script, "load_apple_notarization_configs", lambda _: {TEST_CERT_TYPE: [fake_key]})
    script.setup_apple_notarization_credentials(context)
