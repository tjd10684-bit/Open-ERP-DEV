"""Anonymous GitHub Release checks and verified downloads of the published Setup.

Nothing here draws a window: each client asks and shows progress its own way (Tk:
``update_dialogs``; Qt: ``master_qt.updates``).

Each release also carries an ``OpenERP-contract-<n>.txt`` asset (written by ``packaging\\build.ps1``)
naming the server contract (``erp_api.compatibility.CONTRACT``) that build was made for, so a desktop
signed in to a server can pick the releases that server accepts from the release list alone. Releases
published without it (0.4.8 and earlier) use contract 1.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from threading import Event
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from erp_api.compatibility import SERVER_TOO_OLD, ServerContract, mismatch

from . import __version__
from .diagnostics import logger


REPOSITORY_URL = "https://github.com/tjd10684-bit/Open-ERP-Downloads"
LATEST_API_URL = "https://api.github.com/repos/tjd10684-bit/Open-ERP-Downloads/releases/latest"
RELEASES_API_URL = "https://api.github.com/repos/tjd10684-bit/Open-ERP-Downloads/releases?per_page=100"
MAX_RESPONSE_BYTES = 256 * 1024
MAX_RELEASE_LIST_BYTES = 4 * 1024 * 1024
MAX_CHECKSUM_BYTES = 64 * 1024
MAX_INSTALLER_BYTES = 1024 * 1024 * 1024
CHECKSUMS_NAME = "SHA256SUMS.txt"
CONTRACT_LABEL = re.compile(r"OpenERP-contract-([1-9][0-9]{0,8})\.txt")
_CHUNK_BYTES = 256 * 1024


@dataclass(frozen=True)
class Release:
    version: str
    url: str
    installer_url: str = ""
    installer_size: int = 0
    checksums_url: str = ""
    contract: int = 1

    @property
    def installer_name(self) -> str:
        return f"OpenERP-Setup-{self.version}.exe"

    @property
    def can_install(self) -> bool:
        return bool(self.installer_url and self.installer_size > 0 and self.checksums_url)


class DownloadCancelled(Exception):
    """The user canceled an update download."""


class IncompleteDownload(ValueError):
    """The connection ended before the advertised number of bytes arrived."""


def _user_agent() -> dict[str, str]:
    return {"User-Agent": f"Open-ERP/{__version__}"}


def version_key(value: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"v?([0-9]+)\.([0-9]+)\.([0-9]+)", value)
    if match is None:
        raise ValueError(f"Unsupported release version: {value!r}. Expected major.minor.patch.")
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def _github_get(api_url: str, limit: int) -> bytes | None:
    """GET a GitHub API document of at most `limit` bytes; None for 404."""
    request = Request(api_url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": f"Open-ERP/{__version__}",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    try:
        with urlopen(request, timeout=10) as response:
            content = response.read(limit + 1)
    except HTTPError as error:
        if error.code == 404:
            error.close()
            return None
        raise
    if len(content) > limit:
        raise ValueError("GitHub's release response exceeded the size limit.")
    return content


def fetch_release_payload(api_url: str) -> dict | None:
    """GET a GitHub "latest release" document; None when the repository has no stable release."""
    content = _github_get(api_url, MAX_RESPONSE_BYTES)
    if content is None:
        return None
    payload = json.loads(content)
    if not isinstance(payload, dict):
        raise ValueError("GitHub returned an invalid release response.")
    return payload


def fetch_latest_release() -> Release | None:
    payload = fetch_release_payload(LATEST_API_URL)
    if payload is None:
        return None
    if payload.get("draft") is not False or payload.get("prerelease") is not False:
        raise ValueError("The latest release is not a published stable release.")
    return _release(payload)


def fetch_releases() -> list[Release]:
    """The published stable releases (GitHub lists the newest 100); drafts, prereleases and invalid ones are skipped."""
    content = _github_get(RELEASES_API_URL, MAX_RELEASE_LIST_BYTES)
    if content is None:
        return []
    payload = json.loads(content)
    if not isinstance(payload, list):
        raise ValueError("GitHub returned an invalid release list.")
    found = []
    for item in payload:
        if not isinstance(item, dict) or item.get("draft") is not False or item.get("prerelease") is not False:
            continue
        try:
            found.append(_release(item))
        except ValueError as error:
            logger.info("Skipping release %r: %s", item.get("tag_name"), error)
    return found


def newest_for_server(releases: Iterable[Release], server: ServerContract) -> Release | None:
    """The newest release whose contract the server accepts."""
    accepted = [release for release in releases if mismatch(release.contract, server) is None]
    return max(accepted, key=lambda release: version_key(release.version), default=None)


def release_for_server(
    releases: Iterable[Release], server: ServerContract, installed: str, problem: str,
) -> Release | None:
    """The release to install so this desktop works with `server`, after the server refused it for `problem`.

    Only releases on the server's side of `installed` count (older ones when this desktop is too new,
    newer ones when it is too old), so a mislabeled release can never be offered again and again."""
    current = version_key(installed)
    if problem == SERVER_TOO_OLD:
        candidates = [release for release in releases if version_key(release.version) < current]
    else:
        candidates = [release for release in releases if version_key(release.version) > current]
    return newest_for_server(candidates, server)


def _release(payload: dict) -> Release:
    tag = payload.get("tag_name")
    if not isinstance(tag, str):
        raise ValueError("GitHub's release is missing its version tag.")
    version_key(tag)
    url = payload.get("html_url")
    if url != f"{REPOSITORY_URL}/releases/tag/{tag}":
        raise ValueError("The release page is not in the approved downloads repository.")
    version = tag.removeprefix("v")
    assets = payload.get("assets")
    if not isinstance(assets, list):
        raise ValueError("The published release does not contain its completed Open ERP Setup installer.")
    download_base = f"{REPOSITORY_URL}/releases/download/{tag}/"
    installer = next((
        asset for asset in assets
        if isinstance(asset, dict) and asset.get("name") == f"OpenERP-Setup-{version}.exe"
        and asset.get("state") == "uploaded"
        and isinstance(asset.get("size"), int) and asset["size"] > 0
    ), None)
    if installer is None:
        raise ValueError("The published release does not contain its completed Open ERP Setup installer.")
    installer_url = installer.get("browser_download_url")
    if installer_url != download_base + installer["name"] or installer["size"] > MAX_INSTALLER_BYTES:
        installer_url = ""
    checksums = next((
        asset for asset in assets
        if isinstance(asset, dict) and asset.get("name") == CHECKSUMS_NAME and asset.get("state") == "uploaded"
        and asset.get("browser_download_url") == download_base + CHECKSUMS_NAME
    ), None)
    contracts = {
        int(label.group(1)) for asset in assets
        if isinstance(asset, dict) and asset.get("state") == "uploaded" and isinstance(asset.get("name"), str)
        and (label := CONTRACT_LABEL.fullmatch(asset["name"])) is not None
    }
    if len(contracts) > 1:
        raise ValueError("The published release names more than one server contract.")
    return Release(
        version, url, installer_url=installer_url or "",
        installer_size=installer["size"] if installer_url else 0,
        checksums_url=checksums["browser_download_url"] if checksums else "",
        contract=contracts.pop() if contracts else 1,
    )


def expected_sha256(checksums: str, file_name: str) -> str:
    for line in checksums.splitlines():
        match = re.fullmatch(r"\s*([0-9A-Fa-f]{64})\s+\*?(.+?)\s*", line)
        if match and match.group(2) == file_name:
            return match.group(1).lower()
    raise ValueError(f"{CHECKSUMS_NAME} does not list {file_name}.")


def update_folder() -> Path:
    return Path(tempfile.gettempdir()) / "Open ERP Updates"


def fetch_expected_sha256(checksums_url: str, file_name: str) -> str:
    with urlopen(Request(checksums_url, headers=_user_agent()), timeout=30) as response:
        content = response.read(MAX_CHECKSUM_BYTES + 1)
    if len(content) > MAX_CHECKSUM_BYTES:
        raise ValueError(f"{CHECKSUMS_NAME} exceeded the size limit.")
    return expected_sha256(content.decode("utf-8", errors="replace"), file_name)


def clear_old_downloads(folder: Path, *patterns: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for pattern in patterns:
        for old in folder.glob(pattern):
            try:
                old.unlink()
            except OSError as error:
                logger.warning("Could not remove old update file %s: %s", old, error)


def download_verified(
    url: str, size: int, expected: str, target: Path, progress: Callable[[int, int], None], cancel: Event,
    what: str,
) -> Path:
    """Stream url to target, rejecting any size or SHA-256 mismatch; the file only appears once verified."""
    partial = target.with_suffix(".part")
    digest = hashlib.sha256()
    received = 0
    try:
        with urlopen(Request(url, headers=_user_agent()), timeout=30) as response, partial.open("wb") as stream:
            while True:
                if cancel.is_set():
                    raise DownloadCancelled()
                chunk = response.read(_CHUNK_BYTES)
                if not chunk:
                    break
                received += len(chunk)
                if received > size:
                    raise ValueError(f"The downloaded {what} is larger than the published release.")
                digest.update(chunk)
                stream.write(chunk)
                progress(received, size)
        if received != size:
            raise IncompleteDownload(f"The {what} download was incomplete. Try again.")
        if digest.hexdigest() != expected:
            raise ValueError(f"The downloaded {what} failed its SHA-256 check and was deleted.")
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)
    return target


def download_installer(
    release: Release, progress: Callable[[int, int], None], cancel: Event, folder: Path | None = None,
) -> Path:
    """Download the release's Setup, rejecting any size or SHA-256 mismatch; return the verified file."""
    if not release.can_install:
        raise ValueError("This release cannot be installed automatically. Use the download page.")
    logger.info("Fetching installer checksum for %s", release.version)
    expected = fetch_expected_sha256(release.checksums_url, release.installer_name)
    folder = folder or update_folder()
    clear_old_downloads(folder, "OpenERP-Setup-*.exe", "OpenERP-Setup-*.part")
    logger.info("Downloading %s (%d bytes)", release.installer_name, release.installer_size)
    installer = download_verified(
        release.installer_url, release.installer_size, expected, folder / release.installer_name,
        progress, cancel, "installer",
    )
    logger.info("Verified installer size and SHA-256 for %s", release.version)
    return installer


def last_attempt(path: Path) -> datetime | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("last_attempt"), str):
            raise ValueError("Expected a last_attempt timestamp.")
        timestamp = datetime.fromisoformat(payload["last_attempt"])
        if timestamp.tzinfo is None:
            raise ValueError("The update-check timestamp has no time zone.")
        return timestamp
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        logger.warning("Could not read update-check state %s: %s", path, error)
        return None


def save_attempt(path: Path, now: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix="update-check-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({"last_attempt": now.isoformat()}, stream)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
