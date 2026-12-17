import json
import tempfile
import zipfile

import pytest
from scriptworker.exceptions import TaskVerificationError

from beetmoverscript.constants import BUILDHUB_ARTIFACT, INSTALLER_ARTIFACTS, RELEASE_EXCLUDE
from beetmoverscript.utils import (
    BadXPIFile,
    _check_locale_consistency,
    exists_or_endswith,
    extract_file_config_from_artifact_map,
    extract_full_artifact_map_path,
    generate_beetmover_manifest,
    generate_beetmover_template_args,
    get_addon_data,
    get_candidates_prefix,
    get_credentials,
    get_hash,
    get_partials_props,
    get_partner_build_numbers,
    get_partner_candidates_prefix,
    get_partner_match,
    get_partner_releases_prefix,
    get_product_name,
    get_releases_prefix,
    get_url_prefix,
    is_promotion_action,
    is_release_action,
    matches_exclude,
    validated_task_id,
    warn_unmatched_partners,
    write_file,
    write_json,
)

from . import get_fake_checksums_manifest, get_fake_valid_task, get_test_jinja_env


# get_hash {{{1
def test_get_hash():
    correct_sha1 = "69d0c3a5ff8d7374964cc8202fd713ad0ae9504a"
    text = b"Hello world from beetmoverscript!"

    with tempfile.NamedTemporaryFile(delete=True) as fp:
        count = int(1024 * 1024 / len(text)) * 2
        for i in range(count):
            fp.write(text)
        fp.flush()
        sha1digest = get_hash(fp.name, hash_type="sha1")

    assert sha1digest == correct_sha1


# write_json {{{1
def test_write_json():
    sample_data = get_fake_valid_task()["payload"]["releaseProperties"]

    with tempfile.NamedTemporaryFile(delete=True) as fp:
        write_json(fp.name, sample_data)

        with open(fp.name, "r") as fread:
            retrieved_data = json.load(fread)

        assert sample_data == retrieved_data


# write_file {{{1
def test_write_file():
    sample_data = "\n".join(get_fake_checksums_manifest())

    with tempfile.NamedTemporaryFile(delete=True) as fp:
        write_file(fp.name, sample_data)

        with open(fp.name, "r") as fread:
            retrieved_data = fread.read()

        assert sample_data == retrieved_data


# generate_beetmover_manifest {{{1
def test_generate_manifest(context, mocker):
    mocker.patch("beetmoverscript.utils.JINJA_ENV", get_test_jinja_env())
    manifest = generate_beetmover_manifest(context)
    mapping = manifest["mapping"]
    s3_keys = [mapping[m].get("target_info.txt", {}).get("s3_key") for m in mapping]
    assert sorted(mapping.keys()) == ["en-US", "multi"]
    assert sorted(s3_keys) == ["fake-99.0a1.en-US.target_info.txt", "fake-99.0a1.multi.target_info.txt"]

    expected_destinations = {
        "en-US": [
            "2016/09/2016-09-01-16-26-14-mozilla-central-fake/en-US/fake-99.0a1.en-US.target_info.txt",
            "latest-mozilla-central-fake/en-US/fake-99.0a1.en-US.target_info.txt",
        ],
        "multi": [
            "2016/09/2016-09-01-16-26-14-mozilla-central-fake/fake-99.0a1.multi.target_info.txt",
            "latest-mozilla-central-fake/fake-99.0a1.multi.target_info.txt",
        ],
    }

    actual_destinations = {k: mapping[k]["target_info.txt"]["destinations"] for k in sorted(mapping.keys())}

    assert expected_destinations == actual_destinations


# generate_beetmover_template_args {{{1
@pytest.mark.parametrize(
    "taskjson,partials",
    [
        ("task.json", {}),
        (
            "task_partials.json",
            {
                "target.partial-1.mar": {
                    "artifact_name": "target.partial-1.mar",
                    "buildid": "20170831150342",
                    "locale": "be",
                    "platform": "win32",
                    "previousBuildNumber": "1",
                    "previousVersion": "56.0.2",
                }
            },
        ),
    ],
)
def test_beetmover_template_args_generation(context, taskjson, partials):
    context.task = get_fake_valid_task(taskjson)
    expected_template_args = {
        "branch": "mozilla-central",
        "filename_platform": "android-arm",
        "product": "Fake",
        "stage_platform": "android-api-15",
        "platform": "android-api-15",
        "template_key": "fake_nightly",
        "upload_date": "2016/09/2016-09-01-16-26-14",
        "version": "99.0a1",
        "buildid": "20990205110000",
        "partials": partials,
        "locales": ["en-US"],
    }
    template_args = generate_beetmover_template_args(context)
    assert template_args == expected_template_args

    context.task["payload"]["locale"] = "en-US"
    context.task["payload"]["upstreamArtifacts"][0]["locale"] = "en-US"
    expected_template_args["template_key"] = "fake_nightly"
    expected_template_args["locales"] = ["en-US"]
    template_args = generate_beetmover_template_args(context)
    assert template_args == expected_template_args


