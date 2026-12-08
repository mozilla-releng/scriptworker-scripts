#!/usr/bin/env python
# coding=utf-8

import datetime
import itertools
import os
import plistlib
from pathlib import Path
from shutil import copy2

import pytest

import iscript.hardened_sign as hs
from iscript.exceptions import IScriptError
from scriptworker_client.utils import makedirs

TEST_DATA_DIR = os.path.join(os.path.dirname(__file__), "data")


async def noop_async(*args, **kwargs):
    pass


def noop_sync(*args, **kwargs):
    pass


async def fail_async(*args, **kwargs):
    raise IScriptError("fail_async exception")


def symlink_upstream(config, task):
    data_dir = Path(__file__).parent / "data"
    work_dir = config["work_dir"]
    for artifact in task["payload"]["upstreamArtifacts"]:
        upstream_dir = Path(work_dir) / "cot" / artifact["taskId"]
        if not artifact.get("formats"):
            # for path in artifact["paths"]:
            #     (upstream_dir / path).touch()
            continue
        for path in artifact["paths"]:
            filename = path.split("/")[-1]
            makedirs((upstream_dir / path).parent)
            copy2(data_dir / filename, upstream_dir / path)
            # Path(upstream_dir / path).hardlink_to(data_dir / path)


_base_hs = {"deep": True, "runtime": True, "force": True, "globs": ["/"]}
hs_config = [{**_base_hs, "entitlements": "https://foo.bar", "libconstraints": "https://foo.bar/libconstraints"}]
hs_config_no_libconstraints = [{**_base_hs, "entitlements": "https://foo.bar"}]
hs_config_upstream = [{**_base_hs, "entitlements": "public/build/entitlements.xml", "libconstraints": "public/build/libconstraints.xml"}]
hs_config_mixed = [{**_base_hs, "entitlements": "https://foo.bar", "libconstraints": "public/build/libconstraints.xml"}]


@pytest.mark.asyncio
async def test_download_signing_resources(mocker):
    mocker.patch.object(hs, "retry_async", new=noop_async)
    await hs.download_signing_resources(hs_config, Path("fakefolder"))


@pytest.mark.parametrize(
    "entitlements,libconstraints",
    list(
        itertools.product(
            ["public/build/entitlements.xml", "https://moz.c/public/build/entitlements.xml"],  # entitlements
            ["public/build/libconstraints.xml", "https://moz.c/public/build/libconstraints.xml"],  # libconstraints
        )
    ),
)
def test_get_upstream_signing_resources(tmpdir, entitlements, libconstraints):
    task_id = "task1"
    for path in ["public/build/entitlements.xml", "public/build/libconstraints.xml"]:
        target_path = Path(tmpdir) / "cot" / task_id / path
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.touch()
    # Test with more than one record
    cfg = [{"entitlements": entitlements, "libconstraints": libconstraints}, {"entitlements": entitlements, "libconstraints": libconstraints}]
    resources = hs.get_upstream_signing_resources(cfg, task_id, tmpdir)
    # Should only return resources that are not url
    assert len(resources) == sum(not e.startswith("https://") for e in (entitlements, libconstraints))
    for key, path in resources.items():
        assert path.exists()
        assert key in [entitlements, libconstraints]


def test_check_globs():
    globs = ["doesntexist/*", "/*"]
    hs.check_globs(TEST_DATA_DIR, globs)


def test_copy_provisioning_profile(tmpdir):
    pprofile = {"profile_name": "test.profile", "target_path": "/test.profile"}
    # Source pprofile
    sourcedir = os.path.join(tmpdir, "provisionprofiles")
    os.mkdir(sourcedir)
    source_profile = Path(sourcedir) / pprofile["profile_name"]
    source_profile.touch()
    config = {"work_dir": os.path.join(tmpdir, "foo")}
    hs.copy_provisioning_profile(pprofile, tmpdir, config)
    assert (Path(tmpdir) / pprofile["profile_name"]).exists()


