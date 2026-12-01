import csv
import fitz
import pytest

from finance import bank_import_files, reconciliation_html
from finance.reconciliation import ReconciliationStore, parse_statement, parse_statement_pair, related_imports
from qms_common.document_store import DocumentStoreError, resolve_link


@pytest.fixture
def paired(tmp_path, selected_database, monkeypatch, paired_files):
    root = tmp_path / "erp"
    root.mkdir()
    monkeypatch.setattr(bank_import_files, "current_document_root", lambda: root)
    monkeypatch.setattr(reconciliation_html, "current_document_root", lambda: root)
    csv_path, pdf = paired_files
    account = ReconciliationStore.add_account("Synthetic", "Checking")
    period = ReconciliationStore.save_period(account, "2026-01-01", "2026-01-31", "100", "135")
    return root, csv_path, pdf, account, period


@pytest.mark.parametrize("paired_files", ["legacy", "posted"], indirect=True)
def test_import_stores_originals_reuses_and_includes_them_in_report(paired, tmp_path):
    root, csv_path, pdf, account, period = paired
    before_csv, before_pdf = csv_path.read_bytes(), pdf.read_bytes()
    preview = parse_statement_pair(csv_path, pdf)
    assert bank_import_files.import_with_files(account, preview, csv_path, pdf_path=pdf, period_id=period) == 3
    assert bank_import_files.import_with_files(account, preview, csv_path, pdf_path=pdf, period_id=period) == 0
    report = ReconciliationStore.report(period)
    item = report["imports"][0]
    assert resolve_link(item["csv_link"], root).read_bytes() == before_csv
    assert resolve_link(item["pdf_link"], root).read_bytes() == before_pdf
    assert csv_path.read_bytes() == before_csv and pdf.read_bytes() == before_pdf
    assert not bank_import_files.verify_import_files(report["imports"])
    html = reconciliation_html.create_reconciliation_report(period, tmp_path)
    page = html.read_text(encoding="utf-8")
    assert "Original CSV</a>" in page and "Original statement PDF</a>" in page
    assert len(list((html.parent / "documents").glob("*.csv"))) == 1
    assert len(list((html.parent / "documents").glob("*.pdf"))) == 1
    with fitz.open(html.parent / "printable.pdf") as packet:
        assert packet.page_count >= 2
        assert "PNC" in " ".join(page.get_text() for page in packet)


def test_attach_existing_originals_preserves_transactions_and_requires_hashes(paired, transactions):
    root, csv_path, pdf, account, period = paired
    preview = parse_statement_pair(csv_path, pdf)
    ReconciliationStore.import_csv(account, preview, csv_path, period_id=period)
    entries = ReconciliationStore.report(period)["entries"]
    deposit = next(item for item in entries if item["amount"] == "50.00")
    ReconciliationStore.classify(deposit["id"], "Owner Contribution", "Confirmed", "", deposit["token"])
    debit = next(item for item in entries if item["amount"] == "-5.00")
    purchase = transactions[0]
    candidate = next(item for item in ReconciliationStore.candidates(debit["id"])
                     if item["id"] == purchase.entity_id)
    ReconciliationStore.match(debit["id"], [("Expense", purchase.entity_id, "5", candidate["hash"])],
                              debit["token"])
    before = ReconciliationStore.report(period)
    identity = before["imports"][0]["id"]
    wrong = csv_path.with_name("wrong.csv")
    wrong.write_text("not the original", encoding="utf-8")
    with pytest.raises(ValueError, match="SHA256"):
        bank_import_files.attach_import_files(identity, csv_path=wrong, pdf_path=pdf)
    assert not (root / "300 FINANCE").exists()
    bank_import_files.attach_import_files(identity, csv_path=csv_path, pdf_path=pdf)
    after = ReconciliationStore.report(period)
    assert before["entries"] == after["entries"]
    assert after["imports"][0]["csv_link"] and after["imports"][0]["pdf_link"]
    assert not bank_import_files.verify_import_files(after["imports"])