@pytest.mark.parametrize(
    "payload, expected_locales",
    (
        ({"upstreamArtifacts": [{"path": "some/path", "taskId": "someTaskId", "type": "build"}]}, None),
        ({"upstreamArtifacts": [{"path": "some/path", "taskId": "someTaskId", "type": "build", "locale": "en-US"}]}, ["en-US"]),
        ({"locale": "en-US", "upstreamArtifacts": [{"path": "some/path", "taskId": "someTaskId", "type": "build", "locale": "en-US"}]}, ["en-US"]),
        ({"locale": "ro", "upstreamArtifacts": [{"path": "some/path", "taskId": "someTaskId", "type": "build", "locale": "ro"}]}, ["ro"]),
        (
            {
                "upstreamArtifacts": [
                    {"path": "some/path", "taskId": "someTaskId", "type": "build", "locale": "ro"},
                    {"path": "some/other/path", "taskId": "someOtherTaskId", "type": "signing", "locale": "ro"},
                    {"path": "some/path", "taskId": "someTaskId", "type": "build", "locale": "sk"},
                ]
            },
            ["ro", "sk"],
        ),
        ({"locale": "ro", "upstreamArtifacts": [{"path": "some/path", "taskId": "someTaskId", "type": "build"}]}, ["ro"]),
    ),
)
def test_beetmover_template_args_locales(context, payload, expected_locales):
    context.task = get_fake_valid_task("task_partials.json")
    payload["releaseProperties"] = context.task["payload"]["releaseProperties"]
    context.task["payload"] = payload
    context.task["payload"]["upload_date"] = "2018/04/2018-04-09-15-30-00"

    template_args = generate_beetmover_template_args(context)
    if expected_locales:
        assert "locale" not in template_args  # locale used to be the old way of filling locale
        assert template_args["locales"] == expected_locales
    else:
        assert "locale" not in template_args
        assert "locales" not in template_args


def test_beetmover_template_args_generation_release(context):
    context.resource = "dep"
    context.action = "push-to-candidates"
    context.task["payload"]["build_number"] = 3
    context.task["payload"]["version"] = "4.4"

    expected_template_args = {
        "branch": "mozilla-central",
        "product": "Fake",
        "filename_platform": "android-arm",
        "stage_platform": "android-api-15",
        "platform": "android-api-15",
        "template_key": "fake_candidates",
        "upload_date": "2016/09/2016-09-01-16-26-14",
        "version": "4.4",
        "buildid": "20990205110000",
        "partials": {},
        "build_number": 3,
        "locales": ["en-US"],
    }

    template_args = generate_beetmover_template_args(context)
    assert template_args == expected_template_args


@pytest.mark.parametrize(
    "locale_in_payload, locales_in_upstream_artifacts, raises",
    (("en-US", [], False), ("en-US", ["en-US"], False), ("ro", ["ro"], False), ("en-US", ["ro"], True), ("en-US", ["en-US", "ro"], True)),
)
def test_check_locale_consistency(locale_in_payload, locales_in_upstream_artifacts, raises):
    if raises:
        with pytest.raises(TaskVerificationError):
            _check_locale_consistency(locale_in_payload, locales_in_upstream_artifacts)
    else:
        _check_locale_consistency(locale_in_payload, locales_in_upstream_artifacts)


# is_release_action is_promotion_action {{{1
@pytest.mark.parametrize(
    "action,release,promotion", (("push-to-nightly", False, False), ("push-to-candidates", False, True), ("push-to-releases", True, False))
)
def test_is_action_release_or_promotion(action, release, promotion):
    assert is_release_action(action) is release
    assert is_promotion_action(action) is promotion


