import csv
import hashlib
import json
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from expense_tracker.expense_model import CreditAllocation, ExpenseLine, Purchase
from expense_tracker.persistence import ExpenseStore
from finance.persistence import load_data
from finance.reconciliation import (
    ReconciliationStore as Store, amount, connection, digest, export_review, parse_statement,
    parse_interim_statement, parse_statement_pair, is_interim,
)
from finance.reporting import details
from invoicing.persistence import InvoiceStore
from qms_common.database import create_recovery_snapshot
from master_front_end.recovery import restore_database_from_exports


def statement(tmp_path, rows, name="bank.csv"):
    path = tmp_path / name
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream)
        writer.writerow(["Transaction Date", "Transaction Description", "Amount", "Balance"])
        writer.writerows(rows)
    return path


def setup_review(tmp_path, rows):
    account = Store.add_account("Synthetic checking", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "0", rows[0][3])
    path = statement(tmp_path, rows)
    Store.import_csv(account, parse_statement(path), path.name)
    return account, period


def supplier_credit(purchase, value="20"):
    return Purchase(supplier_id=purchase.supplier_id, expense_date="2026-01-06",
                    kind="Supplier Credit", reference="CREDIT-TEST",
                    lines=[ExpenseLine(category_id=purchase.lines[0].category_id,
                                       description="Synthetic credit", quantity=Decimal(1),
                                       price=Decimal(value))])


def test_supplier_refund_reduces_cash_cost_not_sales(transactions, tmp_path):
    purchase, *_ = transactions
    credit = supplier_credit(purchase)
    ExpenseStore.save(credit)
    _, period = setup_review(tmp_path, [["2026-01-20", "Supplier refund", "20", "20"]])
    e = Store.report(period)["entries"][0]
    candidate = next(c for c in Store.candidates(e["id"]) if c["id"] == credit.entity_id)
    assert candidate["total"] == -20 and candidate["remaining"] == 20
    Store.match(e["id"], [("Expense", credit.entity_id, "20", candidate["hash"])], e["token"])
    assert Store.report(period)["entries"][0]["status"] == "Matched"
    data = load_data()
    cash = [c for c in data.cash_entries if c.entity_id == credit.entity_id]
    assert len(cash) == 1 and cash[0].expense and cash[0].amount == -20
    assert not data.other_income
    assert ExpenseStore.credit_status(credit.entity_id)["remaining"] == 0
    credit.credit_allocations = [CreditAllocation(purchase.entity_id, Decimal("1"),
                                                 "Applied to Purchase", "2026-01-21")]
    with pytest.raises(ValueError, match="bank matches"):
        ExpenseStore.save(credit)


def test_applied_credit_leaves_only_net_cash_payment(transactions, tmp_path):
    purchase, *_ = transactions
    credit = supplier_credit(purchase)
    credit.credit_allocations = [CreditAllocation(purchase.entity_id, Decimal("20"),
                                                 "Applied to Purchase", "2026-01-06")]
    ExpenseStore.save(credit)
    _, period = setup_review(tmp_path, [["2026-01-20", "Net supplier payment", "-38", "-38"]])
    e = Store.report(period)["entries"][0]
    candidates = Store.candidates(e["id"])
    assert not any(c["id"] == credit.entity_id for c in candidates)
    candidate = next(c for c in candidates if c["id"] == purchase.entity_id)
    assert candidate["remaining"] == 38
    Store.match(e["id"], [("Expense", purchase.entity_id, "38", candidate["hash"])], e["token"])
    assert Store.report(period)["entries"][0]["status"] == "Matched"
    data = load_data()
    assert sum(c.amount for c in data.cash_entries if c.expense) == 38
    assert sum(c.amount for c in data.expenses) == 38
    credit.credit_allocations[0].amount = Decimal("21")
    credit.lines[0].price = Decimal("21")
    with pytest.raises(ValueError, match="unpaid/unmatched"):
        ExpenseStore.save(credit)


def test_credit_partial_refund_and_application_share_capacity(transactions, tmp_path):
    purchase, *_ = transactions
    credit = supplier_credit(purchase)
    credit.credit_allocations = [CreditAllocation(purchase.entity_id, Decimal("12"),
                                                 "Applied to Purchase", "2026-01-06")]
    ExpenseStore.save(credit)
    _, period = setup_review(tmp_path, [["2026-01-20", "Remaining refund", "8", "8"]])
    e = Store.report(period)["entries"][0]
    candidate = next(c for c in Store.candidates(e["id"]) if c["id"] == credit.entity_id)
    assert candidate["remaining"] == 8
    with pytest.raises(ValueError, match="remaining"):
        Store.match(e["id"], [("Expense", credit.entity_id, "9", candidate["hash"])], e["token"])
    Store.match(e["id"], [("Expense", credit.entity_id, "8", candidate["hash"])], e["token"])
    assert ExpenseStore.credit_status(credit.entity_id)["remaining"] == 0


def test_existing_expense_fingerprint_unchanged_by_default_kind_and_paid_from(transactions):
    from finance.reconciliation import source_record
    purchase, *_ = transactions
    with connection() as c:
        row = dict(c.execute("SELECT * FROM expense_purchases WHERE id=?", (purchase.entity_id,)).fetchone())
        row.pop("kind")
        row.pop("paid_from")
        row.pop("is_bill")
        row.pop("due_date")
        lines = [dict(r) for r in c.execute("SELECT * FROM expense_lines WHERE purchase_id=? ORDER BY position",
                                           (purchase.entity_id,))]
        assert source_record(c, "Expense", purchase.entity_id)[1] == digest([row, lines])


def test_credit_can_offset_a_grouped_bank_debit(transactions, tmp_path):
    purchase, *_ = transactions
    credit = supplier_credit(purchase)
    ExpenseStore.save(credit)
    _, period = setup_review(tmp_path, [["2026-01-20", "Supplier net debit", "-38", "-38"]])
    e = Store.report(period)["entries"][0]
    candidates = {c["id"]: c for c in Store.candidates(e["id"])}
    Store.match(e["id"], [
        ("Expense", purchase.entity_id, "58", candidates[purchase.entity_id]["hash"]),
        ("Expense", credit.entity_id, "20", candidates[credit.entity_id]["hash"]),
    ], e["token"])
    assert Store.report(period)["entries"][0]["status"] == "Matched"
    assert sum(c.amount for c in load_data().cash_entries if c.expense) == 38
    assert ExpenseStore.credit_status(credit.entity_id)["remaining"] == 0


def test_supplier_credit_not_refunded_by_a_bank_debit_alone(transactions, tmp_path):
    purchase, *_ = transactions
    credit = supplier_credit(purchase)
    ExpenseStore.save(credit)
    _, period = setup_review(tmp_path, [["2026-01-20", "Debit not a refund", "-20", "-20"]])
    e = Store.report(period)["entries"][0]
    candidate = next(c for c in Store.candidates(e["id"]) if c["id"] == credit.entity_id)
    with pytest.raises(ValueError, match="Net allocations"):
        Store.match(e["id"], [("Expense", credit.entity_id, "20", candidate["hash"])], e["token"])


def test_credit_edits_invalidate_refund_cash_until_reconfirmed(transactions, tmp_path):
    purchase, *_ = transactions
    credit = supplier_credit(purchase)
    ExpenseStore.save(credit)
    _, period = setup_review(tmp_path, [["2026-01-20", "Refund", "20", "20"]])
    e = Store.report(period)["entries"][0]
    candidate = next(c for c in Store.candidates(e["id"]) if c["id"] == credit.entity_id)
    Store.match(e["id"], [("Expense", credit.entity_id, "20", candidate["hash"])], e["token"])
    credit.notes = "Changed credit memo evidence"
    ExpenseStore.save(credit)
    assert Store.report(period)["entries"][0]["status"] == "Changed source"
    assert not any(c.entity_id == credit.entity_id for c in load_data().cash_entries)
    candidate = next(c for c in Store.candidates(e["id"]) if c["id"] == credit.entity_id)
    e = Store.report(period)["entries"][0]
    Store.match(e["id"], [("Expense", credit.entity_id, "20", candidate["hash"])], e["token"])
    assert Store.report(period)["entries"][0]["status"] == "Matched"


