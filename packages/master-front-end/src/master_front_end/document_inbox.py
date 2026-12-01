"""Database > Document Inbox: file loose documents into customer, part, PO and job folders."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from qms_common.database import DatabaseError
from qms_common.document_store import (
    DocumentStoreError,
    copy_into_folder,
    ensure_folder,
    inbox_folder,
    list_documents,
)
from qms_common.documents import add_documents, describe_added, open_file, size_text
from qms_common.file_field import register_file_drop
from qms_common.folder_actions import open_in_file_manager
from qms_common.gui_helpers import center_window
from qms_common.search_field import SearchField, matching_records

CUSTOMER = "Contact"
PART_BUILD = "Part Build"
PURCHASE_ORDER = "Purchase Order"
JOB = "Job"
RECORD_KINDS = (PART_BUILD, PURCHASE_ORDER, JOB, CUSTOMER)
_ERRORS = (DocumentStoreError, DatabaseError, OSError, ValueError)


def record_choices(kind: str) -> list[tuple[str, str]]:
    """(record id, label) pairs for the records files can be filed to."""
    if kind == CUSTOMER:
        from customer_registry.persistence import CustomerStore

        return [
            (row["id"], (f"{row['customer_code']} - {row['name']}" if row["customer_code"] else row["name"])
             + (" (inactive)" if row["status"] == "Inactive" else ""))
            for row in CustomerStore.list_summaries()
        ]
    if kind == PART_BUILD:
        from part_builder.persistence import PartBuildStore

        return [
            (row["id"], f"{row['part_number']}  REV {row['revision'] or '-'}  |  {row['customer']}"
             + (f"  |  {row['description']}" if row["description"] else ""))
            for row in PartBuildStore.list_summaries()
        ]
    if kind == PURCHASE_ORDER:
        from po_builder.persistence import PurchaseOrderStore

        return [
            (row["id"], f"PO {row['display_number']}  |  {row['customer']}  |  {row['order_type']}"
             f"  |  received {row['date_received']}")
            for row in PurchaseOrderStore.list_summaries()
        ]
    if kind == JOB:
        from job_traveler.persistence import JobStore

        return [
            (row["id"], f"PO {row['display_po_number']}  |  {row['part_number']} REV {row['revision'] or '-'}"
             f"  |  QTY {row['quantity']}  |  due {row['due_date']}  |  {row['customer']}")
            for row in JobStore.list_summaries()
        ]
    raise ValueError(f"Unknown record type: {kind}")


def record_folder_resolver(kind: str, record_id: str) -> Callable[[Path], Path]:
    """A function giving (and creating on first use) the record's folder under a root."""
    if kind == CUSTOMER:
        from customer_registry.folders import ensure_customer_folder
        from customer_registry.persistence import CustomerStore

        def customer(root: Path) -> Path:
            saved = CustomerStore.load(record_id)
            if saved is None:
                raise ValueError("This contact is no longer in the database.")
            return ensure_customer_folder(root, saved)

        return customer
    if kind == PART_BUILD:
        from part_builder.folders import ensure_part_build_folder_by_id

        return lambda root: ensure_part_build_folder_by_id(root, record_id)
    if kind == PURCHASE_ORDER:
        from po_builder.folders import ensure_purchase_order_folder_by_id

        return lambda root: ensure_purchase_order_folder_by_id(root, record_id)
    if kind == JOB:
        from job_traveler.folders import ensure_job_folder_by_id

        return lambda root: ensure_job_folder_by_id(root, record_id)
    raise ValueError(f"Unknown record type: {kind}")


