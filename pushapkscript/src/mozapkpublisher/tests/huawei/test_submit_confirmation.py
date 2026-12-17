from datetime import datetime, timedelta, timezone
from unittest import mock

import aiohttp
import pytest

import mozapkpublisher.huawei_api
from mozapkpublisher.huawei_api import (
    RELEASE_TYPE_FULL_ROLLOUT,
    SUBMIT_CONFIRMATION_POLL_DELAY,
    SUBMIT_CONFIRMATION_TIMEOUT,
    SUBMIT_RETRY_DELAY,
    HuaweiAppGallery,
)
from mozapkpublisher.huawei_api.error import HuaweiUpdateException
from .common import recorded_calls

CREDENTIALS = {"key_id": "k", "sub_account": "s", "private_key": "x"}
APP_SUBMIT_URL = "https://connect-api.cloud.huawei.com/api/publish/v2/app-submit?appId=appid-1&releaseType=1"
APP_INFO_URL = "https://connect-api.cloud.huawei.com/api/publish/v2/app-info?appId=appid-1"

# The APK metadata carries the version code as a string; app-info returns an integer.
VERSION_CODE = "2016200154"
OTHER_VERSION_CODE = 2016200153
RELEASED_VERSION_CODE = 2016100150

RELEASED = 0
REVIEWING = 4
PENDING_UPDATE_REVIEW = 5
DRAFT = 7

REQUEST_TIMEOUT = {"status": 408, "payload": {"message": "Request Timeout."}}
COMPILING = {"ret": {"code": 204144727, "msg": "[AppGalleryConnectPublishService]The package is being compiled, please try again in 3-5 minutes"}}


def _app_info(release_state, version_code=int(VERSION_CODE), on_shelf_version_code=RELEASED_VERSION_CODE):
    """An app-info response shaped like AppGallery's. Its `appInfo` has no `appId`."""
    return {
        "ret": {"code": 0, "msg": "success"},
        "appInfo": {
            "releaseState": release_state,
            "versionCode": version_code,
            "onShelfVersionCode": on_shelf_version_code,
        },
    }


@pytest.fixture
def fast_clock():
    """Skip the real waits, but advance `time.monotonic` by each sleep so deadlines still
    expire after the expected number of attempts. Yields the `asyncio.sleep` mock."""
    now = 0.0

    async def sleep(seconds):
        nonlocal now
        now += seconds

    with mock.patch.object(mozapkpublisher.huawei_api, "time") as fake_time:
        fake_time.monotonic.side_effect = lambda: now
        with mock.patch.object(mozapkpublisher.huawei_api.asyncio, "sleep", side_effect=sleep) as fake_sleep:
            yield fake_sleep


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    (
        pytest.param(REQUEST_TIMEOUT, id="http_408"),
        pytest.param({"status": 504}, id="http_504"),
        pytest.param({"exception": aiohttp.SocketTimeoutError("Timeout on reading data from socket")}, id="read_timeout"),
        pytest.param({"exception": TimeoutError()}, id="total_timeout"),
    ),
)
async def test_a_timed_out_submission_is_confirmed_from_app_info(responses_mock, mock_jwt, fast_clock, failure):
    """After a timeout, AppGallery may still have accepted the submission, so app-info is
    polled instead of submitting again. A draft does not confirm it, so polling continues
    until the version is under review."""
    responses_mock.post(APP_SUBMIT_URL, **failure)
    responses_mock.get(APP_INFO_URL, payload=_app_info(DRAFT))
    responses_mock.get(APP_INFO_URL, payload=_app_info(REVIEWING))

    async with HuaweiAppGallery(CREDENTIALS) as huawei:
        assert await huawei.submit_app("appid-1", RELEASE_TYPE_FULL_ROLLOUT, version_codes=[VERSION_CODE]) is None

    assert len(recorded_calls(responses_mock, "POST", APP_SUBMIT_URL)) == 1
    assert len(recorded_calls(responses_mock, "GET", APP_INFO_URL)) == 2