def test_changed_bank_file_is_reported_and_excluded_from_report(paired, tmp_path):
    root, csv_path, pdf, account, period = paired
    preview = parse_statement_pair(csv_path, pdf)
    bank_import_files.import_with_files(account, preview, csv_path, pdf_path=pdf, period_id=period)
    item = ReconciliationStore.report(period)["imports"][0]
    resolve_link(item["pdf_link"], root).write_bytes(b"changed")
    assert any("changed since import" in message for message in bank_import_files.verify_import_files([item]))
    html = reconciliation_html.create_reconciliation_report(period, tmp_path)
    page = html.read_text(encoding="utf-8")
    assert "File has changed since import" in page
    assert "Original statement PDF unavailable" in page
    assert not list((html.parent / "documents").glob("*.pdf"))


def test_failed_import_leaves_explicit_notice_about_copies(paired):
    _root, csv_path, pdf, account, _period = paired
    wrong_period = ReconciliationStore.save_period(account, "2026-02-01", "2026-02-28", "0", "0")
    preview = parse_statement_pair(csv_path, pdf)
    with pytest.raises(ValueError, match="Verified copies may remain"):
        bank_import_files.import_with_files(account, preview, csv_path, pdf_path=pdf, period_id=wrong_period)
    assert not ReconciliationStore.report(wrong_period)["imports"]


def test_unrecorded_pdf_hash_cannot_be_attached(paired):
    _root, csv_path, pdf, account, period = paired
    with csv_path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["Transaction Date", "Transaction Description", "Amount", "Balance"])
        writer.writerow(["2026-01-02", "Synthetic", "50", "150"])
    ReconciliationStore.import_csv(account, parse_statement(csv_path), csv_path.name)
    item = ReconciliationStore.report(period)["imports"][0]
    with pytest.raises(ValueError, match="no recorded PDF hash"):
        bank_import_files.attach_import_files(item["id"], pdf_path=pdf)
    assert not ReconciliationStore.report(period)["imports"][0]["pdf_link"]


def test_standard_import_copies_csv_and_reimport_preserves_link(paired):
    root, csv_path, _pdf, account, period = paired
    csv_path.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                        "2026-01-02,Deposit,50,150\n", encoding="utf-8")
    original = csv_path.read_bytes()
    preview = parse_statement(csv_path)
    assert bank_import_files.import_with_files(account, preview, csv_path) == 1
    first = ReconciliationStore.report(period)["imports"][0]
    alternate = csv_path.with_name("another-name.csv")
    alternate.write_bytes(original)
    assert bank_import_files.import_with_files(account, preview, alternate) == 0
    second = ReconciliationStore.report(period)["imports"][0]
    assert second["csv_link"] == first["csv_link"]
    assert resolve_link(first["csv_link"], root).read_bytes() == original == csv_path.read_bytes()
    assert len(ReconciliationStore.report(period)["entries"]) == 1


def test_in_progress_copies_use_upload_name_without_overwriting(paired, tmp_path):
    from finance.reconciliation import parse_interim_statement
    root, _csv, _pdf, account, _period = paired
    first, second = tmp_path / "week1" / "bank.csv", tmp_path / "week2" / "bank.csv"
    first.parent.mkdir()
    second.parent.mkdir()
    first.write_text("Transaction Date,Transaction Description,Amount\n2026-02-02,Deposit,50\n", encoding="utf-8")
    second.write_text("Transaction Date,Transaction Description,Amount\n2026-02-09,Purchase,-5\n"
                      "2026-02-02,Deposit,50\n", encoding="utf-8")
    assert bank_import_files.import_with_files(
        account, parse_interim_statement(first), first, create_period=("2026-02-01", "2026-02-28", "", ""),
        saved_name="20260205 bank.csv",
    ) == 1
    period = next(p for p in ReconciliationStore.periods(account) if p["starts"] == "2026-02-01")["id"]
    assert bank_import_files.import_with_files(
        account, parse_interim_statement(second), second, period_id=period, saved_name="20260205 bank.csv",
    ) == 1
    imports = ReconciliationStore.report(period)["imports"]
    assert [item["filename"] for item in imports] == ["20260205 bank.csv", "20260205 bank-02.csv"]
    assert [resolve_link(item["csv_link"], root).read_bytes() for item in imports] == [
        first.read_bytes(), second.read_bytes(),
    ]
    assert not bank_import_files.verify_import_files(imports, require_pdf=False)


