from decimal import Decimal

import pytest

from finance.reconciliation import ReconciliationStore as Store, connection, parse_statement
from finance.reconciliation_board_model import load_board
from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore


def _period(tmp_path):
    account = Store.add_account("Synthetic bank", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "0", "42")
    csv = tmp_path / "bank.csv"
    csv.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                   "2026-01-20,Deposit,100,42\n2026-01-19,Purchase,-58,-58\n", encoding="utf-8")
    Store.import_csv(account, parse_statement(csv), csv)
    return period


def test_calendar_month_separates_visible_rows_from_full_statement_checks(selected_database, tmp_path):
    account = Store.add_account("Synthetic", "Checking")
    first = Store.save_period(account, "2026-10-20", "2026-11-19", "100", "125")
    second = Store.save_period(account, "2026-11-20", "2026-12-19", "125", "115")
    path = tmp_path / "bank.csv"
    path.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                    "2026-12-01,December,-5,115\n2026-11-25,November debit,-5,120\n"
                    "2026-11-10,November credit,50,125\n2026-10-30,October,-25,75\n", encoding="utf-8")
    Store.import_csv(account, parse_statement(path), path.name)
    november = load_board(account_id=account, year=2026, month=11)["report"]
    assert {entry["description"] for entry in november["entries"]} == {"November credit", "November debit"}
    assert november["activity"] == 45 and november["difference"] is None
    assert {report["period"]["id"] for report in november["statements"]} == {first, second}
    assert all(report["difference"] == 0 for report in november["statements"])
    october = load_board(account_id=account, year=2026, month=10)["report"]
    assert october["period"]["ends"] == "2026-10-31"
    assert october["latest"] == "2026-10-30"
    assert len(october["entries"]) == 1
    assert not any("missing" in warning.lower() for warning in october["warnings"])
    assert Store.report(first)["difference"] == 0

def test_board_derives_open_partial_and_matched_from_allocations(transactions, tmp_path):
    purchase, _po, invoice, _categories = transactions
    period = _period(tmp_path)
    initial = load_board(period)
    assert next(item for item in initial["expenses"] if item["id"] == purchase.entity_id)["state"] == "open"
    assert next(item for item in initial["invoices"] if item["id"] == invoice.entity_id)["po"] == "TEST-PO"
    entries = initial["report"]["entries"]
    debit = next(entry for entry in entries if Decimal(entry["amount"]) < 0)
    credit = next(entry for entry in entries if Decimal(entry["amount"]) > 0)
    assert {(item["bank_id"], item["source"], item["source_id"]) for item in initial["suggestions"]} == {
        (debit["id"], "Expense", purchase.entity_id), (credit["id"], "Invoice", invoice.entity_id),
    }
    assert all(not entry["allocations"] for entry in entries)
    source = next(item for item in Store.candidates(debit["id"]) if item["id"] == purchase.entity_id)
    Store.match(debit["id"], [("Expense", purchase.entity_id, "20", source["hash"])], debit["token"])
    partial = load_board(period)
    card = next(item for item in partial["expenses"] if item["id"] == purchase.entity_id)
    assert card["state"] == "partial" and card["remaining"] == Decimal("38")
    assert not any(item["bank_id"] == debit["id"] for item in partial["suggestions"])
    debit = next(entry for entry in partial["report"]["entries"] if entry["id"] == debit["id"])
    assert debit["status"] == "Partial match" and len(debit["allocations"]) == 1
    Store.match(debit["id"], [("Expense", purchase.entity_id, "58", source["hash"])], debit["token"])
    matched = load_board(period)
    assert next(item for item in matched["expenses"] if item["id"] == purchase.entity_id)["state"] == "matched"
    assert next(entry for entry in matched["report"]["entries"] if entry["id"] == debit["id"])["status"] == "Matched"


def test_board_reports_delivered_without_invoice_as_nonmatchable_exception(transactions, tmp_path):
    _purchase, po, _invoice, _categories = transactions
    period = _period(tmp_path)
    load_board(period)
    with connection(write=True) as c:
        c.execute("INSERT INTO shop_board_cards (line_id,location,version,source,updated_at) VALUES (?,?,?,?,?)",
                  (po.line_items[0].entity_id, "Delivered", 1, "legacy", "2026-01-01"))
    board = load_board(period)
    exception = next(item for item in board["delivery_exceptions"] if item["id"] == po.line_items[0].entity_id)
    assert exception["quantity"] == 10 and exception["invoiced"] == 4
    assert all(card["id"] != exception["id"] for card in board["invoices"])


