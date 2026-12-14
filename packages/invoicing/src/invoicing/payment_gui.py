"""Shared customer payment recording for Invoice Builder and Master Schedule."""

from __future__ import annotations

import tkinter as tk
from datetime import date
from pathlib import Path
from tkinter import messagebox, ttk

from qms_common.database import DatabaseError
from qms_common.date_picker import DatePicker
from qms_common.document_store import (
    DocumentRootUnavailable, DocumentStoreError, copy_into_folder, current_document_root,
    ensure_folder, make_link, payments_folder, resolve_link, to_relative,
)
from qms_common.documents import open_file
from qms_common.file_field import FileField, register_file_drop
from qms_common.gui_helpers import center_window

from .invoice_model import Invoice
from .persistence import InvoiceStore, PAYMENT_METHODS


PAYMENT_FILETYPES = (
    ("Payment documents", "*.pdf *.png *.jpg *.jpeg *.tif *.tiff *.bmp"),
)


def file_payment_document(link: str, paid_date: str, invoice_number: str) -> str:
    """Copy outside documents without moving or overwriting the user's original."""
    link = link.strip()
    if not link:
        return ""
    root = current_document_root()
    source = resolve_link(link, root)
    if not source.is_file():
        raise ValueError(f"The payment document cannot be found:\n{source}")
    if source.suffix.lower() not in {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}:
        raise ValueError("Select a PDF or image for the payment document.")
    if to_relative(root, source) is not None:
        return make_link(source, root)
    folder = ensure_folder(root, payments_folder(paid_date))
    name = f"{paid_date} - {invoice_number} - {source.name}"
    return make_link(copy_into_folder(source, folder, name).path, root)


def open_payment_document(parent: tk.Misc, link: str) -> None:
    try:
        if not link.strip():
            raise ValueError("No payment document is attached.")
        path = resolve_link(link, current_document_root())
        if not path.is_file():
            raise ValueError(
                "The payment document cannot be found. Check Database > Document Folder... "
                "or attach it again."
            )
        open_file(path)
    except (ValueError, DatabaseError, DocumentStoreError, OSError) as error:
        messagebox.showerror("Open Payment Document", str(error), parent=parent)