# get_partials_props {{{1
@pytest.mark.parametrize(
    "taskjson,expected",
    [
        ("task.json", {}),
        (
            "task_partials.json",
            {
                "target.partial-1.mar": {
                    "artifact_name": "target.partial-1.mar",
                    "buildid": "20170831150342",
                    "locale": "be",
                    "platform": "win32",
                    "previousBuildNumber": "1",
                    "previousVersion": "56.0.2",
                }
            },
        ),
    ],
)
def test_get_partials_props(taskjson, expected):
    partials_props = get_partials_props(get_fake_valid_task(taskjson))
    assert partials_props == expected


# get_candidates_prefix {{{1
@pytest.mark.parametrize(
    "product,version,build_number,expected",
    (
        ("firefox", "bar", "baz", "pub/firefox/candidates/bar-candidates/buildbaz/"),
        ("devedition", "99.0a3", 14, "pub/devedition/candidates/99.0a3-candidates/build14/"),
    ),
)
def test_get_candidates_prefix(product, version, build_number, expected):
    assert get_candidates_prefix(product, version, build_number) == expected


# get_releases_prefix {{{1
@pytest.mark.parametrize(
    "product,version,expected", (("firefox", "bar", "pub/firefox/releases/bar/"), ("thunderbird", "99.0a3", "pub/thunderbird/releases/99.0a3/"))
)
def test_get_releases_prefix(product, version, expected):
    assert get_releases_prefix(product, version) == expected


# get_partner_candidates_prefix {{{1
@pytest.mark.parametrize(
    "partner_build_number,expected",
    (
        (1, "foo/partner-repacks/p1/s2/v1/"),
        (10, "foo/partner-repacks/p1/s2/v10/"),
        (202501231439, "foo/partner-repacks/p1/s2/v202501231439/"),
    ),
)
def test_get_partner_candidates_prefix(partner_build_number, expected):
    assert get_partner_candidates_prefix("foo/", "p1/s2", partner_build_number) == expected


# get_partner_build_numbers {{{1
REPACK_CONFIG = {
    "release-partner-repack": {
        "p1": {"s1": {"build_number": 1, "publish_to_releases": True}, "s2": {"build_number": 202501231439, "publish_to_releases": True}},
        "p2": {"s3": {"build_number": 4, "publish_to_releases": False}, "s4": {"build_number": 1}},
    }
}
ATTRIBUTION_CONFIG = {
    "release-partner-attribution": {
        "defaults": {"medium": "distribution"},
        "configs": [
            {"campaign": "p3", "content": "c1", "build_number": 7, "publish_to_releases": True},
            {"campaign": "p3", "content": "c2", "build_number": 1, "publish_to_releases": True},
            {"campaign": "p3", "content": "c3", "build_number": 1},
        ],
    }
}


@pytest.mark.parametrize(
    "payload,expected",
    (
        # deprecated partners field, without partner_config
        ({}, {}),
        ({"partners": []}, {}),
        ({"partners": ["p1/s1", "p1/s2"]}, {"p1/s1": 1, "p1/s2": 1}),
        # partner_config alone decides the partners, from entries with publish_to_releases
        ({"partner_config": {}}, {}),
        ({"partner_config": REPACK_CONFIG}, {"p1/s1": 1, "p1/s2": 202501231439}),
        ({"partner_config": ATTRIBUTION_CONFIG}, {"p3/c1": 7, "p3/c2": 1}),
        ({"partner_config": {**REPACK_CONFIG, **ATTRIBUTION_CONFIG}}, {"p1/s1": 1, "p1/s2": 202501231439, "p3/c1": 7, "p3/c2": 1}),
        ({"partner_config": {"release-partner-repack": {"p1": {"s1": {"build_number": 1.0, "publish_to_releases": True}}}}}, {"p1/s1": 1}),
        # the deprecated partners field is ignored when partner_config is set
        ({"partners": ["p2/s3", "p9/s9"], "partner_config": REPACK_CONFIG}, {"p1/s1": 1, "p1/s2": 202501231439}),
        ({"partners": ["p1/s1"], "partner_config": {}}, {}),
        # EME-free repacks aren't pushed as partners, so their config is ignored
        ({"partner_config": {"release-eme-free-repack": {"p1": {"s1": {"build_number": 5, "publish_to_releases": True}}}}}, {}),
        # the same partner as a repack and an attribution is fine when the build numbers agree
        (
            {
                "partner_config": {
                    "release-partner-repack": {"p1": {"s1": {"build_number": 3, "publish_to_releases": True}}},
                    "release-partner-attribution": {"configs": [{"campaign": "p1", "content": "s1", "build_number": 3, "publish_to_releases": True}]},
                },
            },
            {"p1/s1": 3},
        ),
    ),
)
def test_get_partner_build_numbers(payload, expected):
    partner_build_numbers = get_partner_build_numbers(payload)
    assert partner_build_numbers == expected
    assert all(type(partner_build_number) is int for partner_build_number in partner_build_numbers.values())


