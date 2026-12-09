from typing import Any, Dict, List

from .error import HuaweiContentInfoException

# This is a list of keys we expect the GET app-info response to surface.
MANDATORY_CONTENT_INFO_KEYS = [
    "appId",
]

# `fileType` value for an Android RPK/APK/AAB binary in the app-file-info payload.
FILE_TYPE_ANDROID_BINARY = 5

# `releaseState` values, as documented for `releaseType=1`. That is the API's default, and
# `get_app_info` does not pass a `releaseType`. No values are documented for any other
# `releaseType`.
# https://developer.huawei.com/consumer/en/doc/AppGallery-connect-References/agcapi-app-info-query-0000001158365045
RELEASE_STATES = {
    0: "released",
    1: "release rejected",
    2: "removed (including forcible removal)",
    3: "releasing",
    4: "reviewing",
    5: "pending update review",
    6: "removal requested",
    7: "draft",
    8: "update rejected",
    9: "removal rejected",
    10: "removed by developer",
    11: "release canceled",
    12: "under pre-review",
    13: "pre-review failed",
}

# In this state the released version is in `onShelfVersionCode`, which the docs describe as
# the code of the released version.
RELEASE_STATE_RELEASED = 0

# States a version only reaches after AppGallery has accepted its `app-submit`, and before
# it is released. In these states the submitted version is in `versionCode`. The docs do
# not say this directly. It is inferred from `onShelfVersionCode` being documented as the
# released version.
SUBMITTED_RELEASE_STATES = (3, 4, 5, 12)


class AppContentInfo:
    def __init__(self, content: Dict[str, Any]):
        self._inner = content
        self.validate()

    def validate(self) -> None:
        """
        Validate that the content info looks correct.
        """
        for key in MANDATORY_CONTENT_INFO_KEYS:
            if key not in self._inner:
                raise HuaweiContentInfoException("The app content info is missing a mandatory key: {}".format(key))

    @property
    def app_id(self):
        """
        Return the app ID for this content info
        """
        return self._inner["appId"]

    @property
    def status(self):
        """
        Return the release status for this content info
        """
        return self._inner.get("releaseState")

    @property
    def version_code(self):
        """
        Return `versionCode`. While a version is under review or waiting to be released,
        this is taken to be that version (see `SUBMITTED_RELEASE_STATES`)
        """
        return self._inner.get("versionCode")

    @property
    def on_shelf_version_code(self):
        """
        Return `onShelfVersionCode`, the version currently released
        """
        return self._inner.get("onShelfVersionCode")

    @property
    def submitted_version_code(self):
        """
        Return the version code that AppGallery has accepted a submission for, according
        to `releaseState`, or None if the state does not show one.

        Only a released, releasing or under-review state shows one. Any other state, such
        as a draft, a rejection or a removal, returns None, since it may be left over from
        before the submission being checked.
        """
        if self.status == RELEASE_STATE_RELEASED:
            return self.on_shelf_version_code
        if self.status in SUBMITTED_RELEASE_STATES:
            return self.version_code
        return None

    def describe_release(self) -> str:
        """
        Summarise the release state and both version codes, for logs and error messages.
        """
        return "releaseState={} ({}), versionCode={}, onShelfVersionCode={}".format(
            self.status,
            RELEASE_STATES.get(self.status, "undocumented state"),
            self.version_code,
            self.on_shelf_version_code,
        )

    def as_file_info_payload(self, files: List[Dict[str, str]]) -> Dict[str, Any]:
        """
        Build the body for `PUT /api/publish/v2/app-file-info`. `files` is a list of
        `{"fileName": ..., "fileDestUrl": ...}` entries (`fileDestUrl` is returned by
        the upload step).
        """
        return {
            "fileType": FILE_TYPE_ANDROID_BINARY,
            "files": files,
        }
