"""Invoice additions and UI for the shared part-document gathering workflow."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Iterable
from tkinter import messagebox

from customer_registry.folders import (
    customer_by_name, customer_folder_relative, ensure_customer_folder, ensure_invoices_folder,
)
from job_traveler.document_gathering import collect_documents
from qms_common.database import DatabaseError
from qms_common.document_gathering import DocumentPart
from qms_common.document_store import (
    DOCUMENT_PACKETS_FOLDER, current_document_root, ensure_folder, invoices_folder, sanitize_component,
)
from qms_common.pdf_packet import PdfPacketDialog
from po_builder.folders import ensure_purchase_order_folder_by_id

from .invoice_model import Invoice
from .packing_labels import default_labels_filename
from .report_generator import default_report_filename as invoice_report_filename


def gather_documents(
    parent: tk.Misc, customer: str, parts: Iterable[DocumentPart], *, purchase_order_id: str = "",
    invoices: Iterable[Invoice] = (), label: str = "DOCUMENTS",
) -> None:
    try:
        root = current_document_root()
        invoices = tuple(invoices)
        gathered = collect_documents(root, customer, parts, purchase_order_id)
        for invoice in invoices:
            relative = invoices_folder(
                customer_folder_relative(root, customer_by_name(invoice.customer)), invoice.date,
            )
            folder = root.joinpath(*relative.parts)
            reports = [(default_labels_filename(invoice), "Packing Slips")]
            if invoice.invoice_number.strip():
                reports.append((invoice_report_filename(invoice), "Invoice"))
            for filename, category in reports:
                path = folder / filename
                if path.is_file():
                    if not path.resolve().is_relative_to(root.resolve()):
                        gathered.warnings.append(
                            f"Document outside the ERP document folder was not included:\n{path}"
                        )
                        continue
                    gathered.paths.append(path)
                    gathered.categories[path.resolve()] = category
        documents = gathered.unique_documents()
        if not documents:
            details = "\n\n".join(gathered.warnings)
            messagebox.showwarning(
                "Gather Documents", "No PDFs were found for these parts."
                + (f"\n\n{details}" if details else ""), parent=parent,
            )
            return
        if len(invoices) == 1:
            record_folder = ensure_invoices_folder(root, customer, invoices[0].date)
        elif purchase_order_id:
            record_folder = ensure_purchase_order_folder_by_id(root, purchase_order_id)
        else:
            record_folder = ensure_customer_folder(root, customer_by_name(customer))
        destination = ensure_folder(root, (record_folder.relative_to(root) / DOCUMENT_PACKETS_FOLDER).as_posix())
        PdfPacketDialog(
            parent, documents, initialdir=destination,
            filename=f"{sanitize_component(label)} DOCUMENTS.pdf", warnings=gathered.warnings,
            categories=gathered.categories,
            initially_excluded_paths=gathered.initially_excluded_paths,
        ).show()
    except (DatabaseError, OSError, RuntimeError, ValueError) as error:
        messagebox.showerror("Gather Documents", str(error), parent=parent)
