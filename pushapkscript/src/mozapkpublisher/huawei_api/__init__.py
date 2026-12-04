import asyncio
import logging
import os.path
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import aiohttp

from mozapkpublisher.common.schedule import check_can_schedule, check_not_passed
from mozapkpublisher.common.store_api import build_apk_file_name, request
from mozapkpublisher.common.utils import file_sha256sum

from .auth import create_jwt
from .content_info import AppContentInfo
from .error import HuaweiException, HuaweiUpdateException, HuaweiUploadException
from .result_codes import (
    PACKAGE_COMPILING,
    PACKAGE_PROCESSING_MESSAGES,
    PERMANENT_SUBMIT_SUB_CODES,
    SUBMIT_QUERY_FAILED,
)
from .utils import raise_for_ret_code, raise_for_status_with_message

BASE_URL = "https://connect-api.cloud.huawei.com/"
logger = logging.getLogger(__name__)

# `releaseType` values accepted by the AppGallery publishing API. There is no value 2:
# a phased release is 3, and it only works for an app that already has a released version.
# https://developer.huawei.com/consumer/en/doc/AppGallery-connect-References/agcapi-app-submit-0000001158245061
RELEASE_TYPE_FULL_ROLLOUT = 1
RELEASE_TYPE_PHASED_ROLLOUT = 3

# AppGallery requires both a start and an end time for a phased release and cannot infer
# either, so the length of the window is a policy decision made here.
PHASED_ROLLOUT_WINDOW = timedelta(days=7)

# Format of `phasedReleaseStartTime`/`phasedReleaseEndTime` and of `releaseTime`, documented as
# `yyyy-MM-ddTHH:mm:ssZZ` with the example 2015-01-01T01:01:01+0800. The offset carries no
# colon, which is why this is spelled out rather than using `datetime.isoformat()` -- that
# emits +00:00.
PHASED_ROLLOUT_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S%z"

# AppGallery parses uploaded packages asynchronously and rejects `app-submit` until that
# finishes, so the submission is retried rather than sent once.
#
# The delay cannot go below two minutes: consecutive `app-submit` calls made less than
# that apart are rejected outright, so a shorter retry would fail on the interval rather
# than on the package. Huawei's own message on 204144727 asks for a retry 3 to 5 minutes
# later, which the 10 minute budget covers.
# https://developer.huawei.com/consumer/en/doc/AppGallery-connect-Guides/agcapi-pub-releasenotes-0000001111685226
SUBMIT_MINIMUM_RETRY_DELAY = 120
SUBMIT_RETRY_DELAY = 120
SUBMIT_RETRY_TIMEOUT = 600

# `app-submit` can time out after AppGallery has already accepted the submission. A
# submitted version can no longer be edited, so binding or submitting it again would
# fail. Instead, `app-info` is polled to find out whether the submission went through.
# The two-minute gap between `app-submit` calls does not apply to `app-info`, so it is
# polled more often.
SUBMIT_CONFIRMATION_POLL_DELAY = 30
SUBMIT_CONFIRMATION_TIMEOUT = 600

# HTTP statuses that mean the request reached a server but timed out before an answer:
# 408 from AppGallery itself, 504 from a gateway in front of it. Either way the submission
# may have gone through.
AMBIGUOUS_SUBMIT_STATUSES = (408, 504)


def _submission_may_have_been_received(error):
    """
    Whether AppGallery may have accepted the submission even though `app-submit` failed.

    True for an HTTP 408 or 504, and for any client-side timeout except a connection
    timeout. A connection timeout means the request was never sent.
    """
    if isinstance(error, aiohttp.ClientResponseError):
        return error.status in AMBIGUOUS_SUBMIT_STATUSES
    if isinstance(error, aiohttp.ConnectionTimeoutError):
        return False
    return isinstance(error, TimeoutError)


def _describe_error(error):
    """Return "ExceptionName: message", or only the name when the message is empty, as it often is for a timeout."""
    message = str(error)
    return "{}: {}".format(type(error).__name__, message) if message else type(error).__name__