def test_copy_provisioning_profile_fail(tmpdir):
    pprofile = {"profile_name": "test.profile", "target_path": "/"}
    config = {"work_dir": os.path.join(tmpdir, "foo")}
    sourcedir = os.path.join(tmpdir, "provisionprofiles")
    os.mkdir(sourcedir)

    # Source file doesn't exist
    with pytest.raises(IScriptError):
        hs.copy_provisioning_profile(pprofile, tmpdir, config)

    # Illegal source traversal
    pprofile = {"profile_name": "../test.profile", "target_path": "/"}
    source_profile = Path(sourcedir) / pprofile["profile_name"]
    source_profile.touch()
    with pytest.raises(IScriptError):
        hs.copy_provisioning_profile(pprofile, tmpdir, config)

    # Illegal destination traversal
    pprofile = {"profile_name": "test.profile", "target_path": "../../../"}
    sourcedir = os.path.join(tmpdir, "provisionprofiles")
    source_profile = Path(sourcedir) / pprofile["profile_name"]
    source_profile.touch()
    with pytest.raises(IScriptError):
        hs.copy_provisioning_profile(pprofile, tmpdir, config)


@pytest.mark.parametrize(
    "profile_path, expected",
    (
        ("/w/0/Foo.app/Contents/embedded.provisionprofile", "/w/0/Foo.app"),
        (
            "/w/0/Foo.app/Contents/Library/SystemExtensions/foo.network-extension.systemextension/Contents/embedded.provisionprofile",
            "/w/0/Foo.app/Contents/Library/SystemExtensions/foo.network-extension.systemextension",
        ),
        ("/w/0/Foo.app/Contents/Library/LoginItems/Login.app/Contents/embedded.provisionprofile", "/w/0/Foo.app/Contents/Library/LoginItems/Login.app"),
    ),
)
def test_get_profile_bundle(profile_path, expected):
    assert hs.get_profile_bundle(Path(profile_path)) == Path(expected)


@pytest.mark.parametrize(
    "profile_path",
    (
        # Places macOS never reads a profile from
        "/w/0/Foo.app/embedded.provisionprofile",
        "/w/0/Foo.app/Contents/Resources/embedded.provisionprofile",
        "/w/0/Foo.app/Contents/foo.provisionprofile",
    ),
)
def test_get_profile_bundle_misplaced(profile_path):
    with pytest.raises(IScriptError, match="is not at <bundle>/Contents/embedded.provisionprofile"):
        hs.get_profile_bundle(Path(profile_path))