def test_board_marks_changed_source_even_if_allocated(transactions, tmp_path):
    from expense_tracker.persistence import ExpenseStore

    purchase, *_ = transactions
    period = _period(tmp_path)
    debit = next(entry for entry in Store.report(period)["entries"] if Decimal(entry["amount"]) < 0)
    candidate = next(item for item in Store.candidates(debit["id"]) if item["id"] == purchase.entity_id)
    Store.match(debit["id"], [("Expense", purchase.entity_id, "58", candidate["hash"])], debit["token"])
    purchase.reference = "Updated after match"
    ExpenseStore.save(purchase)
    board = load_board(period)
    assert next(card for card in board["expenses"] if card["id"] == purchase.entity_id)["state"] == "changed"
    assert next(item for item in board["report"]["entries"] if item["id"] == debit["id"])["status"] == "Changed source"


def test_suggestions_do_not_assume_unique_matches_or_include_classified_entries(transactions, tmp_path):
    from expense_tracker.expense_model import ExpenseLine, Purchase
    from expense_tracker.persistence import ExpenseStore

    purchase, *_ = transactions
    duplicate = Purchase(supplier_id=purchase.supplier_id, expense_date="2026-01-06", reference="OTHER",
                         lines=[ExpenseLine(category_id=purchase.lines[0].category_id,
                                            description="Same amount", pricing_mode="Flat Amount",
                                            quantity=None, price=Decimal("58"))])
    ExpenseStore.save(duplicate)
    period = _period(tmp_path)
    board = load_board(period)
    debit = next(item for item in board["report"]["entries"] if Decimal(item["amount"]) < 0)
    assert {item["source_id"] for item in board["suggestions"] if item["bank_id"] == debit["id"]} == {
        purchase.entity_id, duplicate.entity_id,
    }
    Store.classify(debit["id"], "Owner Draw", "Confirmed", "", debit["token"])
    assert not any(item["bank_id"] == debit["id"] for item in load_board(period)["suggestions"])


def test_payee_hints_break_amount_ties_and_mark_strong_suggestions(transactions, tmp_path):
    from expense_tracker.expense_model import ExpenseLine, Purchase
    from expense_tracker.persistence import ExpenseStore

    purchase, _po, invoice, _categories = transactions
    suppliers = {row["name"]: row["id"] for row in ExpenseStore.references("suppliers")}
    other = Purchase(supplier_id=suppliers["Uline"], expense_date="2026-01-18", reference="SAME-AMOUNT",
                     lines=[ExpenseLine(category_id=purchase.lines[0].category_id, description="Same amount",
                                        pricing_mode="Flat Amount", quantity=None, price=Decimal("58"))])
    ExpenseStore.save(other)
    account = Store.add_account("Synthetic bank", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "0", "42")
    csv = tmp_path / "bank.csv"
    csv.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                   "2026-01-20,Mobile deposit,100,42\n2026-01-19,MCMASTER-CARR ORDER 4471,-58,-58\n",
                   encoding="utf-8")
    Store.import_csv(account, parse_statement(csv), csv)

    def suggested(board):
        return {(item["source_id"], item["confidence"]) for item in board["suggestions"]}

    assert suggested(load_board(period)) == {
        (purchase.entity_id, "amount"), (other.entity_id, "amount"), (invoice.entity_id, "amount"),
    }
    with pytest.raises(ValueError, match="three"):
        Store.save_payee_rule(None, "MC", "Supplier", suppliers["McMaster-Carr"], True)
    with pytest.raises(ValueError, match="existing supplier"):
        Store.save_payee_rule(None, "MCMASTER", "Supplier", "missing-supplier", True)
    rule = Store.save_payee_rule(None, "mcmaster-carr", "Supplier", suppliers["McMaster-Carr"], True)
    with pytest.raises(ValueError, match="already uses"):
        Store.save_payee_rule(None, "MCMASTER-CARR", "Supplier", suppliers["Uline"], True)
    Store.save_payee_rule(None, "MOBILE DEPOSIT", "Customer", "  synthetic   customer ", True)

    board = load_board(period)
    assert suggested(board) == {(purchase.entity_id, "strong"), (invoice.entity_id, "strong")}
    debit = next(entry for entry in board["report"]["entries"] if Decimal(entry["amount"]) < 0)
    ranked = Store.candidates(debit["id"])
    assert [item["id"] for item in ranked[:2]] == [purchase.entity_id, other.entity_id]
    assert ranked[0]["payee_match"] and not ranked[1]["payee_match"]

    saved = next(item for item in Store.payee_rules() if item["id"] == rule)
    assert saved["party_name"] == "McMaster-Carr"
    Store.save_payee_rule(rule, saved["match_text"], "Supplier", saved["party"], False, saved["token"])
    assert (other.entity_id, "amount") in suggested(load_board(period))


