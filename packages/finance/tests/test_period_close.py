import calendar
import json
import tkinter as tk
from datetime import date
import sqlite3

import pytest

from expense_tracker.expense_model import OWNER_FUNDS
from expense_tracker.persistence import ExpenseStore
from finance.ledger_sync import post_cash_postings, preview_cash_postings
from finance.period_close import (
    close_period,
    period_close_readiness,
    period_events,
    period_lock_token,
    reopen_period,
)
from finance.reconciliation import ReconciliationStore, connection, parse_statement_pair
from finance.period_close_dialog import PeriodCloseDialog
from ledger.persistence import JournalLine, JournalStore, close_accounting_period, ensure_schema
from qms_common.database import open_connection


def prepare_reconciled_january(paired_files):
    account = ReconciliationStore.add_account("Synthetic checking", "Checking")
    csv_path, pdf_path = paired_files
    preview = parse_statement_pair(csv_path, pdf_path)
    ReconciliationStore.import_csv(
        account, preview, csv_path.name, create_period=("2026-01-01", "2026-01-31", "100", "135"),
    )
    period = ReconciliationStore.periods(account)[0]
    for entry in ReconciliationStore.report(period["id"])["entries"]:
        ReconciliationStore.classify(
            entry["id"], "Account Verification", "Synthetic test classification", "", entry["token"],
        )
    posting = preview_cash_postings("2026-01-01", "2026-01-31")
    assert posting.candidates
    posted = post_cash_postings(
        "2026-01-01", "2026-01-31", expected_signature=posting.signature(),
    )
    assert posted.posted_count == len(posting.candidates)
    report = ReconciliationStore.report(period["id"])
    ReconciliationStore.review(period["id"], report["hash"])
    return period


@pytest.mark.parametrize("paired_files", ["posted"], indirect=True)
def test_close_requires_verified_statements_resolved_items_and_posted_cash(selected_database, paired_files):
    period = prepare_reconciled_january(paired_files)

    readiness = period_close_readiness(2026, 1)

    if date.today() <= date(2026, 1, 31):
        assert not readiness["ready"]
        assert any("completed calendar months" in item for item in readiness["blockers"])
    else:
        assert readiness["ready"], readiness["blockers"]
        closed = close_period(2026, 1, "Finance Tester")
        assert closed["closed"]["closed_by"] == "Finance Tester"
        assert not period_close_readiness(2026, 1)["ready"]


@pytest.mark.parametrize("paired_files", ["posted"], indirect=True)
def test_only_current_pending_activity_dated_in_the_month_blocks_close(selected_database, paired_files):
    period = prepare_reconciled_january(paired_files)

    def pending_blockers():
        ReconciliationStore.review(period["id"], ReconciliationStore.report(period["id"])["hash"])
        return [b for b in period_close_readiness(2026, 1)["blockers"] if "pending bank activity" in b]

    pending = json.dumps([{
        "Transaction Date": "PENDING - 01/30/2026", "Transaction Description": "SYNTHETIC CARD", "Amount": "-5.00",
    }])
    with connection(write=True) as c:
        c.execute("UPDATE finance_bank_imports SET pending_json=? WHERE account_id=?", (pending, period["account_id"]))
    assert pending_blockers()

    stamp = "9999-01-01T00:00:00+00:00"
    with connection(write=True) as c:
        c.execute(
            """INSERT INTO finance_bank_imports
               (id,account_id,sha256,filename,pending_json,warnings_json,imported_at,evidence_json,csv_link,pdf_link)
               VALUES (?,?,?,?,'[]','[]',?,'','','')""",
            (stamp, period["account_id"], stamp, "later.csv", stamp),
        )
    assert not pending_blockers()


@pytest.mark.parametrize("paired_files", ["posted"], indirect=True)
def test_closed_period_rejects_journals_and_reconciliation_changes_and_reopen_is_audited(
    selected_database, paired_files, transactions,
):
    purchase = transactions[0]
    purchase.paid_from = OWNER_FUNDS
    ExpenseStore.save(purchase)
    period = prepare_reconciled_january(paired_files)
    if date.today() <= date(2026, 1, 31):
        pytest.skip("Synthetic January 2026 is not yet a completed month.")
    closed = close_period(2026, 1, "Finance Tester")["closed"]
    token = period_lock_token(closed)
    accounts = {row["system_role"]: row["id"] for row in JournalStore.accounts()}
    cash, equity = accounts["unverified_receipts"], accounts["owner_contributions"]

    with pytest.raises(ValueError, match="period 2026-01 is closed"):
        JournalStore.post(
            "2026-01-20", "Should be blocked",
            [JournalLine(cash, debit_cents=100), JournalLine(equity, credit_cents=100)],
        )
    entry = ReconciliationStore.report(period["id"])["entries"][0]
    with pytest.raises(ValueError, match="period 2026-01 is closed"):
        ReconciliationStore.annotate(entry["id"], "Changed", "", entry["token"])
    with connection(write=True) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="period is closed"):
            conn.execute(
                "UPDATE finance_bank_transactions SET notes='Bypass attempt' WHERE id=?",
                (entry["id"],),
            )
        with pytest.raises(sqlite3.IntegrityError, match="period is closed"):
            conn.execute(
                "UPDATE finance_bank_periods SET notes='Bypass attempt' WHERE id=?",
                (period["id"],),
            )
        with pytest.raises(sqlite3.IntegrityError, match="period is closed"):
            conn.execute(
                "UPDATE expense_purchases SET notes='Changed after close' WHERE id=?",
                (transactions[0].entity_id,),
            )
        with pytest.raises(sqlite3.IntegrityError, match="period is closed"):
            conn.execute(
                "INSERT INTO finance_bank_allocations VALUES (?, 'Expense', 'SYNTHETIC', '1', 'hash')",
                (entry["id"],),
            )
    JournalStore.post(
        "2026-02-01", "Next month remains open",
        [JournalLine(cash, debit_cents=100), JournalLine(equity, credit_cents=100)],
    )
    with pytest.raises(ValueError, match="five characters"):
        reopen_period("2026-01-01", "Finance Admin", "No", token)

    reopened = reopen_period("2026-01-01", "Finance Admin", "Correcting a source record", token)
    assert reopened["closed"] is None
    assert [event["action"] for event in period_events("2026-01-01")] == ["Closed", "Reopened"]
    assert period_close_readiness(2026, 1)["closed"] is None


def test_reopening_control_is_limited_to_administrators(selected_database):
    root = tk.Tk()
    root.withdraw()
    today = date.today()
    month = 12 if today.month == 1 else today.month - 1
    year = today.year - 1 if today.month == 1 else today.year
    starts = f"{year:04d}-{month:02d}-01"
    ends = f"{year:04d}-{month:02d}-{calendar.monthrange(year, month)[1]:02d}"
    try:
        with open_connection() as c:
            ensure_schema(c)
            close_accounting_period(c, starts, ends, "Admin", "test-snapshot")
        dialog = PeriodCloseDialog(root, actor="Operator", can_reopen=False)
        dialog.year_var.set(str(year))
        dialog.month_var.set(calendar.month_name[month])
        dialog.refresh()
        assert str(dialog.reopen_button.cget("state")) == "disabled"
        dialog.can_reopen = True
        dialog.refresh()
        assert str(dialog.reopen_button.cget("state")) == "normal"
        dialog.window.destroy()
    finally:
        root.destroy()