def test_get_partner_build_numbers_conflict():
    payload = {
        "partner_config": {
            "release-partner-repack": {"p1": {"s1": {"build_number": 3, "publish_to_releases": True}}},
            "release-partner-attribution": {"configs": [{"campaign": "p1", "content": "s1", "build_number": 4, "publish_to_releases": True}]},
        },
    }
    with pytest.raises(TaskVerificationError, match="Conflicting partner build numbers for p1/s1: 3 and 4"):
        get_partner_build_numbers(payload)


@pytest.mark.parametrize(
    "payload,expected_info,expected_warnings",
    (
        (
            {"partners": ["p1/s1", "p1/s2"]},
            ["Using partner build number 1 for partner p1/s1", "Using partner build number 1 for partner p1/s2"],
            ["The `partners` payload field is deprecated, use `partner_config` instead"],
        ),
        ({"partners": []}, [], []),
        (
            {"partner_config": REPACK_CONFIG},
            ["Using partner build number 1 for partner p1/s1", "Using partner build number 202501231439 for partner p1/s2"],
            [],
        ),
        (
            {"partners": ["p1/s1"], "partner_config": REPACK_CONFIG},
            [
                "Ignoring the deprecated `partners` payload field because `partner_config` is set",
                "Using partner build number 1 for partner p1/s1",
                "Using partner build number 202501231439 for partner p1/s2",
            ],
            [],
        ),
    ),
)
def test_get_partner_build_numbers_logging(caplog, payload, expected_info, expected_warnings):
    caplog.set_level("INFO", logger="beetmoverscript.utils")
    get_partner_build_numbers(payload)
    assert [r.getMessage() for r in caplog.records if r.levelname == "INFO"] == expected_info
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == expected_warnings


# get_partner_releases_prefix {{{1
def test_get_partner_releases_prefix():
    expected = "pub/firefox/releases/partners/p1/s1/bar/"
    assert get_partner_releases_prefix("firefox", "bar", "p1/s1") == expected


# matches_exclude {{{1
@pytest.mark.parametrize("keyname,expected", (("blah.excludeme", True), ("foo/metoo/blah", True), ("mobile.zip", False)))
def test_matches_exclude(keyname, expected):
    excludes = [r"^.*.excludeme$", r"^.*/metoo/.*$"]
    assert matches_exclude(keyname, excludes) == expected



@pytest.mark.parametrize(
    "keyname,expected",
    (
        ("pub/firefox/candidates/160.0-candidates/build1/linux-x86_64/en-US/firefox-160.0.sbom.json", False),
        ("pub/firefox/candidates/160.0-candidates/build1/linux-x86_64/en-US/firefox-160.0.sbom-build-tooling.json", False),
        ("pub/firefox/candidates/160.0-candidates/build1/mac/en-US/firefox-160.0.sbom-x86_64.json", False),
        ("pub/firefox/candidates/160.0-candidates/build1/mac/en-US/firefox-160.0.sbom-build-tooling-aarch64.json", False),
        ("pub/firefox/candidates/160.0-candidates/build1/linux-x86_64/en-US/firefox-160.0.mozinfo.json", True),
        ("pub/firefox/candidates/160.0-candidates/build1/linux-x86_64/en-US/buildhub.json", True),
        ("pub/firefox/candidates/160.0-candidates/build1/sbom.json/firefox-160.0.json", True),
        ("pub/firefox/candidates/160.0-candidates/build1/linux-x86_64/en-US/firefox-160.0.tar.xz", False),
    ),
)
def test_release_exclude(keyname, expected):
    assert matches_exclude(keyname, RELEASE_EXCLUDE) == expected

