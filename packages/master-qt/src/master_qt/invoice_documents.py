"""Have the API make and file invoice PDFs and packing labels, and combine saved ERP documents into a packet."""

from __future__ import annotations

import shutil
import tempfile
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox

from invoicing.packet_files import packet_filename
from invoicing.packing_labels import copy_labels_to_downloads, default_labels_filename, save_label_files
from invoicing.report_generator import default_report_filename
from qms_common.documents import size_text

from .generated_files import Delivered, complete_generated_files, generate_documents, show_generated
from .pdf_packet import choose_documents
from .widgets import RecordPicker

if TYPE_CHECKING:
    from invoicing.invoice_model import Invoice

    from .invoice_builder import InvoiceBuilderPage


def generate(page: InvoiceBuilderPage, labels: bool) -> None:
    """Have the API make the saved invoice's PDF, or its packing labels, and file them in the
    customer's INVOICES folder, then copy them to Downloads."""
    invoice, client = page.invoice, page.client
    title = "Packing Labels" if labels else "Generate Invoice"

    def run(action, done):
        page.run(action, done, f"{title}...")

    if not labels:
        generate_documents(
            page, client, run, title=title, replace_title="Replace Invoice",
            filename=default_report_filename(invoice),
            file=lambda replace: client.generate_invoice(invoice.entity_id, replace=replace),
            outside=lambda path: client.invoice_pdf(invoice.entity_id, path), after=lambda: None,
            finished=lambda delivered: show_generated(page, title, delivered, downloads_subfolder="Open ERP - Invoices"),
            failed=page.failed, cancelled=lambda: None,
        )
        return

    def save_outside(path: Path) -> None:
        with tempfile.TemporaryDirectory(prefix="open-erp-labels-") as folder:
            pdf, *images = client.packing_labels_files(invoice.entity_id, folder)
            save_label_files(path, pdf, images)

    generate_documents(
        page, client, run, title=title, replace_title="Replace Packing Labels",
        filename=default_labels_filename(invoice),
        file=lambda replace: client.generate_packing_labels(invoice.entity_id, replace=replace),
        outside=save_outside, after=lambda: None,
        finished=lambda delivered: _labels_saved(page, title, invoice, delivered),
        failed=page.failed, cancelled=lambda: None,
    )


def _labels_saved(page: InvoiceBuilderPage, title: str, invoice: Invoice, delivered: Delivered[None]) -> None:
    """Copy the labels to Downloads for the label printer, and say where they were saved."""
    if delivered.filed:
        where = f"ERP copy saved: {PurePosixPath(delivered.filed[-1].path).parent}"
    else:
        where = f"Saved outside ERP: {delivered.local[0].with_suffix('')}"
    try:
        if delivered.download_error:
            raise OSError(delivered.download_error)
        batch = copy_labels_to_downloads(invoice, _label_folder(delivered))
    except (OSError, ValueError) as error:
        QMessageBox.critical(page, title, f"{where}\n\nThe Downloads copy failed: {error}")
        return
    QMessageBox.information(page, title, f"{where}\nDownloads copy: {batch}")


def _label_folder(delivered: Delivered[None]) -> Path:
    """The label images in a folder beside their PDF, as ``copy_labels_to_downloads`` takes them."""
    if not delivered.filed or delivered.temporary is None:
        return delivered.local[0].with_suffix("")
    pdf, *images = delivered.local
    folder = delivered.temporary / "labels" / pdf.name.removesuffix(".pdf")
    folder.mkdir(parents=True)
    pdf.rename(folder.parent / pdf.name)
    for image in images:
        image.rename(folder / image.name)
    return folder


def open_packets(page: InvoiceBuilderPage) -> None:
    invoice, client = page.baseline, page.client

    def read():
        return [{
            "id": packet.path, "name": PurePosixPath(packet.path).name, "size": size_text(packet.size),
            "saved": datetime.fromisoformat(packet.modified).astimezone().strftime("%Y-%m-%d %H:%M:%S"),
        } for packet in client.invoice_packets(invoice.entity_id)]

    def download(path: str) -> tuple[Path, Path]:
        folder = Path(tempfile.mkdtemp(prefix="open-erp-packet-"))
        try:
            target = folder / PurePosixPath(path).name
            client.download_file(path, target)
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        return folder, target

    def opened(path: str, result: tuple[Path, Path]) -> None:
        folder, target = result
        try:
            complete_generated_files(
                page, "Document Packet", [target], downloads_subfolder="Open ERP - Document Packets",
                erp_message=f"Saved packet: {path}", open_output=True, saved_to=[path],
            )
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def choose(rows):
        if not rows:
            page.notice.setText(f"No saved packets for {invoice.invoice_number}. Use Gather Documents... to create one.")
            return
        picker = RecordPicker(
            page, rows, title=f"Saved Packets - {invoice.invoice_number}",
            columns=(("Saved", "saved"), ("Packet", "name"), ("Size", "size")),
            action="Open a Copy", prompt="Open a copy in Downloads without gathering the documents again.",
        )
        # Keep the API's order, newest first, which tells apart packets saved in the same second.
        picker.table.sortByColumn(-1, Qt.SortOrder.AscendingOrder)
        picker.table.selectRow(0)
        if selected := picker.choose():
            page.run(lambda: download(selected), lambda result: opened(selected, result), "Downloading the packet...")

    page.run(read, choose, "Looking for saved packets...")


def gather(page: InvoiceBuilderPage) -> None:
    """Have the API gather the invoice's saved PDFs, let the person choose, then combine them into a
    new version of the invoice's packet, filed in the ERP, and open a copy."""
    invoice, client = page.invoice, page.client
    title = "Gather Documents"

    def run(action, done):
        page.run(action, done, "Combining documents...")

    def finished(delivered: Delivered[None]) -> None:
        page.notice.setText(
            f"Saved packet: {PurePosixPath(delivered.saved_to[0]).name}" if delivered.filed
            else f"Saved outside ERP: {delivered.saved_to[0]}"
        )
        show_generated(page, "Document Packet", delivered, downloads_subfolder="Open ERP - Document Packets", open_output=True)

    def choose(sources):
        selected = choose_documents(page, title, client, sources)
        if not selected:
            return
        # Each packet is filed as a new version, so it never replaces an earlier one.
        generate_documents(
            page, client, run, title="Save Document Packet", replace_title="Replace Document Packet",
            filename=packet_filename(invoice),
            file=lambda _replace: client.generate_invoice_packet(invoice.entity_id, selected),
            outside=lambda target: client.invoice_packet_pdf(invoice.entity_id, selected, target),
            after=lambda: None, finished=finished, failed=page.failed, cancelled=lambda: None,
        )

    page.run(lambda: client.invoice_packet_sources(invoice.entity_id), choose, "Gathering documents...")
