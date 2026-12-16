"""Lightweight Sales screen; collaboration stays in the external document editor."""

from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from qms_common.database import DatabaseError, get_database_path
from qms_common.document_store import DocumentStoreError
from qms_common.documents import open_file
from qms_common.record_picker import RecordList

from .diagnostics import logger
from .sales_documents import (
    customer_notes_path,
    save_notes_copy,
)

_ERRORS = (DatabaseError, DocumentStoreError, OSError, ValueError)


class SalesFrame(ttk.Frame):
    def __init__(self, parent: tk.Misc, store=None) -> None:
        super().__init__(parent, padding=12)
        # An injected store routes customer lookups through the API; the default stays local.
        self._store = store if store is not None else CustomerStore
        ttk.Label(self, text="Sales", font=("", 18, "bold")).pack(anchor=tk.W)
        ttk.Label(
            self, text="Customer contact and engineering notes",
        ).pack(anchor=tk.W, pady=(4, 8))
        toolbar = ttk.Frame(self)
        toolbar.pack(fill=tk.X, pady=(0, 8))
        self.open_button = ttk.Button(toolbar, text="Open Customer Folder", command=self.open_folder)
        self.open_button.pack(side=tk.LEFT)
        self.copy_button = ttk.Button(toolbar, text="Save As Copy...", command=self.save_copy)
        self.copy_button.pack(side=tk.LEFT, padx=8)
        ttk.Button(toolbar, text="Refresh", command=self.refresh).pack(side=tk.LEFT)
        self.inactive_var = tk.BooleanVar(self, value=False)
        ttk.Checkbutton(
            self, text="Show inactive", variable=self.inactive_var, command=self.refresh,
        ).pack(anchor=tk.W)
        self.customers = RecordList(self, [], (
            ("name", "Customer", 260), ("customer_code", "Code", 100),
            ("city", "City", 140), ("status", "Status", 90),
        ))
        self.customers.tree.configure(height=10)
        self.customers.pack(fill=tk.BOTH, expand=True, pady=8)
        self.customers.enable_typeahead("name")
        self.customers.tree.bind("<<TreeviewSelect>>", self._selection_changed)
        self.customers.tree.bind("<Double-1>", lambda _event: self.open_folder())
        self.customers.tree.bind("<Return>", lambda _event: self.open_folder())
        self.status_var = tk.StringVar(self, value="")
        ttk.Label(self, textvariable=self.status_var, wraplength=640).pack(anchor=tk.W, pady=(4, 8))
        ttk.Label(
            self, wraplength=640, justify=tk.LEFT,
            text="Notes are Word documents in Sales beside the selected database. "
            "Open Customer Folder opens that customer's Sales folder so you can choose any document. "
            "It does not create or open a default document. "
            "Save As Copy exports Customer Contact Notes.docx if present, or a new template. "
            "Use dates or project names for additional documents.\n\n"
            "Files open in your computer's default Word-document app. For shared editing, use "
            "Google Drive / Docs in your browser. Open ERP does not upload or sync these files. "
            "Converting a copy to a native Google Doc does not update this Word file.",
        ).pack(anchor=tk.W)
        self.refresh()

    def _report_error(self, action: str, error: Exception) -> None:
        logger.error("Sales %s: %s", action, error)
        self.status_var.set(f"{action} failed.")
        messagebox.showerror("Sales", f"{action} failed:\n{error}", parent=self)

    def refresh(self) -> None:
        try:
            records = self._store.list_summaries(
                customers_only=True, active_only=not self.inactive_var.get(),
            )
        except _ERRORS as error:
            self._report_error("Refresh customers", error)
            return
        self.customers.records = records
        self.customers.refresh()
        self._selection_changed()

    def _selection_changed(self, _event: tk.Event | None = None) -> None:
        selected = bool(self.customers.tree.selection())
        for button in (self.open_button, self.copy_button):
            button.configure(state=tk.NORMAL if selected else tk.DISABLED)
        self.status_var.set("Select a customer, then Open Customer Folder."
                            if not selected else "Ready to open this customer's Sales folder.")

    def _selected_customer(self) -> Customer:
        selection = self.customers.tree.selection()
        if not selection:
            raise ValueError("Select a customer first.")
        customer = self._store.load(selection[0])
        if customer is None or not customer.is_customer:
            raise ValueError("This customer is no longer available. Refresh the list.")
        return customer

    def open_folder(self) -> None:
        try:
            customer = self._selected_customer()
            folder = customer_notes_path(get_database_path(), customer).parent
            open_file(folder)
        except _ERRORS as error:
            self._report_error("Open customer folder", error)
            return
        self.status_var.set(f"Customer folder: {folder}")

    def _open_saved(self, path: Path) -> None:
        self.status_var.set(f"Saved document: {path}")
        try:
            open_file(path)
        except OSError as error:
            logger.error("Sales could not open %s: %s", path, error)
            messagebox.showerror(
                "Sales", f"The document is saved at:\n{path}\n\n"
                f"It could not be opened: {error}\n\n"
                "Choose a default app for .docx files, or open the file through Google Drive / Docs.",
                parent=self,
            )

    def save_copy(self) -> None:
        try:
            customer = self._selected_customer()
            source = customer_notes_path(get_database_path(), customer)
            destination = filedialog.asksaveasfilename(
                parent=self, title="Save Customer Contact Notes As Copy",
                initialdir=str(source.parent), initialfile=source.name,
                defaultextension=".docx", filetypes=[("Word document", "*.docx")],
            )
            if not destination:
                return
            path = save_notes_copy(source, Path(destination), customer)
        except _ERRORS as error:
            self._report_error("Save copy (choose an unused filename)", error)
            return
        self._open_saved(path)
