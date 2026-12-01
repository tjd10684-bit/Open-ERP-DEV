"""Updates for installed measurement modules whose module.toml names a GitHub repository.

A module opts in with ``update_repository = "owner/name"``. Open ERP looks at that repository's latest
stable release for ``<module id>-<version>.zip`` plus ``SHA256SUMS.txt``, asks before doing anything,
verifies the download, and installs it exactly as Settings > Measurement Devices > Add Module does,
so the module's settings and device links are kept.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from concurrent.futures import Future
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from threading import Event
import tkinter as tk
from tkinter import messagebox
from urllib.error import URLError

from qms_common.measurement_modules import ModuleError, ModuleStatus, current_manager, inspect_package

from . import updates
from .diagnostics import logger
from .updates import CHECKSUMS_NAME, version_key

MAX_PACKAGE_BYTES = 512 * 1024 * 1024
_NETWORK_ERRORS = (OSError, URLError, HTTPException, ValueError)


@dataclass(frozen=True)
class ModuleUpdate:
    module_id: str
    name: str
    publisher: str
    repository: str
    installed_version: str
    version: str
    url: str
    package_url: str
    package_size: int
    checksums_url: str

    @property
    def package_name(self) -> str:
        return f"{self.module_id}-{self.version}.zip"


@dataclass(frozen=True)
class ModuleScan:
    updates: tuple[ModuleUpdate, ...] = ()
    problems: tuple[str, ...] = ()
    checked: int = 0

    @property
    def note(self) -> str:
        """Text appended to a manual Check for Updates message so a failed module check is never hidden."""
        if not self.checked:
            return ""
        if self.problems:
            return "\n\nCould not check measurement modules:\n" + "\n".join(self.problems)
        return "\n\nMeasurement modules are up to date."


def _matches(actual: object, expected: str) -> bool:
    # GitHub owner and repository names are not case sensitive.
    return isinstance(actual, str) and actual.lower() == expected.lower()


def _asset(payload: dict, name: str, base_url: str) -> dict | None:
    assets = payload.get("assets")
    if not isinstance(assets, list):
        return None
    return next((
        asset for asset in assets
        if isinstance(asset, dict) and asset.get("name") == name and asset.get("state") == "uploaded"
        and isinstance(asset.get("size"), int) and asset["size"] > 0
        and _matches(asset.get("browser_download_url"), base_url + name)
    ), None)


def fetch_module_update(status: ModuleStatus) -> ModuleUpdate | None:
    """The newer stable release of an installed module, or None when it is current or has no release."""
    repository = status.update_repository
    installed = version_key(status.version)
    payload = updates.fetch_release_payload(f"https://api.github.com/repos/{repository}/releases/latest")
    if payload is None:
        return None
    if payload.get("draft") is not False or payload.get("prerelease") is not False:
        raise ValueError("The latest release is not a published stable release.")
    tag = payload.get("tag_name")
    if not isinstance(tag, str):
        raise ValueError("GitHub's release is missing its version tag.")
    latest = version_key(tag)
    url = f"https://github.com/{repository}/releases/tag/{tag}"
    if not _matches(payload.get("html_url"), url):
        raise ValueError("The release page is not in the module's repository.")
    if latest <= installed:
        return None
    version = tag.removeprefix("v")
    package_name = f"{status.module_id}-{version}.zip"
    base_url = f"https://github.com/{repository}/releases/download/{tag}/"
    package = _asset(payload, package_name, base_url)
    checksums = _asset(payload, CHECKSUMS_NAME, base_url)
    if package is None or checksums is None or package["size"] > MAX_PACKAGE_BYTES:
        raise ValueError(f"Release {tag} does not contain {package_name} with its {CHECKSUMS_NAME}.")
    return ModuleUpdate(
        status.module_id, status.name, status.publisher, repository, status.version, version, url,
        package["browser_download_url"], package["size"], checksums["browser_download_url"],
    )


def verify_package(update: ModuleUpdate, package: Path) -> None:
    """Refuse a package that is not the same module, publisher and repository at the released version."""
    try:
        manifest = inspect_package(package)
    except ModuleError as error:
        raise ValueError(f"The downloaded package is not a valid module: {error}") from error
    problems = [
        label for label, matches in (
            ("module id", manifest.module_id == update.module_id),
            ("publisher", manifest.publisher == update.publisher),
            ("update repository", manifest.update_repository.lower() == update.repository.lower()),
            ("version", manifest.version == update.version),
        ) if not matches
    ]
    if problems:
        raise ValueError(
            f"The downloaded package does not match {update.name} {update.version} "
            f"({', '.join(problems)} differ) and was deleted."
        )


def download_package(
    update: ModuleUpdate, progress: Callable[[int, int], None], cancel: Event, folder: Path | None = None,
) -> Path:
    """Download and verify the update's package; return the verified zip."""
    expected = updates.fetch_expected_sha256(update.checksums_url, update.package_name)
    folder = folder or updates.update_folder() / "modules"
    updates.clear_old_downloads(folder, "*.zip", "*.part")
    target = updates.download_verified(
        update.package_url, update.package_size, expected, folder / update.package_name,
        progress, cancel, "module package",
    )
    try:
        verify_package(update, target)
    except ValueError:
        target.unlink(missing_ok=True)
        raise
    return target