def _is_package_still_processing(ret):
    """
    Whether `app-submit` failed only because AppGallery hasn't finished parsing the
    package that was just uploaded, and is therefore worth retrying.

    Decided by result code wherever a code is decisive, and only by message where none
    is. PACKAGE_COMPILING has a single meaning, so it decides alone. SUBMIT_QUERY_FAILED
    is returned both for permanent failures and for a package still being parsed, so a
    documented sub-code in the message vetoes a retry, and failing that the narrow set of
    observed "still parsing" phrases allows one. Anything unrecognised is treated as
    permanent, so a new failure mode surfaces immediately instead of stalling for the
    whole timeout. See `result_codes` for the provenance of each value.
    """
    code = ret.get("code")
    if code == PACKAGE_COMPILING:
        return True
    if code != SUBMIT_QUERY_FAILED:
        return False

    message = ret.get("msg") or ""
    if any(sub_code in message for sub_code in PERMANENT_SUBMIT_SUB_CODES):
        return False

    return any(fragment in message.lower() for fragment in PACKAGE_PROCESSING_MESSAGES)


def build_phased_release(rollout_rate, start_time=None):
    """
    Build the `app-submit` request body for a phased release. All four fields are
    mandatory whenever `releaseType` is RELEASE_TYPE_PHASED_ROLLOUT, and
    `phasedReleasePercent` is a string with two decimals and no percent sign.

    https://developer.huawei.com/consumer/en/doc/AppGallery-connect-References/agcapi-app-submit-0000001158245061
    """
    if not 0 < rollout_rate <= 100:
        raise HuaweiUpdateException("Rollout percentage must be in (0, 100]. Value given: {}".format(rollout_rate))

    start_time = start_time or datetime.now(timezone.utc)
    percent = "{:.2f}".format(rollout_rate)
    return {
        "phasedReleaseStartTime": start_time.strftime(PHASED_ROLLOUT_TIME_FORMAT),
        "phasedReleaseEndTime": (start_time + PHASED_ROLLOUT_WINDOW).strftime(PHASED_ROLLOUT_TIME_FORMAT),
        "phasedReleasePercent": percent,
        "phasedReleaseDescription": "Phased rollout to {}% of users".format(percent),
    }


