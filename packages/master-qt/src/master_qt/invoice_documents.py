"""Generate invoice outputs and assemble a packet from saved ERP documents."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QFormLayout, QListWidget, QListWidgetItem, QMessageBox, QTextBrowser,
)

from customer_registry.folders import ensure_invoices_folder
from invoicing.packing_labels import copy_labels_to_downloads, default_labels_filename, generate_packing_images
from invoicing.report_generator import default_report_filename, generate_report
from job_traveler.document_gathering import collect_documents
from qms_common.document_gathering import DocumentPart
from qms_common.document_store import DOCUMENT_PACKETS_FOLDER, current_document_root, ensure_folder, sanitize_component
from qms_common.pdf_packet import combine_pdfs

from .editing import add_buttons
from .generated_files import complete_generated_files, confirm_generated_replacement, generated_destination
from .requests import api_context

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
            folder = ensure_invoices_folder(root, invoice.customer, invoice.date).resolve()
            for name, category in ((default_labels_filename(invoice), "Packing Slips"),
                                   (default_report_filename(invoice), "Invoice")):
                path = folder / name
                if path.is_file() and path.resolve().is_relative_to(root):
                    found.paths.append(path)
                    found.categories[path.resolve()] = category
            destination = ensure_folder(root, (folder.relative_to(root) / DOCUMENT_PACKETS_FOLDER).as_posix())
            return found, found.unique_documents(), destination

    def choose(result):
        found, documents, folder = result
        if not documents:
            QMessageBox.warning(page, "Gather Documents", "No PDFs found.\n" + "\n".join(found.warnings))
            return
        dialog = QDialog(page)
        dialog.setWindowTitle("Gather Documents")
        dialog.resize(720, 450)
        form = QFormLayout(dialog)
        if found.warnings:
            warnings = QTextBrowser()
            warnings.setPlainText("\n".join(found.warnings))
            form.addRow(warnings)
        listing = QListWidget()
        for document in documents:
            path = document.path.resolve()
            item = QListWidgetItem(f"{found.categories.get(path, 'Other')}  |  {path.name}", listing)
            item.setToolTip(str(path))
            item.setCheckState(Qt.CheckState.Unchecked if path in found.initially_excluded_paths else Qt.CheckState.Checked)
        form.addRow(listing)
        add_buttons(dialog, form)
        if not dialog.exec():
            return
        selected = [doc for i, doc in enumerate(documents) if listing.item(i).checkState() == Qt.CheckState.Checked]
        target, _ = QFileDialog.getSaveFileName(
            page, "Save Packet", str(folder / f"{sanitize_component(invoice.invoice_number)} DOCUMENTS.pdf"), "PDF (*.pdf)",
        )
        if target:
            page.run(lambda: combine_pdfs(selected, Path(target), protected_paths=found.paths),
                     lambda path: page.notice.setText(f"Saved packet: {path}"), "Combining documents...")

    page.run(collect, choose, "Gathering documents...")