class PaymentDialog:
    """Immediately save optional payment details; cancelling changes nothing."""

    def __init__(
        self, parent: tk.Misc, invoices: list[Invoice], *, choose_invoices: bool = False, store=None,
    ) -> None:
        if not invoices:
            raise ValueError("Select at least one invoice.")
        self.saved = False
        self._store = store or InvoiceStore
        self._expected_payments = {
            invoice.entity_id: (invoice.paid_date, invoice.payment_method, invoice.payment_document)
            for invoice in invoices
        }
        self._root: Path | None = None
        try:
            self._root = current_document_root()
        except DocumentRootUnavailable as error:
            root_hint = str(error)
        else:
            root_hint = "PDF or image; copied to 300 FINANCE/PAYMENTS/<year> when recorded."
        self._dialog = tk.Toplevel(parent)
        self._dialog.title("Customer Payment")
        self._dialog.transient(parent)
        frame = ttk.Frame(self._dialog, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(1, weight=1)
        ttk.Label(frame, text="Records the whole invoice paid. Method and document are optional.").grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 8),
        )
        choices = ttk.Frame(frame)
        choices.grid(row=1, column=0, columnspan=3, sticky="ew")
        self._checks: list[tuple[Invoice, tk.BooleanVar]] = []
        for invoice in invoices:
            variable = tk.BooleanVar(master=self._dialog, value=True)
            label = (
                f"{invoice.invoice_number}   {invoice.customer}   dated {invoice.date}"
                f"   due {invoice.due_date or '?'}"
            )
            if choose_invoices:
                ttk.Checkbutton(choices, text=label, variable=variable).pack(anchor="w")
            else:
                ttk.Label(choices, text=label).pack(anchor="w")
            self._checks.append((invoice, variable))
        initial = invoices[0] if not choose_invoices else Invoice()
        self._initial_document = initial.payment_document
        self._date_var = tk.StringVar(master=self._dialog, value=initial.paid_date or date.today().isoformat())
        self._method_var = tk.StringVar(master=self._dialog, value=initial.payment_method)
        self._document_var = tk.StringVar(master=self._dialog, value=initial.payment_document)
        ttk.Label(frame, text="Date paid").grid(row=2, column=0, sticky="w", pady=8)
        date_row = ttk.Frame(frame)
        date_row.grid(row=2, column=1, columnspan=2, sticky="w")
        ttk.Entry(date_row, textvariable=self._date_var, width=14).pack(side=tk.LEFT)
        ttk.Button(date_row, text="Choose...", command=self._choose_date).pack(side=tk.LEFT, padx=6)
        ttk.Label(frame, text="Payment method").grid(row=3, column=0, sticky="w", padx=(0, 12))
        ttk.Combobox(frame, textvariable=self._method_var, values=PAYMENT_METHODS, state="readonly").grid(
            row=3, column=1, sticky="w", pady=4,
        )
        ttk.Label(frame, text="Payment document").grid(row=4, column=0, sticky="w", padx=(0, 12))
        self._file_field = FileField(
            frame, variable=self._document_var, title="Select Check or Remittance",
            kind="payment document", filetypes=PAYMENT_FILETYPES, root_provider=lambda: self._root,
        )
        self._file_field.grid(row=4, column=1, columnspan=2, sticky="ew", pady=4)
        actions = ttk.Frame(frame)
        actions.grid(row=5, column=1, columnspan=2, sticky="w")
        ttk.Button(actions, text="Open", command=lambda: open_payment_document(
            self._dialog, self._document_var.get(),
        )).pack(side=tk.LEFT)
        ttk.Button(actions, text="Clear", command=lambda: self._document_var.set("")).pack(
            side=tk.LEFT, padx=6,
        )
        ttk.Label(frame, text=root_hint, wraplength=560).grid(
            row=6, column=0, columnspan=3, sticky="w", pady=8,
        )
        buttons = ttk.Frame(frame)
        buttons.grid(row=7, column=0, columnspan=3, sticky="e")
        ttk.Button(buttons, text="Record Payment", command=self._accept).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Cancel", command=self._dialog.destroy).pack(side=tk.LEFT, padx=(8, 0))
        register_file_drop(frame, self._file_field.handle_drop, include_children=True)
        self._dialog.bind("<Escape>", lambda _event: self._dialog.destroy())
        center_window(self._dialog, parent)
        self._dialog.grab_set()
        self._dialog.wait_window()

    def _choose_date(self) -> None:
        DatePicker(self._dialog, self._date_var.get(), self._date_var.set, title="Date Paid")
        if self._dialog.winfo_exists():
            self._dialog.grab_set()

    def _accept(self) -> None:
        try:
            selected = [invoice for invoice, variable in self._checks if variable.get()]
            if not selected:
                raise ValueError("Select at least one invoice.")
            paid_date = self._date_var.get().strip()
            try:
                date.fromisoformat(paid_date)
            except ValueError as error:
                raise ValueError("Date paid must use YYYY-MM-DD format.") from error
            document = self._document_var.get().strip()
            if document != self._initial_document:
                document = file_payment_document(document, paid_date, selected[0].invoice_number)
            self._store.record_payment(
                [invoice.entity_id for invoice in selected], paid_date, self._method_var.get(), document,
                expected_payments=self._expected_payments,
            )
        except (ValueError, DatabaseError, DocumentStoreError, OSError) as error:
            messagebox.showerror("Customer Payment", str(error), parent=self._dialog)
            return
        for invoice in selected:
            invoice.paid_date = paid_date
            invoice.payment_method = self._method_var.get()
            invoice.payment_document = document
        self.saved = True
        self._dialog.destroy()