class HuaweiAppGallery:
    """
    High level wrapper to make actions on application on the huawei app gallery
    """

    def __init__(self, credentials: Dict[str, str], dry_run: bool = False):
        self.api = HuaweiAppGalleryApi(credentials)
        self._dry_run = dry_run

    async def __aenter__(self) -> "HuaweiAppGallery":
        await self.api.__aenter__()
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.api.__aexit__(*args)

    async def upload_apks(self, package_name, apks, rollout_rate, submit=False, scheduled_release_date=None):
        """
        Upload the APKs passed as arguments. The app to be updated will be inferred from
        the package name.

        If `rollout_rate` is not None, the submission is a phased release
        (`releaseType=3`) targeting that percentage of users over
        `PHASED_ROLLOUT_WINDOW`. AppGallery only accepts a phased release for an app
        that already has a released version, so the very first submission for a
        package has to be a full rollout.

        `scheduled_release_date` is an aware `datetime` at which a full release goes live
        instead of as soon as it passes review. It requires `submit`.
        """
        check_can_schedule(package_name, scheduled_release_date, submit=submit, rollout_rate=rollout_rate)

        if self._dry_run:
            logger.warning("No APKs were uploaded since `dry_run` was `True`")
            return

        app_id = await self.infer_app_id_from_package_name(package_name)
        logger.info("Resolved app ID %s for package %s", app_id, package_name)

        files = []
        for apk in apks:
            fd, metadata = apk

            file_name = build_apk_file_name(metadata)
            logger.info("Uploading %s...", file_name)
            file_dest_url = await self.upload_file(app_id, fd.name, file_name)
            files.append({"fileName": file_name, "fileDestUrl": file_dest_url})
            logger.info("Uploaded %s", file_name)

        await self.api.update_app_file_info(app_id, files)
        logger.info("Bound %s binaries to app %s: %s", len(files), app_id, ", ".join(f["fileName"] for f in files))

        if not submit:
            logger.warning("Binaries were uploaded but NOT submitted for release. Pass `--submit` to release them.")
            return

        version_codes = [metadata["version_code"] for _, metadata in apks]

        if rollout_rate is None:
            schedule = " at {}".format(scheduled_release_date.isoformat()) if scheduled_release_date is not None else ""
            logger.info("Submitting app %s for a FULL release to all users%s...", app_id, schedule)
            await self.submit_app(app_id, RELEASE_TYPE_FULL_ROLLOUT, release_time=scheduled_release_date, version_codes=version_codes)
            logger.info("Submitted app %s for full release%s", app_id, schedule)
        else:
            logger.info(
                "Submitting app %s for a PHASED release to %s%% of users over %s days...",
                app_id,
                rollout_rate,
                PHASED_ROLLOUT_WINDOW.days,
            )
            await self.submit_app(app_id, RELEASE_TYPE_PHASED_ROLLOUT, build_phased_release(rollout_rate), version_codes=version_codes)
            logger.info("Submitted app %s for a phased release to %s%% of users", app_id, rollout_rate)

    async def submit_app(self, app_id, release_type, phased_release=None, release_time=None, *, version_codes):
        """
        Submit the app for release once AppGallery has finished parsing the binary that
        was just bound to it.

        Packages are parsed asynchronously and `app-submit` fails while that is in
        flight, so the first attempt goes out immediately -- a small package is often
        ready straight away -- and is then retried every `SUBMIT_RETRY_DELAY` seconds
        until `SUBMIT_RETRY_TIMEOUT`. Any other failure is raised on the first attempt.

        A `release_time` is re-checked before every attempt, since the upload and the
        retries can outlast it.

        An attempt that times out may still have been accepted, so it is not retried.
        `confirm_submission` checks `app-info` for one of `version_codes` (those of the
        binaries just bound) instead, and fails if it cannot confirm the submission.

        Returns the `app-submit` body, or None when the submission was confirmed through
        `app-info`.

        https://developer.huawei.com/consumer/en/doc/AppGallery-connect-References/agcapi-app-submit-0000001158245061
        """
        deadline = time.monotonic() + SUBMIT_RETRY_TIMEOUT

        while True:
            if release_time is not None:
                check_not_passed(
                    "app {}".format(app_id),
                    release_time,
                    consequence="the binary was left uploaded but NOT submitted (it can still be submitted from the AppGallery Connect console)",
                )

            try:
                body = await self.api.submit_app(app_id, release_type=release_type, phased_release=phased_release, release_time=release_time, check_ret=False)
            except (aiohttp.ClientResponseError, TimeoutError) as error:
                if not _submission_may_have_been_received(error):
                    raise
                await self.confirm_submission(app_id, version_codes, error, release_time)
                return None

            ret = body.get("ret") or {}

            if not _is_package_still_processing(ret):
                raise_for_ret_code(body)
                return body

            if time.monotonic() >= deadline:
                raise HuaweiUpdateException(
                    "AppGallery was still processing the uploaded package {} seconds after it was bound to the "
                    "release, so it could not be submitted: ret.code={}: {}. The binary is uploaded, so the "
                    "release can still be submitted from the AppGallery Connect console.".format(SUBMIT_RETRY_TIMEOUT, ret.get("code"), ret.get("msg"))
                )

            logger.info(
                "AppGallery is still processing the package (%s). Retrying the submission in %s seconds.",
                ret.get("msg"),
                SUBMIT_RETRY_DELAY,
            )
            await asyncio.sleep(SUBMIT_RETRY_DELAY)

    async def confirm_submission(self, app_id, version_codes, submit_error, release_time=None):
        """
        Check `app-info` to find out whether AppGallery accepted a submission even
        though its `app-submit` call failed with `submit_error`.

        Returns as soon as `releaseState` shows that one of `version_codes` was submitted
        (see `AppContentInfo.submitted_version_code`). On any other result, such as a
        draft, a different version under review or a failed query, `app-info` is queried
        again every `SUBMIT_CONFIRMATION_POLL_DELAY` seconds. After
        `SUBMIT_CONFIRMATION_TIMEOUT` seconds it raises a `HuaweiUpdateException` that
        names `submit_error` and the last result seen. Nothing is uploaded, bound or
        submitted again.

        app-info does not report when a full release is scheduled. If the submission is
        confirmed and `release_time` is set, a warning says the release time could not be
        checked.

        https://developer.huawei.com/consumer/en/doc/AppGallery-connect-References/agcapi-app-info-query-0000001158365045
        """
        expected = {str(code) for code in version_codes}
        logger.warning(
            "app-submit for app %s failed with %s, but AppGallery may still have accepted the submission. "
            "Checking app-info for version code(s) %s for up to %s seconds instead of submitting again.",
            app_id,
            _describe_error(submit_error),
            ", ".join(sorted(expected)),
            SUBMIT_CONFIRMATION_TIMEOUT,
        )
        deadline = time.monotonic() + SUBMIT_CONFIRMATION_TIMEOUT

        while True:
            try:
                app_info = await self.api.get_app_info(app_id)
            except (HuaweiException, aiohttp.ClientError, TimeoutError) as error:
                last_observed = "the app-info query failed with {}".format(_describe_error(error))
            else:
                submitted = app_info.submitted_version_code
                if submitted is not None and str(submitted) in expected:
                    logger.info("AppGallery accepted the submission: app-info reports %s.", app_info.describe_release())
                    if release_time is not None:
                        logger.warning(
                            "app-info does not report when a full release is scheduled to go live, so it cannot confirm that version "
                            "code %s will be released at %s rather than as soon as it passes review. Check the release time in AppGallery Connect.",
                            submitted,
                            release_time.isoformat(),
                        )
                    return
                last_observed = "app-info reported {}".format(app_info.describe_release())

            if time.monotonic() >= deadline:
                raise HuaweiUpdateException(
                    "app-submit for app {} failed with {}, and app-info did not confirm within {} seconds that AppGallery accepted "
                    "version code(s) {}. Last observed: {}. AppGallery may still have accepted the submission, so nothing was "
                    "submitted again. Check the version in AppGallery Connect before re-running this task, which would upload, "
                    "bind and submit the binary again.".format(
                        app_id,
                        _describe_error(submit_error),
                        SUBMIT_CONFIRMATION_TIMEOUT,
                        ", ".join(sorted(expected)),
                        last_observed,
                    )
                ) from submit_error

            logger.info("The submission is not confirmed yet: %s. Checking again in %s seconds.", last_observed, SUBMIT_CONFIRMATION_POLL_DELAY)
            await asyncio.sleep(SUBMIT_CONFIRMATION_POLL_DELAY)

    async def upload_file(self, app_id, file, name):
        """
        Uploads a file to the huawei app gallery and returns its file destination URL.

        That URL is the storage reference the upload step returns for the uploaded
        binary. It is passed to `update_app_file_info` to bind the binary to the app
        release.

        The upload response misspells the key as `fileDestUlr`, while the
        `app-file-info` request that consumes it spells it `fileDestUrl`. Both
        spellings are accepted here so the client keeps working if Huawei ever fixes
        the typo.

        The file's SHA-256 is sent to `get_upload_url` so the AppGallery store
        verifies the integrity of the uploaded package against it.
        """
        sha256 = file_sha256sum(file)
        upload_info = await self.api.get_upload_url(app_id, suffix=os.path.splitext(name)[1].lstrip(".") or "apk", sha256=sha256)
        file_upload = await self.api.upload_file(upload_info["uploadUrl"], upload_info["authCode"], file, name)

        file_dest_url = file_upload.get("fileDestUlr") or file_upload.get("fileDestUrl")
        if not file_dest_url:
            raise HuaweiUploadException("The upload result didn't contain a file destination URL: {}".format(file_upload))
        return file_dest_url

    async def infer_app_id_from_package_name(self, package_name):
        """
        Returns the app ID related to the package name provided.

        `appid-list` already filters on `packageName` server-side. Its entries are
        `{"key": <app name>, "value": <app id>}` pairs and carry no package name of
        their own, so there is nothing left to match on here.
        """
        result = await self.api.app_id_list(package_name=package_name)
        apps = result.get("appids") or []
        app_ids = [app["value"] for app in apps]

        if len(app_ids) > 1:
            raise HuaweiUpdateException(f"Found multiple app IDs for the package name {package_name}: {app_ids}. Refusing to guess which one to publish to.")
        if not app_ids:
            raise HuaweiUpdateException(f"Couldn't find an app ID for the following package name {package_name}.")

        return app_ids[0]