def test_supplier_refund_cannot_mark_invoice_paid(transactions, tmp_path):
    purchase, *_ = transactions
    credit = supplier_credit(purchase)
    ExpenseStore.save(credit)
    _, period = setup_review(tmp_path, [["2026-01-20", "Refund", "20", "20"]])
    e = Store.report(period)["entries"][0]
    candidate = next(c for c in Store.candidates(e["id"]) if c["id"] == credit.entity_id)
    Store.match(e["id"], [("Expense", credit.entity_id, "20", candidate["hash"])], e["token"])
    e = Store.report(period)["entries"][0]
    with pytest.raises(ValueError, match="before recording payment"):
        Store.record_invoice_payment(e["id"], e["token"])


def test_import_pending_reimport_overlap_and_controls(selected_database, tmp_path):
    rows = [
        ["PENDING - 02/01/2026", "Pending", "- $9", "PENDING"],
        ["2026-01-20", "Debit", "- $20", "$80"],
        ["2026-01-10", "Deposit", "+ $100", "$100"],
    ]
    path = statement(tmp_path, rows)
    preview = parse_statement(path)
    assert len(preview.pending) == 1
    account = Store.add_account("Bank", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "0", "80")
    assert Store.import_csv(account, preview, path.name) == 2
    assert Store.import_csv(account, preview, path.name) == 0
    overlapping = statement(tmp_path, rows[1:], "overlap.csv")
    assert Store.import_csv(account, parse_statement(overlapping), overlapping.name) == 0
    report = Store.report(period)
    assert report["difference"] == 0 and len(report["entries"]) == 2
    assert report["activity"] == Decimal("80")
    assert report["warnings"]  # unresolved
    Store.review(period, report["hash"])
    assert not Store.report(period)["changed"]
    e = report["entries"][0]
    Store.classify(e["id"], "Owner Contribution", "Personal funds", "", e["token"])
    assert Store.report(period)["changed"]


def test_account_rename_preserves_bank_records_and_review(selected_database, tmp_path):
    account, period = setup_review(tmp_path, [["2026-01-02", "Deposit", "50", "50"]])
    before = Store.report(period)
    Store.review(period, before["hash"])
    before = Store.report(period)
    saved = next(item for item in Store.accounts() if item["id"] == account)
    Store.rename_account(account, "  Clear account name  ", digest(saved))
    after = Store.report(period)
    assert after["account"] == {**saved, "name": "Clear account name"}
    assert after["entries"] == before["entries"] and after["imports"] == before["imports"]
    assert after["period"] == before["period"] and not after["changed"]
    with pytest.raises(ValueError, match="changed since preview"):
        Store.rename_account(account, "Stale edit", digest(saved))
    current = after["account"]
    Store.add_account("Other account", "Checking")
    with pytest.raises(ValueError, match="already uses"):
        Store.rename_account(account, "OTHER ACCOUNT", digest(current))
    with pytest.raises(ValueError, match="name is required"):
        Store.rename_account(account, " ", digest(current))


@pytest.mark.parametrize("value", ["NaN", "Infinity", "0.001", "abc", "1000000000001", "1e100"])
def test_bank_amount_rejects_invalid(value):
    with pytest.raises(ValueError):
        amount(value)


def test_invalid_csv_atomic_import(selected_database, tmp_path):
    path = statement(tmp_path, [["2026-01-02", "A", "1", "3"], ["2026-01-01", "B", "1", "1"]])
    with pytest.raises(ValueError, match="Running balances"):
        parse_statement(path)
    path.write_text("Date,Amount\n2026-01-01,2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="columns"):
        parse_statement(path)


@pytest.mark.parametrize("paired_files", ["legacy", "posted"], indirect=True)
@pytest.mark.parametrize("incremental", [False, True])
def test_interim_import_matching_and_statement_completion(transactions, tmp_path, paired_files, incremental):
    csv_path, pdf = paired_files
    original = csv_path.read_bytes()
    lines = csv_path.read_text(encoding="utf-8").splitlines()
    partial = tmp_path / "month-to-date.csv"
    partial.write_text("\n".join([lines[0], next(line for line in lines if ",Deposit," in line)]) + "\n",
                       encoding="utf-8")
    account = Store.add_account("In-progress checking", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "", "", interim=True)
    preview = parse_interim_statement(partial)
    assert preview.evidence is None and preview.rows[0].balance is None
    assert Store.import_csv(account, preview, partial.name, period_id=period) == 1
    assert Store.import_csv(account, preview, partial.name, period_id=period) == 0
    entry = Store.report(period)["entries"][0]
    invoice = transactions[2]
    candidate = next(item for item in Store.candidates(entry["id"]) if item["id"] == invoice.entity_id)
    Store.match(entry["id"], [("Invoice", invoice.entity_id, "50", candidate["hash"])], entry["token"])
    allocations = Store.report(period)["entries"][0]["allocations"]
    if incremental:
        assert Store.import_csv(account, parse_interim_statement(csv_path), csv_path.name, period_id=period) == 2
    report = Store.report(period)
    assert is_interim(report["period"]) and report["difference"] is None
    assert all(e["balance"] == "" and e["balance_kind"] == "unverified" for e in report["entries"])
    assert any("Balance verification pending" in warning for warning in report["warnings"])
    assert any(c.entity_id == invoice.entity_id for c in load_data().cash_entries)
    with pytest.raises(ValueError, match="Balance verification pending"):
        Store.review(period, report["hash"])
    verified = parse_statement_pair(csv_path, pdf)
    with pytest.raises(ValueError, match="complete CSV and statement PDF in Bank Files"):
        Store.import_csv(account, verified, csv_path.name, period_id=period)
    assert Store.import_csv(account, verified, csv_path.name,
                            period_id=period, complete_interim=True) == (0 if incremental else 2)
    report = Store.report(period)
    assert not is_interim(report["period"]) and report["difference"] == 0
    assert (report["period"]["opening"], report["period"]["closing"]) == ("100.00", "135.00")
    assert not report["period"]["reviewed_hash"]
    assert len(report["entries"]) == 3
    assert all(e["balance_kind"] == "daily" and e["balance"] for e in report["entries"])
    assert next(e for e in report["entries"] if e["id"] == entry["id"])["allocations"] == allocations
    assert not InvoiceStore.load(invoice.entity_id).paid_date
    assert verified.evidence is not None
    assert json.loads(report["imports"][-1]["evidence_json"])["sha256"] == verified.evidence.sha256
    assert csv_path.read_bytes() == original
    Store.review(period, report["hash"])


def test_interim_import_and_edit_require_explicit_mode(selected_database, paired_files):
    csv_path, pdf = paired_files
    preview = parse_interim_statement(csv_path)
    account = Store.add_account("Synthetic", "Checking")
    completed = Store.save_period(account, "2026-01-01", "2026-01-31", "100", "135")
    with pytest.raises(ValueError, match="require an in-progress period"):
        Store.import_csv(account, preview, csv_path.name, period_id=completed)
    period = Store.save_period(account, "2026-02-01", "2026-02-28", "", "", interim=True)
    with pytest.raises(ValueError, match="outside the in-progress period"):
        Store.import_csv(account, preview, csv_path.name, period_id=period)
    report = Store.report(period)
    with pytest.raises(ValueError, match="complete CSV and statement PDF in Bank Files"):
        Store.save_period(account, "2026-02-01", "2026-02-28", "0", "0",
                          identity=period, expected=digest(report["period"]))
    assert Store.report(period) == report
    assert not Store.report(completed)["entries"]
    Store.save_period(account, "2026-02-01", "2026-02-28", "", "", "Changed since preview",
                      identity=period, expected=digest(report["period"]), interim=True)
    updated = Store.report(period)
    with pytest.raises(ValueError, match="changed since preview"):
        Store.import_csv(account, parse_statement_pair(csv_path, pdf), csv_path.name, period_id=period,
                         complete_interim=True, expected_period=digest(report["period"]))
    assert Store.report(period) == updated


def test_import_creates_in_progress_period_only_with_its_rows(selected_database, paired_files):
    csv_path, _pdf = paired_files
    preview = parse_interim_statement(csv_path)
    account = Store.add_account("Synthetic", "Checking")
    with pytest.raises(ValueError, match="outside the in-progress period"):
        Store.import_csv(account, preview, csv_path.name, create_period=("2026-02-01", "2026-02-28", "", ""))
    assert not Store.periods(account)
    assert Store.import_csv(account, preview, csv_path.name, create_period=("2026-01-01", "2026-01-31", "", "")) == 3
    period = Store.periods(account)[0]
    assert is_interim(period) and (period["starts"], period["ends"]) == ("2026-01-01", "2026-01-31")
    assert len(Store.report(period["id"])["entries"]) == 3


def test_interim_completion_rejects_activity_missing_from_statement(selected_database, tmp_path, paired_files):
    csv_path, pdf = paired_files
    extra = tmp_path / "extra.csv"
    extra.write_text("Transaction Date,Transaction Description,Amount\n2026-01-04,Unexplained,-2\n",
                     encoding="utf-8")
    account = Store.add_account("Synthetic", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "", "", interim=True)
    Store.import_csv(account, parse_interim_statement(extra), extra.name, period_id=period)
    before = Store.report(period)
    with pytest.raises(ValueError, match="full statement"):
        Store.import_csv(account, parse_statement_pair(csv_path, pdf), csv_path.name,
                         period_id=period, complete_interim=True)
    assert Store.report(period) == before


@pytest.mark.parametrize("overlaps_prior", [False, True])
def test_interim_completion_uses_statement_dates_without_overlapping_periods(
    selected_database, tmp_path, paired_files, overlaps_prior,
):
    import fitz

    csv_path, pdf = paired_files
    with fitz.open(pdf) as document:
        text = document[0].get_text()
    text = (text.replace("01/01/2026", "12/31/2025") if overlaps_prior
            else text.replace("01/31/2026", "01/30/2026"))
    final_pdf = tmp_path / "final-period.pdf"
    with fitz.open() as document:
        document.new_page().insert_text((40, 40), text, fontsize=9)
        document.save(final_pdf)
    account = Store.add_account("Synthetic", "Checking")
    Store.save_period(account, "2025-12-01", "2025-12-31", "100", "100")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "", "", interim=True)
    Store.import_csv(account, parse_interim_statement(csv_path), csv_path.name, period_id=period)
    before = Store.report(period)
    preview = parse_statement_pair(csv_path, final_pdf)
    if overlaps_prior:
        with pytest.raises(ValueError, match="cannot overlap"):
            Store.import_csv(account, preview, csv_path.name, period_id=period, complete_interim=True)
        assert Store.report(period) == before
    else:
        assert Store.import_csv(account, preview, csv_path.name, period_id=period, complete_interim=True) == 0
        assert Store.report(period)["period"]["ends"] == "2026-01-30"
        assert Store.report(period)["difference"] == 0