def test_attach_does_not_replace_existing_links(paired):
    _root, csv_path, pdf, account, period = paired
    preview = parse_statement_pair(csv_path, pdf)
    bank_import_files.import_with_files(account, preview, csv_path, pdf_path=pdf, period_id=period)
    item = ReconciliationStore.report(period)["imports"][0]
    alternate = csv_path.with_name("renamed.csv")
    alternate.write_bytes(csv_path.read_bytes())
    bank_import_files.attach_import_files(item["id"], csv_path=alternate)
    assert ReconciliationStore.report(period)["imports"][0]["csv_link"] == item["csv_link"]
    resolve_link(item["csv_link"], _root).write_bytes(b"changed")
    with pytest.raises(ValueError, match="link cannot be reused"):
        bank_import_files.attach_import_files(item["id"], csv_path=alternate)
    assert ReconciliationStore.report(period)["imports"][0]["csv_link"] == item["csv_link"]


def test_missing_and_outside_bank_files_are_reported(paired, tmp_path):
    root, csv_path, pdf, account, period = paired
    preview = parse_statement_pair(csv_path, pdf)
    bank_import_files.import_with_files(account, preview, csv_path, pdf_path=pdf, period_id=period)
    item = ReconciliationStore.report(period)["imports"][0]
    resolve_link(item["csv_link"], root).unlink()
    warnings = bank_import_files.verify_import_files([item])
    assert any("missing" in warning for warning in warnings)
    item["pdf_link"] = str(pdf)
    assert any("outside" in warning for warning in bank_import_files.verify_import_files([item]))
    html = reconciliation_html.create_reconciliation_report(period, tmp_path)
    assert "linked file was not found" in html.read_text(encoding="utf-8")


def test_copy_failure_does_not_import_rows(paired, monkeypatch):
    _root, csv_path, pdf, account, period = paired
    preview = parse_statement_pair(csv_path, pdf)
    real_copy = bank_import_files.copy_into_folder
    calls = []

    def fail_second(path, folder):
        calls.append(path)
        if len(calls) == 2:
            raise DocumentStoreError("Synthetic copy failure")
        return real_copy(path, folder)

    monkeypatch.setattr(bank_import_files, "copy_into_folder", fail_second)
    with pytest.raises(ValueError, match="Verified copies may remain"):
        bank_import_files.import_with_files(account, preview, csv_path, pdf_path=pdf, period_id=period)
    report = ReconciliationStore.report(period)
    assert not report["imports"] and not report["entries"]


def test_paired_evidence_is_related_when_all_transactions_were_previously_imported(paired, tmp_path):
    _root, csv_path, pdf, account, period = paired
    old = tmp_path / "old.csv"
    old.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                   "2026-01-03,Purchase B,-10,135\n"
                   "2026-01-03,Purchase A,-5,145\n"
                   "2026-01-02,Deposit,50,150\n", encoding="utf-8")
    bank_import_files.import_with_files(account, parse_statement(old), old)
    preview = parse_statement_pair(csv_path, pdf)
    assert bank_import_files.import_with_files(account, preview, csv_path, pdf_path=pdf, period_id=period) == 0
    report = ReconciliationStore.report(period)
    assert len(related_imports(report)) == 2
    html = reconciliation_html.create_reconciliation_report(period, tmp_path)
    assert "Original statement PDF</a>" in html.read_text(encoding="utf-8")
    with fitz.open(html.parent / "printable.pdf") as packet:
        assert sum("PNC" in page.get_text() for page in packet) == 1


def test_identical_documents_are_only_printed_once(paired, tmp_path):
    root, csv_path, pdf, account, period = paired
    preview = parse_statement_pair(csv_path, pdf)
    bank_import_files.import_with_files(account, preview, csv_path, pdf_path=pdf, period_id=period)
    item = ReconciliationStore.report(period)["imports"][0]
    docs = reconciliation_html._Documents(root, tmp_path)
    first = docs.add_link(item["pdf_link"], "Statement", expected_hash=preview.evidence.sha256)
    second = docs.add_link(item["pdf_link"], "Same statement", expected_hash=preview.evidence.sha256)
    assert first == second and len(docs.printable) == 1