def test_build_sign_command(tmpdir):
    file_map = {hs_config[0]["entitlements"]: "entitlements-filename.xml", hs_config[0]["libconstraints"]: "libconstraints-filename.xml"}
    hs.build_sign_command(tmpdir, "12345identity", "keychainpath", hs_config[0], file_map)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "create_pkg,provision_profile,hardened_sign_config",
    (
        (False, None, hs_config),
        (True, None, hs_config),
        (False, {"profile_name": "comexamplehelloworld.provisionprofile", "target_path": "/Contents/embedded.provisionprofile"}, hs_config),
        (True, {"profile_name": "comexamplehelloworld.provisionprofile", "target_path": "/Contents/embedded.provisionprofile"}, hs_config),
        (False, None, hs_config_no_libconstraints),
        (True, None, hs_config_no_libconstraints),
        (False, {"profile_name": "comexamplehelloworld.provisionprofile", "target_path": "/Contents/embedded.provisionprofile"}, hs_config_no_libconstraints),
        (True, {"profile_name": "comexamplehelloworld.provisionprofile", "target_path": "/Contents/embedded.provisionprofile"}, hs_config_no_libconstraints),
        (False, None, hs_config_upstream),
        (True, None, hs_config_upstream),
        (False, {"profile_name": "comexamplehelloworld.provisionprofile", "target_path": "/Contents/embedded.provisionprofile"}, hs_config_upstream),
        (True, {"profile_name": "comexamplehelloworld.provisionprofile", "target_path": "/Contents/embedded.provisionprofile"}, hs_config_upstream),
        (False, None, hs_config_mixed),
        (True, None, hs_config_mixed),
        (False, {"profile_name": "comexamplehelloworld.provisionprofile", "target_path": "/Contents/embedded.provisionprofile"}, hs_config_mixed),
        (True, {"profile_name": "comexamplehelloworld.provisionprofile", "target_path": "/Contents/embedded.provisionprofile"}, hs_config_mixed),
    ),
)
async def test_sign_hardened_behavior(mocker, tmpdir, create_pkg, provision_profile, hardened_sign_config):
    artifact_dir = os.path.join(str(tmpdir), "artifact")
    work_dir = os.path.join(str(tmpdir), "work")
    makedirs(artifact_dir)
    makedirs(work_dir)
    config = {
        "artifact_dir": artifact_dir,
        "work_dir": work_dir,
        "mac_config": {
            "dep": {
                "designated_requirements": "",  # put this here bc it's easier
                "signing_keychain": "keychain_path",
                "sign_with_entitlements": False,
                "identity": "id",
                "keychain_password": "keychain_password",
                "pkg_cert_id": "cert_id",
            }
        },
    }
    task = {
        "scopes": [
            "project:releng:signing:cert:dep-signing",
        ],
        "payload": {
            "upstreamArtifacts": [
                {"taskId": "task1", "paths": ["public/build/example.tar.gz"], "formats": ["macapp"]},
                {"taskId": "task2", "paths": ["public/build/entitlements.xml", "public/build/libconstraints.xml"], "formats": []},
            ],
            "behavior": "mac_sign_hardened",
            "hardened-sign-config": hardened_sign_config,
        },
    }
    symlink_upstream(config, task)
    if provision_profile is not None:
        task["payload"]["provisioning-profile-config"] = [provision_profile]
        pprofile_dir = os.path.join(str(tmpdir), "provisionprofiles")
        makedirs(pprofile_dir)
        with open(os.path.join(pprofile_dir, provision_profile["profile_name"]), "w"):
            pass

    def mock_get_upstream_signing_resources(*_):
        res = {hardened_sign_config[0]["entitlements"]: "public/build/entitlements.xml"}
        if libconstraints := hardened_sign_config[0].get("libconstraints", None):
            res[libconstraints] = "public/build/libconstraints.xml"
        return res

    async def mock_download_signing_resources(*_):
        return mock_get_upstream_signing_resources(None, None, None)

    orig_run_command = hs.run_command

    async def mock_run_command(cmd, **kwargs):
        if cmd[0] != "codesign":
            return orig_run_command(cmd, **kwargs)

        # Verify the codesign arguments
        assert "--sign" in cmd
        assert "--keychain" in cmd
        assert "--entitlements" in cmd
        pass

    mocker.patch.object(hs, "download_signing_resources", new=mock_download_signing_resources)
    # These functions return the exact same type of data
    mocker.patch.object(hs, "get_upstream_signing_resources", new=mock_get_upstream_signing_resources)
    mocker.patch.object(hs, "unlock_keychain", new=noop_async)
    mocker.patch.object(hs, "update_keychain_search_path", new=noop_async)
    mocker.patch.object(hs, "get_sign_config", return_value=config["mac_config"]["dep"])
    mocker.patch.object(hs, "run_command", new=mock_run_command)
    verify_calls = []

    async def mock_verify_provisioning_profile(profile_path, app_path):
        verify_calls.append((profile_path, app_path))

    mocker.patch.object(hs, "verify_provisioning_profile", new=mock_verify_provisioning_profile)

    async def mock_create_pkg_files(config, sign_config, apps, requirements_plist_path):
        data_dir = os.path.join(os.path.dirname(__file__), "data")
        for app in apps:
            hs.set_app_path_and_name(app)

            # Check that the provisioning profile was copied into the bundle
            if provision_profile is not None:
                filename = os.path.join(app.app_path, provision_profile["target_path"].strip("/"))
                assert os.path.isfile(filename)

            app.pkg_path = app.app_path.replace(".app", ".pkg")
            copy2(os.path.join(data_dir, "example.pkg"), app.pkg_path)

    if create_pkg:
        mocker.patch.object(hs, "download_requirements_plist_file", return_value=os.path.join(work_dir, "requirements.plist"))
        mocker.patch.object(hs, "create_pkg_files", new=mock_create_pkg_files)
    else:
        mocker.patch.object(hs, "download_requirements_plist_file", new=fail_async)
        mocker.patch.object(hs, "create_pkg_files", new=fail_async)
        mocker.patch.object(hs, "copy_pkgs_to_artifact_dir", new=fail_async)

    apps = await hs.sign_hardened_behavior(config, task, create_pkg=create_pkg)

    # The profile is verified once per app, after being copied into that app
    if provision_profile is None:
        assert verify_calls == []
    else:
        assert len(verify_calls) == len(apps) == 1
        for (profile_path, app_path), app in zip(verify_calls, apps):
            assert Path(app_path) == Path(app.app_path)
            assert Path(profile_path).is_file()
            assert Path(profile_path).is_relative_to(app.app_path)

    # The output artifacts should be created
    assert os.path.isfile(os.path.join(artifact_dir, "public", "build", "example.tar.gz"))
    if create_pkg:
        assert os.path.isfile(os.path.join(artifact_dir, "public", "build", "example.pkg"))


