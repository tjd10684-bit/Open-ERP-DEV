from decimal import Decimal
from uuid import uuid4

from expense_tracker.expense_model import OWNER_FUNDS
from expense_tracker.persistence import ExpenseStore
from finance.payables import accounts_payable
from finance.persistence import ensure_schema
from finance.reconciliation import source_record
from qms_common.database import open_connection


def test_accounts_payable_shows_only_open_bills_and_uses_verified_partial_payments(transactions):
    purchase, _po, _invoice, _categories = transactions
    purchase.is_bill = True
    purchase.due_date = "2026-01-20"
    ExpenseStore.save(purchase)

    with open_connection() as connection:
        ensure_schema(connection)
        bank_account_id, import_id, transaction_id = (str(uuid4()) for _ in range(3))
        connection.execute(
            "INSERT INTO finance_bank_accounts(id,name,kind) VALUES (?,?,?)",
            (bank_account_id, "Synthetic Checking", "Checking"),
        )
        connection.execute(
            """INSERT INTO finance_bank_imports
            (id,account_id,sha256,filename,pending_json,warnings_json,imported_at)
            VALUES (?,?,?,?,?,?,?)""",
            (import_id, bank_account_id, str(uuid4()), "synthetic.csv", "[]", "[]", "2026-01-25"),
        )
        connection.execute(
            """INSERT INTO finance_bank_transactions
            (id,account_id,import_id,fingerprint,date,description,amount,balance,classification)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (transaction_id, bank_account_id, import_id, str(uuid4()), "2026-01-25",
             "Partial bill payment", "-20.00", "0.00", "Unresolved"),
        )
        total, fingerprint, _date, _reference, _description = source_record(
            connection, "Expense", purchase.entity_id
        )
        connection.execute(
            """INSERT INTO finance_bank_allocations
            (transaction_id,source,source_id,amount,source_hash) VALUES (?,?,?,?,?)""",
            (transaction_id, "Expense", purchase.entity_id, "20.00", fingerprint),
        )

    purchase.due_date = "2026-01-21"
    ExpenseStore.save(purchase)
    with open_connection() as connection:
        ensure_schema(connection)
        rows = accounts_payable(connection, "2026-02-01")

    assert len(rows) == 1
    assert rows[0]["total"] == total
    assert rows[0]["paid"] == Decimal("20.00")
    assert rows[0]["balance"] == total - Decimal("20.00")
    assert rows[0]["aging"] == "1-30 days"
    assert rows[0]["days_past_due"] == 11


def test_owner_paid_bills_are_not_open_payables(transactions):
    purchase, _po, _invoice, _categories = transactions
    purchase.is_bill = True
    purchase.due_date = "2026-01-20"
    purchase.paid_from = OWNER_FUNDS
    ExpenseStore.save(purchase)

    with open_connection() as connection:
        ensure_schema(connection)
        assert accounts_payable(connection, "2026-02-01") == []
