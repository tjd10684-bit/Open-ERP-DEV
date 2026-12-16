"""Invoicing's screen: pick a saved Purchase Order, invoice some or all of its lines (supporting
partial shipments across more than one Invoice per PO), and generate the combined Invoice/
Packing Slip/Signature Page PDF (see ``invoice_model`` module docstring and ADR 0003).

Each line's initial Price Each uses the saved PO unit price, or falls back to a saved Quote Builder
quote line matching the same Customer/Part #/Revision/**PO-line's full ordered quantity** (not
the quantity being invoiced right now, since a quoted price is usually tied to the quantity break
that was originally ordered - see ``quote_builder.persistence.QuoteStore.find_line_item``). If no
matching quote line exists (an unquoted quantity, or a walk-in/verbal order), a cut-down pricing
popup prices it from the latest Quote's cost snapshot or the Part Build with a markup preset or
overridden markup % (see the ``pricing`` module).
Edit Price Each explicitly overrides a selected invoice line without changing source pricing.
"""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk
from typing import Protocol

from customer_registry.customer_model import Customer
from customer_registry.folders import ensure_invoices_folder
from customer_registry.persistence import CustomerStore
from job_traveler import po_review
from job_traveler.job_model import Job, JobTraveler
from job_traveler.scanning import traveler_id_from_scan
from part_builder.operation_rates import OperationRates
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder, PurchaseOrderLineItem
from quote_builder.persistence import QuoteSettingsStore, QuoteStore
from qms_common.database import DatabaseError
from qms_common.generated_files import (
    complete_generated_files, confirm_generated_replacement, generated_destination, show_generated_files,
)
from qms_common.date_picker import DatePicker as _DatePicker
from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton
from qms_common.number_input import positive_whole_number as _to_int
from qms_common.record_picker import RecordPicker as _RecordPicker
from qms_common.search_field import RecordSearch, SearchField
from qms_common.session import jsonable, read_variables, write_variables
from qms_common.unsaved_changes import confirm_unsaved_changes

from .invoice_model import (
    DEFAULT_TERMS,
    CloseoutRow,
    Invoice,
    InvoiceLineItem,
    default_invoice_date,
    fallback_customer_code,
    invoice_due_date,
)
from .document_packet import DocumentPart, gather_documents
from .persistence import InvoiceStore, PaidInvoiceError, StalePaymentError
from .payment_gui import PaymentDialog, open_payment_document
from .packing_labels import copy_labels_to_downloads, default_labels_filename, generate_packing_images
from .pricing import PricingBasis, find_pricing_basis
from .report_generator import default_report_filename, generate_report