APP_ID = "com.apple.application-identifier"
PKC = "com.apple.developer.web-browser.public-key-credential"
FUTURE = datetime.datetime(2999, 1, 1)
PAST = datetime.datetime(2000, 1, 1)
GOOD_PROFILE = {
    "DeveloperCertificates": [b"old", b"signer"],
    "ExpirationDate": FUTURE,
    "Entitlements": {APP_ID: "TEAM.org.mozilla.nightly", "com.apple.developer.web-browser.public-key-credential": True},
}
GOOD_ENTITLEMENTS = {
    APP_ID: "TEAM.org.mozilla.nightly",
    "com.apple.developer.web-browser.public-key-credential": True,
    "com.apple.security.cs.allow-jit": False,
}


@pytest.mark.parametrize(
    "profile_changes, entitlements_changes, expected",
    (
        ({}, {}, None),
        ({"DeveloperCertificates": [b"old"]}, {}, "DeveloperCertificates"),
        ({"ExpirationDate": PAST}, {}, "expired"),
        ({"ExpirationDate": None}, {}, "no ExpirationDate"),
        ({}, {APP_ID: "TEAM.other"}, APP_ID),
        ({"Entitlements": {APP_ID: "TEAM.*"}}, {PKC: None}, None),
        ({"Entitlements": {APP_ID: "TEAM.org.mozilla.nightly"}}, {}, "public-key-credential"),
        ({}, {"com.apple.developer.associated-domains": ["a"]}, "associated-domains"),
        (
            {"Entitlements": {APP_ID: "TEAM.*", "com.apple.developer.associated-domains": ["a", "b"]}},
            {APP_ID: "TEAM.x", "com.apple.developer.associated-domains": ["a"], PKC: None},
            None,
        ),
        (
            {"Entitlements": {APP_ID: "TEAM.*", "com.apple.developer.associated-domains": ["a"]}},
            {APP_ID: "TEAM.x", "com.apple.developer.associated-domains": ["a", "b"], PKC: None},
            "associated-domains",
        ),
        (
            {"Entitlements": {APP_ID: "TEAM.*", "com.apple.developer.ubiquity-container-identifiers": ["TEAM.*"]}},
            {APP_ID: "TEAM.x", "com.apple.developer.ubiquity-container-identifiers": ["TEAM.x", "TEAM.y"], PKC: None},
            None,
        ),
        (
            {"Entitlements": {APP_ID: "TEAM.*", "com.apple.developer.ubiquity-container-identifiers": ["TEAM.*"]}},
            {APP_ID: "TEAM.x", "com.apple.developer.ubiquity-container-identifiers": ["TEAM.x", "OTHER.y"], PKC: None},
            "ubiquity-container-identifiers",
        ),
        # keychain-access-groups is restricted even though it isn't under com.apple.developer.
        (
            {"Entitlements": {APP_ID: "TEAM.*", "keychain-access-groups": ["TEAM.*"]}},
            {APP_ID: "TEAM.x", "keychain-access-groups": ["TEAM.x"], PKC: None},
            None,
        ),
        ({}, {"keychain-access-groups": ["TEAM.x"]}, "keychain-access-groups"),
        (
            {"Entitlements": {APP_ID: "TEAM.*", "keychain-access-groups": ["TEAM.*"]}},
            {APP_ID: "TEAM.x", "keychain-access-groups": ["OTHER.x"], PKC: None},
            "keychain-access-groups",
        ),
        # com.apple.security.* entitlements don't need the profile
        ({}, {"com.apple.security.application-groups": ["TEAM.group"], "com.apple.security.get-task-allow": True}, None),
    ),
)
def test_check_profile_matches_app(profile_changes, entitlements_changes, expected):
    profile = {**GOOD_PROFILE, **profile_changes}
    entitlements = {**GOOD_ENTITLEMENTS, **entitlements_changes}
    if profile_changes.get("ExpirationDate", 1) is None:
        del profile["ExpirationDate"]
    # a None in entitlements_changes means "remove"
    entitlements = {k: v for k, v in entitlements.items() if v is not None}
    problems = hs.check_profile_matches_app(profile, b"signer", entitlements)
    if expected is None:
        assert problems == []
    else:
        assert len(problems) == 1 and expected in problems[0]


