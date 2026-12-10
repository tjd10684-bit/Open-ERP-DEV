import tkinter as tk
from tkinter import ttk

import pytest

from finance.ledger_page import LedgerPage, _parse_cents
from finance.ledger_pdf import export_ledger_pdf
from finance.ledger_sync import CashPosting, PostingIssue, PostingPreview
from finance.opening_balances import opening_balance_accounts
from finance.opening_balances_dialog import OpeningBalancesDialog
from finance.reconciliation import ReconciliationStore


def test_ledger_page_loads_reports_for_selected_database(selected_database, tmp_path):
    root = tk.Tk()
    root.withdraw()
    try:
        page = LedgerPage(root)
        assert page.refresh()
        assert page.database_var.get().endswith("finance.sqlite3")
        assert "opening balances are unverified" in page.note_var.get().lower()
        assert page.account_combo.cget("values")
        assert len(page.tree.get_children()) > 0

        page.report_var.set("Profit & Loss")
        assert page.refresh()
        assert "Cash-Basis Profit & Loss" in page._report_title

        output = tmp_path / "ledger-report.pdf"
        export_ledger_pdf(output, page._report_title, page._headers, page._rows, page.summary_var.get())
        assert output.read_bytes().startswith(b"%PDF-")
    finally:
        root.destroy()


def test_cash_posting_preview_lists_entries_by_date(selected_database):
    root = tk.Tk()
    root.withdraw()
    try:
        page = LedgerPage(root)
        preview = PostingPreview(
            candidates=[
                CashPosting("2026-07-20", "Later", (), "BankEntry", "1", "a"),
                CashPosting("2026-07-05", "Earlier", (), "Expense", "2", "b"),
            ],
            issues=[
                PostingIssue("2026-08-02", "BankEntry", "3", "Later issue"),
                PostingIssue("2026-07-01", "Expense", "4", "Earlier issue"),
            ],
        )
        page._show_preview(preview)
        window = next(child for child in page.winfo_children() if isinstance(child, tk.Toplevel))
        trees = []
        pending = [window]
        while pending:
            widget = pending.pop(0)
            if isinstance(widget, ttk.Treeview):
                trees.append(widget)
            pending.extend(widget.winfo_children())
        dates = [[tree.item(item, "values")[0] for item in tree.get_children()] for tree in trees]
        assert ["2026-07-05", "2026-07-20"] in dates
        assert ["2026-07-01", "2026-08-02"] in dates
        window.destroy()
    finally:
        root.destroy()


def test_opening_balance_dialog_keeps_blank_accounts_unknown(selected_database):
    root = tk.Tk()
    root.withdraw()
    dialog = None
    try:
        ReconciliationStore.add_account("Synthetic checking", "Checking")
        dialog = OpeningBalancesDialog(root)
        bank_id = next(
            row["id"] for row in opening_balance_accounts() if row["name"] == "Synthetic checking"
        )
        assert all(not variable.get() for variable in dialog.amount_vars.values())

        dialog.amount_vars[bank_id].set("0.00")
        dialog._preview()

        rows = [dialog.preview_tree.item(item, "values") for item in dialog.preview_tree.get_children()]
        bank_row = next(row for row in rows if "Synthetic checking" in row[0])
        unknown_row = next(row for row in rows if row[4] == "Not entered")
        assert bank_row[1] == "$0.00"
        assert bank_row[4] == "Verified zero"
        assert unknown_row[1] == "Unknown"
        assert "disabled" in dialog.confirm_button.state()
    finally:
        if dialog is not None:
            dialog.window.destroy()
        root.destroy()


@pytest.mark.parametrize(("value", "expected"), [("12.34", 1234), ("$1,200.00", 120000), ("", 0)])
def test_manual_journal_amounts_parse_to_exact_cents(value, expected):
    assert _parse_cents(value) == expected


@pytest.mark.parametrize("value", ("1.001", "-2.00", "NaN", "not a number"))
def test_manual_journal_rejects_invalid_amounts(value):
    with pytest.raises(ValueError):
        _parse_cents(value)