@pytest.mark.parametrize("description", ["Coffee", "OTHER WORDING"])
def test_interim_repeated_charges_need_unambiguous_overlap(selected_database, tmp_path, description):
    csv_path, pdf = repeated_purchase_files(tmp_path)
    partial = tmp_path / "earlier.csv"
    partial.write_text(f"Transaction Date,Transaction Description,Amount\n2026-01-03,{description},-5\n",
                       encoding="utf-8")
    account = Store.add_account("Synthetic", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "", "", interim=True)
    Store.import_csv(account, parse_interim_statement(partial), partial.name, period_id=period)
    before = Store.report(period)
    if description != "Coffee":
        with pytest.raises(ValueError, match="Ambiguous overlapping"):
            Store.import_csv(account, parse_interim_statement(csv_path), csv_path.name, period_id=period)
        assert Store.report(period) == before
    else:
        assert Store.import_csv(account, parse_interim_statement(csv_path), csv_path.name, period_id=period) == 1
        assert Store.import_csv(account, parse_statement_pair(csv_path, pdf), csv_path.name,
                                period_id=period, complete_interim=True) == 0
        assert len(Store.report(period)["entries"]) == 2


def test_interim_changed_wording_needs_statement_verification(selected_database, tmp_path, paired_files):
    csv_path, pdf = paired_files
    earlier = tmp_path / "earlier.csv"
    earlier.write_text("Transaction Date,Transaction Description,Amount\n2026-01-02,OLD DEPOSIT WORDING,50\n",
                       encoding="utf-8")
    account = Store.add_account("Synthetic", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "", "", interim=True)
    Store.import_csv(account, parse_interim_statement(earlier), earlier.name, period_id=period)
    before = Store.report(period)
    with pytest.raises(ValueError, match="Ambiguous overlapping"):
        Store.import_csv(account, parse_interim_statement(csv_path), csv_path.name, period_id=period)
    assert Store.report(period) == before
    assert Store.import_csv(account, parse_statement_pair(csv_path, pdf), csv_path.name,
                            period_id=period, complete_interim=True) == 2
    assert Store.report(period)["difference"] == 0


def test_interim_balance_exports_still_reject_changed_balances(selected_database, tmp_path):
    account = Store.add_account("Synthetic", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "", "", interim=True)
    first = statement(tmp_path, [["2026-01-02", "Deposit", "50", "150"]])
    Store.import_csv(account, parse_statement(first), first.name, period_id=period)
    before = Store.report(period)
    other = statement(tmp_path, [["2026-01-02", "Deposit", "50", "151"]], "other.csv")
    with pytest.raises(ValueError, match="changed balance"):
        Store.import_csv(account, parse_statement(other), other.name, period_id=period)
    assert Store.report(period) == before


def test_interim_state_survives_recovery(selected_database, tmp_path, monkeypatch, paired_files):
    from qms_common import database
    csv_path, _pdf = paired_files
    account = Store.add_account("Synthetic", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "", "", interim=True)
    Store.import_csv(account, parse_interim_statement(csv_path), csv_path.name, period_id=period)
    before = Store.report(period)
    snapshot = create_recovery_snapshot(selected_database)
    restored = tmp_path / "restored-interim.sqlite3"
    restore_database_from_exports(restored, snapshot)
    monkeypatch.setattr(database, "_database_path", restored)
    assert Store.report(period) == before


@pytest.mark.parametrize("paired_files", ["legacy", "posted"], indirect=True)
def test_paired_statement_rejects_partial_statement_preserving_existing_matches(
    selected_database, tmp_path, paired_files,
):
    csv_path, pdf = paired_files
    account = Store.add_account("Synthetic", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "100", "135")
    prior = statement(tmp_path, [["2026-01-02", "Deposit", "50", "150"]], "prior.csv")
    Store.import_csv(account, parse_statement(prior), prior.name)
    old = Store.report(period)["entries"][0]
    Store.classify(old["id"], "Owner Contribution", "Confirmed", "", old["token"])
    before = Store.report(period)
    preview = parse_statement_pair(csv_path, pdf)
    with pytest.raises(ValueError, match="statement overlaps existing bank activity") as raised:
        Store.import_csv(account, preview, csv_path.name, period_id=period)
    assert "2026-01-03 withdrawal $10.00: Open ERP already has 0 transaction(s), but the PDF lists 1." in str(raised.value)
    assert "2026-01-03 withdrawal $5.00: Open ERP already has 0 transaction(s), but the PDF lists 1." in str(raised.value)
    assert Store.report(period) == before