# get_partner_match {{{1
@pytest.mark.parametrize(
    "keyname,partner_build_numbers,expected",
    (
        ("blah.excludeme", {}, None),
        ("foo/partner-repacks/p1/s1/v1/baz/biz.buzz", {"p1/s1": 1}, "p1/s1"),
        ("foo/partner-repacks/p1/s1/v1/baz/biz.buzz", {"p1/s1": 1, "p1/s2": 1}, "p1/s1"),
        ("foo/partner-repacks/p1/s2/v1/baz/biz.buzz", {"p1/s1": 1, "p1/s2": 1}, "p1/s2"),
        ("foo/partner-repacks/p2/s3/v1/baz/biz.buzz", {"p1/s1": 1, "p1/s2": 1}, None),
        # v1/ must not match v10/ or v12/, and vice versa
        ("foo/partner-repacks/p1/s1/v10/baz/biz.buzz", {"p1/s1": 1}, None),
        ("foo/partner-repacks/p1/s1/v12/baz/biz.buzz", {"p1/s1": 1}, None),
        ("foo/partner-repacks/p1/s1/v1/baz/biz.buzz", {"p1/s1": 10}, None),
        ("foo/partner-repacks/p1/s1/v10/baz/biz.buzz", {"p1/s1": 10}, "p1/s1"),
        # a timestamp partner build number only matches its own directory
        ("foo/partner-repacks/p1/s1/v202501231439/baz/biz.buzz", {"p1/s1": 202501231439, "p1/s2": 1}, "p1/s1"),
        ("foo/partner-repacks/p1/s1/v1/baz/biz.buzz", {"p1/s1": 202501231439, "p1/s2": 1}, None),
        ("foo/partner-repacks/p1/s2/v1/baz/biz.buzz", {"p1/s1": 202501231439, "p1/s2": 1}, "p1/s2"),
        ("foo/partner-repacks/p1/s2/v202501231439/baz/biz.buzz", {"p1/s1": 202501231439, "p1/s2": 1}, None),
    ),
)
def test_get_partner_match(keyname, partner_build_numbers, expected):
    assert get_partner_match(keyname, "foo/", partner_build_numbers) == expected


# warn_unmatched_partners {{{1
def test_warn_unmatched_partners(caplog):
    caplog.set_level("WARNING", logger="beetmoverscript.utils")
    warn_unmatched_partners("foo/", {"p1/s1": 202501231439, "p1/s2": 1}, {"p1/s2"})
    assert [r.getMessage() for r in caplog.records] == ["Not pushing partner p1/s1: no files found for partner build number 202501231439 under foo/partner-repacks/p1/s1/v202501231439/"]


# product_name {{{1
@pytest.mark.parametrize(
    "appName,stage_platform,expected",
    (
        ("firefox", "dummy", "firefox"),
        ("firefox", "devedition", "devedition"),
        ("Firefox", "devedition", "Devedition"),
        ("thunderbird", "dummy", "thunderbird"),
        ("Firefox", "dummy", "Firefox"),
        ("Thunderbird", "dummy", "Thunderbird"),
    ),
)
def test_get_product_name(context, appName, stage_platform, expected):
    context.task["payload"]["releaseProperties"]["appName"] = appName
    context.task["payload"]["releaseProperties"]["platform"] = stage_platform
    assert get_product_name(context.task, context.config, lowercase_app_name=False) == expected


# validated_task_id {{{1
@pytest.mark.parametrize("task_id", ("eSzfNqMZT_mSiQQXu8hyqg", "eSzfNqMZT_mSiQQXu8hyqg"))
def test_validated_task_id(task_id):
    assert validated_task_id(task_id) == task_id


# validated_task_id {{{1
@pytest.mark.parametrize("task_id", ("foobar", "", "eSzfNqMZT_mSiQQXu8hyq"))
def test_validated_task_id_raises(task_id):
    with pytest.raises(ValueError):
        validated_task_id(task_id)


def test_extract_file_config_from_artifact_map():
    task_def = get_fake_valid_task(taskjson="task_artifact_map.json")
    task_id = "eSzfNqMZT_mSiQQXu8hyqg"
    locale = "en-US"
    filename = "target.txt"
    expected = {
        "destinations": [
            "pub/mobile/nightly/2016/09/2016-09-01-16-26-14-mozilla-central-fake/en-US/fake-99.0a1.en-US.target.txt",
            "pub/mobile/nightly/latest-mozilla-central-fake/en-US/fake-99.0a1.en-US.target.txt",
        ],
        "checksums_path": "",
        "from_buildid": 19991231235959,
        "update_balrog_manifest": True,
    }
    assert extract_file_config_from_artifact_map(task_def["payload"]["artifactMap"], filename, task_id, locale) == expected