class HuaweiAppGalleryApi:
    """
    A low level wrapper around the huawei app gallery API. You should probably use the `HuaweiAppGallery` wrapper around this instead
    """

    def __init__(self, credentials: Dict[str, str]):
        self._credentials = credentials
        self._client = aiohttp.ClientSession()

    async def __aenter__(self) -> "HuaweiAppGalleryApi":
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self._client.close()

    def _default_headers(self) -> Dict[str, str]:
        """
        Returns headers necessary for every authenticated request. In Service Account
        mode the bearer token is a freshly self-signed JWT (the JWT *is* the access
        token), so there is no separate `client_id` header.
        https://developer.huawei.com/consumer/en/doc/appgallery-connect-guides/agc-remoteconfig-getapicredentials-0000002539183415
        """
        token = create_jwt(
            self._credentials["key_id"],
            self._credentials["sub_account"],
            self._credentials["private_key"],
        )
        return {
            "Authorization": f"Bearer {token}",
            "User-Agent": "mozapkpublisher",
        }

    async def _request(
        self,
        method: str,
        route: str,
        *,
        base_url: str = BASE_URL,
        check_ret: bool = True,
        **kwargs: Any,
    ) -> Any:
        return await request(
            self._client,
            method,
            route,
            base_url=base_url,
            headers=self._default_headers(),
            raise_for_status=raise_for_status_with_message,
            raise_for_ret_code=raise_for_ret_code if check_ret else None,
            **kwargs,
        )

    async def get_upload_url(self, app_id: str, suffix: str = "apk", release_type: int = RELEASE_TYPE_FULL_ROLLOUT, sha256: str = None) -> Dict[str, Any]:
        """
        Get an upload URL for a binary. When `sha256` (the hex digest of the file) is
        provided, the store verifies the integrity of the uploaded package against it.

        `/api/publish/v2/upload-url` is undocumented: the reference page below describes
        `/api/publish/v2/upload-url/for-obs`, which is a separate endpoint rather than a
        rename. `for-obs` rejects this parameter set with "Parameter is [fileName].
        Parameter is required.", and its docs additionally make `chineseMainlandFlag`
        mandatory for developers registered outside the Chinese mainland.

        We call the undocumented route because it is the one that accepts these
        parameters, confirmed against the production API. Being undocumented, it may be
        withdrawn without notice; `for-obs` is then the migration target, and moving to it
        means supplying those two extra parameters rather than only changing the path.

        https://developer.huawei.com/consumer/en/doc/AppGallery-connect-References/agcapi-upload-url-new-0000001111685200
        """
        params = {"appId": app_id, "suffix": suffix, "releaseType": release_type}
        if sha256 is not None:
            params["sha256"] = sha256
        return await self._request("GET", "/api/publish/v2/upload-url", params=params)

    async def upload_file(self, upload_url: str, auth_code: str, file_path: str, name: str) -> Dict[str, Any]:
        """
        Upload a file using a previously obtained upload URL + auth code.

        https://developer.huawei.com/consumer/en/doc/AppGallery-connect-References/agcapi-upload-file-new-0000001111845090
        """
        original_file_size = os.path.getsize(file_path)

        form = aiohttp.FormData()
        with open(file_path, "rb") as file:
            form.add_field("authCode", auth_code)
            form.add_field("fileCount", "1")
            form.add_field("file", file, filename=name)

            # The upload URL is one-off and absolute (returned by get_upload_url); urljoin
            # leaves it untouched. The upload response has no `ret` envelope, so no in-band check.
            body = await request(
                self._client,
                "POST",
                upload_url,
                base_url=BASE_URL,
                headers=self._default_headers(),
                raise_for_status=raise_for_status_with_message,
                data=form,
            )

        result_list = body.get("result", {}).get("UploadFileRsp", {}).get("fileInfoList", [])
        if not result_list:
            raise HuaweiUploadException("The upload result didn't contain a fileInfoList entry: {}".format(body))
        result = result_list[0]

        # Huawei doesn't return a checksum for the uploaded binary, so the best we
        # can do is validate that the reported size matches what we sent.
        if int(result.get("size", 0)) != original_file_size:
            raise HuaweiUploadException(
                "The upload result gave a file size different than what was uploaded. Got {}, expected {}".format(result.get("size"), original_file_size)
            )

        return result

    async def update_app_file_info(self, app_id: str, files: List[Dict[str, str]]) -> Dict[str, Any]:
        """
        Update the file info bound to an app release.

        https://developer.huawei.com/consumer/en/doc/AppGallery-connect-References/agcapi-app-file-info-0000001111685202
        """
        payload = AppContentInfo({"appId": app_id}).as_file_info_payload(files)
        return await self._request(
            "PUT",
            "/api/publish/v2/app-file-info",
            params={"appId": app_id},
            json=payload,
        )

    async def submit_app(
        self,
        app_id: str,
        release_type: int = RELEASE_TYPE_FULL_ROLLOUT,
        phased_release: Optional[Dict[str, str]] = None,
        release_time: Optional[datetime] = None,
        check_ret: bool = True,
    ) -> Dict[str, Any]:
        """
        Submit the application for release. `release_type` is RELEASE_TYPE_FULL_ROLLOUT (1) for a
        full release and RELEASE_TYPE_PHASED_ROLLOUT (3) for a phased release.

        A full release takes no request body. A phased release requires `phased_release`,
        the body built by `build_phased_release`.

        `release_time` is an aware `datetime` to release at once the app passes review. It is
        sent in UTC as the `releaseTime` query parameter; without it the app is released as
        soon as it passes review.

        Pass `check_ret=False` to get the raw body back instead of raising on a non-zero
        `ret.code`, so the caller can tell a retryable failure from a terminal one.

        https://developer.huawei.com/consumer/en/doc/appgallery-connect-references/agcapi-app-submit-0000001158245061
        """
        kwargs = {}
        if phased_release is not None:
            kwargs["json"] = phased_release

        params = {"appId": app_id, "releaseType": release_type}
        if release_time is not None:
            params["releaseTime"] = release_time.astimezone(timezone.utc).strftime(PHASED_ROLLOUT_TIME_FORMAT)

        return await self._request(
            "POST",
            "/api/publish/v2/app-submit",
            params=params,
            check_ret=check_ret,
            **kwargs,
        )

    async def get_app_info(self, app_id: str) -> AppContentInfo:
        """
        Get the app info for the given app ID.

        https://developer.huawei.com/consumer/en/doc/AppGallery-connect-References/agcapi-app-info-query-0000001158365045
        """
        result = await self._request("GET", "/api/publish/v2/app-info", params={"appId": app_id})

        return AppContentInfo(result.get("appInfo") or {})

    async def app_id_list(self, package_name: str) -> Dict[str, Any]:
        """
        Return the appId list for a given package name.

        https://developer.huawei.com/consumer/en/doc/AppGallery-connect-References/agcapi-appid-list-0000001111845086
        """
        return await self._request(
            "GET",
            "/api/publish/v2/appid-list",
            params={"packageName": package_name},
        )
