"""Tk's Help > Check for Updates, its daily start-up check and the download progress window.

Release checks and verified downloads come from :mod:`master_front_end.updates`.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
import os
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
import tkinter as tk
from tkinter import messagebox, ttk
from typing import TYPE_CHECKING
from urllib.error import URLError
import webbrowser

from qms_common.database import get_config_dir
from qms_common.gui_helpers import input_grabbed

from . import __version__
from .diagnostics import logger
from .updates import (
    REPOSITORY_URL, DownloadCancelled, Release, download_installer, fetch_latest_release, last_attempt,
    save_attempt, version_key,
)

if TYPE_CHECKING:
    from .module_updates import ModuleScan, ModuleUpdates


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