@pytest.mark.parametrize("paired_files", ["legacy", "posted"], indirect=True)
def test_standard_csv_after_paired_import_does_not_duplicate_daily_rows(selected_database, tmp_path, paired_files):
    csv_path, pdf = paired_files
    account = Store.add_account("Synthetic", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "100", "135")
    paired = parse_statement_pair(csv_path, pdf)
    assert Store.import_csv(account, paired, csv_path.name, period_id=period) == 3

    standard = statement(tmp_path, [
        ["2026-01-03", "Purchase B", "-10", "135"],
        ["2026-01-03", "Purchase A", "-5", "145"],
        ["2026-01-02", "Deposit", "50", "150"],
    ], "standard.csv")
    assert Store.import_csv(account, parse_statement(standard), standard.name) == 0

    report = Store.report(period)
    assert len(report["entries"]) == 3
    assert report["difference"] == Decimal("0.00")


@pytest.mark.parametrize("paired_files", ["posted"], indirect=True)
def test_posted_csv_preserves_original_and_legacy_matches(selected_database, tmp_path, paired_files):
    csv_path, pdf = paired_files
    original = csv_path.read_bytes()
    preview = parse_statement_pair(csv_path, pdf)
    assert preview.sha256 == hashlib.sha256(original).hexdigest()
    assert csv_path.read_bytes() == original
    assert not preview.pending
    assert [(row.date, row.amount, row.balance, row.balance_kind) for row in preview.rows] == [
        ("2026-01-03", Decimal("-10"), Decimal("135"), "daily"),
        ("2026-01-03", Decimal("-5"), Decimal("135"), "daily"),
        ("2026-01-02", Decimal("50"), Decimal("150"), "daily"),
    ]
    legacy = tmp_path / "legacy.csv"
    legacy.write_text("Transaction Date,Transaction Description,Amount\n"
                      "2026-01-03,Purchase B,-10\n2026-01-03,Purchase A,-5\n"
                      "2026-01-02,Deposit,50\n", encoding="utf-8")
    prior = parse_statement_pair(legacy, pdf)
    assert [row.key for row in preview.rows] == [row.key for row in prior.rows]
    account = Store.add_account("Synthetic", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "100", "135")
    Store.import_csv(account, prior, legacy.name, period_id=period)
    deposit = next(e for e in Store.report(period)["entries"] if e["amount"] == "50.00")
    Store.classify(deposit["id"], "Owner Contribution", "Confirmed", "", deposit["token"])
    before = Store.report(period)["entries"]
    assert Store.import_csv(account, preview, csv_path.name, period_id=period) == 0
    assert Store.import_csv(account, preview, csv_path.name, period_id=period) == 0
    assert Store.report(period)["entries"] == before


@pytest.mark.parametrize("when,withdrawal,deposit,error", [
    ("01/03/2026", "", "", "Exactly one"),
    ("01/03/2026", "-10", "10", "Exactly one"),
    ("01/03/2026", "10", "", "Withdrawals must be negative"),
    ("01/03/2026", "", "-10", "Deposits must be positive"),
    ("01/32/2026", "-10", "", "does not match format"),
])
def test_posted_csv_rejects_invalid_fields(paired_files, when, withdrawal, deposit, error):
    csv_path, pdf = paired_files
    with csv_path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["Date", "Description", "Withdrawals", "Deposits", "Category"])
        writer.writerow([when, "Synthetic purchase", withdrawal, deposit, "Utilities"])
    with pytest.raises(ValueError, match=f"CSV line 2: .*{error}"):
        parse_statement_pair(csv_path, pdf)


@pytest.mark.parametrize("paired_files", ["posted"], indirect=True)
@pytest.mark.parametrize("change", ["amount", "missing", "extra", "order"])
def test_posted_csv_requires_matching_pdf_activity(paired_files, change):
    csv_path, pdf = paired_files
    rows = csv_path.read_text(encoding="utf-8").splitlines()
    if change == "amount":
        rows[1] = rows[1].replace("-10.0", "-11")
    elif change == "missing":
        rows.pop(1)
    elif change == "extra":
        rows.insert(1, rows[1])
    else:
        rows[1:] = reversed(rows[1:])
    csv_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="newest-first" if change == "order" else "do not match") as raised:
        parse_statement_pair(csv_path, pdf)
    missing, extra = {
        "amount": ("2026-01-03 withdrawal $10.00", "2026-01-03 withdrawal $11.00"),
        "missing": ("2026-01-03 withdrawal $10.00", "none"),
        "extra": ("none", "2026-01-03 withdrawal $10.00"),
    }.get(change, (None, None))
    if missing:
        assert f"In the PDF but missing from the CSV: {missing}" in str(raised.value)
        assert f"In the CSV but not in the PDF: {extra}" in str(raised.value)


def test_paired_statement_rejects_missing_or_ambiguous_activity(selected_database, paired_files):
    csv_path, pdf = paired_files
    original = csv_path.read_text()
    csv_path.write_text(original.replace("Purchase B,-10", "Purchase B,-11"))
    with pytest.raises(ValueError, match="do not match"):
        parse_statement_pair(csv_path, pdf)
    csv_path.write_text(original + "2026-01-03,Purchase A,-5\n")
    with pytest.raises(ValueError, match="do not match"):
        parse_statement_pair(csv_path, pdf)


def repeated_purchase_files(tmp_path):
    import csv
    import fitz

    text = """PNC
For the Period 01/01/2026 to 01/31/2026
Balance Summary
Beginning balance
Deposits and other additions
Checks and other deductions
Ending balance
100.00
0.00
10.00
90.00
Daily Balance
01/01
100.00
01/03
90.00
Activity Detail
Debit Card Purchases
01/03
5.00
Coffee
01/03
5.00
Coffee
Detail of Services
"""
    pdf = tmp_path / "repeat-statement.pdf"
    with fitz.open() as document:
        document.new_page().insert_text((40, 40), text, fontsize=9)
        document.save(pdf)
    csv_path = tmp_path / "repeat-activity.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["Transaction Date", "Transaction Description", "Amount"])
        writer.writerows([["2026-01-03", "Coffee", "-5"], ["2026-01-03", "Coffee", "-5"]])
    return csv_path, pdf


def test_paired_statement_imports_repeated_identical_charges_with_warning(selected_database, tmp_path):
    csv_path, pdf = repeated_purchase_files(tmp_path)
    preview = parse_statement_pair(csv_path, pdf)
    assert len(preview.rows) == 2 and len({row.key for row in preview.rows}) == 2
    assert any("indistinguishable repeated" in warning for warning in preview.warnings)
    account = Store.add_account("Synthetic", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "100", "90")
    assert Store.import_csv(account, preview, csv_path.name, period_id=period) == 2
    assert Store.import_csv(account, preview, csv_path.name, period_id=period) == 0
    report = Store.report(period)
    assert report["difference"] == 0 and len(report["entries"]) == 2


def test_repeated_charges_are_not_duplicated_by_an_overlapping_paired_import(selected_database, tmp_path):
    csv_path, pdf = repeated_purchase_files(tmp_path)
    account = Store.add_account("Synthetic", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "100", "90")
    Store.import_csv(account, parse_statement_pair(csv_path, pdf), csv_path.name, period_id=period)
    second = tmp_path / "second"
    second.mkdir()
    csv_again, pdf_again = repeated_purchase_files(second)
    csv_again.write_bytes(csv_again.read_bytes() + b"\n")
    assert Store.import_csv(account, parse_statement_pair(csv_again, pdf_again), csv_again.name,
                            period_id=period) == 0
    assert len(Store.report(period)["entries"]) == 2


def test_paired_statement_refuses_wrong_period_without_importing(selected_database, paired_files):
    csv_path, pdf = paired_files
    account = Store.add_account("Synthetic", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "100", "136")
    with pytest.raises(ValueError, match="closing balance"):
        Store.import_csv(account, parse_statement_pair(csv_path, pdf), csv_path.name, period_id=period)
    assert not Store.report(period)["entries"]
    assert not Store.report(period)["imports"]


