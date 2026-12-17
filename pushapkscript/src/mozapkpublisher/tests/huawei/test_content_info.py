import copy
import pytest

from mozapkpublisher.huawei_api.content_info import AppContentInfo


MINIMAL_VALID_CONTENT_INFO = {
    "releaseState": "Released",
}


def test_content_info_basic_accessors():
    content_info = AppContentInfo(copy.copy(MINIMAL_VALID_CONTENT_INFO))
    assert content_info.status == "Released"


@pytest.mark.parametrize(
    "release_state,expected",
    (
        pytest.param(0, 1, id="released_reads_the_on_shelf_version"),
        pytest.param(3, 2, id="releasing"),
        pytest.param(4, 2, id="reviewing"),
        pytest.param(5, 2, id="pending_update_review"),
        pytest.param(12, 2, id="under_pre_review"),
        pytest.param(1, None, id="release_rejected"),
        pytest.param(7, None, id="draft"),
        pytest.param(8, None, id="update_rejected"),
        pytest.param(11, None, id="release_canceled"),
        pytest.param(13, None, id="pre_review_failed"),
        pytest.param(None, None, id="no_state"),
    ),
)
def test_submitted_version_code_reads_the_field_the_state_refers_to(release_state, expected):
    """The released state reads `onShelfVersionCode` (1), review and releasing states read
    `versionCode` (2), and any other state returns None."""
    content_info = AppContentInfo({"releaseState": release_state, "versionCode": 2, "onShelfVersionCode": 1})
    assert content_info.submitted_version_code == expected


def test_describe_release():
    content_info = AppContentInfo({"releaseState": 4, "versionCode": 2, "onShelfVersionCode": 1})
    assert content_info.describe_release() == "releaseState=4 (reviewing), versionCode=2, onShelfVersionCode=1"


def test_as_file_info_payload():
    content_info = AppContentInfo(copy.copy(MINIMAL_VALID_CONTENT_INFO))
    payload = content_info.as_file_info_payload(
        [{"fileName": "x.apk", "fileDestUrl": "https://example/x"}]
    )
    assert payload == {
        "fileType": 5,
        "files": [{"fileName": "x.apk", "fileDestUrl": "https://example/x"}],
    }
