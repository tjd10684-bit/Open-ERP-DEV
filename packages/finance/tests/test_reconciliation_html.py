import csv
import re
from pathlib import Path

import fitz

from expense_tracker.persistence import ExpenseStore
from finance import reconciliation_html
from finance.reconciliation import ReconciliationStore, parse_statement


def test_interim_reports_show_unknown_balances_not_zero(selected_database, tmp_path, monkeypatch, paired_files):
    from finance import bank_import_files
    from finance.reconciliation import export_review, parse_interim_statement

    root = tmp_path / "erp"
    root.mkdir()
    monkeypatch.setattr(bank_import_files, "current_document_root", lambda: root)
    monkeypatch.setattr(reconciliation_html, "current_document_root", lambda: root)
    csv_path, _pdf = paired_files
    account = ReconciliationStore.add_account("Synthetic", "Checking")
    period = ReconciliationStore.save_period(account, "2026-01-01", "2026-01-31", "", "", interim=True)
    bank_import_files.import_with_files(account, parse_interim_statement(csv_path), csv_path, period_id=period)
    report = reconciliation_html.create_reconciliation_report(period, tmp_path)
    page = report.read_text(encoding="utf-8")
    assert "Balance verification pending" in page and "Opening/closing unknown" in page
    assert "difference None" not in page and "Original CSV</a>" in page
    with fitz.open(report.parent / "printable.pdf") as packet:
        assert "Balance verification pending" in packet[0].get_text()
    export = tmp_path / "review.csv"
    export_review(export, ReconciliationStore.report(period))
    assert "Balance verification pending" in export.read_text(encoding="utf-8")


def _deposit(path: Path, amount: str) -> None:
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["Transaction Date", "Transaction Description", "Amount", "Balance"])
        writer.writerow(["2026-01-20", "Synthetic <deposit>", amount, amount])


def test_portable_report_contains_links_details_and_printable_documents(transactions, tmp_path, monkeypatch):
    purchase, _po, invoice, _categories = transactions
    root = tmp_path / "erp"
    root.mkdir()
    receipt = root / "receipt.png"
    pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 10, 10), False)
    pixmap.clear_with(255)
    pixmap.save(receipt)
    purchase.receipt = "receipt.png"
    purchase.reference = "SYNTHETIC <script>"
    ExpenseStore.save(purchase)
    monkeypatch.setattr(reconciliation_html, "current_document_root", lambda: root)

    account = ReconciliationStore.add_account("Synthetic", "Checking")
    period = ReconciliationStore.save_period(account, "2026-01-01", "2026-01-31", "0", "-58")
    path = tmp_path / "bank.csv"
    _deposit(path, "-58")
    ReconciliationStore.import_csv(account, parse_statement(path), path.name)
    entry = ReconciliationStore.report(period)["entries"][0]
    candidate = next(c for c in ReconciliationStore.candidates(entry["id"]) if c["id"] == purchase.entity_id)
    ReconciliationStore.match(entry["id"], [("Expense", purchase.entity_id, "58", candidate["hash"])], entry["token"])

    report = reconciliation_html.create_reconciliation_report(period, tmp_path)
    page = report.read_text(encoding="utf-8")
    assert "Synthetic &lt;deposit&gt;" in page
    assert "SYNTHETIC &lt;script&gt;" in page
    assert "<script>" not in page
    assert "Synthetic material" in page and "McMaster-Carr" in page
    assert "bank.csv" in page and "Original CSV unavailable" in page
    assert "Open report and documents for printing" in page
    href = re.search(r'href="(documents/[^"]+)"', page).group(1)
    assert (report.parent / href).is_file()
    with fitz.open(report.parent / "printable.pdf") as packet:
        assert packet.page_count >= 2
        assert "Synthetic material" not in packet[0].get_text()
        assert "SYNTHETIC" in packet[0].get_text()
    assert receipt.is_file()
    second = reconciliation_html.create_reconciliation_report(period, tmp_path)
    assert second != report and report.is_file()


def test_missing_outside_and_unsupported_documents_are_reported(transactions, tmp_path, monkeypatch):
    purchase, *_ = transactions
    root = tmp_path / "erp"
    root.mkdir()
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"private")
    purchase.receipt = str(outside)
    ExpenseStore.save(purchase)
    monkeypatch.setattr(reconciliation_html, "current_document_root", lambda: root)
    account = ReconciliationStore.add_account("Synthetic", "Checking")
    period = ReconciliationStore.save_period(account, "2026-01-01", "2026-01-31", "0", "-58")
    path = tmp_path / "bank.csv"
    _deposit(path, "-58")
    ReconciliationStore.import_csv(account, parse_statement(path), path.name)
    entry = ReconciliationStore.report(period)["entries"][0]
    candidate = next(c for c in ReconciliationStore.candidates(entry["id"]) if c["id"] == purchase.entity_id)
    ReconciliationStore.match(entry["id"], [("Expense", purchase.entity_id, "58", candidate["hash"])], entry["token"])
    report = reconciliation_html.create_reconciliation_report(period, tmp_path)
    page = report.read_text(encoding="utf-8")
    assert "outside the ERP document folder" in page
    assert "Receipt unavailable" in page
    assert not (report.parent / "documents").exists()
    assert outside.read_bytes() == b"private"