@pytest.mark.parametrize("existing", [2, 3])
def test_paired_statement_rejects_ambiguous_prior_rows_atomically(
    selected_database, tmp_path, paired_files, existing,
):
    csv_path, pdf = paired_files
    account = Store.add_account("Synthetic", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "100", "135")
    prior = statement(tmp_path, [["2026-01-02", "Deposit", "50", str(100 + 50 * n)]
                                 for n in range(existing, 0, -1)], "duplicates.csv")
    Store.import_csv(account, parse_statement(prior), prior.name)
    with pytest.raises(ValueError, match=f"already has {existing} transaction.*PDF lists 1"):
        Store.import_csv(account, parse_statement_pair(csv_path, pdf), csv_path.name, period_id=period)
    report = Store.report(period)
    assert len(report["entries"]) == existing and len(report["imports"]) == 1


@pytest.mark.parametrize("paired_files", ["posted"], indirect=True)
@pytest.mark.parametrize("existing", [1, 2, 3])
def test_paired_statement_requires_complete_activity_with_other_wording(
    selected_database, tmp_path, paired_files, existing,
):
    csv_path, pdf = paired_files
    account = Store.add_account("Synthetic", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "100", "135")
    prior = statement(tmp_path, [
        ["2026-01-03", "PURCHASE B DEBIT CARD", "-10", "135"],
        ["2026-01-03", "PURCHASE A DEBIT CARD", "-5", "145"],
        ["2026-01-02", "MOBILE DEPOSIT", "50", "150"],
    ][-existing:], "earlier-export.csv")
    assert Store.import_csv(account, parse_statement(prior), prior.name) == existing
    deposit = next(e for e in Store.report(period)["entries"] if e["amount"] == "50.00")
    Store.classify(deposit["id"], "Owner Contribution", "Confirmed", "", deposit["token"])
    before = Store.report(period)
    preview = parse_statement_pair(csv_path, pdf)
    if existing < 3:
        with pytest.raises(ValueError, match="statement overlaps existing bank activity"):
            Store.import_csv(account, preview, csv_path.name, period_id=period)
        assert Store.report(period) == before
    else:
        assert Store.import_csv(account, preview, csv_path.name, period_id=period) == 0
        assert Store.report(period)["entries"] == before["entries"]


@pytest.mark.parametrize("existing", [1, 3])
def test_paired_statement_rejects_partial_activity_with_other_wording(selected_database, tmp_path, existing):
    csv_path, pdf = repeated_purchase_files(tmp_path)
    account = Store.add_account("Synthetic", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "100", "90")
    prior = statement(tmp_path, [["2026-01-03", "COFFEE SHOP", "-5", str(100 - 5 * n)]
                                 for n in range(existing, 0, -1)], "earlier-export.csv")
    Store.import_csv(account, parse_statement(prior), prior.name)
    with pytest.raises(ValueError, match="already has .* PDF lists 2"):
        Store.import_csv(account, parse_statement_pair(csv_path, pdf), csv_path.name, period_id=period)
    report = Store.report(period)
    assert len(report["entries"]) == existing and len(report["imports"]) == 1


def test_paired_statement_rejects_statement_balance_mismatch(selected_database, tmp_path, paired_files):
    import fitz
    csv_path, pdf = paired_files
    with fitz.open(pdf) as original:
        text = original[0].get_text().replace("135.00\nActivity Detail", "134.00\nActivity Detail")
    altered = fitz.open()
    altered.new_page().insert_text((40, 40), text, fontsize=9)
    altered.save(tmp_path / "incorrect.pdf")
    altered.close()
    with pytest.raises(ValueError, match="daily balance"):
        parse_statement_pair(csv_path, tmp_path / "incorrect.pdf")


def test_paired_statement_evidence_survives_recovery(selected_database, tmp_path, monkeypatch, paired_files):
    from qms_common.database import open_connection
    from finance import bank_import_files

    csv_path, pdf = paired_files
    root = tmp_path / "erp"
    root.mkdir()
    monkeypatch.setattr(bank_import_files, "current_document_root", lambda: root)
    account = Store.add_account("Synthetic", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "100", "135")
    preview = parse_statement_pair(csv_path, pdf)
    bank_import_files.import_with_files(account, preview, csv_path, pdf_path=pdf, period_id=period)
    snapshot = create_recovery_snapshot(selected_database)
    restored = tmp_path / "restored-paired.sqlite3"
    restore_database_from_exports(restored, snapshot)
    with open_connection(restored) as c:
        row = c.execute("SELECT evidence_json,csv_link,pdf_link FROM finance_bank_imports").fetchone()
        evidence = json.loads(row["evidence_json"])
        assert evidence["sha256"] == preview.evidence.sha256
        assert row["csv_link"] and row["pdf_link"]
        assert c.execute("SELECT COUNT(*) FROM finance_bank_transactions WHERE balance_kind='daily'").fetchone()[0] == 3
        assert not c.execute("PRAGMA foreign_key_check").fetchall()


def test_legacy_recovery_without_bank_file_links(selected_database, tmp_path, paired_files):
    from qms_common.database import open_connection

    csv_path, pdf = paired_files
    account = Store.add_account("Synthetic", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "100", "135")
    Store.import_csv(account, parse_statement_pair(csv_path, pdf), csv_path, period_id=period)
    snapshot = create_recovery_snapshot(selected_database)
    finance_file = snapshot / "finance.json"
    payload = json.loads(finance_file.read_text(encoding="utf-8"))
    for row in payload["tables"]["finance_bank_imports"]:
        row.pop("csv_link")
        row.pop("pdf_link")
    finance_file.write_text(json.dumps(payload), encoding="utf-8")
    restored = tmp_path / "restored-legacy.sqlite3"
    restore_database_from_exports(restored, snapshot)
    with open_connection(restored) as c:
        row = c.execute("SELECT csv_link,pdf_link FROM finance_bank_imports").fetchone()
        assert tuple(row) == ("", "")
        assert c.execute("SELECT COUNT(*) FROM finance_bank_transactions").fetchone()[0] == 3
        assert not c.execute("PRAGMA foreign_key_check").fetchall()


def test_partial_split_capacity_stale_and_concurrency(transactions, tmp_path):
    purchase, *_ = transactions
    account, period = setup_review(tmp_path, [
        ["2026-01-20", "Second payment", "-28", "42"],
        ["2026-01-10", "First payment", "-30", "70"],
        ["2026-01-01", "Owner funds", "100", "100"],
    ])
    report = Store.report(period)
    first = next(e for e in report["entries"] if e["amount"] == "-30.00")
    second = next(e for e in report["entries"] if e["amount"] == "-28.00")
    candidate = next(c for c in Store.candidates(first["id"]) if c["id"] == purchase.entity_id)
    allocation = ("Expense", purchase.entity_id, "30", candidate["hash"])
    Store.match(first["id"], [allocation], first["token"])
    with pytest.raises(ValueError, match="changed since preview"):
        Store.match(first["id"], [], first["token"])
    Store.match(second["id"], [("Expense", purchase.entity_id, "28", candidate["hash"])], second["token"])
    assert sum(e["status"] == "Matched" for e in Store.report(period)["entries"]) == 2
    other = Store.add_account("Other account", "Checking")
    other_period = Store.save_period(other, "2026-01-01", "2026-01-31", "1", "0")
    path = statement(tmp_path, [["2026-01-02", "Duplicate use", "-1", "0"]], "other.csv")
    Store.import_csv(other, parse_statement(path), path.name)
    third = Store.report(other_period)["entries"][0]
    with pytest.raises(ValueError, match="remaining"):
        Store.match(third["id"], [("Expense", purchase.entity_id, "1", candidate["hash"])], third["token"])
    purchase.notes = "Changed source evidence"
    ExpenseStore.save(purchase)
    assert sum(e["status"] == "Changed source" for e in Store.report(period)["entries"]) == 2


def test_grouped_invoice_match_and_explicit_payment(transactions, tmp_path):
    purchase, po, invoice, _ = transactions
    _, period = setup_review(tmp_path, [["2026-01-20", "Customer", "100", "100"]])
    e = Store.report(period)["entries"][0]
    candidate = next(c for c in Store.candidates(e["id"]) if c["id"] == invoice.entity_id)
    Store.match(e["id"], [("Invoice", invoice.entity_id, "100", candidate["hash"])], e["token"])
    assert not InvoiceStore.load(invoice.entity_id).paid_date
    e = Store.report(period)["entries"][0]
    Store.record_invoice_payment(e["id"], e["token"])
    assert InvoiceStore.load(invoice.entity_id).paid_date == "2026-01-20"
    e = Store.report(period)["entries"][0]
    assert e["status"] == "Matched"
    with pytest.raises(ValueError, match="already marked paid"):
        Store.record_invoice_payment(e["id"], e["token"])