def write_fake_profile(path, profile):
    """Write a profile as a CMS-ish blob: binary junk around the XML plist."""
    path.write_bytes(b"\x30\x82junk" + plistlib.dumps(profile) + b"\x00trailer")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "profile_certs, entitlements, error",
    (
        ([b"signer"], GOOD_ENTITLEMENTS, None),
        ([b"old"], GOOD_ENTITLEMENTS, "DeveloperCertificates"),
        ([b"signer"], None, None),  # signed without entitlements
    ),
)
async def test_verify_provisioning_profile(mocker, tmp_path, profile_certs, entitlements, error):
    profile_path = tmp_path / "embedded.provisionprofile"
    write_fake_profile(profile_path, {**GOOD_PROFILE, "DeveloperCertificates": profile_certs})

    async def mock_run_command(cmd, cwd=None, **kwargs):
        assert cmd[0] == "codesign"
        if "--entitlements" in cmd:
            assert "--xml" in cmd
            if entitlements is not None:
                with open(cmd[cmd.index("--entitlements") + 1], "wb") as fh:
                    plistlib.dump(entitlements, fh)
        else:
            Path(cmd[2].split("=", 1)[1] + "0").write_bytes(b"signer")

    mocker.patch.object(hs, "run_command", new=mock_run_command)
    if error is None:
        await hs.verify_provisioning_profile(profile_path, "app")
    else:
        with pytest.raises(IScriptError, match=error):
            await hs.verify_provisioning_profile(profile_path, "app")


def test_load_provisioning_profile_no_plist(tmp_path):
    path = tmp_path / "bad.provisionprofile"
    path.write_bytes(b"not a profile")
    with pytest.raises(ValueError):
        hs.load_provisioning_profile(path)