class _NonQuotedPriceDialog:
    """Cut-down Quantity & Pricing window for a PO line whose ordered quantity was never quoted:
    pick a markup preset (or override the markup %) and accept the resulting Price Each.

    ``result`` is ``(markup_percent, price_each)`` on Accept, otherwise ``None``.
    """

    def __init__(
        self,
        parent: tk.Misc,
        customer: str,
        line: PurchaseOrderLineItem,
        basis: PricingBasis,
        rounding_increment: float,
    ) -> None:
        self._basis = basis
        self._quantity = line.quantity
        self._rounding_increment = rounding_increment
        self._pricing: tuple[float, float] | None = None
        self.result: tuple[float, float] | None = None

        self._dialog = tk.Toplevel(parent)
        self._dialog.title("Price Non-Quoted Quantity")
        self._dialog.transient(parent)
        self._dialog.resizable(False, False)

        frame = ttk.Frame(self._dialog, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(
            frame,
            text=(
                f"No saved quote line for {line.part_number} (Rev {line.revision or '-'}) at "
                f"quantity {line.quantity} for {customer}."
            ),
            wraplength=440,
            justify=tk.LEFT,
        ).grid(row=0, column=0, columnspan=2, sticky=tk.W)
        ttk.Label(frame, text=f"Cost basis: {basis.source}").grid(
            row=1, column=0, columnspan=2, sticky=tk.W, pady=(4, 10)
        )

        ttk.Label(frame, text="Markup Preset:").grid(row=2, column=0, sticky=tk.W, pady=2)
        self.preset_var = tk.StringVar(value=basis.default_preset)
        preset_box = ttk.Combobox(
            frame, textvariable=self.preset_var, values=basis.preset_names, state="readonly", width=14
        )
        preset_box.grid(row=2, column=1, sticky=tk.W, padx=(8, 0), pady=2)
        preset_box.bind("<<ComboboxSelected>>", lambda _event: self._apply_preset())

        ttk.Label(frame, text="Markup %:").grid(row=3, column=0, sticky=tk.W, pady=2)
        self.markup_var = tk.StringVar()
        markup_entry = ttk.Entry(frame, textvariable=self.markup_var, width=16)
        markup_entry.grid(row=3, column=1, sticky=tk.W, padx=(8, 0), pady=2)
        self.markup_var.trace_add("write", lambda *_args: self._recalculate())

        columns = (("quantity", "Qty", 80), ("markup", "Markup %", 90), ("price_each", "Price Each", 110), ("extended", "Ext Price", 120))
        self.tree = ttk.Treeview(
            frame, columns=[name for name, _title, _width in columns], show="headings", height=1, selectmode="none"
        )
        for name, column_title, width in columns:
            self.tree.heading(name, text=column_title)
            self.tree.column(name, width=width, anchor=tk.E)
        self.tree.grid(row=4, column=0, columnspan=2, sticky=tk.EW, pady=(10, 0))
        self.tree.insert("", tk.END, iid="price", values=(self._quantity, "", "", ""))

        actions = ttk.Frame(self._dialog, padding=(12, 0, 12, 12))
        actions.pack(fill=tk.X)
        ttk.Button(actions, text="Cancel", command=self._dialog.destroy).pack(side=tk.RIGHT)
        self.accept_button = ttk.Button(actions, text="Accept", command=self._accept)
        self.accept_button.pack(side=tk.RIGHT, padx=(0, 8))
        self._dialog.bind("<Return>", lambda _event: self._accept())
        self._dialog.bind("<Escape>", lambda _event: self._dialog.destroy())

        self._apply_preset()
        center_window(self._dialog, parent)
        self._dialog.grab_set()
        markup_entry.focus_set()
        markup_entry.select_range(0, tk.END)
        self._dialog.wait_window()

    def _apply_preset(self) -> None:
        markup = self._basis.preset_markup(self.preset_var.get(), self._quantity)
        self.markup_var.set(f"{markup:g}")

    def _recalculate(self) -> None:
        self._pricing = None
        try:
            markup = float(self.markup_var.get().strip())
            price_each = self._basis.price_each(
                self._quantity, markup, self._rounding_increment, preset_name=self.preset_var.get(),
            )
        except ValueError:
            price_each = None
            markup = None
        if price_each is not None and price_each > 0:
            self._pricing = (markup, price_each)
            values = (self._quantity, f"{markup:g}", f"{price_each:.2f}", f"{price_each * self._quantity:,.2f}")
        else:
            values = (self._quantity, self.markup_var.get().strip(), "-", "-")
        self.tree.item("price", values=values)
        self.accept_button.configure(state=tk.NORMAL if self._pricing else tk.DISABLED)

    def _accept(self) -> None:
        if self._pricing is None:
            return
        self.result = self._pricing
        self._dialog.destroy()


class TravelerLookups(Protocol):
    def require_current(self, traveler_id: str) -> tuple[Job, JobTraveler]: ...
    def load_line(self, po_id: str, line_id: str) -> tuple[PurchaseOrder, PurchaseOrderLineItem]: ...
    def source_version(self, po_id: str, line_id: str) -> str: ...
    def top_level_job(self, job_id: str) -> Job | None: ...


class InvoicingFrame(ttk.Frame):
    """The Invoicing tab: one Purchase Order's lines, invoiced in full or in part."""

    def __init__(
        self, parent: tk.Misc, store=None, purchase_order_store=None, customer_store=None,
        quote_store=None, part_build_store=None, operation_rates=None, quote_settings_store=None,
        *, traveler_lookups: TravelerLookups | None = None,
    ) -> None:
        super().__init__(parent, padding=16)
        # Injected stores let the shell route this screen through the API; defaults stay local.
        self._store = store or InvoiceStore
        self._purchase_order_store = purchase_order_store or PurchaseOrderStore
        self._customer_store = customer_store or CustomerStore
        self._quote_store = quote_store or QuoteStore
        self._part_build_store = part_build_store or PartBuildStore
        self._operation_rates = operation_rates or OperationRates()
        self._quote_settings_store = quote_settings_store or QuoteSettingsStore
        self._traveler_lookups = traveler_lookups
        self.on_open_job: Callable[[str, str], bool] | None = None
        self.invoice = Invoice()
        self.current_invoice_id: str | None = None
        self._purchase_order: PurchaseOrder | None = None
        self._bill_to_customer: Customer | None = None
        # The printed blanket history when the open invoice is a blanket closeout (lines are fixed).
        self._closeout_rows: list[CloseoutRow] = []
        self._build_ui()
        self._write_header_from_invoice()
        self._refresh_po_lines()
        self._refresh_invoice_lines()
        self._saved_snapshot = self._current_snapshot()

    # ==================================================
    # UI
    # ==================================================

    def _build_ui(self) -> None:
        toolbar = ttk.Frame(self)
        toolbar.pack(fill=tk.X, pady=(0, 12))
        ttk.Button(toolbar, text="New Invoice", command=self._new_invoice).pack(side=tk.LEFT)
        ttk.Button(toolbar, text="Open...", command=self._open_invoice).pack(side=tk.LEFT, padx=(8, 0))
        SaveButton(toolbar, text="Save", command=self._save_invoice).pack(side=tk.LEFT, padx=(8, 0))
        self.delete_invoice_button = ttk.Button(
            toolbar, text="Delete Invoice...", command=self._delete_invoice, state=tk.DISABLED,
        )
        self.delete_invoice_button.pack(side=tk.LEFT, padx=(8, 0))
        self.file_label = ttk.Label(toolbar, text="(unsaved invoice)", style="Hint.TLabel")
        self.file_label.pack(side=tk.RIGHT, padx=(0, 12))
        reports = ttk.Frame(self)
        reports.pack(fill=tk.X, pady=(0, 12))
        ttk.Button(reports, text="Generate Invoice", command=self._generate_report).pack(side=tk.LEFT)
        ttk.Button(reports, text="Packing Labels...", command=self._generate_packing_labels).pack(
            side=tk.LEFT, padx=(8, 0)
        )
        ttk.Button(reports, text="Gather Documents...", command=self._gather_documents).pack(
            side=tk.LEFT, padx=(8, 0)
        )
        self.closeout_job_button = ttk.Button(
            reports, text="Open Closeout Job...", command=self._open_closeout_job,
        )

        header = ttk.LabelFrame(self, text="Invoice Info", padding=12)
        header.pack(fill=tk.X, pady=(0, 12))
        header.columnconfigure(1, weight=1)
        header.columnconfigure(3, weight=1)

        self.invoice_number_var = tk.StringVar()
        self.date_var = tk.StringVar()
        self.customer_var = tk.StringVar()
        self.customer_po_var = tk.StringVar()
        self.terms_var = tk.StringVar()
        self.attn_var = tk.StringVar()

        ttk.Label(header, text="Invoice #").grid(row=0, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        self.invoice_search = SearchField(
            header, textvariable=self.invoice_number_var, width=22,
            search=RecordSearch(
                lambda: self._store.list_summaries(), value_key="invoice_number",
                label_keys=("invoice_number", "customer", "display_po_number", "date"),
            ),
            on_pick=lambda result: self.open_invoice_id(result.id),
        )
        self.invoice_search.grid(
            row=0, column=1, sticky=tk.W, padx=(0, 24), pady=4
        )
        ttk.Label(header, text="Date").grid(row=0, column=2, sticky=tk.W, padx=(0, 8), pady=4)
        date_entry_frame = ttk.Frame(header)
        date_entry_frame.grid(row=0, column=3, sticky=tk.W, pady=4)
        ttk.Entry(date_entry_frame, textvariable=self.date_var, width=16).pack(side=tk.LEFT)
        ttk.Button(date_entry_frame, text="Choose...", command=self._choose_date).pack(side=tk.LEFT, padx=(6, 0))

        ttk.Label(header, text="Customer").grid(row=1, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        ttk.Entry(header, textvariable=self.customer_var, width=28, state="readonly").grid(
            row=1, column=1, sticky=tk.EW, padx=(0, 24), pady=4
        )
        ttk.Label(header, text="Customer PO #").grid(row=1, column=2, sticky=tk.W, padx=(0, 8), pady=4)
        self.customer_po_entry = ttk.Entry(
            header, textvariable=self.customer_po_var, width=22, state="readonly",
        )
        self.customer_po_entry.grid(
            row=1, column=3, sticky=tk.W, pady=4
        )

        ttk.Label(header, text="Terms").grid(row=2, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        ttk.Entry(header, textvariable=self.terms_var, width=22).grid(row=2, column=1, sticky=tk.W, pady=4)
        ttk.Button(header, text="Select PO...", command=self._select_po).grid(
            row=2, column=2, sticky=tk.E, padx=(0, 8), pady=4
        )
        self.po_label = ttk.Label(header, text="No purchase order selected.", style="Hint.TLabel")
        self.po_label.grid(row=2, column=3, sticky=tk.W, pady=4)

        scan_frame = ttk.Frame(header)
        scan_frame.grid(row=7, column=0, columnspan=4, sticky=tk.EW, pady=(8, 0))
        scan_frame.columnconfigure(1, weight=1)
        ttk.Label(scan_frame, text="Scan Traveler").grid(row=0, column=0, padx=(0, 8))
        self.traveler_scan_var = tk.StringVar(self)
        self.traveler_scan_entry = ttk.Entry(scan_frame, textvariable=self.traveler_scan_var)
        self.traveler_scan_entry.grid(row=0, column=1, sticky=tk.EW)
        for key in ("<Return>", "<KP_Enter>"):
            self.traveler_scan_entry.bind(key, self._scan_traveler)
        ttk.Button(scan_frame, text="Use Traveler", command=self._scan_traveler).grid(
            row=0, column=2, padx=(8, 0),
        )
        self.traveler_scan_status = tk.StringVar(self, value="Scan a traveler QR to load its PO and select its line.")
        ttk.Label(scan_frame, textvariable=self.traveler_scan_status, style="Hint.TLabel",
                  wraplength=750).grid(row=1, column=1, columnspan=2, sticky=tk.W, pady=(3, 0))

        ttk.Label(header, text="Due").grid(row=3, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        self.due_label = ttk.Label(header, text="")
        self.due_label.grid(row=3, column=1, sticky=tk.W, pady=4)
        ttk.Label(header, text="Paid").grid(row=3, column=2, sticky=tk.W, padx=(0, 8), pady=4)
        paid_frame = ttk.Frame(header)
        paid_frame.grid(row=3, column=3, sticky=tk.W, pady=4)
        self.paid_label = ttk.Label(paid_frame, text="Not paid", width=12)
        self.paid_label.pack(side=tk.LEFT)
        ttk.Button(paid_frame, text="Mark Paid...", command=self._mark_paid).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(paid_frame, text="Clear Paid", command=self._clear_paid).pack(side=tk.LEFT, padx=(6, 0))
        self.date_var.trace_add("write", lambda *_args: self._update_due_label())
        self.terms_var.trace_add("write", lambda *_args: self._update_due_label())

        ttk.Label(header, text="Attn").grid(row=4, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        ttk.Entry(header, textvariable=self.attn_var, width=40).grid(
            row=4, column=1, columnspan=3, sticky=tk.W, pady=4
        )

        self.address_hint_label = ttk.Label(header, text="", style="Hint.TLabel", wraplength=760, justify=tk.LEFT)
        self.address_hint_label.grid(row=5, column=0, columnspan=4, sticky=tk.W, pady=(4, 0))
        payment_record = ttk.Frame(header)
        payment_record.grid(row=6, column=0, columnspan=4, sticky="ew", pady=(4, 0))
        self.payment_record_label = ttk.Label(payment_record, text="", wraplength=600)
        self.payment_record_label.pack(side=tk.LEFT)
        self.open_payment_button = ttk.Button(
            payment_record, text="Open Payment Document", command=self._open_payment_document,
        )
        self.open_payment_button.pack(side=tk.LEFT, padx=(8, 0))

        po_lines_frame = ttk.LabelFrame(self, text="Purchase Order Lines", padding=12)
        po_lines_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 12))
        po_lines_frame.columnconfigure(0, weight=1)
        po_lines_frame.rowconfigure(0, weight=1)

        po_columns = ("part_number", "revision", "ordered", "already_invoiced", "remaining")
        self.po_lines_tree = ttk.Treeview(
            po_lines_frame, columns=po_columns, show="headings", height=6, selectmode="browse"
        )
        po_headings = {
            "part_number": "Part #",
            "revision": "Revision",
            "ordered": "Ordered",
            "already_invoiced": "Already Invoiced",
            "remaining": "Remaining",
        }
        for column in po_columns:
            self.po_lines_tree.heading(column, text=po_headings[column])
            self.po_lines_tree.column(column, width=140, minwidth=80, anchor=tk.CENTER)
        po_lines_scrollbar = ttk.Scrollbar(po_lines_frame, orient=tk.VERTICAL, command=self.po_lines_tree.yview)
        self.po_lines_tree.configure(yscrollcommand=po_lines_scrollbar.set)
        self.po_lines_tree.grid(row=0, column=0, sticky="nsew")
        po_lines_scrollbar.grid(row=0, column=1, sticky="ns")
        self.po_lines_tree.bind("<<TreeviewSelect>>", self._on_po_line_select)

        add_row = ttk.Frame(po_lines_frame)
        add_row.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Label(add_row, text="Qty to Invoice").pack(side=tk.LEFT)
        self.invoice_quantity_var = tk.StringVar()
        ttk.Entry(add_row, textvariable=self.invoice_quantity_var, width=10).pack(side=tk.LEFT, padx=(8, 12))
        ttk.Button(add_row, text="Add to Invoice", command=self._add_to_invoice).pack(side=tk.LEFT)

        lines_frame = ttk.LabelFrame(self, text="Invoice Lines", padding=12)
        lines_frame.pack(fill=tk.BOTH, expand=True)
        self.lines_frame = lines_frame
        lines_frame.columnconfigure(0, weight=1)
        lines_frame.rowconfigure(0, weight=1)

        line_columns = ("part_number", "revision", "quantity_invoiced", "quantity_shipped", "price_each", "extended_price")
        self.invoice_lines_tree = ttk.Treeview(
            lines_frame, columns=line_columns, show="headings", height=8, selectmode="browse"
        )
        line_headings = {
            "part_number": "Part #",
            "revision": "Revision",
            "quantity_invoiced": "Qty Invoiced",
            "quantity_shipped": "Qty Shipped",
            "price_each": "Price Each",
            "extended_price": "Ext Price",
        }
        for column in line_columns:
            self.invoice_lines_tree.heading(column, text=line_headings[column])
            self.invoice_lines_tree.column(column, width=130, minwidth=80, anchor=tk.CENTER)
        lines_scrollbar = ttk.Scrollbar(lines_frame, orient=tk.VERTICAL, command=self.invoice_lines_tree.yview)
        self.invoice_lines_tree.configure(yscrollcommand=lines_scrollbar.set)
        self.invoice_lines_tree.grid(row=0, column=0, sticky="nsew")
        lines_scrollbar.grid(row=0, column=1, sticky="ns")

        lines_buttons = ttk.Frame(lines_frame)
        lines_buttons.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Button(lines_buttons, text="Remove", command=self._remove_invoice_line).pack(side=tk.LEFT)
        ttk.Button(
            lines_buttons, text="Edit Qty Shipped...", command=self._edit_quantity_shipped
        ).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(
            lines_buttons, text="Edit Price Each...", command=self._edit_price_each
        ).pack(side=tk.LEFT, padx=(8, 0))
        self.total_label = ttk.Label(lines_buttons, text="Total: $0.00")
        self.total_label.pack(side=tk.RIGHT)

    # ==================================================
    # Header <-> model sync
    # ==================================================

    def _read_header_into_invoice(self) -> None:
        self.invoice.date = self.date_var.get().strip()
        self.invoice.terms = self.terms_var.get().strip() or DEFAULT_TERMS
        self.invoice.attn = self.attn_var.get().strip()

    def _write_header_from_invoice(self) -> None:
        self.invoice_number_var.set(self.invoice.invoice_number or "(assigned on save)")
        self.date_var.set(self.invoice.date or default_invoice_date())
        self.customer_var.set(self.invoice.customer)
        self.customer_po_var.set(self.invoice.customer_po_number)
        self.terms_var.set(self.invoice.terms or DEFAULT_TERMS)
        self.attn_var.set(self.invoice.attn)
        if self._purchase_order is not None:
            self.po_label.configure(text=f"{self._purchase_order.display_number} ({self._purchase_order.customer})")
        else:
            self.po_label.configure(text="No purchase order selected.")
        self._update_address_hint()
        self._update_due_label()
        self._update_payment_labels()

    def _update_payment_labels(self) -> None:
        self.paid_label.configure(text=self.invoice.paid_date or "Not paid")
        details = [self.invoice.payment_method] if self.invoice.payment_method else []
        if self.invoice.payment_document:
            details.append(f"Document: {Path(self.invoice.payment_document).name}")
        self.payment_record_label.configure(text="Payment: " + " | ".join(details) if details else "")
        self.open_payment_button.configure(state="normal" if self.invoice.payment_document else "disabled")

    def _open_payment_document(self) -> None:
        if not self._lookup_selection_valid():
            return
        open_payment_document(self, self.invoice.payment_document)

    def _update_due_label(self) -> None:
        due = invoice_due_date(self.date_var.get(), self.terms_var.get())
        self.due_label.configure(text=due or "? (terms have no day count)")

    def _mark_paid(self) -> None:
        if not self._lookup_selection_valid():
            return
        if self.current_invoice_id is None:
            messagebox.showinfo("Mark Paid", "Save this invoice before marking it paid.", parent=self)
            return
        try:
            invoice = self._store.load(self.current_invoice_id)
            if invoice is None:
                raise DatabaseError("The invoice no longer exists in this database.")
            dialog = PaymentDialog(self, [invoice], store=self._store)
        except (DatabaseError, OSError, ValueError) as error:
            messagebox.showerror("Customer Payment", str(error), parent=self)
            return
        if dialog.saved:
            self.invoice.paid_date = invoice.paid_date
            self.invoice.payment_method = invoice.payment_method
            self.invoice.payment_document = invoice.payment_document
            self._update_payment_labels()

    def _clear_paid(self) -> None:
        if not self._lookup_selection_valid():
            return
        if self.current_invoice_id is None or not self.invoice.paid_date:
            return
        if messagebox.askyesno(
            "Clear Paid",
            "Mark this invoice as not paid and clear its payment method/document link?\n"
            "The document file itself will not be deleted.",
            parent=self,
        ):
            self._set_paid_date("")

    def _set_paid_date(self, paid_date: str) -> None:
        if not self._lookup_selection_valid():
            return
        try:
            self._store.set_paid_date(
                self.current_invoice_id,
                paid_date,
                expected=(self.invoice.paid_date, self.invoice.payment_method, self.invoice.payment_document),
            )
        except StalePaymentError as error:
            messagebox.showerror("Mark Paid", str(error), parent=self)
            latest = self._store.load(self.current_invoice_id)
            if latest is not None:
                self.invoice.paid_date = latest.paid_date
                self.invoice.payment_method = latest.payment_method
                self.invoice.payment_document = latest.payment_document
                self._update_payment_labels()
            return
        except (DatabaseError, OSError, ValueError) as error:
            messagebox.showerror("Mark Paid", f"Could not update paid date:\n{error}", parent=self)
            return
        self.invoice.paid_date = paid_date
        if not paid_date:
            self.invoice.payment_method = ""
            self.invoice.payment_document = ""
        self._update_payment_labels()

    def _update_address_hint(self) -> None:
        if not self.invoice.customer:
            self.address_hint_label.configure(text="")
        elif self._bill_to_customer is None:
            self.address_hint_label.configure(
                text=(
                    f"No Contact Registry record found for \"{self.invoice.customer}\" - "
                    "Bill To/Ship To will print the name only, with no address."
                )
            )
        else:
            self.address_hint_label.configure(text="")

    def _choose_date(self) -> None:
        _DatePicker(self, self.date_var.get(), self.date_var.set, title="Choose Invoice Date")

    # ==================================================
    # Purchase order selection / lines
    # ==================================================

    def _scan_traveler(self, _event=None):
        lookups = po_review if self._traveler_lookups is None else self._traveler_lookups
        top_level_job = None if self._traveler_lookups is None else self._traveler_lookups.top_level_job
        try:
            identity = traveler_id_from_scan(self.traveler_scan_var.get())
            job, _traveler = lookups.require_current(identity)
            po_review.require_invoiceable(job, top_level_job=top_level_job)
            version = lookups.source_version(job.purchase_order_id, job.purchase_order_line_item_id)
            if job.purchase_order_line_item_id in self._purchase_order_store.closed_line_ids():
                raise ValueError("This PO line is closed. Reopen it before starting another invoice.")
            if not self._confirm_discard_changes("Scan Traveler"):
                self.traveler_scan_status.set("Scan canceled; current invoice retained.")
                return "break"
            job, _traveler = lookups.require_current(identity)
            po_review.require_invoiceable(job, top_level_job=top_level_job)
            order, line = lookups.load_line(job.purchase_order_id, job.purchase_order_line_item_id)
            if (lookups.source_version(order.entity_id, line.entity_id) != version
                    or line.entity_id in self._purchase_order_store.closed_line_ids()):
                raise ValueError("The PO or traveler changed during the scan. Scan again.")
            self._reset_invoice()
            self._use_purchase_order(order)
            self.po_lines_tree.selection_set(line.entity_id)
            self.po_lines_tree.focus(line.entity_id)
            self.po_lines_tree.see(line.entity_id)
            self._on_po_line_select()
            self.traveler_scan_var.set("")
            self.traveler_scan_status.set(
                f"Loaded PO {order.display_number} | {line.part_number} Rev {line.revision}. "
                "Review remaining quantity, then Add to Invoice."
            )
        except (DatabaseError, OSError, RuntimeError, ValueError) as error:
            self.traveler_scan_status.set(str(error))
            messagebox.showerror("Scan Traveler", str(error), parent=self)
        return "break"

    def _select_po(self) -> None:
        try:
            records = [row for row in self._purchase_order_store.list_summaries(exclude_fully_closed=True)
                       if row["order_type"] != "Blanket"]
        except (RuntimeError, OSError) as error:
            messagebox.showerror(
                "Select Purchase Order", f"Could not list purchase orders:\n{error}", parent=self
            )
            return
        po_id = _RecordPicker(
            self,
            "Select Purchase Order",
            records,
            (
                ("display_number", "PO / Release", 170),
                ("customer", "Customer", 200),
                ("date_received", "Date Received", 140),
                ("updated_at", "Last Saved", 170),
            ),
            search_keys=("display_number", "po_number", "customer"),
            search_label="Search (PO # or Customer):",
            action_label="Select",
        ).result
        if po_id is None:
            return
        current = self._purchase_order
        if current is not None and po_id != current.entity_id and (
            self.invoice.line_items or self.current_invoice_id
        ):
            unsaved = self._current_snapshot() != self._saved_snapshot
            if not messagebox.askyesno(
                "Select Purchase Order",
                f"This invoice already bills PO {current.display_number}, and an invoice can bill only "
                "one PO.\n\nStart a new invoice for the selected PO instead?"
                + ("\n\nUnsaved changes to this invoice will be lost." if unsaved
                   else "\n\nThe saved invoice is not changed."),
                parent=self,
            ):
                return
            self._reset_invoice()
        self._pick_po_id(po_id)

    def _pick_po_id(self, po_id: str) -> bool:
        try:
            purchase_order = self._purchase_order_store.load(po_id)
            if purchase_order is None:
                raise RuntimeError("The selected purchase order no longer exists in this database.")
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror(
                "Select Purchase Order", f"Could not load purchase order:\n{error}", parent=self
            )
            return False
        if purchase_order.order_type == "Blanket":
            messagebox.showerror("Select Purchase Order", "Select a linked Release, not the Blanket commitment.", parent=self)
            return False
        self._use_purchase_order(purchase_order)
        return True

    def _use_purchase_order(self, purchase_order: PurchaseOrder) -> None:
        if purchase_order.order_type == "Blanket":
            messagebox.showerror("Select Purchase Order", "Select a linked Release, not the Blanket commitment.", parent=self)
            return
        # Keep what's typed in the header (it's only read into the invoice on save otherwise).
        self._read_header_into_invoice()
        self._purchase_order = purchase_order
        self.invoice.purchase_order_id = purchase_order.entity_id
        self.invoice.customer = purchase_order.customer
        self.invoice.customer_po_number = purchase_order.po_number
        try:
            self._bill_to_customer = self._customer_store.for_record(
                "purchase_orders", purchase_order.entity_id, purchase_order.customer
            )
        except (RuntimeError, OSError):
            self._bill_to_customer = None
        if self.current_invoice_id is None and self._bill_to_customer is not None:
            if self._bill_to_customer.default_terms:
                self.invoice.terms = self._bill_to_customer.default_terms
            self.invoice.attn = self._bill_to_customer.attn_text()
        elif self.current_invoice_id is None:
            self.invoice.attn = ""
        self._write_header_from_invoice()
        self._refresh_po_lines()

    def _pending_quantity_for_line(self, purchase_order_line_item_id: str) -> int:
        """Quantity already staged for this PO line on the invoice currently being edited (not
        yet saved), so remaining-to-invoice stays accurate as lines are added/removed/resaved."""
        return sum(
            line.quantity_invoiced
            for line in self.invoice.line_items
            if line.purchase_order_line_item_id == purchase_order_line_item_id
        )

    def _remaining_for_line(self, line: PurchaseOrderLineItem) -> tuple[int, int]:
        """Return ``(already_invoiced, remaining)`` for one PO line, combining what's saved in
        other invoices with what's staged (but not yet saved) on this one."""
        already = self._store.quantity_invoiced_for_line(
            line.entity_id, exclude_invoice_id=self.current_invoice_id or ""
        )
        already += self._pending_quantity_for_line(line.entity_id)
        return already, max(line.quantity - already, 0)

    def _refresh_po_lines(self) -> None:
        self.po_lines_tree.delete(*self.po_lines_tree.get_children())
        if self._purchase_order is None:
            return
        for line in self._purchase_order.line_items:
            already, remaining = self._remaining_for_line(line)
            self.po_lines_tree.insert(
                "",
                tk.END,
                iid=line.entity_id,
                values=(line.part_number, line.revision, line.quantity, already, remaining),
            )

    def _on_po_line_select(self, _event=None) -> None:
        selection = self.po_lines_tree.selection()
        if not selection or self._purchase_order is None:
            return
        line = self._line_by_id(selection[0])
        if line is None:
            return
        _already, remaining = self._remaining_for_line(line)
        self.invoice_quantity_var.set(str(remaining))

    def _line_by_id(self, line_id: str) -> PurchaseOrderLineItem | None:
        if self._purchase_order is None:
            return None
        return next((l for l in self._purchase_order.line_items if l.entity_id == line_id), None)

    def _add_to_invoice(self) -> None:
        if not self._lookup_selection_valid() or self._refuse_closeout_edit("Add to Invoice"):
            return
        if self._purchase_order is None:
            messagebox.showinfo("Add to Invoice", "Select a Purchase Order first.", parent=self)
            return
        selection = self.po_lines_tree.selection()
        if not selection:
            messagebox.showinfo("Add to Invoice", "Select a PO line first.", parent=self)
            return
        line = self._line_by_id(selection[0])
        if line is None:
            return
        try:
            closed = line.entity_id in self._purchase_order_store.closed_line_ids()
        except (DatabaseError, RuntimeError, OSError) as error:
            messagebox.showerror("Add to Invoice", f"Could not check the PO line:\n{error}", parent=self)
            return
        if closed:
            messagebox.showerror(
                "Add to Invoice",
                f"{line.part_number} on PO {self._purchase_order.display_number} is closed on the Master "
                "Schedule. Reopen it there (Reopen Line) before invoicing more of it.",
                parent=self,
            )
            return
        try:
            quantity = _to_int(self.invoice_quantity_var.get(), "Qty to Invoice")
        except ValueError as error:
            messagebox.showerror("Add to Invoice", str(error), parent=self)
            return
        _already, remaining = self._remaining_for_line(line)
        if quantity > remaining:
            messagebox.showerror(
                "Add to Invoice", f"Only {remaining} remaining to invoice on this line.", parent=self
            )
            return

        price_each = line.unit_price
        if price_each is None:
            try:
                match = self._quote_store.find_line_item(
                    self._purchase_order.customer, line.part_number, line.revision, line.quantity
                )
            except (RuntimeError, OSError) as error:
                messagebox.showerror("Add to Invoice", f"Could not look up quoted price:\n{error}", parent=self)
                return
            if match is None:
                price_each = self._price_non_quoted_line(line)
                if price_each is None:
                    return
            else:
                price_each = match["price_each"]

        self.invoice.add_line_item(
            line.entity_id, line.part_number, line.revision, quantity, price_each
        )
        self._refresh_invoice_lines()
        self._refresh_po_lines()

    def _price_non_quoted_line(self, line: PurchaseOrderLineItem) -> float | None:
        """Price a PO line whose ordered quantity has no saved quote line, via the cut-down
        pricing popup (see ``pricing`` module docstring). Returns ``None`` if cancelled or no
        cost basis exists."""
        assert self._purchase_order is not None
        customer = self._purchase_order.customer
        try:
            basis = find_pricing_basis(
                customer,
                line.part_number,
                line.revision,
                quote_store=self._quote_store,
                part_store=self._part_build_store,
                rates=self._operation_rates,
            )
            rounding_increment = self._quote_settings_store.get_rounding_increment()
        except (DatabaseError, RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Add to Invoice", f"Could not look up a cost basis:\n{error}", parent=self)
            return None
        if basis is None:
            messagebox.showerror(
                "Add to Invoice",
                f"No saved Quote or Part Build found for {line.part_number} "
                f"(Rev {line.revision or '-'}).\n\n"
                "Build this part in Part Builder (or quote it in Quote Builder) before invoicing it.",
                parent=self,
            )
            return None
        result = _NonQuotedPriceDialog(self, customer, line, basis, rounding_increment).result
        return None if result is None else result[1]

    # ==================================================
    # Invoice lines
    # ==================================================

    def _refresh_invoice_lines(self) -> None:
        self.delete_invoice_button.configure(
            state=tk.NORMAL if self.current_invoice_id is not None else tk.DISABLED,
        )
        if self._closeout_rows and self.invoice.line_items and self.on_open_job is not None:
            self.closeout_job_button.pack(side=tk.LEFT, padx=(8, 0))
        else:
            self.closeout_job_button.pack_forget()
        self.lines_frame.configure(
            text="Invoice Lines - Blanket Closeout (lines are fixed; date, terms and Attn can change)"
            if self._closeout_rows else "Invoice Lines"
        )
        self.invoice_lines_tree.delete(*self.invoice_lines_tree.get_children())
        for line in self.invoice.line_items:
            self.invoice_lines_tree.insert(
                "",
                tk.END,
                iid=line.entity_id,
                values=(
                    line.part_number,
                    line.revision,
                    line.quantity_invoiced,
                    line.quantity_shipped,
                    f"{line.price_each:.2f}",
                    f"{line.extended_price:.2f}",
                ),
            )
        self.total_label.configure(text=f"Total: ${self.invoice.total:,.2f}")

    def _open_closeout_job(self) -> None:
        if not self._closeout_rows or self.on_open_job is None or not self.invoice.line_items:
            return
        selection = self.invoice_lines_tree.selection()
        identity = selection[0] if selection else ""
        if not identity and len(self.invoice.line_items) == 1:
            identity = self.invoice.line_items[0].entity_id
        if not identity:
            identity = _RecordPicker(
                self, "Choose Closeout Job",
                [dict(id=line.entity_id, part_number=line.part_number, revision=line.revision,
                      quantity=line.quantity_invoiced) for line in self.invoice.line_items],
                (("part_number", "Part #", 180), ("revision", "Rev", 80), ("quantity", "Closeout Qty", 110)),
            ).result
        line = next((item for item in self.invoice.line_items if item.entity_id == identity), None)
        if line is None:
            return
        try:
            self.on_open_job(self.invoice.purchase_order_id, line.purchase_order_line_item_id)
        except (DatabaseError, RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Closeout Job", str(error), parent=self)

    def _refuse_closeout_edit(self, title: str) -> bool:
        """True (after telling the user) when the open invoice is a blanket closeout."""
        if not self._closeout_rows:
            return False
        messagebox.showinfo(
            title,
            "This is a blanket closeout invoice. Its lines bill what was left on the blanket and can't be "
            "changed here; only the date, terms and Attn can.\n\n"
            "To bill a release, click New Invoice and select the release.",
            parent=self,
        )
        return True

    def _remove_invoice_line(self) -> None:
        if not self._lookup_selection_valid() or self._refuse_closeout_edit("Remove Line"):
            return
        selection = self.invoice_lines_tree.selection()
        if not selection:
            messagebox.showinfo("Remove Line", "Select an invoice line first.", parent=self)
            return
        self.invoice.line_items = [
            line for line in self.invoice.line_items if line.entity_id != selection[0]
        ]
        self._refresh_invoice_lines()
        self._refresh_po_lines()

    def _edit_price_each(self) -> None:
        if not self._lookup_selection_valid() or self._refuse_closeout_edit("Edit Price Each"):
            return
        selection = self.invoice_lines_tree.selection()
        if not selection:
            messagebox.showinfo("Edit Price Each", "Select an invoice line first.", parent=self)
            return
        line = next((item for item in self.invoice.line_items if item.entity_id == selection[0]), None)
        if line is None:
            return
        price = simpledialog.askfloat(
            "Edit Price Each",
            f"Agreed unit price for {line.part_number} (Rev {line.revision or '-'}):\n\n"
            "Changes this invoice line only, not the quote or default pricing.",
            initialvalue=line.price_each,
            parent=self,
        )
        if price is None:
            return
        try:
            line.set_price_each(price)
        except ValueError as error:
            messagebox.showerror("Edit Price Each", str(error), parent=self)
            return
        self._refresh_invoice_lines()
        self.invoice_lines_tree.selection_set(line.entity_id)
        self.invoice_lines_tree.see(line.entity_id)

    def _edit_quantity_shipped(self) -> None:
        if not self._lookup_selection_valid() or self._refuse_closeout_edit("Edit Qty Shipped"):
            return
        selection = self.invoice_lines_tree.selection()
        if not selection:
            messagebox.showinfo("Edit Qty Shipped", "Select an invoice line first.", parent=self)
            return
        line = next((l for l in self.invoice.line_items if l.entity_id == selection[0]), None)
        if line is None:
            return
        new_value = simpledialog.askinteger(
            "Edit Qty Shipped",
            f"Quantity shipped for {line.part_number}:",
            initialvalue=line.quantity_shipped,
            minvalue=1,
            maxvalue=line.quantity_invoiced,
            parent=self,
        )
        if new_value is None:
            return
        if new_value <= 0:
            messagebox.showerror("Edit Qty Shipped", "Quantity shipped must be greater than zero.", parent=self)
            return
        line.quantity_shipped = new_value
        self._refresh_invoice_lines()

    # ==================================================
    # New / Open / Save
    # ==================================================

    def _invoice_label(self) -> str:
        return f"{self.invoice.invoice_number or '(unsaved invoice)'} [{self.invoice.entity_id[:8]}]"

    def _new_invoice(self) -> None:
        if not self._confirm_discard_changes("New Invoice"):
            return
        self._reset_invoice()

    def _reset_invoice(self) -> None:
        self.invoice = Invoice()
        self.current_invoice_id = None
        self._purchase_order = None
        self._bill_to_customer = None
        self._closeout_rows = []
        self.traveler_scan_var.set("")
        self.traveler_scan_status.set("Scan a traveler QR to load its PO and select its line.")
        self.file_label.configure(text="(unsaved invoice)")
        self._write_header_from_invoice()
        self._refresh_po_lines()
        self._refresh_invoice_lines()
        self._saved_snapshot = self._current_snapshot()

    def _current_snapshot(self) -> dict:
        self._read_header_into_invoice()
        return {
            "invoice": jsonable(self.invoice),
            "purchase_order_id": self._purchase_order.entity_id if self._purchase_order else "",
            "invoice_quantity": self.invoice_quantity_var.get().strip(),
        }

    def _confirm_discard_changes(self, title: str) -> bool:
        if self._current_snapshot() == self._saved_snapshot:
            return True
        return confirm_unsaved_changes(
            self, title, "invoice", self._save_invoice, lambda: self._current_snapshot() == self._saved_snapshot
        )

    def start_invoice_for_po_line(self, purchase_order_id: str, line_id: str) -> bool:
        """Start a new invoice on ``purchase_order_id`` with ``line_id`` selected, ready to add.

        Used by Master Schedule's "Open in Invoice Builder..." to jump straight here. Returns False
        if the user keeps the invoice they were working on, or the PO can't be loaded.
        """
        if not self._confirm_discard_changes("Open in Invoice Builder"):
            return False
        try:
            purchase_order = self._purchase_order_store.load(purchase_order_id)
            if purchase_order is None:
                raise RuntimeError("The purchase order no longer exists in this database.")
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Open in Invoice Builder", f"Could not load purchase order:\n{error}", parent=self)
            return False
        self._reset_invoice()
        self._use_purchase_order(purchase_order)
        if self.po_lines_tree.exists(line_id):
            self.po_lines_tree.selection_set(line_id)
            self.po_lines_tree.focus(line_id)
            self.po_lines_tree.see(line_id)
            # Fill Qty to Invoice now rather than waiting for the <<TreeviewSelect>> event.
            self._on_po_line_select()
        return True

    def _open_invoice(self) -> None:
        try:
            records = self._store.list_summaries()
        except (RuntimeError, OSError) as error:
            messagebox.showerror("Open Invoice", f"Could not list invoices:\n{error}", parent=self)
            return
        entity_id = _RecordPicker(
            self,
            "Open Invoice",
            records,
            (
                ("invoice_number", "Invoice #", 140),
                ("date", "Date", 110),
                ("customer", "Customer", 200),
                ("display_po_number", "PO / Release", 170),
                ("updated_at", "Last Saved", 170),
            ),
            search_keys=("invoice_number", "customer", "display_po_number", "customer_po_number"),
            search_label="Search (Invoice #, Customer, or Customer PO #):",
            action_label="Open",
        ).result
        if entity_id is None:
            return
        self.open_invoice_id(entity_id)

    def _session_variables(self) -> dict[str, tk.Variable]:
        return {
            "invoice_number": self.invoice_number_var,
            "date": self.date_var,
            "customer": self.customer_var,
            "customer_po": self.customer_po_var,
            "terms": self.terms_var,
            "attn": self.attn_var,
            "invoice_quantity": self.invoice_quantity_var,
        }

    # Session timeout (qms_common.session.SessionParticipant)
    session_key = "invoicing.invoice"

    def has_unsaved_changes(self) -> bool:
        return self._current_snapshot() != self._saved_snapshot

    def session_title(self) -> str:
        number = self.invoice.invoice_number or self.invoice_number_var.get().strip()
        customer = self.customer_var.get().strip() or self.invoice.customer or "new invoice"
        return f"Invoice - {number or customer}"

    def session_save(self) -> None:
        # A paid invoice is only changed with the user's confirmation, so a timeout keeps a draft instead.
        if self.invoice.paid_date:
            return
        self._save_invoice()

    def session_draft(self) -> dict:
        return {
            "entity_id": self.current_invoice_id,
            "invoice": jsonable(self.invoice),
            "purchase_order_id": self._purchase_order.entity_id if self._purchase_order else "",
            "purchase_order": jsonable(self._purchase_order) if self._purchase_order else None,
            "fields": read_variables(self._session_variables()),
        }

    def session_restore(self, draft: dict) -> None:
        data = dict(draft.get("invoice", {}))
        lines = [InvoiceLineItem(**line) for line in data.pop("line_items", [])]
        self.invoice = Invoice(**data, line_items=lines) if data else Invoice()
        self.current_invoice_id = draft.get("entity_id") or None
        self._purchase_order = None
        purchase_order_id = draft.get("purchase_order_id") or self.invoice.purchase_order_id
        if purchase_order_id:
            try:
                self._purchase_order = self._purchase_order_store.load(purchase_order_id)
            except (RuntimeError, OSError, ValueError):
                self._purchase_order = None
        if self._purchase_order is None and draft.get("purchase_order"):
            po_data = dict(draft["purchase_order"])
            po_lines = [PurchaseOrderLineItem(**line) for line in po_data.pop("line_items", [])]
            self._purchase_order = PurchaseOrder(**po_data, line_items=po_lines)
        try:
            self._bill_to_customer = self._customer_store.for_record(
                "invoices", self.current_invoice_id or "", self.invoice.customer
            )
        except (RuntimeError, OSError):
            self._bill_to_customer = None
        try:
            self._closeout_rows = self._store.closeout_rows(self.current_invoice_id) if self.current_invoice_id else []
        except (DatabaseError, RuntimeError, OSError):
            self._closeout_rows = []
        self.file_label.configure(text=self._invoice_label() if self.current_invoice_id else "(unsaved invoice)")
        self._write_header_from_invoice()
        write_variables(self._session_variables(), draft.get("fields", {}))
        self._refresh_po_lines()
        self._refresh_invoice_lines()
        self.file_label.configure(text="Recovered draft - check it, then Save")
        self._saved_snapshot = None

    def open_invoice_id(self, entity_id: str) -> bool:
        """Open a saved invoice for source drill-down without losing unsaved edits."""
        if not self._confirm_discard_changes("Open Invoice"):
            return False
        try:
            invoice = self._store.load(entity_id)
            if invoice is None:
                raise RuntimeError("The selected invoice no longer exists in this database.")
            purchase_order = self._purchase_order_store.load(invoice.purchase_order_id) if invoice.purchase_order_id else None
            customer = self._customer_store.for_record("invoices", invoice.entity_id, invoice.customer)
            closeout_rows = self._store.closeout_rows(invoice.entity_id)
        except (DatabaseError, RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Open Invoice", f"Could not open invoice:\n{error}", parent=self)
            return False

        self.invoice = invoice
        self.current_invoice_id = invoice.entity_id
        self._purchase_order = purchase_order
        self._bill_to_customer = customer
        self._closeout_rows = closeout_rows
        self.file_label.configure(text=self._invoice_label())
        self._write_header_from_invoice()
        self._refresh_po_lines()
        self._refresh_invoice_lines()
        self._saved_snapshot = self._current_snapshot()
        return True

    def _save_invoice(self) -> None:
        self._write_to(as_new=self.current_invoice_id is None)

    def _delete_invoice(self) -> None:
        invoice_id = self.current_invoice_id
        if invoice_id is None or not self._lookup_selection_valid():
            return
        try:
            blockers, version, is_closeout = self._store.deletion_references(invoice_id)
        except (DatabaseError, OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Delete Invoice", str(error), parent=self)
            return
        if blockers:
            messagebox.showerror(
                "Invoice Cannot Be Deleted",
                f"Invoice {self.invoice.invoice_number} is protected:\n\n" + "\n".join(blockers),
                parent=self,
            )
            return
        description = (
            "The blanket closeout jobs will also be removed and the remaining blanket balance reopened. "
            "The blanket PO and its releases will stay."
            if is_closeout else "The invoiced quantities will be released back to their PO lines."
        )
        typed = simpledialog.askstring(
            "Permanently Delete Invoice",
            f"Delete invoice {self.invoice.invoice_number} for {self.invoice.customer}?\n\n"
            f"{description}\n"
            "A recovery snapshot is created first. Invoice PDFs and other document files are NOT deleted.\n"
            "Only continue if this invoice has not been sent to the customer and no goods have shipped.\n"
            + ("Unsaved screen edits will be discarded.\n" if self.has_unsaved_changes() else "")
            + "\nType DELETE to confirm:",
            parent=self,
        )
        if typed != "DELETE":
            return
        try:
            snapshot = self._store.delete_invoice(
                invoice_id,
                version,
                confirmed_unissued_and_unshipped=True,
            )
        except (DatabaseError, OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Delete Invoice", str(error), parent=self)
            return
        invoice_number = self.invoice.invoice_number
        self._reset_invoice()
        messagebox.showinfo(
            "Invoice Deleted",
            f"Invoice {invoice_number} was deleted.\n\nRecovery snapshot:\n{snapshot}\n\n"
            "Document files were kept.",
            parent=self,
        )

    def _write_to(self, as_new: bool = False) -> None:
        if not self._lookup_selection_valid():
            return
        if self._purchase_order is None:
            messagebox.showerror("Save Invoice", "Select a Purchase Order first.", parent=self)
            return
        if not self.invoice.line_items and not self._closeout_rows:
            messagebox.showerror("Save Invoice", "Add at least one line before saving.", parent=self)
            return
        invoice_date = self.date_var.get().strip()
        try:
            parsed_invoice_date = datetime.strptime(invoice_date, "%Y-%m-%d").date()
        except ValueError:
            messagebox.showerror("Save Invoice", "Date must use YYYY-MM-DD format.", parent=self)
            return
        self.date_var.set(parsed_invoice_date.isoformat())
        self._read_header_into_invoice()

        try:
            order = self._purchase_order_store.load(self.invoice.purchase_order_id)
            if order is None:
                raise ValueError("The purchase order no longer exists. Reload it before saving.")
            ordered = {line.entity_id: line.quantity for line in order.line_items}
            quantities: dict[str, int] = {}
            for line in self.invoice.line_items:
                key = line.purchase_order_line_item_id
                if key not in ordered:
                    raise ValueError(
                        f"The PO line for {line.part_number} no longer exists. "
                        "Correct its link before saving this invoice."
                    )
                quantities[key] = quantities.get(key, 0) + line.quantity_invoiced
            for key, quantity in quantities.items():
                billed = self._store.quantity_invoiced_for_line(
                    key, exclude_invoice_id=self.current_invoice_id or "",
                )
                if quantity + billed > ordered[key]:
                    raise ValueError(
                        "These quantities would invoice a PO line more than once or exceed its ordered quantity. "
                        "Open the existing invoice or reduce the quantity; no invoice was saved."
                    )
        except (DatabaseError, OSError, ValueError) as error:
            messagebox.showerror("Save Invoice", str(error), parent=self)
            return

        if as_new or not self.invoice.invoice_number.strip():
            customer_code = (
                self._bill_to_customer.customer_code
                if self._bill_to_customer and self._bill_to_customer.customer_code
                else fallback_customer_code(self.invoice.customer)
            )
            self.invoice.invoice_number = self._store.next_invoice_number(customer_code, parsed_invoice_date)

        attempts = 2 if as_new else 1
        allow_paid = False
        attempt = 0
        while True:
            try:
                self.current_invoice_id = self._store.save(self.invoice, as_new=as_new, allow_paid=allow_paid)
                break
            except PaidInvoiceError as error:
                if allow_paid or not messagebox.askyesno(
                    "Save Invoice",
                    f"{error}\n\nChange this paid invoice anyway? Its paid date and payment record are kept.",
                    icon="warning",
                    parent=self,
                ):
                    return
                allow_paid = True
            except ValueError as error:
                attempt += 1
                if attempt < attempts and "already in use" in str(error):
                    self.invoice.invoice_number = self._store.next_invoice_number(customer_code, parsed_invoice_date)
                    continue
                messagebox.showerror("Save Invoice", f"Could not save invoice:\n{error}", parent=self)
                return
            except (DatabaseError, OSError) as error:
                messagebox.showerror("Save Invoice", f"Could not save invoice:\n{error}", parent=self)
                return
        self._write_header_from_invoice()
        self.file_label.configure(text=self._invoice_label())
        self._saved_snapshot = self._current_snapshot()

    # ==================================================
    # Report
    # ==================================================

    def _lookup_selection_valid(self) -> bool:
        if (
            self.customer_po_var.get() != self.invoice.customer_po_number
            or self.invoice_number_var.get() != (self.invoice.invoice_number or "(assigned on save)")
        ):
            messagebox.showerror(
                "Select a Record",
                "No new record was selected. The current invoice and purchase order numbers will be restored.\n\n"
                "Choose a matching record from the suggestions or use the browse button before continuing. "
                "Invoice numbers are assigned automatically.",
                parent=self,
            )
            self.customer_po_var.set(self.invoice.customer_po_number)
            self.invoice_number_var.set(self.invoice.invoice_number or "(assigned on save)")
            return False
        return True

    def _gather_documents(self) -> None:
        if not self._lookup_selection_valid():
            return
        if not self.invoice.line_items:
            messagebox.showinfo("Gather Documents", self._closeout_rows and (
                "This blanket closeout bills nothing, so there are no part documents to gather."
            ) or "Add at least one invoice line first.", parent=self)
            return
        self._read_header_into_invoice()
        try:
            purchase_order = self._purchase_order_store.load(self.invoice.purchase_order_id)
        except (DatabaseError, OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Gather Documents", str(error), parent=self)
            return
        po_lines = {line.entity_id: line for line in purchase_order.line_items} if purchase_order else {}
        parts = [
            DocumentPart(
                line.part_number, line.revision, line.purchase_order_line_item_id,
                po_lines[line.purchase_order_line_item_id].part_build_id
                if line.purchase_order_line_item_id in po_lines else "",
            )
            for line in self.invoice.line_items
        ]
        gather_documents(
            self, self.invoice.customer, parts, purchase_order_id=self.invoice.purchase_order_id,
            invoices=[self.invoice], label=self.invoice.invoice_number or self.invoice.customer_po_number or "INVOICE",
        )

    def _generate_report(self) -> None:
        if not self._lookup_selection_valid():
            return
        if not self.invoice.line_items and not self._closeout_rows:
            messagebox.showinfo(
                "Generate Invoice", "Add at least one line before generating an invoice PDF.", parent=self
            )
            return
        result = generated_destination(
            self, "Generate Invoice",
            lambda root: ensure_invoices_folder(
                root, self.invoice.customer, self.date_var.get().strip() or date.today(),
            ),
            default_report_filename(self.invoice), extension=".pdf", filetypes=[("PDF Document", "*.pdf")],
        )
        if result is None:
            return
        destination, managed = result
        if not confirm_generated_replacement(self, "Replace Invoice", [destination]):
            return
        try:
            order = self._purchase_order_store.load(self.invoice.purchase_order_id)
            if order is None:
                raise ValueError("The invoice's purchase order no longer exists.")
            report_path = generate_report(self.invoice, self._bill_to_customer, destination,
                                          release_number=order.release_number,
                                          ordered_quantities={line.entity_id: line.quantity
                                                              for line in order.line_items},
                                          closeout=self._closeout_rows or None)
        except (RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Generate Invoice Error", str(error), parent=self)
            return
        complete_generated_files(
            self, "Invoice Generated", [report_path], downloads_subfolder="Open ERP - Invoices",
            erp_message=("ERP copy saved in the customer's invoice folder." if managed else
                         f"Saved at the chosen location (not an ERP copy):\n{report_path}"),
        )

    def _generate_packing_labels(self) -> None:
        if not self._lookup_selection_valid():
            return
        if not self.invoice.line_items:
            messagebox.showinfo("Packing Labels", self._closeout_rows and (
                "This blanket closeout ships nothing, so there are no packing labels to print."
            ) or "Add at least one invoice line first.", parent=self)
            return
        self._read_header_into_invoice()
        try:
            order = self._purchase_order_store.load(self.invoice.purchase_order_id)
            if order is None:
                raise ValueError("The invoice's purchase order no longer exists.")
            result = generated_destination(
                self, "Packing Labels",
                lambda root: ensure_invoices_folder(
                    root, self.invoice.customer, self.date_var.get().strip() or date.today(),
                ),
                Path(default_labels_filename(self.invoice)).with_suffix(".png").name,
                extension=".png", filetypes=[("PNG Label Images", "*.png")],
            )
            if result is None:
                return
            target, managed = result
            if target.suffix.lower() != ".png":
                raise ValueError("Choose a .png filename for packing labels.")
            existing = [path for path in (target.with_suffix(""), target.with_suffix(".pdf")) if path.exists()]
            if existing and not messagebox.askyesno(
                "Replace Packing Labels", "Replace the existing label image set and its gathering PDF?",
                default=messagebox.NO, parent=self,
            ):
                return
            report_path = generate_packing_images(self.invoice, order, target)
        except (DatabaseError, RuntimeError, OSError, ValueError) as error:
            messagebox.showerror("Packing Labels Error", str(error), parent=self)
            return
        try:
            download_path = copy_labels_to_downloads(self.invoice, report_path)
        except (OSError, ValueError) as error:
            messagebox.showerror(
                "Packing Labels - Downloads Copy Failed",
                f"Your labels were saved to:\n{report_path}\n\n"
                f"The additional Downloads copy failed:\n{error}\n\n"
                "The saved labels are still available; do not assume the Downloads copy is current.",
                parent=self,
            )
            return
        show_generated_files(
            self, "Packing Labels Generated", download_path, folder=download_path,
            erp_message=("ERP copies saved in the customer's invoice folder." if managed else
                         f"Saved at the chosen location (not an ERP copy):\n{report_path}"),
            details="One 300-DPI PNG per line and a matching PDF. "
            "Brother QL-800 / DK-2251: select 62 mm continuous roll and 62 mm label length. "
            "Print at Actual Size / 100% (not Fit), with Black/Red mode and cut each page. "
            "For images, import each PNG into P-touch Editor and size it to 62 x 62 mm. "
            "Print one test label first; printer/application settings control color and cutting.",
        )
