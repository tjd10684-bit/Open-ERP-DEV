import sqlite3

import pytest

from ledger.persistence import JournalLine, JournalStore, ensure_schema
from ledger.reporting import balance_sheet, cash_flow, general_ledger, income_statement, trial_balance
from qms_common.database import create_database_file, open_connection


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    from qms_common import database

    path = create_database_file(tmp_path / "ledger.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    with open_connection(path) as connection:
        ensure_schema(connection)
    return path


def accounts():
    return {row["system_role"]: row for row in JournalStore.accounts() if row["system_role"]}


def test_chart_of_accounts_seeds_standard_control_accounts(selected_database):
    rows = accounts()

    assert rows["owner_contributions"]["account_number"] == 3010
    assert rows["owner_draws"]["normal_balance"] == "Debit"
    assert rows["unverified_receipts"]["account_type"] == "Asset"
    assert rows["expense_group"]["is_group"] == 1


def test_mapping_migration_allows_multiple_sources_to_share_one_account(selected_database):
    with open_connection() as connection:
        account_id = connection.execute(
            "SELECT id FROM gl_accounts WHERE system_role='sales_income'"
        ).fetchone()["id"]
        connection.execute("DROP TABLE gl_account_mappings")
        connection.execute(
            """CREATE TABLE gl_account_mappings (
                source_kind TEXT NOT NULL, source_id TEXT NOT NULL,
                account_id TEXT NOT NULL REFERENCES gl_accounts(id) ON DELETE RESTRICT,
                mapping_status TEXT NOT NULL DEFAULT 'approved'
                    CHECK(mapping_status IN ('approved','provisional')),
                PRIMARY KEY(source_kind,source_id), UNIQUE(account_id)
            )"""
        )
        connection.execute(
            "INSERT INTO gl_account_mappings(source_kind,source_id,account_id) VALUES ('old','1',?)",
            (account_id,),
        )
        ensure_schema(connection)
        connection.execute(
            "INSERT INTO gl_account_mappings(source_kind,source_id,account_id) VALUES ('new','2',?)",
            (account_id,),
        )
        assert connection.execute(
            "SELECT COUNT(*) FROM gl_account_mappings WHERE account_id=?", (account_id,)
        ).fetchone()[0] == 2


def test_journal_requires_balanced_cents_and_active_posting_accounts(selected_database):
    rows = accounts()
    cash, sales = rows["unverified_receipts"], rows["sales_income"]

    with pytest.raises(ValueError, match="debits must equal credits"):
        JournalStore.post(
            "2026-01-05", "Unbalanced",
            [JournalLine(cash["id"], debit_cents=100), JournalLine(sales["id"], credit_cents=99)],
        )
    with pytest.raises(ValueError, match="active posting account"):
        JournalStore.post(
            "2026-01-05", "Group account",
            [JournalLine(rows["cash_group"]["id"], debit_cents=100),
             JournalLine(sales["id"], credit_cents=100)],
        )


def test_posted_journal_is_immutable_and_corrected_by_reversal(selected_database):
    rows = accounts()
    source = JournalStore.post(
        "2026-01-05", "Owner-funded expense",
        [JournalLine(rows["unverified_receipts"]["id"], debit_cents=1250),
         JournalLine(rows["owner_contributions"]["id"], credit_cents=1250)],
    )

    with open_connection() as connection:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute(
                "UPDATE gl_journal_entries SET memo='Changed' WHERE id=?", (source,)
            )
    reversal = JournalStore.reverse(source, "2026-01-06", "Reverse owner-funded expense")
    with open_connection() as connection:
        original_lines = connection.execute(
            "SELECT debit_cents,credit_cents FROM gl_journal_lines WHERE entry_id=?", (source,)
        ).fetchall()
        reversal_lines = connection.execute(
            "SELECT debit_cents,credit_cents FROM gl_journal_lines WHERE entry_id=?", (reversal,)
        ).fetchall()

    assert [(r["debit_cents"], r["credit_cents"]) for r in reversal_lines] == [
        (r["credit_cents"], r["debit_cents"]) for r in original_lines
    ]
    with pytest.raises(ValueError, match="already been reversed"):
        JournalStore.reverse(source, "2026-01-07", "Duplicate reversal")


def test_reports_exclude_drafts_and_calculate_period_and_running_balances(selected_database):
    rows = accounts()
    cash, sales, expense = (
        rows["unverified_receipts"], rows["sales_income"], rows["other_expense"]
    )
    JournalStore.post(
        "2026-01-05", "Customer receipt",
        [JournalLine(cash["id"], debit_cents=10000), JournalLine(sales["id"], credit_cents=10000)],
    )
    JournalStore.post(
        "2026-01-10", "Shop expense",
        [JournalLine(expense["id"], debit_cents=2500), JournalLine(cash["id"], credit_cents=2500)],
    )
    with open_connection() as connection:
        ensure_schema(connection)
        # A draft is intentionally ignored by reports.
        connection.execute(
            """INSERT INTO gl_journal_entries
            (id,entry_date,memo,status,created_at) VALUES ('draft','2026-01-20','Draft','DRAFT','now')"""
        )
        tb = trial_balance(connection, "2026-01-31")
        pnl = income_statement(connection, "2026-01-01", "2026-01-31")
        bs = balance_sheet(connection, "2026-01-31")
        ledger_rows = general_ledger(connection, cash["id"], "2026-01-10", "2026-01-31")

    assert sum(row["debits_cents"] for row in tb) == sum(row["credits_cents"] for row in tb)
    assert next(row for row in pnl if row["account_id"] == sales["id"])["balance_cents"] == 10000
    assert sum(row["balance_cents"] for row in pnl if row["account_type"] == "Expense") == 2500
    assert sum(row["balance_cents"] for row in bs if row["account_type"] in ("Liability", "Equity")) == 7500
    assert ledger_rows[0]["running_balance_cents"] == 7500


def test_cash_flow_separates_operating_financing_and_unclassified_activity(selected_database):
    rows = accounts()
    with open_connection() as connection:
        connection.execute(
            """INSERT INTO gl_accounts
            (id,account_number,name,account_type,normal_balance,parent_account_id)
            VALUES ('checking',1010,'Test Checking','Asset','Debit',?)""",
            (rows["cash_group"]["id"],),
        )
        connection.execute(
            """INSERT INTO gl_account_mappings(source_kind,source_id,account_id)
               VALUES ('bank_account','test-checking','checking')"""
        )
    bank = "checking"
    JournalStore.post(
        "2026-01-05", "Customer receipt",
        [JournalLine(bank, debit_cents=10000), JournalLine(rows["sales_income"]["id"], credit_cents=10000)],
    )
    JournalStore.post(
        "2026-01-10", "Shop expense",
        [JournalLine(rows["other_expense"]["id"], debit_cents=2500), JournalLine(bank, credit_cents=2500)],
    )
    JournalStore.post(
        "2026-01-15", "Owner contribution",
        [JournalLine(bank, debit_cents=5000), JournalLine(rows["owner_contributions"]["id"], credit_cents=5000)],
    )
    JournalStore.post(
        "2026-01-17", "Equipment purchase",
        [JournalLine(rows["equipment_review"]["id"], debit_cents=500),
         JournalLine(bank, credit_cents=500)],
    )
    JournalStore.post(
        "2026-01-20", "Bank verification",
        [JournalLine(bank, debit_cents=200), JournalLine(rows["bank_verification"]["id"], credit_cents=200)],
    )
    with open_connection() as connection:
        flow = cash_flow(connection, "2026-01-01", "2026-01-31")

    totals = {}
    for row in flow:
        totals[row["activity"]] = totals.get(row["activity"], 0) + row["amount_cents"]
    assert totals == {
        "Operating Activities": 7500,
        "Investing Activities": -500,
        "Financing Activities": 5000,
        "Unclassified Cash Activity": 200,
    }