# Spelled with the query sorted, as `responses_mock` records it.
SCHEDULED_APP_SUBMIT_URL = (
    "https://connect-api.cloud.huawei.com/api/publish/v2/app-submit?appId=appid-1&releaseTime=2026-12-08T14:00:17%2B0000&releaseType=1"
)
RELEASE_TIME = datetime(2026, 12, 8, 14, 0, 17, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_a_timeout_after_a_package_processing_retry_is_confirmed_without_submitting_again(responses_mock, mock_jwt, fast_clock, caplog):
    """A scheduled release is submitted while the package is still compiling, so the
    submission is retried after `SUBMIT_RETRY_DELAY`. The retry times out with an HTTP 408,
    which is not retried: app-info confirms the submission instead. app-info has no release
    time, so a warning says the schedule could not be checked."""
    responses_mock.post(SCHEDULED_APP_SUBMIT_URL, payload=COMPILING)
    responses_mock.post(SCHEDULED_APP_SUBMIT_URL, **REQUEST_TIMEOUT)
    responses_mock.get(APP_INFO_URL, payload=_app_info(PENDING_UPDATE_REVIEW))

    with mock.patch("mozapkpublisher.common.schedule.datetime") as schedule_datetime:
        schedule_datetime.now.return_value = RELEASE_TIME - timedelta(days=4)
        with caplog.at_level("INFO", logger="mozapkpublisher.huawei_api"):
            async with HuaweiAppGallery(CREDENTIALS) as huawei:
                await huawei.submit_app("appid-1", RELEASE_TYPE_FULL_ROLLOUT, release_time=RELEASE_TIME, version_codes=[VERSION_CODE])

    assert len(recorded_calls(responses_mock, "POST", SCHEDULED_APP_SUBMIT_URL)) == 2
    fast_clock.assert_any_await(SUBMIT_RETRY_DELAY)

    messages = [record.getMessage() for record in caplog.records]
    assert any("releaseState=5 (pending update review), versionCode=2016200154" in m for m in messages), messages
    warnings = [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]
    assert any("cannot confirm that version code 2016200154 will be released at 2026-12-08T14:00:17+00:00" in m for m in warnings), warnings


@pytest.mark.asyncio
async def test_the_released_state_is_matched_against_the_released_version(responses_mock, mock_jwt, fast_clock):
    """In the released state, app-info names the released version in `onShelfVersionCode`.
    A matching `versionCode` alone confirms nothing, so polling continues until
    `onShelfVersionCode` matches."""
    responses_mock.post(APP_SUBMIT_URL, **REQUEST_TIMEOUT)
    responses_mock.get(APP_INFO_URL, payload=_app_info(RELEASED, version_code=int(VERSION_CODE), on_shelf_version_code=RELEASED_VERSION_CODE))
    responses_mock.get(APP_INFO_URL, payload=_app_info(RELEASED, version_code=int(VERSION_CODE), on_shelf_version_code=int(VERSION_CODE)))

    async with HuaweiAppGallery(CREDENTIALS) as huawei:
        await huawei.submit_app("appid-1", RELEASE_TYPE_FULL_ROLLOUT, version_codes=[VERSION_CODE])

    assert len(recorded_calls(responses_mock, "GET", APP_INFO_URL)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "app_info_response,last_observed",
    (
        pytest.param(
            {"payload": _app_info(DRAFT)},
            "app-info reported releaseState=7 (draft), versionCode=2016200154",
            id="still_a_draft",
        ),
        pytest.param(
            {"payload": _app_info(REVIEWING, version_code=OTHER_VERSION_CODE)},
            "app-info reported releaseState=4 (reviewing), versionCode=2016200153",
            id="different_version_in_review",
        ),
        pytest.param(
            {"status": 500, "payload": {"message": "Internal Server Error"}},
            "the app-info query failed with ClientResponseError: 500",
            id="app_info_query_fails",
        ),
        pytest.param(
            {"payload": {"ret": {"code": 0, "msg": "success"}, "appInfo": None}},
            "app-info reported releaseState=None (undocumented state), versionCode=None",
            id="no_app_info",
        ),
    ),
)
async def test_polling_expires_with_the_original_timeout_and_the_last_state(responses_mock, mock_jwt, fast_clock, app_info_response, last_observed):
    """If app-info never confirms the submission, the task fails with the original timeout
    and what app-info last returned. Nothing is submitted again."""
    responses_mock.post(APP_SUBMIT_URL, **REQUEST_TIMEOUT)
    responses_mock.get(APP_INFO_URL, repeat=True, **app_info_response)

    async with HuaweiAppGallery(CREDENTIALS) as huawei:
        with pytest.raises(HuaweiUpdateException) as exc:
            await huawei.submit_app("appid-1", RELEASE_TYPE_FULL_ROLLOUT, version_codes=[VERSION_CODE])

    message = str(exc.value)
    assert "ClientResponseError: 408, message='Request Timeout.'" in message
    assert "Last observed: {}".format(last_observed) in message
    assert "AppGallery Connect" in message
    assert isinstance(exc.value.__cause__, aiohttp.ClientResponseError)
    assert exc.value.__cause__.status == 408

    assert len(recorded_calls(responses_mock, "POST", APP_SUBMIT_URL)) == 1
    polls = len(recorded_calls(responses_mock, "GET", APP_INFO_URL))
    assert polls == SUBMIT_CONFIRMATION_TIMEOUT // SUBMIT_CONFIRMATION_POLL_DELAY + 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,expected_exception",
    (
        pytest.param({"status": 400, "payload": {"message": "Bad Request"}}, aiohttp.ClientResponseError, id="http_400"),
        pytest.param({"status": 500, "payload": {"message": "Internal Server Error"}}, aiohttp.ClientResponseError, id="http_500"),
        pytest.param({"exception": aiohttp.ConnectionTimeoutError("Connection timeout")}, aiohttp.ConnectionTimeoutError, id="connect_timeout"),
    ),
)
async def test_any_other_failure_is_raised_without_polling(responses_mock, mock_jwt, fast_clock, failure, expected_exception):
    """Only an HTTP 408 or 504, or a read or total timeout, is treated as a submission
    AppGallery may have accepted. Any other failure, such as an HTTP 500 or a connection
    timeout, is raised straight away without polling app-info."""
    responses_mock.post(APP_SUBMIT_URL, **failure)

    async with HuaweiAppGallery(CREDENTIALS) as huawei:
        with pytest.raises(expected_exception):
            await huawei.submit_app("appid-1", RELEASE_TYPE_FULL_ROLLOUT, version_codes=[VERSION_CODE])

    assert recorded_calls(responses_mock, "GET", APP_INFO_URL) == []
