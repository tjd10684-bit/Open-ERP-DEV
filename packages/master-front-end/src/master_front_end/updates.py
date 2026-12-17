"""Anonymous GitHub Release checks; on request, download, verify and launch the published Setup."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import tempfile
from threading import Event, Thread
import tkinter as tk
from tkinter import messagebox, ttk
from typing import TYPE_CHECKING
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import webbrowser

from qms_common.database import get_config_dir
from qms_common.gui_helpers import input_grabbed

from . import __version__
from .diagnostics import logger

if TYPE_CHECKING:
    from .module_updates import ModuleScan, ModuleUpdates


REPOSITORY_URL = "https://github.com/tjd10684-bit/Open-ERP-Downloads"
LATEST_API_URL = "https://api.github.com/repos/tjd10684-bit/Open-ERP-Downloads/releases/latest"
MAX_RESPONSE_BYTES = 256 * 1024
MAX_CHECKSUM_BYTES = 64 * 1024
MAX_INSTALLER_BYTES = 1024 * 1024 * 1024
CHECKSUMS_NAME = "SHA256SUMS.txt"
_CHUNK_BYTES = 256 * 1024


@dataclass(frozen=True)
class Release:
    version: str
    url: str
    installer_url: str = ""
    installer_size: int = 0
    checksums_url: str = ""

    @property
    def installer_name(self) -> str:
        return f"OpenERP-Setup-{self.version}.exe"

    @property
    def can_install(self) -> bool:
        return bool(self.installer_url and self.installer_size > 0 and self.checksums_url)


class DownloadCancelled(Exception):
    """The user canceled an update download."""


def _user_agent() -> dict[str, str]:
    return {"User-Agent": f"Open-ERP/{__version__}"}


def version_key(value: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"v?([0-9]+)\.([0-9]+)\.([0-9]+)", value)
    if match is None:
        raise ValueError(f"Unsupported release version: {value!r}. Expected major.minor.patch.")
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def fetch_release_payload(api_url: str) -> dict | None:
    """GET a GitHub "latest release" document; None when the repository has no stable release."""
    request = Request(api_url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": f"Open-ERP/{__version__}",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    try:
        with urlopen(request, timeout=10) as response:
            content = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        if error.code == 404:
            error.close()
            return None
        raise
    if len(content) > MAX_RESPONSE_BYTES:
        raise ValueError("GitHub's release response exceeded the size limit.")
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
    return Release(
        version, url, installer_url=installer_url or "",
        installer_size=installer["size"] if installer_url else 0,
        checksums_url=checksums["browser_download_url"] if checksums else "",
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
            raise ValueError(f"The {what} download was incomplete. Try again.")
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
    expected = fetch_expected_sha256(release.checksums_url, release.installer_name)
    folder = folder or update_folder()
    clear_old_downloads(folder, "OpenERP-Setup-*.exe", "OpenERP-Setup-*.part")
    return download_verified(
        release.installer_url, release.installer_size, expected, folder / release.installer_name,
        progress, cancel, "installer",
    )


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


class UpdateChecker:
    def __init__(
        self, root: tk.Tk, confirm_close: Callable[[], bool] | None = None,
        finish_close: Callable[[], None] | None = None, module_updates: ModuleUpdates | None = None,
    ) -> None:
        self.root = root
        self._confirm_close = confirm_close
        self._finish_close = finish_close
        self._modules = module_updates
        self._module_scan: ModuleScan | None = None
        self._after_id: str | None = None
        self._results: Queue[Release | Exception | None] = Queue()
        self._running = False
        self._manual = False
        self._stopped = False
        self._installing = False

    def schedule_startup(self) -> None:
        self._after_id = self.root.after(2500, self.check)

    def check(self, *, manual: bool = False) -> None:
        if self._stopped:
            return
        if self._running:
            self._manual = self._manual or manual
            return
        now = datetime.now(timezone.utc)
        try:
            path = get_config_dir() / "update-check.json"
        except OSError as error:
            logger.warning("Could not access update-check settings: %s", error)
            if manual:
                messagebox.showwarning("Check for Updates", f"Could not access update-check settings:\n{error}",
                                       parent=self.root)
            return
        previous = last_attempt(path)
        if not manual and previous is not None and timedelta(0) <= now - previous < timedelta(days=1):
            return
        if self._after_id is not None:
            self.root.after_cancel(self._after_id)
            self._after_id = None
        try:
            save_attempt(path, now)
        except OSError as error:
            logger.warning("Could not save update-check state %s: %s", path, error)
        self._manual = manual
        self._running = True
        Thread(target=self._fetch, name="OpenERP-update-check", daemon=True).start()
        self._after_id = self.root.after(150, self._poll)

    def _fetch(self) -> None:
        try:
            outcome: Release | Exception | None = fetch_latest_release()
        except (OSError, URLError, HTTPException, ValueError) as error:
            outcome = error
        if self._modules is not None:
            try:
                self._module_scan = self._modules.scan()
            except Exception:  # noqa: BLE001 - a daemon thread must not die and leave checks stuck.
                logger.exception("Measurement module update check failed")
        self._results.put(outcome)

    def _poll(self) -> None:
        self._after_id = None
        if self._stopped:
            return
        # Do not interrupt a database/settings/file dialog, an unsaved-work prompt or an open list.
        if input_grabbed(self.root):
            self._after_id = self.root.after(150, self._poll)
            return
        try:
            result = self._results.get_nowait()
        except Empty:
            self._after_id = self.root.after(150, self._poll)
            return
        self._running = False
        scan, self._module_scan = self._module_scan, None
        pending = scan.updates if scan is not None else ()
        modules_note = scan.note if scan is not None else ""
        if isinstance(result, Exception):
            logger.warning("Update check failed: %s", result)
            if self._manual:
                messagebox.showwarning(
                    "Check for Updates", f"Could not check for updates:\n{result}\n\n"
                    "Check your internet connection and try again later. You can also visit:\n"
                    f"{REPOSITORY_URL}/releases", parent=self.root,
                )
        elif result is None:
            logger.info("No published Open ERP release is available in the downloads repository.")
            if self._manual and not pending:
                messagebox.showinfo("Check for Updates", "No installer release has been published yet."
                                    + modules_note, parent=self.root)
        elif version_key(result.version) > version_key(__version__):
            self._offer_update(result)
        elif self._manual and not pending:
            messagebox.showinfo(
                "Check for Updates",
                f"You are up to date.\nInstalled: {__version__}\nLatest published: {result.version}" + modules_note,
                parent=self.root,
            )
        # An Open ERP update that is installing closes the app, so module updates wait for the next check.
        if pending and self._modules is not None and not self._installing:
            self._modules.offer(self.root, pending)

    def _automatic_install_available(self, release: Release) -> bool:
        return release.can_install and self._confirm_close is not None and self._finish_close is not None

    def _offer_update(self, release: Release) -> None:
        if self._installing:
            return
        heading = f"Open ERP {release.version} has been released.\nYou are running {__version__}.\n\n"
        if not self._automatic_install_available(release):
            if messagebox.askyesno(
                "Open ERP Update Available",
                heading + "Open the download page now?\n\n"
                "Download and run the Setup installer when you are ready. "
                "Save your work before installing. Your database, documents and settings are kept.",
                parent=self.root,
            ):
                self._open_download_page(release)
            return
        if messagebox.askyesno(
            "Open ERP Update Available",
            heading + "Update now?\n\n"
            "Open ERP will download and verify the installer, close (asking about any unsaved work), "
            "then start Setup. Your database, documents and settings are kept.",
            parent=self.root,
        ):
            self._installing = True
            _DownloadDialog(self.root, release, self._downloaded, self._download_failed)

    def _downloaded(self, release: Release, installer: Path) -> None:
        if self._stopped:
            self._installing = False
            return
        if not self._confirm_close():  # type: ignore[misc]
            self._installing = False
            messagebox.showinfo(
                "Open ERP Update",
                "The update was not installed because Open ERP stayed open.\n"
                "Use Help > Check for Updates... when you are ready.",
                parent=self.root,
            )
            return
        try:
            os.startfile(str(installer))  # noqa: S606 - verified installer from the approved release.
        except OSError as error:
            self._installing = False
            logger.warning("Could not start update installer %s: %s", installer, error)
            messagebox.showerror(
                "Open ERP Update", f"Could not start the installer:\n{error}\n\nIt was saved to:\n{installer}",
                parent=self.root,
            )
            return
        logger.info("Started Open ERP %s installer %s", release.version, installer)
        self._finish_close()  # type: ignore[misc]

    def _download_failed(self, release: Release, error: Exception | None) -> None:
        self._installing = False
        if error is None:
            return
        logger.warning("Update download failed: %s", error)
        if messagebox.askyesno(
            "Open ERP Update",
            f"The update could not be downloaded:\n{error}\n\nOpen the download page instead?",
            parent=self.root,
        ):
            self._open_download_page(release)

    def _open_download_page(self, release: Release) -> None:
        try:
            opened = webbrowser.open(release.url)
        except webbrowser.Error as error:
            logger.warning("Could not open update download page: %s", error)
            opened = False
        if not opened:
            logger.warning("Browser did not open update download page %s", release.url)
            messagebox.showerror("Update Download", f"Could not open your browser.\nVisit:\n{release.url}",
                                 parent=self.root)

    def stop(self) -> None:
        self._stopped = True
        if self._after_id is not None:
            self.root.after_cancel(self._after_id)
            self._after_id = None


class _DownloadDialog:
    """Modal progress window; the network worker only touches a queue, never Tk.

    Defaults download the Open ERP installer; a caller can pass its own title, heading, total size and
    download function (progress, cancel) -> Path to reuse the window for another file.
    """

    def __init__(
        self, root: tk.Misc, release: Release,
        on_success: Callable[[Release, Path], None],
        on_failure: Callable[[Release, Exception | None], None],
        *, title: str = "Downloading Open ERP Update", heading: str | None = None, total: int | None = None,
        download: Callable[[Callable[[int, int], None], Event], Path] | None = None,
    ) -> None:
        self.root = root
        self.release = release
        self.on_success = on_success
        self.on_failure = on_failure
        self._download = download
        self.cancel = Event()
        self.events: Queue[tuple[str, object]] = Queue()
        self.window = tk.Toplevel(root)
        self.window.title(title)
        self.window.resizable(False, False)
        self.window.transient(root)
        self.window.protocol("WM_DELETE_WINDOW", self._cancel)
        frame = ttk.Frame(self.window, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text=heading or f"Downloading Open ERP {release.version}...").pack(anchor=tk.W)
        self.progress = ttk.Progressbar(
            frame, length=360, maximum=max(release.installer_size if total is None else total, 1),
        )
        self.progress.pack(fill=tk.X, pady=8)
        self.status = tk.StringVar(self.window, value="Connecting...")
        ttk.Label(frame, textvariable=self.status).pack(anchor=tk.W)
        self.cancel_button = ttk.Button(frame, text="Cancel", command=self._cancel)
        self.cancel_button.pack(anchor=tk.E, pady=(8, 0))
        try:
            self.window.grab_set()
        except tk.TclError:
            pass
        Thread(target=self._work, name="OpenERP-update-download", daemon=True).start()
        self.window.after(100, self._poll)

    def _work(self) -> None:
        def report(done: int, total: int) -> None:
            self.events.put(("progress", (done, total)))

        try:
            if self._download is not None:
                path = self._download(report, self.cancel)
            else:
                path = download_installer(self.release, report, self.cancel)
        except DownloadCancelled:
            self.events.put(("cancelled", None))
        except (OSError, URLError, HTTPException, ValueError) as error:
            self.events.put(("failed", error))
        else:
            self.events.put(("done", path))

    def _cancel(self) -> None:
        self.cancel.set()
        self.status.set("Canceling...")
        self.cancel_button.state(["disabled"])

    def _poll(self) -> None:
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == "progress":
                    done, total = value  # type: ignore[misc]
                    self.progress["value"] = done
                    self.status.set(f"{done / 1048576:.1f} of {total / 1048576:.1f} MB")
                    continue
                self._close()
                if kind == "done":
                    self.on_success(self.release, value)  # type: ignore[arg-type]
                else:
                    self.on_failure(self.release, value if kind == "failed" else None)  # type: ignore[arg-type]
                return
        except Empty:
            pass
        self.window.after(100, self._poll)

    def _close(self) -> None:
        try:
            self.window.grab_release()
            self.window.destroy()
        except tk.TclError:
            pass