class DocumentInboxDialog:
    """Lists ``900 INBOX`` and copies selected files into a chosen record's folder."""

    def __init__(self, parent: tk.Misc, root: Path) -> None:
        self.parent = parent
        self.root = Path(root)
        self.inbox = ensure_folder(self.root, inbox_folder())
        self._records: list[tuple[str, str]] = []

        self.window = tk.Toplevel(parent)
        self.window.title("Document Inbox")
        self.window.transient(parent)
        self.window.geometry("1040x520")
        self.window.minsize(760, 360)
        frame = ttk.Frame(self.window, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(0, weight=3)
        frame.columnconfigure(1, weight=2)
        frame.rowconfigure(1, weight=1)
        ttk.Label(
            frame,
            text="Drop files here to collect them in the inbox, then choose a record and File Selected. "
            "Files are copied into the record's folder (drawings to DRAWINGS, programs to PROGRAMS, "
            "spreadsheets to INSPECTION PLAN where those exist).",
            wraplength="9.5i", justify=tk.LEFT, style="Hint.TLabel",
        ).grid(row=0, column=0, columnspan=2, sticky=tk.W, pady=(0, 8))

        files = ttk.LabelFrame(frame, text="Inbox", padding=8)
        files.grid(row=1, column=0, sticky=tk.NSEW, padx=(0, 10))
        files.columnconfigure(0, weight=1)
        files.rowconfigure(0, weight=1)
        self.files = ttk.Treeview(files, columns=("modified", "size"), selectmode="extended")
        self.files.heading("#0", text="File")
        self.files.heading("modified", text="Modified")
        self.files.heading("size", text="Size")
        self.files.column("#0", width=330, stretch=True)
        self.files.column("modified", width=130, stretch=False)
        self.files.column("size", width=70, stretch=False, anchor=tk.E)
        self.files.grid(row=0, column=0, sticky=tk.NSEW)
        file_scroll = ttk.Scrollbar(files, orient=tk.VERTICAL, command=self.files.yview)
        file_scroll.grid(row=0, column=1, sticky=tk.NS)
        self.files.configure(yscrollcommand=file_scroll.set)
        self.files.bind("<Double-1>", lambda _event: self.open_selected())
        file_buttons = ttk.Frame(files)
        file_buttons.grid(row=1, column=0, columnspan=2, sticky=tk.W, pady=(8, 0))
        for text, command in (
            ("Add Files...", self.browse_files),
            ("Open", self.open_selected),
            ("Open Inbox Folder", lambda: open_in_file_manager(self.inbox, self.window, "Document Inbox")),
            ("Refresh", self.refresh_files),
        ):
            ttk.Button(file_buttons, text=text, command=command).pack(side=tk.LEFT, padx=(0, 6))

        target = ttk.LabelFrame(frame, text="File To", padding=8)
        target.grid(row=1, column=1, sticky=tk.NSEW)
        target.columnconfigure(1, weight=1)
        target.rowconfigure(2, weight=1)
        ttk.Label(target, text="Record").grid(row=0, column=0, sticky=tk.W, padx=(0, 8))
        self.kind_var = tk.StringVar(value=PART_BUILD)
        kind = ttk.Combobox(target, textvariable=self.kind_var, values=RECORD_KINDS, state="readonly")
        kind.grid(row=0, column=1, sticky=tk.EW)
        kind.bind("<<ComboboxSelected>>", lambda _event: self.load_records())
        ttk.Label(target, text="Search").grid(row=1, column=0, sticky=tk.W, padx=(0, 8), pady=(6, 6))
        self.search_var = tk.StringVar()
        self.record_search = SearchField(
            target, textvariable=self.search_var,
            search=lambda query: matching_records(
                query, [dict(id=identity, label=label) for identity, label in self._records],
                value_key="label", label_keys=("label",),
            ),
            on_pick=self._pick_record,
        )
        self.record_search.grid(row=1, column=1, sticky=tk.EW, pady=(6, 6))
        self.search_var.trace_add("write", lambda *_args: self.filter_records())
        records = ttk.Frame(target)
        records.grid(row=2, column=0, columnspan=2, sticky=tk.NSEW)
        records.columnconfigure(0, weight=1)
        records.rowconfigure(0, weight=1)
        self.records = ttk.Treeview(records, show="tree", selectmode="browse")
        self.records.grid(row=0, column=0, sticky=tk.NSEW)
        record_scroll = ttk.Scrollbar(records, orient=tk.VERTICAL, command=self.records.yview)
        record_scroll.grid(row=0, column=1, sticky=tk.NS)
        self.records.configure(yscrollcommand=record_scroll.set)
        self.records.bind("<Double-1>", lambda _event: self.file_selected())
        ttk.Button(target, text="File Selected", command=self.file_selected).grid(
            row=3, column=0, columnspan=2, sticky=tk.E, pady=(8, 0)
        )

        bottom = ttk.Frame(frame)
        bottom.grid(row=2, column=0, columnspan=2, sticky=tk.EW, pady=(8, 0))
        self.status_var = tk.StringVar()
        ttk.Label(bottom, textvariable=self.status_var, style="Hint.TLabel").pack(side=tk.LEFT)
        ttk.Button(bottom, text="Close", command=self.window.destroy).pack(side=tk.RIGHT)
        self.window.bind("<Escape>", lambda _event: self.window.destroy())

        if not register_file_drop(files, self.collect, include_children=True):
            self.status_var.set("Drag and drop is not available; use Add Files...")
        self.refresh_files()
        self.load_records()
        center_window(self.window, parent)

    # -- inbox files --------------------------------------------------------------------

    def refresh_files(self) -> None:
        self.files.delete(*self.files.get_children(""))
        for path in list_documents(self.inbox):
            try:
                stat = path.stat()
            except OSError:
                continue
            modified = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M")
            self.files.insert(
                "", tk.END, iid=str(path), text=path.relative_to(self.inbox).as_posix(),
                values=(modified, size_text(stat.st_size)),
            )

    def collect(self, paths: list[Path]) -> None:
        problems: list[str] = []
        for path in paths:
            if Path(path).is_dir():
                problems.append(f"{Path(path).name} is a folder; add the files inside it.")
                continue
            try:
                copy_into_folder(path, self.inbox)
            except DocumentStoreError as error:
                problems.append(str(error))
        self.refresh_files()
        if problems:
            messagebox.showwarning("Document Inbox", "\n".join(problems), parent=self.window)

    def browse_files(self) -> None:
        chosen = filedialog.askopenfilenames(parent=self.window, title="Add Files to Inbox")
        if chosen:
            self.collect([Path(item) for item in chosen])

    def selected_files(self) -> list[Path]:
        return [Path(item) for item in self.files.selection()]

    def open_selected(self) -> None:
        for path in self.selected_files():
            try:
                open_file(path)
            except OSError as error:
                messagebox.showerror("Document Inbox", str(error), parent=self.window)

    # -- records ------------------------------------------------------------------------

    def load_records(self) -> None:
        if hasattr(self, "record_search"):
            self.record_search.suggestions.hide()
        try:
            self._records = record_choices(self.kind_var.get())
        except _ERRORS as error:
            self._records = []
            messagebox.showerror("Document Inbox", f"Could not load records:\n{error}", parent=self.window)
        self.filter_records()

    def _pick_record(self, result) -> bool:
        if not any(identity == result.id for identity, _label in self._records):
            raise ValueError("The selected record is no longer available. Choose its record type again.")
        self.search_var.set(result.value)
        self.records.selection_set(result.id)
        self.records.focus(result.id)
        self.records.see(result.id)
        return True

    def filter_records(self) -> None:
        words = self.search_var.get().casefold().split()
        self.records.delete(*self.records.get_children(""))
        for record_id, label in self._records:
            if all(word in label.casefold() for word in words):
                self.records.insert("", tk.END, iid=record_id, text=label)

    # -- filing -------------------------------------------------------------------------

    def file_selected(self) -> None:
        files = self.selected_files()
        record = self.records.selection()
        if not files:
            messagebox.showinfo("Document Inbox", "Select the inbox files to file.", parent=self.window)
            return
        if not record:
            messagebox.showinfo("Document Inbox", "Select the record to file them to.", parent=self.window)
            return
        try:
            folder = record_folder_resolver(self.kind_var.get(), record[0])(self.root)
        except _ERRORS as error:
            messagebox.showerror("Document Inbox", str(error), parent=self.window)
            return
        results = add_documents(folder, files)
        summary = describe_added(results, folder)
        filed = [item.source for item in results if item.result is not None]
        if len(filed) != len(results):
            messagebox.showwarning("Document Inbox", summary, parent=self.window)
        if filed and messagebox.askyesno(
            "Document Inbox",
            f"{summary}\n\nin {folder}\n\nRemove the filed file(s) from the inbox?",
            parent=self.window,
        ):
            for path in filed:
                try:
                    path.unlink()
                except OSError as error:
                    messagebox.showerror("Document Inbox", f"Could not remove {path.name}: {error}",
                                         parent=self.window)
        self.status_var.set(f"Filed {len(filed)} file(s) to {folder}")
        self.refresh_files()