@pytest.mark.asyncio
async def test_sign_hardened_behavior_profile_in_every_app(mocker, tmp_path):
    """With several apps in one task (e.g. l10n chunks), each one gets the worker's profile and is verified."""
    work_dir = tmp_path / "work"
    artifact_dir = tmp_path / "artifact"
    makedirs(work_dir)
    makedirs(artifact_dir)
    sign_config = {
        "designated_requirements": "",
        "signing_keychain": "keychain_path",
        "sign_with_entitlements": False,
        "identity": "id",
        "keychain_password": "keychain_password",
        "pkg_cert_id": "cert_id",
    }
    config = {"artifact_dir": str(artifact_dir), "work_dir": str(work_dir), "mac_config": {"dep": sign_config}}
    locales = ("de", "fr", "it")
    pprofile = {"profile_name": "comexamplehelloworld.provisionprofile", "target_path": "/Contents/embedded.provisionprofile"}
    task = {
        "scopes": ["project:releng:signing:cert:dep-signing"],
        "payload": {
            "upstreamArtifacts": [
                {"taskId": f"task-{locale}", "paths": [f"public/build/{locale}/example.tar.gz"], "formats": ["macapp"]} for locale in locales
            ],
            "behavior": "mac_sign_hardened",
            "hardened-sign-config": [dict(_base_hs)],
            "provisioning-profile-config": [pprofile],
        },
    }
    symlink_upstream(config, task)
    profile_dir = tmp_path / "provisionprofiles"
    makedirs(profile_dir)
    (profile_dir / pprofile["profile_name"]).write_bytes(b"worker profile")

    async def mock_download_signing_resources(*_):
        return {}

    verified = []

    async def mock_verify_provisioning_profile(profile_path, app_path):
        verified.append((Path(profile_path).read_bytes(), app_path))

    mocker.patch.object(hs, "download_signing_resources", new=mock_download_signing_resources)
    mocker.patch.object(hs, "get_upstream_signing_resources", return_value={})
    mocker.patch.object(hs, "unlock_keychain", new=noop_async)
    mocker.patch.object(hs, "update_keychain_search_path", new=noop_async)
    mocker.patch.object(hs, "get_sign_config", return_value=sign_config)
    mocker.patch.object(hs, "run_command", new=noop_async)
    mocker.patch.object(hs, "verify_provisioning_profile", new=mock_verify_provisioning_profile)

    apps = await hs.sign_hardened_behavior(config, task)

    assert len(apps) == len(locales)
    assert sorted(Path(app.app_path) for app in apps) == sorted(Path(app_path) for _, app_path in verified)
    for app in apps:
        assert (Path(app.app_path) / "Contents" / "embedded.provisionprofile").read_bytes() == b"worker profile"
    assert all(content == b"worker profile" for content, _ in verified)


NETWORK_EXTENSION = "Contents/Library/SystemExtensions/org.example.network-extension.systemextension"


