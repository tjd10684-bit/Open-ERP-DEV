"""Generate invoice outputs and assemble a packet from saved ERP documents."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox

from customer_registry.folders import customer_by_name, customer_folder_relative, ensure_invoices_folder
from invoicing.packet_files import ensure_packet_folder, packet_filename, saved_packets
from invoicing.packing_labels import copy_labels_to_downloads, default_labels_filename, generate_packing_images
from invoicing.report_generator import default_report_filename, generate_report
from job_traveler.document_gathering import collect_documents
from qms_common.document_gathering import DocumentPart
from qms_common.document_store import current_document_root, invoices_folder, to_absolute
from qms_common.documents import size_text
from qms_common.pdf_packet import combine_pdfs

from .generated_files import (
    choose_destination, complete_generated_files, confirm_generated_replacement, generated_destination, resolve_destination,
)
from .pdf_packet import choose_documents
from .requests import api_context
from .widgets import RecordPicker

if TYPE_CHECKING:
    from .invoice_builder import InvoiceBuilderPage


def generate(page: InvoiceBuilderPage, labels: bool) -> None:
    invoice, customer, closeout = page.invoice, page.data.customer, page.data.closeout
    title = "Packing Labels" if labels else "Generate Invoice"
    with api_context(page.client):
        result = generated_destination(
            page, title, lambda root: ensure_invoices_folder(root, invoice.customer, invoice.date),
            Path(default_labels_filename(invoice)).with_suffix(".png").name if labels else default_report_filename(invoice),
            extension=".png" if labels else ".pdf", filter="PNG (*.png)" if labels else "PDF (*.pdf)",
        )
    if result is None:
        return
    target, managed = result
    if target.suffix.lower() != (".png" if labels else ".pdf"):
        QMessageBox.warning(page, title, "Choose a filename with the requested extension.")
        return
    outputs = [target.with_suffix(""), target.with_suffix(".pdf")] if labels else [target]
    if not confirm_generated_replacement(page, title, outputs):
        return

    def write():
        with api_context(page.client):
            order = page.client.purchase_order(invoice.purchase_order_id)
            if order is None:
                raise ValueError("The purchase order no longer exists.")
            company = page.client.company_profile()
            if labels:
                folder = generate_packing_images(invoice, order, target, company)
                try:
                    return copy_labels_to_downloads(invoice, folder)
                except (OSError, ValueError) as error:
                    raise RuntimeError(f"Labels saved to {folder}, but Downloads copy failed: {error}") from error
            return generate_report(
                invoice, customer, target, company, release_number=order.release_number,
                ordered_quantities={line.entity_id: line.quantity for line in order.line_items}, closeout=closeout or None,
            )

    def written(path):
        if labels:
            QMessageBox.information(page, title, f"Labels saved to {outputs[0]}.\nDownloads copy: {path}")
        else:
            complete_generated_files(
                page, title, [path], downloads_subfolder="Open ERP - Invoices",
                erp_message=f"ERP copy saved: {path}" if managed else f"Saved outside ERP: {path}",
            )

    page.run(write, written, f"{title}...")


def _open_packet_copy(page: InvoiceBuilderPage, path: Path, *, managed: bool = True) -> None:
    complete_generated_files(
        page, "Document Packet", [path], downloads_subfolder="Open ERP - Document Packets",
        erp_message=f"Saved packet: {path}" if managed else f"Saved outside ERP (not in Saved Packets): {path}",
        open_output=True,
    )


def open_packets(page: InvoiceBuilderPage) -> None:
    invoice = page.baseline

    def read():
        with api_context(page.client):
            packets = saved_packets(current_document_root().resolve(), invoice)
        return [{
            "id": str(path), "name": path.name, "size": size_text(stat.st_size),
            "saved": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        } for path, stat in packets]

    def choose(rows):
        if not rows:
            page.notice.setText(f"No saved packets for {invoice.invoice_number}. Use Gather Documents... to create one.")
            return
        picker = RecordPicker(
            page, rows, title=f"Saved Packets - {invoice.invoice_number}",
            columns=(("Saved", "saved"), ("Packet", "name"), ("Size", "size")),
            action="Open a Copy", prompt="Open a copy in Downloads without gathering the documents again.",
        )
        # Preserve the subsecond and version order, not just the displayed local time.
        picker.table.sortByColumn(-1, Qt.SortOrder.AscendingOrder)
        picker.table.selectRow(0)
        if selected := picker.choose():
            _open_packet_copy(page, Path(selected))

    page.run(read, choose, "Looking for saved packets...")


def gather(page: InvoiceBuilderPage) -> None:
    invoice = page.invoice

    def collect():
        with api_context(page.client):
            root = current_document_root().resolve()
            order = page.client.purchase_order(invoice.purchase_order_id)
            if not order:
                raise ValueError("The purchase order no longer exists.")
            builds = {line.entity_id: line.part_build_id for line in order.line_items}
            parts = [DocumentPart(line.part_number, line.revision, line.purchase_order_line_item_id,
                                  builds.get(line.purchase_order_line_item_id, "")) for line in invoice.line_items]
            found = collect_documents(root, invoice.customer, parts, invoice.purchase_order_id)
            customer = customer_folder_relative(root, customer_by_name(invoice.customer))
            folder = to_absolute(root, invoices_folder(customer, invoice.date))
            for name, category in ((default_labels_filename(invoice), "Packing Slips"),
                                   (default_report_filename(invoice), "Invoice")):
                path = folder / name
                if path.is_file() and path.resolve().is_relative_to(root):
                    found.paths.append(path)
                    found.categories[path.resolve()] = category
            destination = resolve_destination(
                lambda base: ensure_packet_folder(base, invoice), packet_filename(invoice), ".pdf",
            )
            return found, found.unique_documents(), destination

    def choose(result):
        found, documents, destination = result
        selected = choose_documents(page, "Gather Documents", found, documents)
        if not selected:
            return
        choice = choose_destination(page, "Save Document Packet", destination, extension=".pdf", filter="PDF (*.pdf)")
        if not choice:
            return
        target, managed = choice

        def written(path: Path):
            page.notice.setText(f"Saved packet: {path.name}" if managed else f"Saved outside ERP: {path}")
            _open_packet_copy(page, path, managed=managed)

        page.run(lambda: combine_pdfs(selected, target, protected_paths=found.paths, keep_versions=True),
                 written, "Combining documents...")

    page.run(collect, choose, "Gathering documents...")
