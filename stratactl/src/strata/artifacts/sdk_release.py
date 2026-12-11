"""Where the StrataBI SDK's data-plane bundle comes from: the GitHub releases of shaleio/stratabi-dev.

Every release carries `stratabi_dev-release.json` (which version, which zip, its SHA-256) beside the zip itself. The
manifest is read here, over https, and names what the runner then downloads and checks. StrataHQ is never asked, and no
GitHub account or API is needed.
"""

from __future__ import annotations

import http.client
import json
import re
import urllib.error
from dataclasses import dataclass

from strata.artifacts.bundle import open_https
from strata.errors import StrataError

RELEASES = "https://github.com/shaleio/stratabi-dev/releases"
MODULE_ID = "stratabi_dev"
MANIFEST = f"{MODULE_ID}-release.json"
_VERSION = re.compile(r"\d+\.\d+\.\d+[A-Za-z0-9.-]{0,20}")
_MAX_MANIFEST = 1024 * 1024
_OWN_COPY = ("Or put a bundle in your StrataCI bucket (the only one the runner can read) and name it: "
             "stratactl dev install --source s3://<StrataCI bucket>/<key>.zip --to <version>")


@dataclass(frozen=True)
class SdkRelease:
    version: str
    url: str
    sha256: str


def find(version: str = "latest") -> SdkRelease:
    """The release `version` ("latest", or one by number) describes, checked field by field."""
    wanted = version.removeprefix("v")
    if wanted != "latest" and not _VERSION.fullmatch(wanted):
        raise StrataError(f"'{version}' is not a version of the StrataBI SDK (for example 1.9.10).")
    url = f"{RELEASES}/latest/download/{MANIFEST}" if wanted == "latest" else f"{RELEASES}/download/v{wanted}/{MANIFEST}"
    try:
        with open_https(url, timeout=30) as resp:
            raw = resp.read(_MAX_MANIFEST + 1)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise StrataError(f"{url} answered {exc.code}: GitHub, or a proxy between it and this machine.\n{_OWN_COPY}") from exc
        what = ("No StrataBI SDK release with a data-plane bundle was found." if wanted == "latest"
                else f"StrataBI SDK {wanted} is not a release that has a data-plane bundle.")
        raise StrataError(f"{what} Releases: {RELEASES}\n{_OWN_COPY}") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise StrataError(f"could not reach {RELEASES}: {exc}\nCheck this machine's connection or proxy.\n{_OWN_COPY}") from exc
    return _parse(raw, wanted, url)


def _parse(raw: bytes, wanted: str, url: str) -> SdkRelease:
    try:
        if len(raw) > _MAX_MANIFEST:
            raise ValueError("too large")
        try:
            doc = json.loads(raw)
        except ValueError:
            raise StrataError(f"{url} did not answer with a release manifest but with something else: usually the page of a "
                              f"proxy between this machine and GitHub. Nothing was started.\n{_OWN_COPY}") from None
        version, sha256 = doc["version"], doc["sha256"]
        ok = (doc["module_id"] == MODULE_ID and _VERSION.fullmatch(version) and wanted in ("latest", version)
              and doc["artifact"] == f"{MODULE_ID}-{version}-module.zip" and re.fullmatch(r"[0-9a-f]{64}", sha256))
        if not ok:
            raise ValueError("unexpected content")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise StrataError(f"the release manifest at {url} is not one this StrataCTL understands ({exc}). Nothing was "
                          "started. Update StrataCTL (`pipx upgrade stratactl`) and try again.") from exc
    # The zip of exactly that version, also when "latest" moves on between the two downloads.
    return SdkRelease(version, f"{RELEASES}/download/v{version}/{doc['artifact']}", sha256)