def test_partial_invoice_cannot_be_marked_paid(transactions, tmp_path):
    invoice = transactions[2]
    _, period = setup_review(tmp_path, [["2026-01-20", "Partial", "20", "20"]])
    e = Store.report(period)["entries"][0]
    candidate = Store.candidates(e["id"])[0]
    Store.match(e["id"], [("Invoice", invoice.entity_id, "20", candidate["hash"])], e["token"])
    e = Store.report(period)["entries"][0]
    with pytest.raises(ValueError, match="full invoice"):
        Store.record_invoice_payment(e["id"], e["token"])
    assert not InvoiceStore.load(invoice.entity_id).paid_date


def test_other_income_enters_finance_once_and_exclusions(transactions, tmp_path):
    account, period = setup_review(tmp_path, [
        ["2026-01-20", "Bank bonus", "40", "140"],
        ["2026-01-10", "Owner contribution", "100", "100"],
    ])
    report = Store.report(period)
    for e in report["entries"]:
        kind = "Other Income" if e["description"] == "Bank bonus" else "Owner Contribution"
        Store.classify(e["id"], kind, "Owner confirmed", "", e["token"])
    data = load_data()
    assert data.actuals(2026, as_of=date(2026, 1, 31))[0].revenue == Decimal("140")
    income = details(data, "Revenue", 2026, [1], date(2026, 1, 31))
    assert sum(r.amount for r in income) == Decimal("140")
    assert any(r.source == "Bank Other Income" for r in income)
    e = next(e for e in Store.report(period)["entries"] if e["description"] == "Bank bonus")
    Store.classify(e["id"], "Unresolved", "Recheck", "", e["token"])
    assert load_data().actuals(2026, as_of=date(2026, 1, 31))[0].revenue == Decimal("100")


def test_create_expense_atomic_match_and_no_duplicate(transactions, tmp_path):
    _, _, _, categories = transactions
    _, period = setup_review(tmp_path, [
        ["2026-01-20", "New cost", "-12", "8"], ["2026-01-01", "Funds", "20", "20"],
    ])
    e = next(e for e in Store.report(period)["entries"] if e["amount"] == "-12.00")
    supplier = ExpenseStore.references("suppliers")[0]["id"]
    p = Purchase(supplier_id=supplier, expense_date="2026-01-18", lines=[
        ExpenseLine(category_id=categories["OFFICE"], description="New cost", quantity=None,
                    pricing_mode="Flat Amount", price=Decimal("12")),
    ])
    Store.create_expense(e["id"], p, e["token"])
    assert Store.report(period)["entries"][-1]["status"] == "Matched"
    with pytest.raises(ValueError):
        Store.create_expense(e["id"], p, e["token"])
    assert ExpenseStore.load(p.entity_id).total == Decimal("12")


@pytest.fixture
def registry_expense(transactions, tmp_path):
    contact = Customer(name="MSI Viking", customer_code="MSV", is_customer=False, is_supplier=True)
    CustomerStore.save(contact)
    _, period = setup_review(tmp_path, [
        ["2026-01-20", "Calibration service", "-12", "8"], ["2026-01-01", "Funds", "20", "20"],
    ])
    entry = next(e for e in Store.report(period)["entries"] if e["amount"] == "-12.00")
    purchase = Purchase(supplier_id=contact.entity_id, expense_date="2026-01-18", lines=[
        ExpenseLine(category_id=transactions[3]["OFFICE"], description="Calibration service",
                    quantity=None, pricing_mode="Flat Amount", price=Decimal("12")),
    ])
    return contact, purchase, entry, period


def test_create_expense_resolves_registry_supplier_and_matches_atomically(registry_expense):
    contact, purchase, entry, period = registry_expense
    before = len(ExpenseStore.references("suppliers"))
    Store.create_expense(entry["id"], purchase, entry["token"], supplier_name=" msi viking ")
    assert purchase.supplier_id != contact.entity_id
    assert ExpenseStore.load(purchase.entity_id) == purchase
    suppliers = ExpenseStore.references("suppliers")
    assert len(suppliers) == before + 1
    assert next(row for row in suppliers if row["id"] == purchase.supplier_id)["name"] == "MSI Viking"
    matched = next(e for e in Store.report(period)["entries"] if e["id"] == entry["id"])
    assert matched["status"] == "Matched"
    assert matched["allocations"][0]["source_id"] == purchase.entity_id
    assert CustomerStore.load(contact.entity_id) == contact


def test_create_expense_reuses_payee_added_since_preview(registry_expense, transactions):
    contact, purchase, entry, _ = registry_expense
    original = ExpenseStore.load(transactions[0].entity_id)
    identity = ExpenseStore.save_reference("suppliers", "msi viking")
    before = ExpenseStore.references("suppliers")
    Store.create_expense(entry["id"], purchase, entry["token"], supplier_name=contact.name)
    assert purchase.supplier_id == identity
    assert ExpenseStore.references("suppliers") == before
    assert ExpenseStore.load(original.entity_id) == original


@pytest.mark.parametrize("change", ["inactive", "role", "rename", "delete"])
def test_create_expense_rechecks_registry_supplier_before_writing(registry_expense, change):
    contact, purchase, entry, period = registry_expense
    if change == "delete":
        CustomerStore.delete(contact.entity_id)
    else:
        if change == "inactive":
            contact.inactive = True
        elif change == "role":
            contact.is_customer, contact.is_supplier = True, False
        else:
            contact.name = "Renamed supplier"
        CustomerStore.save(contact)
    suppliers = ExpenseStore.references("suppliers")
    with pytest.raises(ValueError, match="active supplier"):
        Store.create_expense(entry["id"], purchase, entry["token"], supplier_name="MSI Viking")
    assert purchase.supplier_id == contact.entity_id
    assert ExpenseStore.load(purchase.entity_id) is None
    assert ExpenseStore.references("suppliers") == suppliers
    assert next(e for e in Store.report(period)["entries"] if e["id"] == entry["id"])["allocations"] == []


@pytest.mark.parametrize("failure", ["stale", "category", "allocation"])
def test_create_expense_failure_leaves_no_registry_payee_or_purchase(registry_expense, monkeypatch, failure):
    from finance import reconciliation
    contact, purchase, entry, period = registry_expense
    suppliers = ExpenseStore.references("suppliers")
    if failure == "stale":
        Store.annotate(entry["id"], "Changed since preview", "", entry["token"])
    elif failure == "category":
        purchase.lines[0].category_id = "missing"
    else:
        def fail(*args, **kwargs):
            raise ValueError("Synthetic allocation failure")
        monkeypatch.setattr(reconciliation, "allocate", fail)
    with pytest.raises(ValueError):
        Store.create_expense(entry["id"], purchase, entry["token"], supplier_name=contact.name)
    assert purchase.supplier_id == contact.entity_id
    assert ExpenseStore.references("suppliers") == suppliers
    assert ExpenseStore.load(purchase.entity_id) is None
    assert next(e for e in Store.report(period)["entries"] if e["id"] == entry["id"])["allocations"] == []


def test_create_expense_duplicate_guard_does_not_create_registry_payee(registry_expense, transactions):
    contact, purchase, entry, _ = registry_expense
    duplicate = transactions[0].duplicate()
    duplicate.lines = [ExpenseLine(
        category_id=transactions[3]["OFFICE"], description="Same total", price=Decimal("12"),
    )]
    duplicate.tax = duplicate.shipping = None
    ExpenseStore.save(duplicate)
    suppliers = ExpenseStore.references("suppliers")
    with pytest.raises(ValueError, match="explicitly confirm"):
        Store.create_expense(entry["id"], purchase, entry["token"], supplier_name=contact.name)
    assert ExpenseStore.references("suppliers") == suppliers
    assert ExpenseStore.load(purchase.entity_id) is None