class ModuleUpdates:
    """Checks installed modules and walks the operator through updating them."""

    def __init__(self) -> None:
        self._active: set[str] = set()

    def scan(self) -> ModuleScan:
        """Look for newer releases of every installed module that names a repository (worker thread)."""
        manager = current_manager(create=False)
        candidates = [status for status in manager.statuses() if status.update_repository] if manager else []
        found: list[ModuleUpdate] = []
        problems: list[str] = []
        for status in candidates:
            try:
                update = fetch_module_update(status)
            except _NETWORK_ERRORS as error:
                logger.warning("Update check for module %s failed: %s", status.module_id, error)
                problems.append(f"{status.name}: {error}")
                continue
            if update is not None:
                found.append(update)
        return ModuleScan(tuple(found), tuple(problems), len(candidates))

    def offer(self, parent: tk.Misc, available: Iterable[ModuleUpdate]) -> None:
        """Ask about each update in turn; nothing is downloaded or installed without a yes."""
        queue = [update for update in available if update.module_id not in self._active]

        def next_update() -> None:
            if not queue:
                return
            update = queue.pop(0)
            if not messagebox.askyesno(
                "Measurement Module Update",
                f"{update.name} {update.version} is available.\nYou have {update.installed_version}.\n"
                f"Publisher: {update.publisher}\n\nUpdate now?\n\n"
                "Open ERP will download and verify the package, then replace the module. Its settings and "
                "device links are kept. Capture from its devices pauses for a few seconds.",
                parent=parent,
            ):
                next_update()
                return
            self._active.add(update.module_id)
            updates._DownloadDialog(
                parent, update,
                lambda _update, package: self._install(parent, update, package, next_update),
                lambda _update, error: self._failed(parent, update, error, next_update),
                title="Downloading Module Update", heading=f"Downloading {update.name} {update.version}...",
                total=update.package_size,
                download=lambda progress, cancel: download_package(update, progress, cancel),
            )

        next_update()

    def _failed(
        self, parent: tk.Misc, update: ModuleUpdate, error: Exception | None, proceed: Callable[[], None],
    ) -> None:
        self._active.discard(update.module_id)
        if error is not None:
            logger.warning("Update of module %s to %s failed: %s", update.module_id, update.version, error)
            messagebox.showerror(
                "Measurement Module Update",
                f"{update.name} could not be updated:\n{error}\n\nYou can also download it from:\n{update.url}",
                parent=parent,
            )
        proceed()

    def _install(
        self, parent: tk.Misc, update: ModuleUpdate, package: Path, proceed: Callable[[], None],
    ) -> None:
        manager = current_manager(create=False)
        if manager is None:
            package.unlink(missing_ok=True)
            self._failed(parent, update, ValueError("Measurement modules are not running."), proceed)
            return
        self._await(parent, update, package, manager.install_package(package), proceed)

    def _await(
        self, parent: tk.Misc, update: ModuleUpdate, package: Path, future: Future, proceed: Callable[[], None],
    ) -> None:
        if not future.done():
            parent.after(200, lambda: self._await(parent, update, package, future, proceed))
            return
        package.unlink(missing_ok=True)
        try:
            future.result()
        except Exception as error:  # noqa: BLE001 - every install failure is reported to the operator.
            self._failed(parent, update, error, proceed)
            return
        self._active.discard(update.module_id)
        logger.info("Updated measurement module %s to %s", update.module_id, update.version)
        messagebox.showinfo(
            "Measurement Module Update", f"{update.name} was updated to {update.version}.", parent=parent,
        )
        proceed()