@pytest.mark.asyncio
async def test_sign_hardened_behavior_nested_profile(mocker, tmp_path):
    """A profile copied into a nested bundle (like the VPN's network extension) is verified against that nested bundle."""
    work_dir = tmp_path / "work"
    artifact_dir = tmp_path / "artifact"
    makedirs(work_dir)
    makedirs(artifact_dir)
    sign_config = {
        "designated_requirements": "",
        "signing_keychain": "keychain_path",
        "sign_with_entitlements": False,
        "identity": "id",
        "keychain_password": "keychain_password",
        "pkg_cert_id": "cert_id",
    }
    config = {"artifact_dir": str(artifact_dir), "work_dir": str(work_dir), "mac_config": {"dep": sign_config}}
    pprofiles = [
        {"profile_name": "app.provisionprofile", "target_path": "/Contents/embedded.provisionprofile"},
        {"profile_name": "extension.provisionprofile", "target_path": f"/{NETWORK_EXTENSION}/Contents/embedded.provisionprofile"},
    ]
    task = {
        "scopes": ["project:releng:signing:cert:dep-signing"],
        "payload": {
            "upstreamArtifacts": [{"taskId": "task1", "paths": ["public/build/example.tar.gz"], "formats": ["macapp"]}],
            "behavior": "mac_sign_hardened",
            "hardened-sign-config": [dict(_base_hs)],
            "provisioning-profile-config": pprofiles,
        },
    }
    symlink_upstream(config, task)
    profile_dir = tmp_path / "provisionprofiles"
    makedirs(profile_dir)
    for pprofile in pprofiles:
        (profile_dir / pprofile["profile_name"]).write_bytes(pprofile["profile_name"].encode())

    orig_extract_all_apps = hs.extract_all_apps

    async def extract_with_network_extension(config, apps):
        await orig_extract_all_apps(config, apps)
        for app in apps:
            makedirs(Path(app.parent_dir) / "example.app" / NETWORK_EXTENSION / "Contents")

    async def mock_download_signing_resources(*_):
        return {}

    verified = []

    async def mock_verify_provisioning_profile(profile_path, bundle_path):
        verified.append((Path(profile_path).read_bytes(), Path(bundle_path)))

    mocker.patch.object(hs, "extract_all_apps", new=extract_with_network_extension)
    mocker.patch.object(hs, "download_signing_resources", new=mock_download_signing_resources)
    mocker.patch.object(hs, "get_upstream_signing_resources", return_value={})
    mocker.patch.object(hs, "unlock_keychain", new=noop_async)
    mocker.patch.object(hs, "update_keychain_search_path", new=noop_async)
    mocker.patch.object(hs, "get_sign_config", return_value=sign_config)
    mocker.patch.object(hs, "run_command", new=noop_async)
    mocker.patch.object(hs, "verify_provisioning_profile", new=mock_verify_provisioning_profile)

    [app] = await hs.sign_hardened_behavior(config, task)

    assert verified == [
        (b"app.provisionprofile", Path(app.app_path)),
        (b"extension.provisionprofile", Path(app.app_path) / NETWORK_EXTENSION),
    ]


@pytest.mark.asyncio
async def test_sign_hardened_behavior_misplaced_profile(mocker, tmp_path):
    """A target_path that puts the profile where macOS won't read it fails the task before anything is signed."""
    work_dir = tmp_path / "work"
    artifact_dir = tmp_path / "artifact"
    makedirs(work_dir)
    makedirs(artifact_dir)
    sign_config = {
        "designated_requirements": "",
        "signing_keychain": "keychain_path",
        "sign_with_entitlements": False,
        "identity": "id",
        "keychain_password": "keychain_password",
        "pkg_cert_id": "cert_id",
    }
    config = {"artifact_dir": str(artifact_dir), "work_dir": str(work_dir), "mac_config": {"dep": sign_config}}
    pprofile = {"profile_name": "app.provisionprofile", "target_path": "/"}
    task = {
        "scopes": ["project:releng:signing:cert:dep-signing"],
        "payload": {
            "upstreamArtifacts": [{"taskId": "task1", "paths": ["public/build/example.tar.gz"], "formats": ["macapp"]}],
            "behavior": "mac_sign_hardened",
            "hardened-sign-config": [dict(_base_hs)],
            "provisioning-profile-config": [pprofile],
        },
    }
    symlink_upstream(config, task)
    profile_dir = tmp_path / "provisionprofiles"
    makedirs(profile_dir)
    (profile_dir / pprofile["profile_name"]).write_bytes(b"worker profile")

    async def mock_download_signing_resources(*_):
        return {}

    async def mock_run_command(cmd, **kwargs):
        assert cmd[0] != "codesign", "codesign ran before the misplaced profile was rejected"

    mocker.patch.object(hs, "download_signing_resources", new=mock_download_signing_resources)
    mocker.patch.object(hs, "get_upstream_signing_resources", return_value={})
    mocker.patch.object(hs, "unlock_keychain", new=noop_async)
    mocker.patch.object(hs, "update_keychain_search_path", new=noop_async)
    mocker.patch.object(hs, "get_sign_config", return_value=sign_config)
    mocker.patch.object(hs, "run_command", new=mock_run_command)
    mocker.patch.object(hs, "verify_provisioning_profile", new=fail_async)

    with pytest.raises(IScriptError, match="is not at <bundle>/Contents/embedded.provisionprofile"):
        await hs.sign_hardened_behavior(config, task)
