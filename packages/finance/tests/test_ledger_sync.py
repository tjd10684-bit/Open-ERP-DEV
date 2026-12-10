from decimal import Decimal
from uuid import uuid4

import pytest

from expense_tracker.expense_model import OWNER_FUNDS
from expense_tracker.persistence import ExpenseStore
from finance.ledger_sync import post_cash_postings, preview_cash_postings
from finance.persistence import ensure_schema
from finance.reconciliation import ReconciliationStore, source_record
from ledger.persistence import ensure_source_mappings
from qms_common.database import open_connection


def _add_bank_transaction(
    source_kind=None, source_id=None, *, amount=None, classification="Unresolved",
    description="Synthetic bank event", account_kind="Checking",
):
    with open_connection() as connection:
        ensure_schema(connection)
        connection.commit()
        connection.execute("BEGIN IMMEDIATE")
        account_id = str(uuid4())
        import_id = str(uuid4())
        transaction_id = str(uuid4())
        connection.execute(
            "INSERT INTO finance_bank_accounts(id,name,kind) VALUES (?,?,?)",
            (account_id, "Synthetic Checking", account_kind),
        )
        ensure_source_mappings(connection)
        connection.execute(
            """INSERT INTO finance_bank_imports
            (id,account_id,sha256,filename,pending_json,warnings_json,imported_at)
            VALUES (?,?,?,?,?,?,?)""",
            (import_id, account_id, str(uuid4()), "synthetic.csv", "[]", "[]", "2026-07-10T00:00:00Z"),
        )
        connection.execute(
            """INSERT INTO finance_bank_transactions
            (id,account_id,import_id,fingerprint,date,description,amount,balance,classification)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (transaction_id, account_id, import_id, str(uuid4()), "2026-07-10",
             description, amount or "-25.00", "0.00", classification),
        )
        if source_kind and source_id:
            total, fingerprint, _date, _reference, _description = source_record(
                connection, source_kind, source_id
            )
            if amount is None:
                amount = str(abs(total) if source_kind == "Invoice" else -abs(total))
                connection.execute(
                    "UPDATE finance_bank_transactions SET amount=? WHERE id=?", (amount, transaction_id)
                )
            connection.execute(
                """INSERT INTO finance_bank_allocations
                (transaction_id,source,source_id,amount,source_hash) VALUES (?,?,?,?,?)""",
                (transaction_id, source_kind, source_id, str(abs(total)), fingerprint),
            )
    return transaction_id


def test_full_bank_matched_expense_posts_once_and_balances(transactions):
    purchase, _po, _invoice, _categories = transactions
    transaction_id = _add_bank_transaction("Expense", purchase.entity_id)

    preview = preview_cash_postings()
    assert len(preview.candidates) == 1
    assert not preview.issues

    posted = post_cash_postings()
    assert len(posted.candidates) == 1
    repeated = post_cash_postings()
    assert repeated.already_posted == 1
    assert not repeated.candidates

    with open_connection() as connection:
        connection.execute(
            "UPDATE finance_bank_transactions SET balance='100.00',balance_kind='daily',notes='Verified' "
            "WHERE id=?", (transaction_id,)
        )
    evidence_update = preview_cash_postings()
    assert evidence_update.already_posted == 1
    assert not evidence_update.candidates
    assert not evidence_update.issues

    with open_connection() as connection:
        entry = connection.execute(
            "SELECT id FROM gl_journal_entries WHERE origin_kind='bank_transaction'"
        ).fetchone()
        totals = connection.execute(
            "SELECT SUM(debit_cents),SUM(credit_cents) FROM gl_journal_lines WHERE entry_id=?",
            (entry["id"],),
        ).fetchone()
    assert totals[0] == totals[1] == 5800


def test_unresolved_bank_transaction_is_reviewed_not_guessed(selected_database):
    _add_bank_transaction(amount="-25.00")

    preview = preview_cash_postings()

    assert not preview.candidates
    assert any("Needs review" in issue.message for issue in preview.issues)


def test_bank_rule_suggests_expense_account_for_reviewed_checking_posting(transactions):
    _purchase, _po, _invoice, _categories = transactions
    _add_bank_transaction(amount="-25.00")
    with open_connection() as connection:
        account_id = connection.execute(
            "SELECT id FROM gl_accounts WHERE system_role='other_expense'"
        ).fetchone()["id"]
    ReconciliationStore.save_bank_rule(None, "Synthetic bank event", account_id, True)

    preview = preview_cash_postings()

    assert len(preview.candidates) == 1
    assert not any(issue.source_kind == "Bank" for issue in preview.issues)
    assert preview.candidates[0].lines[0].account_id == account_id
    assert preview.candidates[0].lines[0].debit_cents == 2500
    assert preview.candidates[0].lines[0].source_kind == "BankRule"


def test_overlapping_bank_rules_remain_in_review(transactions):
    _purchase, _po, _invoice, _categories = transactions
    _add_bank_transaction(amount="-25.00")
    with open_connection() as connection:
        account_id = connection.execute(
            "SELECT id FROM gl_accounts WHERE system_role='other_expense'"
        ).fetchone()["id"]
    ReconciliationStore.save_bank_rule(None, "Synthetic", account_id, True)
    ReconciliationStore.save_bank_rule(None, "bank event", account_id, True)

    preview = preview_cash_postings()

    assert not preview.candidates
    assert any("multiple active bank rules match" in issue.message for issue in preview.issues)


def test_bank_rule_suggests_income_account_for_deposit(transactions):
    _purchase, _po, _invoice, _categories = transactions
    _add_bank_transaction(amount="25.00", description="Bank bonus")
    with open_connection() as connection:
        account_id = connection.execute(
            "SELECT id FROM gl_accounts WHERE system_role='other_income'"
        ).fetchone()["id"]
    ReconciliationStore.save_bank_rule(None, "Bank bonus", account_id, True)

    preview = preview_cash_postings()

    assert len(preview.candidates) == 1
    assert preview.candidates[0].lines[0].account_id == account_id
    assert preview.candidates[0].lines[0].credit_cents == 2500


def test_bank_rules_do_not_categorize_credit_card_activity(transactions):
    _purchase, _po, _invoice, _categories = transactions
    _add_bank_transaction(amount="-25.00", account_kind="Credit Card")
    with open_connection() as connection:
        account_id = connection.execute(
            "SELECT id FROM gl_accounts WHERE system_role='other_expense'"
        ).fetchone()["id"]
    ReconciliationStore.save_bank_rule(None, "Synthetic bank event", account_id, True)

    preview = preview_cash_postings()

    assert not preview.candidates
    assert any("credit-card accounting needs a separate workflow" in issue.message for issue in preview.issues)


def test_posting_rejects_changes_since_rule_preview(transactions):
    _purchase, _po, _invoice, _categories = transactions
    _add_bank_transaction(amount="-25.00")
    with open_connection() as connection:
        accounts = {
            row["system_role"]: row["id"]
            for row in connection.execute(
                "SELECT id,system_role FROM gl_accounts WHERE system_role IN ('other_expense','cogs_materials')"
            )
        }
    ReconciliationStore.save_bank_rule(None, "Synthetic bank event", accounts["other_expense"], True)
    preview = preview_cash_postings()
    rule = ReconciliationStore.bank_rules()[0]
    ReconciliationStore.save_bank_rule(
        rule["id"], rule["match_text"], accounts["cogs_materials"], True, rule["token"],
    )

    with pytest.raises(ValueError, match="preview changed"):
        post_cash_postings(expected_signature=preview.signature())
    with open_connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM gl_journal_entries WHERE status='POSTED'").fetchone()[0] == 0


def test_owner_paid_expense_posts_to_contribution_equity(transactions):
    purchase, _po, _invoice, _categories = transactions
    purchase.paid_from = OWNER_FUNDS
    ExpenseStore.save(purchase)

    preview = preview_cash_postings()

    assert len(preview.candidates) == 1
    candidate = preview.candidates[0]
    assert candidate.origin_kind == "owner_expense"
    assert candidate.entry_date == purchase.expense_date
    assert sum(line.debit_cents for line in candidate.lines) == 5800
    assert sum(line.credit_cents for line in candidate.lines) == 5800


def test_pre_bank_paid_invoice_uses_clearing_and_recorded_date(transactions):
    _purchase, _po, invoice, _categories = transactions
    with open_connection() as connection:
        ensure_schema(connection)
        connection.execute(
            "UPDATE invoices SET paid_date='2026-05-02' WHERE id=?", (invoice.entity_id,)
        )
    _add_bank_transaction(amount="1.00", classification="Account Verification")

    preview = preview_cash_postings()

    history = next(item for item in preview.candidates if item.origin_kind == "historical_invoice_receipt")
    assert history.entry_date == "2026-05-02"
    assert history.lines[0].debit_cents == int(Decimal("100.00") * 100)
    assert any("Unverified receipt source" in line.description for line in history.lines)


def test_pre_bank_receipt_uses_bank_history_outside_preview_range(transactions):
    _purchase, _po, invoice, _categories = transactions
    with open_connection() as connection:
        ensure_schema(connection)
        connection.execute(
            "UPDATE invoices SET paid_date='2026-06-02' WHERE id=?", (invoice.entity_id,)
        )
    _add_bank_transaction(amount="-25.00", classification="Unresolved")

    preview = preview_cash_postings("2026-06-01", "2026-06-30")

    history = next(item for item in preview.candidates if item.origin_kind == "historical_invoice_receipt")
    assert history.entry_date == "2026-06-02"