def test_review_prior_balance_warnings_and_overlap(selected_database, tmp_path):
    account, period = setup_review(tmp_path, [["2026-01-01", "Funds", "10", "10"]])
    with pytest.raises(ValueError, match="overlap"):
        Store.save_period(account, "2026-01-20", "2026-02-01", "0", "0")
    following = Store.save_period(account, "2026-02-01", "2026-02-28", "10", "10")
    r = Store.report(following)
    Store.review(following, r["hash"])
    p = Store.report(period)["period"]
    Store.save_period(account, p["starts"], p["ends"], p["opening"], "11", identity=period, expected=digest(p))
    r = Store.report(following)
    assert r["changed"] and any("continuity" in w for w in r["warnings"])
    with pytest.raises(ValueError, match="balances differ"):
        Store.review(period, Store.report(period)["hash"])


def test_export_and_recovery_roundtrip(transactions, tmp_path):
    account, period = setup_review(tmp_path, [["2026-01-20", "=unsafe", "40", "40"]])
    e = Store.report(period)["entries"][0]
    Store.classify(e["id"], "Other Income", "Bank bonus", "", e["token"])
    path = tmp_path / "review.csv"
    export_review(path, Store.report(period))
    assert "'=unsafe" in path.read_text(encoding="utf-8-sig")
    from qms_common.database import get_database_path, open_connection
    snapshot = create_recovery_snapshot(get_database_path())
    payload = json.loads((snapshot / "finance.json").read_text(encoding="utf-8"))
    assert payload["tables"]["finance_bank_accounts"][0]["id"] == account
    target = tmp_path / "restored.sqlite3"
    restore_database_from_exports(target, snapshot)
    with open_connection(target) as c:
        assert c.execute("SELECT COUNT(*) FROM finance_bank_transactions").fetchone()[0] == 1
        assert c.execute("SELECT classification FROM finance_bank_transactions").fetchone()[0] == "Other Income"
        assert not c.execute("PRAGMA foreign_key_check").fetchall()


def test_net_deposit_with_separate_fee_expense(transactions, tmp_path):
    purchase, _, invoice, categories = transactions
    fee = Purchase(supplier_id=purchase.supplier_id, expense_date="2026-01-20", lines=[
        ExpenseLine(category_id=categories["OFFICE"], description="Processor fee",
                    quantity=None, pricing_mode="Flat Amount", price=Decimal("3")),
    ])
    ExpenseStore.save(fee)
    _, period = setup_review(tmp_path, [["2026-01-20", "Net receipt", "97", "97"]])
    e = Store.report(period)["entries"][0]
    candidates = Store.candidates(e["id"], include_fees=True)
    invoice_candidate = next(c for c in candidates if c["id"] == invoice.entity_id)
    fee_candidate = next(c for c in candidates if c["id"] == fee.entity_id)
    Store.match(e["id"], [
        ("Invoice", invoice.entity_id, "100", invoice_candidate["hash"]),
        ("Expense", fee.entity_id, "3", fee_candidate["hash"]),
    ], e["token"])
    e = Store.report(period)["entries"][0]
    assert e["status"] == "Matched"
    Store.record_invoice_payment(e["id"], e["token"])
    assert InvoiceStore.load(invoice.entity_id).paid_date == "2026-01-20"
    assert ExpenseStore.load(fee.entity_id).total == Decimal("3")
    assert any(e["id"] == fee.entity_id for e in Store.candidates(e["id"], include_fees=True))


def test_grouped_deposit_two_invoices(transactions, tmp_path):
    from invoicing.invoice_model import Invoice
    _, po, invoice, _ = transactions
    second = Invoice(invoice_number="SECOND", date="2026-01-12", customer=po.customer,
                     purchase_order_id=po.entity_id, terms="NET30")
    second.add_line_item(po.line_items[0].entity_id, "TEST-PART", "A", 2, 25)
    InvoiceStore.save(second)
    _, period = setup_review(tmp_path, [["2026-01-20", "Grouped receipt", "150", "150"]])
    e = Store.report(period)["entries"][0]
    candidates = Store.candidates(e["id"])
    allocations = [
        ("Invoice", candidate["id"], str(candidate["total"]), candidate["hash"])
        for candidate in candidates
    ]
    Store.match(e["id"], allocations, e["token"])
    e = Store.report(period)["entries"][0]
    assert e["status"] == "Matched" and len(e["allocations"]) == 2
    Store.record_invoice_payment(e["id"], e["token"])
    assert InvoiceStore.load(second.entity_id).paid_date == "2026-01-20"


def test_open_items_span_periods_and_unassigned(transactions, tmp_path):
    account, period = setup_review(tmp_path, [["2026-01-20", "Refund", "12", "12"]])
    e = Store.report(period)["entries"][0]
    Store.classify(e["id"], "Refund Pending Allocation", "Await memo", "", e["token"])
    assert Store.open_items()[0]["status"] == "Refund Pending Allocation"
    path = statement(tmp_path, [["2026-02-02", "Later cost", "-2", "10"]], "later.csv")
    Store.import_csv(account, parse_statement(path), path.name)
    assert {e["status"] for e in Store.open_items()} == {"Refund Pending Allocation", "Outside statement periods"}


def test_duplicate_expense_requires_current_confirmation(transactions, tmp_path):
    p = transactions[0]
    _, period = setup_review(tmp_path, [
        ["2026-01-20", "Same cost different purchase", "-58", "42"],
        ["2026-01-01", "Funds", "100", "100"],
    ])
    e = next(e for e in Store.report(period)["entries"] if e["amount"] == "-58.00")
    new = p.duplicate()
    with pytest.raises(ValueError, match="explicitly confirm"):
        Store.create_expense(e["id"], new, e["token"])
    candidate = next(c for c in Store.candidates(e["id"]) if c["id"] == p.entity_id)
    Store.create_expense(e["id"], new, e["token"], {p.entity_id: candidate["hash"]})
    assert ExpenseStore.load(new.entity_id).total == Decimal("58")


def test_signed_card_account_and_classification_guard(transactions, tmp_path):
    account = Store.add_account("Signed card", "Credit Card")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "0", "-58")
    path = statement(tmp_path, [["2026-01-20", "Card purchase", "-58", "-58"]])
    Store.import_csv(account, parse_statement(path), path.name)
    e = Store.report(period)["entries"][0]
    with pytest.raises(ValueError, match="credit"):
        Store.classify(e["id"], "Other Income", "Not income", "", e["token"])
    candidate = Store.candidates(e["id"])[0]
    Store.match(e["id"], [("Expense", candidate["id"], "58", candidate["hash"])], e["token"])
    assert Store.report(period)["difference"] == 0


def test_changed_overlap_export_rejected_without_partial_import(selected_database, tmp_path):
    account, period = setup_review(tmp_path, [["2026-01-20", "Charge", "-5", "5"]])
    path = statement(tmp_path, [
        ["2026-01-22", "New row", "5", "15"], ["2026-01-20", "Charge", "-5", "10"],
    ], "changed.csv")
    with pytest.raises(ValueError, match="ambiguous"):
        Store.import_csv(account, parse_statement(path), path.name)
    assert len(Store.report(period)["entries"]) == 1
    with connection() as c:
        assert c.execute("SELECT COUNT(*) FROM finance_bank_imports").fetchone()[0] == 1