@pytest.mark.parametrize(
    "task_id, locale, filename",
    (
        ("wrongqMZT_mSiQQXu8hyqg", "en-US", "target.txt"),
        ("eSzfNqMZT_mSiQQXu8hyqg", "en-wrong", "target.txt"),
        ("eSzfNqMZT_mSiQQXu8hyqg", "en-US", "target.wrong"),
    ),
)
def test_extract_file_config_from_artifact_map_raises(task_id, locale, filename):
    task_def = get_fake_valid_task(taskjson="task_artifact_map.json")
    with pytest.raises(TaskVerificationError):
        extract_file_config_from_artifact_map(task_def["payload"]["artifactMap"], filename, task_id, locale)


@pytest.mark.parametrize(
    "path,locale,found", (("buildhub.json", "en-US", "buildhub.json"), ("buildhub.json", "en-GB", None), ("foobar", "en-GB", None), ("foobar", "en-US", None))
)
def test_extract_full_artifact_map_path(path, locale, found):
    task_def = get_fake_valid_task(taskjson="task_artifact_map.json")
    assert extract_full_artifact_map_path(task_def["payload"]["artifactMap"], path, locale) == found


@pytest.mark.parametrize(
    "filename, basenames, expected",
    (
        ("public/build/target.dmg", INSTALLER_ARTIFACTS, True),
        ("public/build/en-US/target.dmg", INSTALLER_ARTIFACTS, True),
        ("sfvxcvcxvbvcb", INSTALLER_ARTIFACTS, False),
        ("public/build/target.dmgx", INSTALLER_ARTIFACTS, False),
        ("target.dmg", INSTALLER_ARTIFACTS, True),
        ("target.dmgx", INSTALLER_ARTIFACTS, False),
        ("public/build/en-US/buildhub.json", BUILDHUB_ARTIFACT, True),
        ("public/build/buildhub.json", BUILDHUB_ARTIFACT, True),
        ("buildhub.json", BUILDHUB_ARTIFACT, True),
        ("public/build/buildhub.jsonxX", BUILDHUB_ARTIFACT, False),
        ("buildhub.jsonsdf03094", BUILDHUB_ARTIFACT, False),
        ("buildhub.jsonXXX", BUILDHUB_ARTIFACT, False),
    ),
)
def test_exists_or_endswith(filename, basenames, expected):
    assert exists_or_endswith(filename, basenames) == expected


@pytest.mark.parametrize(
    "cloud,bucket,expected,raises",
    (
        ("aws", "nightly", {"id": "dummy", "key": "dummy"}, False),
        ("gcloud", "nightly", "eyJoZWxsbyI6ICJ3b3JsZCJ9Cg==", False),
        ("gcloud", "fakeRelease", None, False),
        ("ibw", "fakeRelease", None, True),
    ),
)
def test_get_credentials(context, cloud, bucket, expected, raises):
    context.resource = bucket

    if raises:
        with pytest.raises(ValueError):
            get_credentials(context, cloud)
    else:
        aws_creds = get_credentials(context, cloud)
        assert aws_creds == expected


def test_get_url_prefix(context):
    assert get_url_prefix(context) == "https://archive.test"

    with pytest.raises(ValueError):
        context.resource = "FakeRelease"
        get_url_prefix(context)


def test_get_addon_data():
    addon_data = get_addon_data("tests/fixtures/dummy.xpi")
    assert addon_data["name"] == "@some-test-xpi"
    assert addon_data["version"] == "1.0.0"


INSTALL_RDF = """<?xml version="1.0"?>
<RDF xmlns="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:em="http://www.mozilla.org/2004/em-rdf#">
  <Description about="urn:mozilla:install-manifest">
    <em:id>@some-rdf-xpi</em:id>
    <em:version>2.0.0</em:version>
  </Description>
</RDF>
"""


def test_get_addon_data_install_rdf(tmp_path):
    xpi = tmp_path / "rdf.xpi"
    with zipfile.ZipFile(xpi, "w") as zf:
        zf.writestr("install.rdf", INSTALL_RDF)
        zf.writestr("manifest.json", json.dumps({"version": "ignored"}))
    assert get_addon_data(str(xpi)) == {"name": "@some-rdf-xpi", "version": "2.0.0"}


@pytest.mark.parametrize(
    "members",
    (
        {},
        {"other.json": "{}"},
        {"sub/manifest.json": json.dumps({"version": "1.0", "applications": {"gecko": {"id": "@x"}}})},
        {"manifest.json": json.dumps({"version": "1.0"})},
    ),
)
def test_get_addon_data_bad_xpi(tmp_path, members):
    xpi = tmp_path / "bad.xpi"
    with zipfile.ZipFile(xpi, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    with pytest.raises(BadXPIFile):
        get_addon_data(str(xpi))
