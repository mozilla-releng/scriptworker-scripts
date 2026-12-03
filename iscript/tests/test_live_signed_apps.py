#!/usr/bin/env python
"""Check the provisioning profiles embedded in the latest shipped Firefox Nightly and Mozilla VPN builds.

These download a few hundred MB and run ``pkgutil`` and ``codesign``, so they only run on
macOS when asked for explicitly:

    uv run pytest tests/test_live_signed_apps.py --run-live
"""

import hashlib
import logging
import re
import subprocess
import sys

import pytest
import requests
from packaging.version import Version

import iscript.hardened_sign as hs
from iscript.exceptions import IScriptError

log = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS pkgutil and codesign"),
]

FIREFOX_NIGHTLY_DIR = "https://archive.mozilla.org/pub/firefox/nightly/latest-mozilla-central/"
# The update URL Mozilla VPN itself queries; see src/update/balrog.cpp in mozilla-vpn-client
VPN_BALROG_URL = "https://aus5.mozilla.org/json/2/FirefoxVPN/{version}/Darwin_x86/release/{os_version}/update.json"
VPN_OLDEST_VERSION = "2.0.0"
VPN_OS_VERSION = "27.0"
MAX_BALROG_HOPS = 20
TIMEOUT = 60


def latest_firefox_nightly():
    """Return the newest en-US mac pkg in latest-mozilla-central.

    Around merge day the directory holds builds for two versions, so pick the highest.
    """
    response = requests.get(FIREFOX_NIGHTLY_DIR, timeout=TIMEOUT)
    response.raise_for_status()
    versions = set(re.findall(r"firefox-([0-9][^/\"]*)\.en-US\.mac\.pkg\"", response.text))
    assert versions, f"No en-US mac pkg listed in {FIREFOX_NIGHTLY_DIR}"
    version = max(versions, key=Version)
    return {"url": f"{FIREFOX_NIGHTLY_DIR}firefox-{version}.en-US.mac.pkg"}


def latest_vpn_release():
    """Return Balrog's update entry for the newest Mozilla VPN mac release.

    Balrog sends old clients through required intermediate releases first, so follow the
    chain from an old version until it stops offering updates.
    """
    version, update = VPN_OLDEST_VERSION, None
    for _ in range(MAX_BALROG_HOPS):
        response = requests.get(VPN_BALROG_URL.format(version=version, os_version=VPN_OS_VERSION), timeout=TIMEOUT)
        if response.status_code == 404:
            break
        response.raise_for_status()
        update = response.json()
        version = update["version"]
    else:
        pytest.fail(f"Balrog still offered updates after {MAX_BALROG_HOPS} hops (last version {version})")
    assert update, f"Balrog offered no Mozilla VPN release to version {VPN_OLDEST_VERSION}"
    assert update["hashFunction"] == "sha512", f"Unexpected Balrog hashFunction: {update['hashFunction']}"
    return {"url": update["url"], "sha512": update["hashValue"]}


def download(url, dest, sha512=None):
    hasher = hashlib.sha512()
    with requests.get(url, stream=True, timeout=TIMEOUT) as response:
        response.raise_for_status()
        with open(dest, "wb") as fh:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                fh.write(chunk)
                hasher.update(chunk)
    if sha512 is not None:
        assert hasher.hexdigest() == sha512, f"sha512 mismatch for {url}"


def describe_error(exc):
    """Return a readable message for an IScriptError.

    ``run_command`` raises it with a printf-style format string and its arguments,
    which ``str()`` would show as a raw tuple.
    """
    if len(exc.args) > 1:
        return exc.args[0] % exc.args[1:]
    return str(exc)


@pytest.mark.asyncio
@pytest.mark.parametrize("find_latest", (latest_firefox_nightly, latest_vpn_release), ids=("firefox-nightly", "mozilla-vpn"))
async def test_embedded_provisioning_profiles(tmp_path, caplog, find_latest):
    """Every profile embedded in the shipped build passes the same check iscript runs after signing."""
    # Capture INFO logs so a failure shows which build was checked and what codesign printed
    caplog.set_level(logging.INFO)
    build = find_latest()
    log.info(f"Checking {build['url']}")
    pkg = tmp_path / "signed.pkg"
    download(build["url"], pkg, build.get("sha512"))
    expanded = tmp_path / "expanded"
    subprocess.run(["pkgutil", "--expand-full", str(pkg), str(expanded)], check=True)
    # The pkg isn't needed once expanded, and pytest keeps the tmp dirs of recent runs, so free the space now
    pkg.unlink()

    apps = sorted([*expanded.glob("Payload/*.app"), *expanded.glob("*/Payload/*.app")])
    assert apps, f"No .app found in {build['url']}"

    checked, problems = [], []
    for app in apps:
        for profile in sorted(app.rglob("embedded.provisionprofile")):
            checked.append(profile.relative_to(app.parent))
            try:
                await hs.verify_provisioning_profile(profile, hs.get_profile_bundle(profile))
            except IScriptError as e:
                problems.append(describe_error(e))
    log.info(f"Checked provisioning profiles: {[str(p) for p in checked]}")
    assert checked, f"No embedded.provisionprofile found in {build['url']}"
    assert not problems, f"{build['url']}:\n" + "\n".join(problems)