def test_reconciled_cash_dates_partial_fees_exclusions_and_stale_sources(transactions, tmp_path):
    p, _, invoice, categories = transactions
    fee = Purchase(supplier_id=p.supplier_id, expense_date="2025-12-01", lines=[
        ExpenseLine(category_id=categories["OFFICE"], description="Withheld fee",
                    quantity=None, pricing_mode="Flat Amount", price=Decimal("3")),
    ])
    ExpenseStore.save(fee)
    _, period = setup_review(tmp_path, [
        ["2026-01-25", "Refund awaiting memo", "5", "152"],
        ["2026-01-23", "Bank bonus", "10", "147"],
        ["2026-01-22", "Partial expense payment", "-10", "137"],
        ["2026-01-20", "Net receipt", "97", "147"],
        ["2026-01-01", "Owner funds", "50", "50"],
    ])
    for e in Store.report(period)["entries"]:
        if e["description"] == "Net receipt":
            candidates = Store.candidates(e["id"], include_fees=True)
            Store.match(e["id"], [
                (kind, identity, value, next(c["hash"] for c in candidates if c["id"] == identity))
                for kind, identity, value in [("Invoice", invoice.entity_id, "100"), ("Expense", fee.entity_id, "3")]
            ], e["token"])
        elif e["description"] == "Partial expense payment":
            candidate = next(c for c in Store.candidates(e["id"]) if c["id"] == p.entity_id)
            Store.match(e["id"], [("Expense", p.entity_id, "10", candidate["hash"])], e["token"])
        else:
            classification = {
                "Owner funds": "Owner Contribution", "Bank bonus": "Other Income",
                "Refund awaiting memo": "Refund Pending Allocation",
            }[e["description"]]
            Store.classify(e["id"], classification, "Owner confirmed", "", e["token"])
    data = load_data()
    result = data.overview(2026, "Reconciled Cash", as_of=date(2026, 1, 31))[0]
    assert (result.revenue, result.expenses, result.net) == (Decimal("110"), Decimal("13"), Decimal("97"))
    assert sum(r.amount for r in details(data, "Revenue", 2026, [1], date(2026, 1, 31),
                                       "Reconciled Cash")) == Decimal("110")
    assert sum(r.amount for r in details(data, "Expenses", 2026, [1], date(2026, 1, 31),
                                       "Reconciled Cash")) == Decimal("13")
    assert data.overview(2026, "Reconciled Cash", as_of=date(2026, 1, 19))[0].revenue == 0
    assert any("Refund Pending" in w for w in data.reconciliation_warnings(2026, [1], date(2026, 1, 31)))
    assert not data.historical_values(2026, [1], date(2026, 1, 31), "Reconciled Cash")
    p.notes = "Changed evidence invalidates old allocation"
    ExpenseStore.save(p)
    result = load_data().overview(2026, "Reconciled Cash", as_of=date(2026, 1, 31))[0]
    assert result.expenses == Decimal("3")
    assert any("stale" in w for w in load_data().reconciliation_warnings(2026, [1], date(2026, 1, 31)))


def test_cash_no_bank_data_never_falls_back_to_invoice_or_purchase(transactions):
    data = load_data()
    result = data.overview(2026, "Reconciled Cash", as_of=date(2026, 12, 31))
    assert sum((r.revenue + r.expenses for r in result), Decimal(0)) == 0
    assert any("No bank accounts" in w for w in data.reconciliation_warnings(2026, [1], date(2026, 12, 31)))


def test_owner_paid_expense_needs_no_bank_match_and_counts_on_expense_date(transactions, tmp_path):
    from expense_tracker.expense_model import OWNER_FUNDS
    from finance.reconciliation import source_record
    from finance.reconciliation_board_model import load_board

    purchase, *_ = transactions
    bank_paid = replace(purchase, entity_id="bank-paid", reference="BANK-PAID",
                        lines=[replace(line, entity_id=f"bank-{i}") for i, line in enumerate(purchase.lines)])
    ExpenseStore.save(bank_paid)
    _, period = setup_review(tmp_path, [["2026-01-19", "Purchase", "-58", "-58"]])
    debit = Store.report(period)["entries"][0]
    candidate = next(c for c in Store.candidates(debit["id"]) if c["id"] == bank_paid.entity_id)
    Store.match(debit["id"], [("Expense", bank_paid.entity_id, "58", candidate["hash"])], debit["token"])
    bank_paid.paid_from = OWNER_FUNDS
    with pytest.raises(ValueError, match="Remove the bank match"):
        ExpenseStore.save(bank_paid)
    with pytest.raises(ValueError, match="Remove the bank match"):
        Store.mark_owner_paid(bank_paid.entity_id, candidate["hash"])
    card = next(c for c in load_board(period)["expenses"] if c["id"] == purchase.entity_id)
    assert any("No confirmed bank payment: expense SYNTHETIC" in w for _, w in load_data().cash_warnings)

    Store.mark_owner_paid(purchase.entity_id, card["hash"])
    assert ExpenseStore.load(purchase.entity_id).paid_from == OWNER_FUNDS
    with pytest.raises(ValueError, match="changed since"):
        Store.mark_owner_paid(purchase.entity_id, card["hash"])
    assert purchase.entity_id not in {c["id"] for c in load_board(period)["expenses"]}
    assert purchase.entity_id not in {c["id"] for c in Store.candidates(debit["id"])}
    with connection() as c:
        fresh = source_record(c, "Expense", purchase.entity_id)[1]
    with pytest.raises(ValueError, match="owner personal funds"):
        Store.match(debit["id"], [("Expense", purchase.entity_id, "58", fresh)], Store.report(period)["entries"][0]["token"])

    data = load_data()
    owner = next(c for c in data.cash_entries if c.entity_id == purchase.entity_id)
    assert (owner.record_date, owner.amount, owner.bank_id, owner.expense) == ("2026-01-05", Decimal("58"), "", True)
    assert not any("expense SYNTHETIC" in w for _, w in data.cash_warnings)
    assert data.overview(2026, "Reconciled Cash", as_of=date(2026, 1, 31))[0].expenses == Decimal("116")
    rows = details(data, "Expenses", 2026, [1], date(2026, 1, 31), "Reconciled Cash")
    assert {r.category for r in rows} == {"Matched cash payment - deduction unreviewed",
                                          "Owner-paid expense - deduction unreviewed"}


def test_invoice_paid_to_owner_needs_no_bank_deposit_and_counts_on_paid_date(transactions, tmp_path):
    from finance.reconciliation import source_record
    from finance.reconciliation_board_model import load_board
    from invoicing.persistence import OWNER_ACCOUNT

    _purchase, _po, invoice, _categories = transactions
    _, period = setup_review(tmp_path, [["2026-01-20", "Deposit", "100", "100"]])
    with connection() as c:
        unpaid = source_record(c, "Invoice", invoice.entity_id)[1]
    with pytest.raises(ValueError, match="no paid date"):
        Store.mark_paid_to_owner(invoice.entity_id, unpaid)
    InvoiceStore.set_paid_date(invoice.entity_id, "2026-01-25")
    credit = Store.report(period)["entries"][0]
    candidate = next(c for c in Store.candidates(credit["id"]) if c["id"] == invoice.entity_id)
    Store.match(credit["id"], [("Invoice", invoice.entity_id, "100", candidate["hash"])], credit["token"])
    with pytest.raises(ValueError, match="matched to a bank deposit"):
        Store.mark_paid_to_owner(invoice.entity_id, candidate["hash"])
    Store.match(credit["id"], [], Store.report(period)["entries"][0]["token"])

    card = next(c for c in load_board(period)["invoices"] if c["id"] == invoice.entity_id)
    Store.mark_paid_to_owner(invoice.entity_id, card["hash"])
    assert InvoiceStore.load(invoice.entity_id).payment_method == OWNER_ACCOUNT
    assert invoice.entity_id not in {c["id"] for c in load_board(period)["invoices"]}
    assert invoice.entity_id not in {c["id"] for c in Store.candidates(credit["id"])}
    with connection() as c:
        fresh = source_record(c, "Invoice", invoice.entity_id)[1]
    with pytest.raises(ValueError, match="owner's personal account"):
        Store.match(credit["id"], [("Invoice", invoice.entity_id, "100", fresh)],
                    Store.report(period)["entries"][0]["token"])
    owner = next(c for c in load_data().cash_entries if c.entity_id == invoice.entity_id)
    assert (owner.record_date, owner.amount, owner.bank_id, owner.expense) == ("2026-01-25", Decimal("100"), "", False)
