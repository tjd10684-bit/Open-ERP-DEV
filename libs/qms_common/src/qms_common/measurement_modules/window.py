"""Settings > Measurement Devices: installed modules, their status and their own setup windows."""

from __future__ import annotations

from collections.abc import Iterable
from concurrent.futures import Future
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from ..documents import open_file
from ..gui_helpers import center_window
from ..measurement_accessory import Equipment
from ..theme import current_mode, palette
from .helper import ModuleError, ModuleStatus
from .manager import ModuleManager
from .manifest import ManifestError
from .package import inspect_package

__all__ = ["ModulesWindow", "show_modules_window"]

TITLE = "Measurement Devices"
POLL_MS = 300
_EMPTY = (
    "No measurement modules are installed. Get a module package (.zip) for your devices from its "
    "publisher, then choose Add Module..."
)
_TRUST = (
    "Modules are programs. They run on this computer with your Windows permissions. "
    "Only add modules from publishers you trust."
)


class ModulesWindow:
    """Lists the installed modules; each module links its own devices to assets in its setup."""

    def __init__(self, parent: tk.Misc, manager: ModuleManager, equipment: Iterable[Equipment]) -> None:
        self.manager = manager
        self.equipment = tuple(equipment)
        self.task: tuple[Future, str] | None = None
        self.setup: tuple[Future, str] | None = None
        self.statuses: dict[str, ModuleStatus] = {}
        self._poll_id: str | None = None
        manager.discover()

        self.window = tk.Toplevel(parent)
        self.window.title(TITLE)
        self.window.transient(parent.winfo_toplevel())
        self.window.geometry("760x420")
        self.window.minsize(560, 320)
        frame = ttk.Frame(self.window, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)
        ttk.Label(
            frame, wraplength=700, justify=tk.LEFT,
            text="Each module talks to one brand of measuring device. Open a module's setup to link "
            "its devices to Open ERP assets; Inspection then captures from the linked device.",
        ).grid(row=0, column=0, columnspan=2, sticky=tk.W, pady=(0, 8))

        columns = ("module", "version", "publisher", "status")
        self.tree = ttk.Treeview(frame, columns=columns, show="headings", selectmode="browse", height=8)
        for column, heading, width in zip(columns, ("Module", "Version", "Publisher", "Status"), (220, 90, 160, 220)):
            self.tree.heading(column, text=heading)
            self.tree.column(column, width=width, minwidth=60, stretch=column in ("module", "status"))
        self.tree.grid(row=1, column=0, sticky=tk.NSEW)
        scrollbar = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=self.tree.yview)
        scrollbar.grid(row=1, column=1, sticky=tk.NS)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self._update_controls())
        self.tree.bind("<Double-1>", lambda _event: self.open_setup())
        self.tree.bind("<Return>", lambda _event: self.open_setup())

        self.detail_var = tk.StringVar(self.window)
        ttk.Label(frame, textvariable=self.detail_var, wraplength=700, justify=tk.LEFT).grid(
            row=2, column=0, columnspan=2, sticky=tk.W, pady=(8, 0)
        )
        self.busy_var = tk.StringVar(self.window)
        ttk.Label(frame, textvariable=self.busy_var, style="Hint.TLabel", wraplength=700, justify=tk.LEFT).grid(
            row=3, column=0, columnspan=2, sticky=tk.W, pady=(4, 0)
        )

        buttons = ttk.Frame(frame)
        buttons.grid(row=4, column=0, columnspan=2, sticky=tk.EW, pady=(10, 0))
        self.buttons: dict[str, ttk.Button] = {}
        for key, text, command in (
            ("setup", "Open Setup...", self.open_setup),
            ("add", "Add Module...", self.add_module),
            ("restart", "Restart", self.restart),
            ("remove", "Remove", self.remove),
            ("log", "View Log", self.view_log),
        ):
            self.buttons[key] = ttk.Button(buttons, text=text, command=command)
            self.buttons[key].pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(buttons, text="Close", command=self.close).pack(side=tk.RIGHT)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Escape>", lambda _event: self.close())

        self._refresh()
        children = self.tree.get_children()
        if children:
            self.tree.selection_set(children[0])
            self.tree.focus(children[0])
        self._update_controls()
        center_window(self.window, parent)
        self._poll_id = self.window.after(POLL_MS, self._poll)

    # Display ---------------------------------------------------------------------------------

    def selected(self) -> ModuleStatus | None:
        selection = self.tree.selection()
        return self.statuses.get(selection[0]) if selection else None

    def _refresh(self) -> None:
        statuses = self.manager.statuses()
        self.statuses = {status.module_id: status for status in statuses}
        for index, status in enumerate(statuses):
            values = (status.name, status.version, status.publisher, status.state_label)
            if self.tree.exists(status.module_id):
                if tuple(self.tree.item(status.module_id, "values")) != values:
                    self.tree.item(status.module_id, values=values)
                self.tree.move(status.module_id, "", index)
            else:
                self.tree.insert("", index, iid=status.module_id, values=values)
        for stale in set(self.tree.get_children()) - set(self.statuses):
            self.tree.delete(stale)

    def _detail(self, status: ModuleStatus | None) -> str:
        if not self.statuses:
            return _EMPTY
        if status is None:
            return "Select a module."
        lines = [status.description] if status.description else []
        if status.message:
            lines.append(status.message)
        if status.state == "running":
            reading = "a new reading" if status.acquisition_mode == "fresh" else "the latest reading"
            lines.append(f"Linked assets: {status.linked_assets}. Each capture takes {reading} from the device.")
        return "\n".join(lines)

    def _update_controls(self) -> None:
        status = self.selected()
        busy = self.task is not None or self.setup is not None
        enabled = {
            "setup": status is not None and status.state == "running" and not busy,
            "add": not busy,
            "restart": status is not None and not busy,
            "remove": status is not None and not busy,
            "log": status is not None,
        }
        for key, button in self.buttons.items():
            button.configure(state=tk.NORMAL if enabled[key] else tk.DISABLED)
        self.buttons["restart"].configure(text="Start" if status is not None and status.state == "stopped" else "Restart")
        self.detail_var.set(self._detail(status))

    def _poll(self) -> None:
        self._poll_id = None
        if self.task is not None and self.task[0].done():
            future, success = self.task
            self.task = None
            error = future.exception()
            if error is None:
                self.busy_var.set(success)
            else:
                self.busy_var.set("")
                messagebox.showerror(TITLE, str(error), parent=self.window)
        if self.setup is not None and self.setup[0].done():
            future, name = self.setup
            self.setup = None
            error = future.exception()
            self.busy_var.set("" if error is None else f"{name} setup did not finish.")
            if error is not None:
                messagebox.showerror(TITLE, f"{name} setup did not finish: {error}", parent=self.window)
        if not self.window.winfo_exists():
            return
        self._refresh()
        self._update_controls()
        self._poll_id = self.window.after(POLL_MS, self._poll)

    def _begin(self, future: Future, busy: str, success: str) -> None:
        self.task = (future, success)
        self.busy_var.set(busy)
        self._update_controls()

    # Actions ---------------------------------------------------------------------------------

    def open_setup(self) -> None:
        status = self.selected()
        if status is None or status.state != "running" or self.task is not None or self.setup is not None:
            return
        colors = palette()
        try:
            future = self.manager.open_setup(status.module_id, self.equipment, theme={
                "version": 1,
                "mode": current_mode(),
                "colors": {
                    "background": colors["bg"],
                    "field": colors["field"],
                    "field_readonly": colors["readonly_field"],
                    "border": colors["border"],
                    "button": colors["button"],
                    "button_active": colors["button_active"],
                    "text": colors["fg"],
                    "text_muted": colors["hint"],
                    "text_disabled": colors["disabled_fg"],
                    "selection": colors["select_bg"],
                    "selection_text": colors["select_fg"],
                    "ready": colors["success"],
                    "caution": colors["purchase_stock"],
                    "error": colors["warning"],
                    "neutral": colors["note"],
                    "accent": colors["charge"],
                },
            })
        except ModuleError as error:
            messagebox.showerror(TITLE, str(error), parent=self.window)
            return
        self.setup = (future, status.name)
        self.busy_var.set(f"{status.name} setup is open. Finish there; this list updates when it closes.")
        self._update_controls()

    def add_module(self) -> None:
        if self.task is not None or self.setup is not None:
            return
        chosen = filedialog.askopenfilename(
            parent=self.window, title="Add Measurement Module",
            filetypes=[("Module packages", "*.zip"), ("All files", "*.*")],
        )
        if not chosen:
            return
        package = Path(chosen)
        try:
            manifest = inspect_package(package)
        except (ModuleError, ManifestError, OSError) as error:
            messagebox.showerror(TITLE, f"{package.name} is not a usable module package.\n\n{error}", parent=self.window)
            return
        problem = manifest.incompatibility()
        if problem:
            messagebox.showerror(TITLE, problem, parent=self.window)
            return
        existing = self.statuses.get(manifest.module_id)
        replaces = (
            f"\n\nThis replaces {existing.name} {existing.version}. Its settings are kept." if existing else ""
        )
        if not messagebox.askyesno(
            TITLE,
            f"{manifest.name} {manifest.version}\nPublisher: {manifest.publisher or 'not stated'}{replaces}"
            f"\n\n{_TRUST}\n\nAdd this module?",
            icon=messagebox.WARNING, default=messagebox.NO, parent=self.window,
        ):
            return
        self._begin(
            self.manager.install_package(package), f"Adding {manifest.name}...",
            f"{manifest.name} {manifest.version} was added. Choose Open Setup... to link its devices to assets.",
        )

    def restart(self) -> None:
        status = self.selected()
        if status is None or self.task is not None or self.setup is not None:
            return
        self._begin(self.manager.restart(status.module_id), f"Starting {status.name}...", f"{status.name} is running.")

    def remove(self) -> None:
        status = self.selected()
        if status is None or self.task is not None or self.setup is not None:
            return
        if not messagebox.askyesno(
            TITLE,
            f"Remove {status.name}?\n\nAssets linked through it can no longer be captured. "
            "Its settings are kept in case you add it again.",
            icon=messagebox.WARNING, default=messagebox.NO, parent=self.window,
        ):
            return
        self._begin(self.manager.remove(status.module_id), f"Removing {status.name}...", f"{status.name} was removed.")

    def view_log(self) -> None:
        status = self.selected()
        if status is None:
            return
        if not status.log_path.is_file():
            messagebox.showinfo(TITLE, f"{status.name} has no log yet.", parent=self.window)
            return
        try:
            open_file(status.log_path)
        except OSError as error:
            messagebox.showerror(TITLE, f"Could not open the log: {error}", parent=self.window)

    def close(self) -> None:
        if self.task is not None:
            messagebox.showinfo(TITLE, f"Wait until this finishes: {self.busy_var.get()}", parent=self.window)
            return
        if self._poll_id is not None:
            self.window.after_cancel(self._poll_id)
            self._poll_id = None
        self.window.destroy()

    def run(self) -> None:
        self.window.grab_set()
        self.tree.focus_set()
        self.window.wait_window()


def show_modules_window(parent: tk.Misc, manager: ModuleManager, equipment: Iterable[Equipment]) -> None:
    ModulesWindow(parent, manager, equipment).run()