def test_earlier_unmatched_expenses_carry_forward_and_outside_links_are_preserved(transactions, tmp_path):
    from expense_tracker.expense_model import ExpenseLine, Purchase
    from expense_tracker.persistence import ExpenseStore

    purchase, *_ = transactions
    period = _period(tmp_path)
    expenses = {}
    for when in ("2025-12-31", "2026-01-01", "2026-01-31", "2026-02-01"):
        item = Purchase(supplier_id=purchase.supplier_id, expense_date=when, reference=when,
                        lines=[ExpenseLine(category_id=purchase.lines[0].category_id,
                                           description="Synthetic", pricing_mode="Flat Amount",
                                           quantity=None, price=Decimal("58"))])
        ExpenseStore.save(item)
        expenses[when] = item
    board = load_board(period)
    visible = {item["id"] for item in board["expenses"]}
    assert {expenses["2026-01-01"].entity_id, expenses["2026-01-31"].entity_id, purchase.entity_id} <= visible
    assert expenses["2025-12-31"].entity_id in visible
    assert expenses["2026-02-01"].entity_id not in visible

    debit = next(item for item in board["report"]["entries"] if Decimal(item["amount"]) < 0)
    candidate = next(item for item in Store.candidates(debit["id"])
                     if item["id"] == expenses["2025-12-31"].entity_id)
    Store.match(debit["id"], [("Expense", candidate["id"], "58", candidate["hash"])], debit["token"])
    before_load = Store.report(period)
    after = load_board(period)
    entry = next(item for item in after["report"]["entries"] if item["id"] == debit["id"])
    assert entry["status"] == "Matched" and entry["allocations"][0]["source_id"] == candidate["id"]
    assert entry["outside_expense_links"][0]["date"] == "2025-12-31"
    assert candidate["id"] not in {item["id"] for item in after["expenses"]}
    assert Store.report(period) == before_load

    account = after["report"]["account"]["id"]
    february = Store.save_period(account, "2026-02-01", "2026-02-28", "42", "42")
    feb_cards = {item["id"] for item in load_board(february)["expenses"]}
    assert expenses["2026-02-01"].entity_id in feb_cards
    assert expenses["2026-01-31"].entity_id in feb_cards
    assert candidate["id"] not in feb_cards


def test_paid_invoices_stay_from_paid_date_until_matched(transactions, tmp_path):
    _purchase, _po, invoice, _categories = transactions
    period = _period(tmp_path)
    account = load_board(period)["report"]["account"]["id"]
    february = Store.save_period(account, "2026-02-01", "2026-02-28", "42", "42")

    def visible(period_id, paid_date=None):
        if paid_date is not None:
            with connection(write=True) as c:
                c.execute("UPDATE invoices SET paid_date=? WHERE id=?", (paid_date, invoice.entity_id))
        return invoice.entity_id in {card["id"] for card in load_board(period_id)["invoices"]}

    assert not visible(period, "2026-01-18")  # paid before the first imported bank line
    assert not visible(period, "2026-02-02")  # paid after the selected month
    assert visible(period, "2026-01-20") and visible(february)

    credit = next(item for item in Store.report(period)["entries"] if Decimal(item["amount"]) > 0)
    candidate = next(item for item in Store.candidates(credit["id"]) if item["id"] == invoice.entity_id)
    Store.match(credit["id"], [("Invoice", invoice.entity_id, "100", candidate["hash"])], credit["token"])
    january = load_board(period)
    assert next(card for card in january["invoices"] if card["id"] == invoice.entity_id)["state"] == "matched"
    assert not visible(february)


def test_invoices_paid_with_one_document_are_suggested_together_for_their_deposit(transactions, tmp_path):
    _purchase, po, first, _categories = transactions
    second = Invoice(invoice_number="SYNTHETIC-2", date="2026-01-11", customer=po.customer,
                     purchase_order_id=po.entity_id, customer_po_number=po.po_number, terms="NET30")
    second.add_line_item(po.line_items[0].entity_id, "TEST-PART", "A", 2, 25)
    InvoiceStore.save(second)
    account = Store.add_account("Synthetic bank", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "0", "300")
    csv = tmp_path / "bank.csv"
    csv.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                   "2026-01-30,Late deposit,150,300\n2026-01-20,Deposit,150,150\n", encoding="utf-8")
    Store.import_csv(account, parse_statement(csv), csv)
    folder = "300 FINANCE/PAYMENTS/2026"

    def suggested(first_scan, second_scan):
        for invoice, scan in ((first, first_scan), (second, second_scan)):
            InvoiceStore.record_payment([invoice.entity_id], "2026-01-21", "Bank transfer",
                                        f"{folder}/2026-01-21 - {invoice.invoice_number} - {scan}")
        board = load_board(period)
        dates = {entry["id"]: entry["date"] for entry in board["report"]["entries"]}
        return {(dates[item["bank_id"]], item["source_id"]) for item in board["suggestions"]}

    assert suggested("scan_001.pdf", "scan_001.pdf") == {
        ("2026-01-20", first.entity_id), ("2026-01-20", second.entity_id),
    }
    assert suggested("scan_001.pdf", "scan_002.pdf") == set()
