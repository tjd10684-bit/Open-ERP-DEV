"""Tk prompts for measurement-module updates: ask, download, install and report."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from concurrent.futures import Future
from pathlib import Path
import tkinter as tk
from tkinter import messagebox

from qms_common.measurement_modules import current_manager

from . import update_dialogs
from .diagnostics import logger
from .module_updates import ModuleUpdate, ModuleUpdates, download_package


class TkModuleUpdates(ModuleUpdates):
    """The shared module scan and verified install, with Tk prompts."""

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
            update_dialogs._DownloadDialog(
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
