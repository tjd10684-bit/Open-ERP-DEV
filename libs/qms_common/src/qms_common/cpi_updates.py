"""Shared quarterly/manual CPI checks, with network work off the Tk thread.

Only an administrator may refresh the shared CPI table: ``CPIUpdater.allowed`` is set by the
host (the master shell uses the signed-in user's administrator permission) and defaults to
True for a module running on its own, where no sign-in exists.
"""

from collections.abc import Callable
from datetime import datetime, timezone
from http.client import HTTPException
import logging
from queue import Empty, Queue
from threading import Thread
import tkinter as tk
from tkinter import messagebox
from urllib.error import URLError

from .database import DatabaseError
from .gui_helpers import input_grabbed
from .inflation import CPI_ANNUAL, claim_cpi_check, fetch_annual_cpi, save_cpi_update

_logger = logging.getLogger(__name__)
UPDATE_TITLE = "Update CPI Data"
UPDATE_LABEL = "Update CPI Data..."


class CPIUpdater:
    def __init__(self, root: tk.Misc) -> None:
        self.root = root
        self.allowed = True
        self.updated_by = ""
        self._after_id = None
        self._running = False
        self._manual = False
        self._stopped = False
        self._results: Queue[dict[int, float] | Exception] = Queue()

    def schedule_startup(self) -> None:
        self._after_id = self.root.after(4000, self.check)

    def check(self, *, manual: bool = False) -> None:
        if self._stopped:
            return
        if not self.allowed:
            if manual:
                messagebox.showinfo(
                    UPDATE_TITLE, "Only an administrator can update CPI data.\n\n"
                    "The CPI values come from the shared database, so a change made by an "
                    "administrator applies to everyone.", parent=self.root,
                )
            return
        if self._running:
            self._manual = self._manual or manual
            return
        now = datetime.now(timezone.utc)
        try:
            if not claim_cpi_check(now, manual=manual, updated_by=self.updated_by):
                return
        except (OSError, DatabaseError) as error:
            _logger.warning("Could not save CPI check state: %s", error)
            if manual:
                messagebox.showwarning(UPDATE_TITLE, f"Could not access the shared CPI data:\n{error}",
                                       parent=self.root)
            return
        if self._after_id is not None:
            self.root.after_cancel(self._after_id)
        self._manual = manual
        self._running = True
        Thread(target=self._fetch, name="OpenERP-CPI-update", daemon=True).start()
        self._after_id = self.root.after(150, self._poll)

    def _fetch(self) -> None:
        try:
            self._results.put(fetch_annual_cpi())
        except (OSError, URLError, HTTPException, ValueError) as error:
            self._results.put(error)

    def _poll(self) -> None:
        self._after_id = None
        if self._stopped:
            return
        if input_grabbed(self.root):
            self._after_id = self.root.after(150, self._poll)
            return
        try:
            result = self._results.get_nowait()
        except Empty:
            self._after_id = self.root.after(150, self._poll)
            return
        self._running = False
        if not isinstance(result, Exception):
            try:
                save_cpi_update(result, updated_by=self.updated_by)
            except (OSError, ValueError, DatabaseError) as error:
                result = error
        if isinstance(result, Exception):
            _logger.warning("CPI update failed; existing values retained: %s", result)
            if self._manual:
                messagebox.showwarning(UPDATE_TITLE, f"Could not update CPI:\n{result}\n\n"
                                       "Existing CPI data is unchanged.", parent=self.root)
        else:
            latest = max(CPI_ANNUAL)
            _logger.info("CPI data updated; available annual coverage %s-%s", min(CPI_ANNUAL), latest)
            self.root.event_generate("<<CPIDataUpdated>>", when="tail")
            if self._manual:
                messagebox.showinfo(
                    UPDATE_TITLE, f"BLS annual CPI-U data checked and saved to the shared database.\n"
                    f"Available years: {min(CPI_ANNUAL)}-{latest}.\n\n"
                    "Only published annual averages are used; missing years are never estimated.\n"
                    "Quote History and Crystal Ball now use the same updated values on every PC.",
                    parent=self.root,
                )

    def stop(self) -> None:
        self._stopped = True
        if self._after_id is not None:
            self.root.after_cancel(self._after_id)
            self._after_id = None


def get_cpi_updater(parent: tk.Misc) -> CPIUpdater:
    root = parent._root()
    updater = getattr(root, "_open_erp_cpi_updater", None)
    if updater is None:
        updater = CPIUpdater(root)
        root._open_erp_cpi_updater = updater
    return updater


def add_update_command(menu: tk.Menu, parent: tk.Misc) -> None:
    """Add the shared Update CPI Data command; it is disabled unless this user may update."""
    updater = get_cpi_updater(parent)
    menu.add_command(
        label=UPDATE_LABEL, command=lambda: updater.check(manual=True),
        state=tk.NORMAL if updater.allowed else tk.DISABLED,
    )


def on_cpi_updated(widget: tk.Misc, refresh: Callable[[], None]) -> None:
    root = widget._root()
    binding = root.bind("<<CPIDataUpdated>>", lambda _event: refresh(), add="+")

    def cleanup(event):
        if event.widget is widget:
            root.unbind("<<CPIDataUpdated>>", binding)

    widget.bind("<Destroy>", cleanup, add="+")