def test_invoice_and_payment_documents_are_gathered(transactions, tmp_path, monkeypatch):
    from customer_registry.customer_model import Customer
    from customer_registry.folders import ensure_invoices_folder
    from customer_registry.persistence import CustomerStore
    from invoicing.persistence import InvoiceStore
    from invoicing.report_generator import default_report_filename

    _purchase, _po, invoice, _categories = transactions
    root = tmp_path / "erp"
    root.mkdir()
    CustomerStore.save(Customer(name=invoice.customer, customer_code="SYN"))
    invoice_folder = ensure_invoices_folder(root, invoice.customer, invoice.date)
    invoice_pdf = invoice_folder / default_report_filename(invoice)
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 50), "Invoice sample")
        pdf.save(invoice_pdf)
    payment = root / "payment.pdf"
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 50), "Payment sample")
        pdf.save(payment)
    InvoiceStore.record_payment([invoice.entity_id], "2026-01-20", "Bank transfer", "payment.pdf")
    monkeypatch.setattr(reconciliation_html, "current_document_root", lambda: root)
    account = ReconciliationStore.add_account("Synthetic", "Checking")
    period = ReconciliationStore.save_period(account, "2026-01-01", "2026-01-31", "0", "100")
    path = tmp_path / "bank.csv"
    _deposit(path, "100")
    ReconciliationStore.import_csv(account, parse_statement(path), path.name)
    entry = ReconciliationStore.report(period)["entries"][0]
    candidate = next(c for c in ReconciliationStore.candidates(entry["id"]) if c["id"] == invoice.entity_id)
    ReconciliationStore.match(entry["id"], [("Invoice", invoice.entity_id, "100", candidate["hash"])], entry["token"])
    report = reconciliation_html.create_reconciliation_report(period, tmp_path)
    page = report.read_text(encoding="utf-8")
    assert "Invoice PDF</a>" in page and "Payment document</a>" in page
    assert "Paid date: 2026-01-20" in page and "SYNTHETIC-1" in page
    with fitz.open(report.parent / "printable.pdf") as packet:
        text = " ".join(page.get_text() for page in packet)
        assert packet.page_count >= 3
        assert "Invoice sample" in text and "Payment sample" in text
    assert invoice_pdf.is_file() and payment.is_file()


def test_partial_match_and_unavailable_receipt_remain_visible(transactions, tmp_path, monkeypatch):
    purchase, *_ = transactions
    root = tmp_path / "erp"
    root.mkdir()
    purchase.receipt = "missing.pdf"
    ExpenseStore.save(purchase)
    monkeypatch.setattr(reconciliation_html, "current_document_root", lambda: root)
    account = ReconciliationStore.add_account("Synthetic", "Checking")
    period = ReconciliationStore.save_period(account, "2026-01-01", "2026-01-31", "0", "-70")
    path = tmp_path / "bank.csv"
    _deposit(path, "-70")
    ReconciliationStore.import_csv(account, parse_statement(path), path.name)
    entry = ReconciliationStore.report(period)["entries"][0]
    candidate = next(c for c in ReconciliationStore.candidates(entry["id"]) if c["id"] == purchase.entity_id)
    ReconciliationStore.match(entry["id"], [("Expense", purchase.entity_id, "58", candidate["hash"])], entry["token"])
    report = reconciliation_html.create_reconciliation_report(period, tmp_path)
    page = report.read_text(encoding="utf-8")
    assert "Partial match" in page and "Unallocated to a source: $12.00" in page
    assert "The linked file was not found" in page and "Receipt unavailable" in page


def test_nonprintable_receipt_is_copied_and_warned(transactions, tmp_path, monkeypatch):
    purchase, *_ = transactions
    root = tmp_path / "erp"
    root.mkdir()
    (root / "receipt.docx").write_bytes(b"synthetic document")
    purchase.receipt = "receipt.docx"
    ExpenseStore.save(purchase)
    monkeypatch.setattr(reconciliation_html, "current_document_root", lambda: root)
    account = ReconciliationStore.add_account("Synthetic", "Checking")
    period = ReconciliationStore.save_period(account, "2026-01-01", "2026-01-31", "0", "-58")
    path = tmp_path / "bank.csv"
    _deposit(path, "-58")
    ReconciliationStore.import_csv(account, parse_statement(path), path.name)
    entry = ReconciliationStore.report(period)["entries"][0]
    candidate = next(c for c in ReconciliationStore.candidates(entry["id"]) if c["id"] == purchase.entity_id)
    ReconciliationStore.match(entry["id"], [("Expense", purchase.entity_id, "58", candidate["hash"])], entry["token"])
    report = reconciliation_html.create_reconciliation_report(period, tmp_path)
    page = report.read_text(encoding="utf-8")
    assert "cannot be printed in the combined PDF" in page
    assert len(list((report.parent / "documents").glob("*.docx"))) == 1
    with fitz.open(report.parent / "printable.pdf") as packet:
        assert packet.page_count == 1
