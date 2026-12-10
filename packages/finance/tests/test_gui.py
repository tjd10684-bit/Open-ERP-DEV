import tkinter as tk
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from expense_tracker.persistence import ExpenseStore
from finance import gui
from finance.gui import FinanceFrame
from finance.persistence import ScenarioStore
from qms_common.theme import DARK, LIGHT, apply_theme, palette


@pytest.fixture
def frame(transactions, monkeypatch):
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *args, **kwargs: pytest.fail(str(args)))
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda *args, **kwargs: None)
    root = tk.Tk()
    root.geometry("1200x850")
    apply_theme(root, LIGHT)
    screen = FinanceFrame(root)
    screen.today = date(2026, 10, 2)
    screen.year_var.set("2026")
    screen.period_var.set("Full Year")
    screen.scenario.year = 2026
    screen.scenario.start_month = 11
    screen._write_scenario()
    screen._saved_snapshot = screen._snapshot()
    screen.pack(fill="both", expand=True)
    screen.refresh()
    root.update()
    yield screen
    root.destroy()


def test_overview_and_breakdown_sources_and_drilldown(frame, transactions):
    purchase, po, invoice, _ = transactions
    assert "Revenue: $100.00" in frame.overview_summary.get()
    assert "Expenses: $58.00" in frame.overview_summary.get()
    assert "Net: $42.00" in frame.overview_summary.get()
    assert frame.month_tree.item("2", "values")[-1] == "No records"
    assert "Reconciled:" in frame.breakdown_hint.get()
    assert len(frame.detail_tree.get_children()) == 4
    first = frame.group_tree.get_children()[0]
    frame.group_tree.selection_set(first)
    frame._group_selected()
    assert frame._selected_group == "MATERIALS"
    assert len(frame._detail_rows) == 1
    opened = []
    frame.on_open_source = lambda source, identity: opened.append((source, identity))
    frame.detail_tree.selection_set(frame.detail_tree.get_children()[0])
    frame.open_source()
    assert opened == [("Expense", purchase.entity_id)]
    frame.view_var.set("Revenue")
    frame._change_view()
    frame.detail_tree.selection_set(frame.detail_tree.get_children()[0])
    frame.open_source()
    assert opened[-1] == ("Invoice", invoice.entity_id)
    frame._open_month(0)
    assert frame.period_var.get() == "January"
    assert frame.notebook.select() == str(frame.breakdown_tab)


def test_showing_finance_again_reloads_only_after_something_changes(frame, monkeypatch):
    from types import SimpleNamespace
    from qms_common.database import open_connection
    reloads = []
    original = frame.refresh
    monkeypatch.setattr(frame, "refresh", lambda: reloads.append(1) or original())
    shown = SimpleNamespace(widget=frame)
    frame._on_map(shown)
    assert reloads == []
    with open_connection() as connection:
        connection.execute("CREATE TABLE finance_change_probe (value)")
    frame._on_map(shown)
    assert reloads == [1]
    frame._on_map(shown)
    assert reloads == [1]
    frame.period_var.set("March")
    frame._on_map(shown)
    assert reloads == [1, 1]
    assert frame.report_months == [3]


def test_reconciliation_page_import_display_review_and_income_navigation(frame, tmp_path, monkeypatch):
    from finance.reconciliation import ReconciliationStore as Store, parse_statement
    from finance import reconciliation_page
    path = tmp_path / "synthetic.csv"
    path.write_text(
        "Transaction Date,Transaction Description,Amount,Balance\n2026-01-20,Bank bonus,40,40\n",
        encoding="utf-8",
    )
    account = Store.add_account("Synthetic bank", "Checking")
    Store.save_period(account, "2026-01-01", "2026-01-31", "0", "40")
    Store.import_csv(account, parse_statement(path), path.name)
    page = frame.reconciliation_page
    page.refresh()
    assert page.report["entries"]
    identity = page.report["entries"][0]["id"]
    page.select_bank(identity)
    page.show_detail()
    entry = page.selected()
    Store.classify(identity, "Other Income", "Bonus confirmed", "", entry["token"])
    frame.refresh()
    assert "Revenue: $140.00" in frame.overview_summary.get()
    frame.view_var.set("Revenue")
    frame._change_view()
    bank_row = next(key for key, row in frame._detail_map.items() if row.source == "Bank Other Income")
    frame.detail_tree.selection_set(bank_row)
    frame.open_source()
    assert frame.notebook.select() == str(frame.reconciliation_tab)
    assert page.selected_bank_id == identity
    monkeypatch.setattr(reconciliation_page.messagebox, "askyesno", lambda *a, **k: True)
    page.mark_reviewed()
    assert "Reviewed" in page.summary.get()
    assert frame.period_var.get() == "January"
    frame.notebook.select(frame.overview_tab)
    frame.winfo_toplevel().update()
    assert frame.period_var.get() == "Full Year"


def test_create_expense_dialog_uses_refreshing_supplier_search(frame, monkeypatch):
    from finance import reconciliation_page
    monkeypatch.setattr(reconciliation_page.simpledialog.Dialog, "__init__", lambda *args, **kwargs: None)
    dialog = reconciliation_page.Fields(
        frame, "New Expense", [("Supplier", "", None), ("Category", "", ["OFFICE"])],
        supplier_field="Supplier",
    )
    container = tk.Frame(frame)
    combo = dialog.body(container)
    contact = Customer(name="MSI Viking", customer_code="MSV", is_customer=False, is_supplier=True)
    CustomerStore.save(contact)
    CustomerStore.save(Customer(name="Inactive supplier", is_supplier=True, inactive=True))
    CustomerStore.save(Customer(name="Customer only"))
    dialog.variables["Supplier"].set("Keep typed text")
    combo.tk.call(combo.cget("postcommand"))
    assert "MSI Viking" in combo.cget("values")
    assert "Inactive supplier" not in combo.cget("values")
    assert "Customer only" not in combo.cget("values")
    assert dialog.variables["Supplier"].get() == "Keep typed text"
    combo.suggestions.search.reset()
    matches = combo.suggestions.search("MSV")
    assert [result.value for result in matches] == ["MSI Viking"]
    dialog.variables["Supplier"].set(matches[0].value)
    dialog.apply()
    assert dialog.result["Supplier"] == "MSI Viking"
    assert not any(row["name"] == "MSI Viking" for row in ExpenseStore.references("suppliers"))
    container.destroy()


@pytest.mark.parametrize("decision", ["cancel_dialog", "decline_confirmation", "confirm"])
def test_create_expense_registry_supplier_is_saved_only_after_confirmation(frame, tmp_path, monkeypatch, decision):
    from types import SimpleNamespace
    from finance import reconciliation_page
    from finance.reconciliation import ReconciliationStore as Store, parse_statement
    contact = Customer(name="MSI Viking", customer_code="MSV", is_customer=False, is_supplier=True)
    CustomerStore.save(contact)
    path = tmp_path / "new-expense.csv"
    path.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                    "2026-01-20,Calibration service,-12,8\n2026-01-01,Funds,20,20\n", encoding="utf-8")
    account = Store.add_account("Expense test", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "0", "8")
    Store.import_csv(account, parse_statement(path), path.name)
    page = frame.reconciliation_page
    page.refresh()
    entry = next(e for e in page.report["entries"] if e["amount"] == "-12.00")
    page.select_bank(entry["id"])
    suppliers = ExpenseStore.references("suppliers")
    purchases = ExpenseStore.all_purchases()
    prompts = []

    def fields(parent, title, definitions, *, supplier_field=None):
        assert supplier_field == "Supplier"
        result = dict(Supplier="msi viking", Category="OFFICE", Reference="MSV-01",
                      Description="Calibration service", Notes="Confirmed receipt")
        result["Expense date"] = "2026-01-18"
        return SimpleNamespace(result=None if decision == "cancel_dialog" else result)

    def confirm(title, text, **kwargs):
        prompts.append(title)
        assert "MSI Viking / OFFICE" in text
        return decision == "confirm"

    monkeypatch.setattr(reconciliation_page, "Fields", fields)
    monkeypatch.setattr(reconciliation_page.messagebox, "askyesno", confirm)
    page.create_expense()
    if decision == "cancel_dialog":
        assert prompts == []
    else:
        assert prompts == ["Confirm Expense Creation"]
    if decision == "confirm":
        created = next(p for p in ExpenseStore.all_purchases() if p.reference == "MSV-01")
        assert created.supplier_id != contact.entity_id
        assert created.total == Decimal("12")
        assert next(row for row in ExpenseStore.references("suppliers")
                    if row["id"] == created.supplier_id)["name"] == "MSI Viking"
        assert next(e for e in Store.report(period)["entries"] if e["id"] == entry["id"])["status"] == "Matched"
    else:
        assert ExpenseStore.references("suppliers") == suppliers
        assert ExpenseStore.all_purchases() == purchases
        assert next(e for e in Store.report(period)["entries"] if e["id"] == entry["id"])["allocations"] == []


def find_widget(parent, text):
    for widget in parent.winfo_children():
        try:
            if widget.cget("text") == text:
                return widget
        except tk.TclError:
            pass
        found = find_widget(widget, text)
        if found is not None:
            return found
    return None


class Prompts:
    def __init__(self, monkeypatch, answer=True):
        from finance import bank_files_dialog
        self.answer, self.asked, self.info, self.errors = answer, [], [], []
        box = bank_files_dialog.messagebox
        monkeypatch.setattr(box, "askyesno", lambda title, message, **kwargs: self.asked.append(
            (title, message)) or self.answer)
        monkeypatch.setattr(box, "showinfo", lambda title, message, **kwargs: self.info.append((title, message)))
        monkeypatch.setattr(box, "showerror", lambda title, message, **kwargs: self.errors.append(message))


def open_bank_files(frame, tmp_path, monkeypatch, year=2026, month=1, today=date(2026, 1, 15)):
    from finance import bank_files_dialog, bank_import_files

    class Today(date):
        @classmethod
        def today(cls):
            return cls.current

    Today.current = today

    root = tmp_path / "erp"
    root.mkdir(exist_ok=True)
    monkeypatch.setattr(bank_import_files, "current_document_root", lambda: root)
    monkeypatch.setattr(bank_files_dialog, "date", Today)
    frame.select_calendar_month(year, month)
    return frame.reconciliation_page, frame.reconciliation_page.bank_files(), root


def saved_files(root):
    return sorted(path.name for path in root.rglob("*") if path.is_file())


def test_bank_files_button_and_statements_menu_fit_reconciliation_toolbar(frame, monkeypatch):
    root = frame.winfo_toplevel()
    root.geometry("1000x850")
    frame.notebook.select(frame.reconciliation_tab)
    root.update()
    page = frame.reconciliation_page
    button = find_widget(page, "Bank Files...")
    controls = button.master
    visible = controls.winfo_children()
    assert [widget.cget("text") for widget in visible] == [
        "Statements", "Bank Files...", "Mark Reviewed...", "All Open Items...", "Bank Rules...",
    ]
    assert all(widget.winfo_x() + widget.winfo_width() <= controls.winfo_width() for widget in visible)
    calls = []
    monkeypatch.setattr(page, "run", lambda action: calls.append(action.__name__))
    button.invoke()
    for label in ("Export Statement Review...", "Interactive Report..."):
        page.statements_menu.invoke(label)
    assert page.statements_menu.index("end") == 1
    assert calls == ["bank_files", "export_statement", "interactive_report"]
    apply_theme(root, DARK)
    page.statements_menu.tk.call(page.statements_menu.cget("postcommand"))
    apply_theme(root, LIGHT)
    with pytest.raises(ValueError, match="Add/select an account first"):
        page.bank_files()


def test_bank_rules_dialog_adds_supplier_payee_hint(frame, monkeypatch):
    from tkinter import ttk

    from finance import reconciliation_page
    from finance.reconciliation import ReconciliationStore as Store

    def widgets(parent):
        for child in parent.winfo_children():
            yield child
            yield from widgets(child)

    page = frame.reconciliation_page
    page.bank_rules()
    window = next(child for child in page.winfo_children()
                  if isinstance(child, tk.Toplevel) and child.title() == "Bank Rules")
    notebook = next(child for child in window.winfo_children() if isinstance(child, ttk.Notebook))
    assert [notebook.tab(tab, "text") for tab in notebook.tabs()] == ["Payee hints", "Posting accounts"]

    class Answer:
        def __init__(self, _parent, title, fields):
            assert title == "Supplier Payee Hint"
            self.result = {"Description contains": "ULINE SHIP", "Supplier": "Uline", "Status": "Active"}

    monkeypatch.setattr(reconciliation_page, "Fields", Answer)
    find_widget(window, "Add Supplier Hint...").invoke()
    tree = next(widget for widget in widgets(window) if isinstance(widget, ttk.Treeview))
    assert [tree.item(item, "values") for item in tree.get_children()] == [
        ("ULINE SHIP", "Supplier", "Uline", "Active"),
    ]
    assert Store.payee_rules()[0]["match_text"] == "ULINE SHIP"
    window.destroy()


def test_bank_files_in_progress_csvs_then_complete_month(frame, tmp_path, monkeypatch, paired_files):
    from finance import bank_files_dialog, reconciliation_page
    from finance.reconciliation import ReconciliationStore as Store, is_interim
    from qms_common.document_store import resolve_link

    csv_path, pdf = paired_files
    week_one = tmp_path / "week1" / csv_path.name
    week_one.parent.mkdir()
    week_one.write_text("Transaction Date,Transaction Description,Amount\n2026-01-02,Deposit,50\n", encoding="utf-8")
    account = Store.add_account("Synthetic bank", "Checking")
    page, dialog, root = open_bank_files(frame, tmp_path, monkeypatch)
    assert dialog.title() == "Bank Files - Synthetic bank - January 2026"
    assert dialog.latest.get() == "No in-progress CSV saved for this month yet."
    prompts = Prompts(monkeypatch, answer=False)
    dialog.progress_field.set_path(week_one)
    assert prompts.asked[-1][0] == "In-progress CSV Preview"
    assert "Starts January 2026 as an in-progress month (2026-01-01 through 2026-01-31)" in prompts.asked[-1][1]
    assert 'saved as "20260115 synthetic-activity.csv"' in prompts.asked[-1][1]
    assert not Store.periods(account) and not saved_files(root) and not dialog.progress_field.variable.get()
    prompts.answer = True
    dialog.progress_field.set_path(week_one)
    period = Store.periods(account)[0]
    assert (period["starts"], period["ends"], period["opening"], period["closing"]) == (
        "2026-01-01", "2026-01-31", "", "",
    )
    assert saved_files(root) == ["20260115 synthetic-activity.csv"]
    assert dialog.latest.get() == "Latest: 20260115 synthetic-activity.csv"
    assert "balance verification pending" in dialog.status.get()
    first_ids = {entry["id"] for entry in page.report["entries"]}
    dialog.progress_field.set_path(week_one)
    assert prompts.info[-1][0] == "Already Saved" and saved_files(root) == ["20260115 synthetic-activity.csv"]
    errors = []
    monkeypatch.setattr(reconciliation_page.messagebox, "showerror",
                        lambda title, message, **kwargs: errors.append(message))
    review_button = find_widget(page, "Mark Reviewed...")
    review_button.invoke()
    assert errors == ["Balance verification pending. Add the complete CSV and statement PDF in Bank Files first."]

    bank_files_dialog.date.current = date(2026, 1, 22)
    dialog.progress_field.set_path(csv_path)
    assert "Adds to the in-progress month" in prompts.asked[-1][1]
    assert saved_files(root) == ["20260115 synthetic-activity.csv", "20260122 synthetic-activity.csv"]
    assert dialog.latest.get() == "Latest: 20260122 synthetic-activity.csv"
    assert len(page.report["entries"]) == 3 and first_ids <= {entry["id"] for entry in page.report["entries"]}
    ids = {entry["id"] for entry in page.report["entries"]}

    dialog.csv_field.set_path(csv_path)
    assert prompts.asked[-1][0] == "In-progress CSV Preview"
    dialog.pdf_field.set_path(pdf)
    assert prompts.asked[-1][0] == "Statement Preview" and "Completes the in-progress month" in prompts.asked[-1][1]
    statement = page.report["statements"][0]
    assert not is_interim(statement["period"]) and statement["difference"] == 0
    assert {entry["id"] for entry in page.report["entries"]} == ids
    assert not dialog.csv_field.variable.get() and not dialog.pdf_field.variable.get()
    assert "verified with the bank statement" in dialog.status.get()
    assert "all match their recorded hashes" in dialog.status.get()
    monkeypatch.setattr(reconciliation_page.messagebox, "askyesno", lambda *args, **kwargs: True)
    review_button.invoke()
    assert Store.periods(account)[0]["reviewed_hash"]
    evidence = next(item for item in page.report["imports"] if item["pdf_link"])
    resolve_link(evidence["pdf_link"], root).write_bytes(b"changed")
    dialog.update_status()
    assert "check these files" in dialog.status.get()


@pytest.mark.parametrize("paired_files", ["legacy", "posted"], indirect=True)
def test_bank_files_complete_pair_creates_statement_for_unstarted_month(frame, tmp_path, monkeypatch, paired_files):
    from finance.reconciliation import ReconciliationStore as Store

    csv_path, pdf = paired_files
    account = Store.add_account("Synthetic bank", "Checking")
    page, dialog, root = open_bank_files(frame, tmp_path, monkeypatch)
    prompts = Prompts(monkeypatch, answer=False)
    dialog.csv_field.set_path(csv_path)
    dialog.pdf_field.set_path(pdf)
    assert "Creates this statement from the PDF dates and balances" in prompts.asked[-1][1]
    assert not Store.periods(account) and not saved_files(root)
    prompts.answer = True
    dialog.pdf_field.set_path(pdf)
    period = Store.periods(account)[0]
    assert (period["starts"], period["ends"], period["opening"], period["closing"]) == (
        "2026-01-01", "2026-01-31", "100.00", "135.00",
    )
    report = page.report
    assert len(report["entries"]) == 3
    assert all(e["classification"] == "Unresolved" and not e["allocations"] for e in report["entries"])
    item = report["imports"][0]
    assert item["csv_link"] and item["pdf_link"] and item["filename"] == csv_path.name
    assert saved_files(root) == sorted([csv_path.name, pdf.name])
    page.select_bank(report["entries"][0]["id"])
    page.show_detail()
    assert "Statement end-of-day balance" in page.detail.get()


def test_bank_files_rejects_files_for_another_month(frame, tmp_path, monkeypatch, paired_files):
    from finance.reconciliation import ReconciliationStore as Store

    csv_path, pdf = paired_files
    account = Store.add_account("Synthetic bank", "Checking")
    _page, dialog, root = open_bank_files(frame, tmp_path, monkeypatch, month=2)
    prompts = Prompts(monkeypatch)
    dialog.csv_field.set_path(csv_path)
    dialog.pdf_field.set_path(pdf)
    assert "This statement covers 2026-01-01 through 2026-01-31" in prompts.errors[-1]
    dialog.progress_field.set_path(csv_path)
    assert "outside 2026-02-01 through 2026-02-28" in prompts.errors[-1]
    unsupported = tmp_path / "other.csv"
    unsupported.write_text("When,What\n2026-02-01,Deposit\n", encoding="utf-8")
    dialog.progress_field.set_path(unsupported)
    assert "Unsupported CSV columns" in prompts.errors[-1]
    assert not prompts.asked and not Store.periods(account) and not saved_files(root)


def test_bank_files_links_missing_originals_and_rejects_wrong_pdf(frame, tmp_path, monkeypatch, paired_files):
    from finance.reconciliation import ReconciliationStore as Store, parse_statement_pair

    csv_path, pdf = paired_files
    account = Store.add_account("Synthetic bank", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "100", "135")
    Store.import_csv(account, parse_statement_pair(csv_path, pdf), csv_path, period_id=period)
    before = Store.report(period)["entries"]
    _page, dialog, root = open_bank_files(frame, tmp_path, monkeypatch)
    prompts = Prompts(monkeypatch)
    wrong = tmp_path / "wrong.pdf"
    wrong.write_bytes(b"wrong")
    dialog.csv_field.set_path(csv_path)
    dialog.pdf_field.set_path(wrong)
    assert "does not match" in prompts.errors[-1]
    item = Store.report(period)["imports"][0]
    assert not item["csv_link"] and not item["pdf_link"] and not saved_files(root)
    dialog.pdf_field.set_path(pdf)
    assert prompts.asked[-1][0] == "Link Original Files"
    item = Store.report(period)["imports"][0]
    assert item["csv_link"] and item["pdf_link"] and Store.report(period)["entries"] == before
    dialog.progress_field.set_path(csv_path)
    assert prompts.info[-1][0] == "Already Saved"
    assert len(Store.report(period)["imports"]) == 1


def test_calendar_controls_share_year_month_and_preserve_report_range(frame, tmp_path):
    from finance.reconciliation import ReconciliationStore as Store, parse_statement
    account = Store.add_account("Synthetic calendar", "Checking")
    Store.save_period(account, "2026-10-31", "2026-11-30", "100", "125")
    path = tmp_path / "cross-month.csv"
    path.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                    "2026-11-10,November deposit,50,125\n2026-10-31,October payment,-25,75\n", encoding="utf-8")
    Store.import_csv(account, parse_statement(path), path.name)
    frame.period_var.set("Full Year")
    frame.notebook.select(frame.reconciliation_tab)
    frame.winfo_toplevel().update()
    assert tuple(frame.period_combo["values"]) == gui.MONTHS
    assert not hasattr(frame.reconciliation_page, "period_combo")
    frame.period_var.set("November")
    frame.period_combo.event_generate("<<ComboboxSelected>>")
    frame.winfo_toplevel().update()
    page = frame.reconciliation_page
    assert [e["description"] for e in page.report["entries"]] == ["November deposit"]
    assert page.report["activity"] == 50
    assert "2026-10-31 through 2026-11-30" in page.summary.get()
    assert "difference 0.00" in page.summary.get()
    frame.select_calendar_month(2025, 11)
    assert not page.report["entries"] and not page.report["statements"]
    assert len(Store.periods(account)) == 1
    frame.notebook.select(frame.overview_tab)
    frame.winfo_toplevel().update()
    assert frame.period_var.get() == "Full Year"
    assert "Year to Date" in frame.period_combo["values"]


def test_calendar_account_rename_preserves_selection_and_cancellation(frame, monkeypatch):
    from types import SimpleNamespace
    from finance import reconciliation_page
    from finance.reconciliation import ReconciliationStore as Store
    account = Store.add_account("Old display name", "Checking")
    page = frame.reconciliation_page
    page.refresh()
    monkeypatch.setattr(reconciliation_page, "Fields", lambda *args, **kwargs: SimpleNamespace(result=None))
    page.edit_account()
    assert Store.accounts()[0]["name"] == "Old display name"
    monkeypatch.setattr(reconciliation_page, "Fields",
                        lambda *args, **kwargs: SimpleNamespace(result={"Name": "PNC Business Checking"}))
    page.edit_account()
    assert page.account_id == account
    assert page.account_var.get() == "PNC Business Checking (Checking)"


def test_calendar_review_targets_whole_statement_and_export_targets_month(frame, tmp_path, monkeypatch):
    import csv
    from types import SimpleNamespace
    from finance import reconciliation_page
    from finance.reconciliation import ReconciliationStore as Store, parse_statement
    account = Store.add_account("Synthetic", "Checking")
    first = Store.save_period(account, "2026-10-31", "2026-11-15", "100", "125")
    second = Store.save_period(account, "2026-11-16", "2026-12-15", "125", "120")
    path = tmp_path / "bank.csv"
    path.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                    "2026-11-20,Second statement,-5,120\n2026-11-10,First statement,50,125\n"
                    "2026-10-31,October only,-25,75\n", encoding="utf-8")
    Store.import_csv(account, parse_statement(path), path.name)
    frame.select_calendar_month(2026, 11)
    page = frame.reconciliation_page
    monkeypatch.setattr(reconciliation_page, "RecordPicker",
                        lambda *args, **kwargs: SimpleNamespace(result=second))
    prompts = []
    monkeypatch.setattr(reconciliation_page.messagebox, "askyesno",
                        lambda title, message, **kwargs: prompts.append(message) or True)
    page.mark_reviewed()
    assert "Whole statement: 2026-11-16 through 2026-12-15" in prompts[0]
    assert not Store.report(first)["period"]["reviewed_hash"]
    assert Store.report(second)["period"]["reviewed_hash"]
    output = tmp_path / "november.csv"
    monkeypatch.setattr(reconciliation_page.filedialog, "asksaveasfilename", lambda **kwargs: str(output))
    page.export()
    with output.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.reader(stream))
    assert any(row[:3] == ["CALENDAR_MONTH", "2026-11-01", "2026-11-30"] for row in rows)
    assert {row[2] for row in rows if row[0] == "BANK"} == {"First statement", "Second statement"}
    assert len([row for row in rows if row[0] == "STATEMENT_CHECK"]) == 2


def test_interactive_report_gui_confirms_and_opens_selected_period(frame, tmp_path, monkeypatch):
    from finance import reconciliation_html, reconciliation_page
    from finance.reconciliation import ReconciliationStore as Store

    account = Store.add_account("Synthetic bank", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "0", "0")
    page = frame.reconciliation_page
    page.refresh()
    report = tmp_path / "report.html"
    calls, opened = [], []
    monkeypatch.setattr(reconciliation_page.messagebox, "askyesno", lambda *args, **kwargs: True)
    monkeypatch.setattr(reconciliation_page.filedialog, "askdirectory", lambda **kwargs: str(tmp_path))
    monkeypatch.setattr(reconciliation_html, "create_reconciliation_report",
                        lambda identity, folder: calls.append((identity, folder)) or report)
    monkeypatch.setattr(reconciliation_page, "open_file", opened.append)
    page.interactive_report()
    assert calls == [(period, tmp_path)]
    assert opened == [report]


def test_match_sources_ctrl_click_selects_and_confirms_grouped_payment(frame, tmp_path, monkeypatch):
    from tkinter import ttk
    from finance import reconciliation_page
    from finance.reconciliation import ReconciliationStore as Store, parse_statement

    account = Store.add_account("Synthetic bank", "Checking")
    Store.save_period(account, "2026-01-01", "2026-01-31", "0", "100")
    path = tmp_path / "deposit.csv"
    path.write_text("Transaction Date,Transaction Description,Amount,Balance\n2026-01-20,Deposit,100,100\n",
                    encoding="utf-8")
    Store.import_csv(account, parse_statement(path), path.name)
    page = frame.reconciliation_page
    frame.notebook.select(frame.reconciliation_tab)
    page.refresh()
    page.select_bank(page.report["entries"][0]["id"])
    candidates = [
        {"source": "Invoice", "id": str(i), "date": "2026-01-01", "reference": f"INV-{i}",
         "remaining": Decimal(value), "total": Decimal(value), "description": "Synthetic", "hash": str(i)}
        for i, value in enumerate(("40", "60"))
    ]
    monkeypatch.setattr(Store, "candidates", lambda *args, **kwargs: candidates)
    saved = []
    monkeypatch.setattr(Store, "match", lambda identity, allocations, token: saved.extend(allocations))
    monkeypatch.setattr(reconciliation_page.messagebox, "askyesno",
                        lambda title, *args, **kwargs: title == "Confirm Matches")
    monkeypatch.setattr(reconciliation_page.simpledialog, "askstring",
                        lambda *args, **kwargs: kwargs["initialvalue"])

    def interact(dialog):
        dialog.update()
        table = next(child for child in dialog.winfo_children() if isinstance(child, ttk.Frame))
        tree = next(child for child in table.winfo_children() if isinstance(child, ttk.Treeview))
        for index, state in ((0, 0), (1, 4)):
            x, y, width, height = tree.bbox(str(index))
            tree.event_generate("<ButtonPress-1>", x=x + width // 2, y=y + height // 2, state=state)
            tree.event_generate("<ButtonRelease-1>", x=x + width // 2, y=y + height // 2, state=state)
            dialog.update()
        assert set(tree.selection()) == {"0", "1"}
        next(child for child in dialog.winfo_children()
             if isinstance(child, ttk.Button) and child.cget("text") == "Preview / Confirm Allocation...").invoke()

    monkeypatch.setattr(page, "wait_window", interact)
    page.match()
    assert {(allocation[1], Decimal(allocation[2])) for allocation in saved} == {
        ("0", Decimal("40")), ("1", Decimal("60")),
    }


def test_board_drag_creates_partial_then_solid_match(frame, transactions, tmp_path, monkeypatch):
    from finance import reconciliation_page
    from finance.reconciliation import ReconciliationStore as Store, parse_statement

    purchase, *_ = transactions
    account = Store.add_account("Synthetic bank", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "0", "-58")
    csv_path = tmp_path / "debit.csv"
    csv_path.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                        "2026-01-20,Purchase,-58,-58\n", encoding="utf-8")
    Store.import_csv(account, parse_statement(csv_path), csv_path)
    page = frame.reconciliation_page
    frame.select_calendar_month(2026, 1)
    frame.winfo_toplevel().geometry("1500x900")
    frame.notebook.select(frame.reconciliation_tab)
    page.refresh()
    frame.update()
    bank_id = page.report["entries"][0]["id"]
    values = iter(["20", "38"])
    monkeypatch.setattr(reconciliation_page.simpledialog, "askstring", lambda *args, **kwargs: next(values))
    monkeypatch.setattr(reconciliation_page.messagebox, "askyesno", lambda *args, **kwargs: True)

    def drag():
        canvas = page.board.canvas
        canvas.xview_moveto(0)
        canvas.yview_moveto(0)
        source = page.board._positions[("Expense", purchase.entity_id)]
        bank = page.board._positions[("Bank", bank_id)]
        x1, y1 = int((source[0] + source[2]) / 2), int((source[1] + source[3]) / 2)
        x2, y2 = int((bank[0] + bank[2]) / 2), int((bank[1] + bank[3]) / 2)
        canvas.event_generate("<ButtonPress-1>", x=x1, y=y1)
        canvas.event_generate("<B1-Motion>", x=x2, y=y2)
        canvas.event_generate("<ButtonRelease-1>", x=x2, y=y2)
        frame.update()

    drag()
    assert Store.report(period)["entries"][0]["status"] == "Partial match"
    lines = [item for item in page.board.canvas.find_all() if page.board.canvas.type(item) == "line"]
    assert len(lines) == 1 and page.board.canvas.itemcget(lines[0], "dash")
    drag()
    entry = Store.report(period)["entries"][0]
    assert entry["status"] == "Matched" and entry["allocations"][0]["amount"] == "58.00"
    lines = [item for item in page.board.canvas.find_all() if page.board.canvas.type(item) == "line"]
    assert len(lines) == 1 and not page.board.canvas.itemcget(lines[0], "dash")


def test_board_widens_link_gaps_and_aligns_confirmed_pairs(frame, transactions, tmp_path):
    from finance.reconciliation import ReconciliationStore as Store, parse_statement

    purchase, _po, invoice, _categories = transactions
    account = Store.add_account("Synthetic bank", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "0", "42")
    path = tmp_path / "bank.csv"
    path.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                    "2026-01-20,Deposit,100,42\n2026-01-19,Purchase,-58,-58\n", encoding="utf-8")
    Store.import_csv(account, parse_statement(path), path)
    entries = Store.report(period)["entries"]
    debit = next(item for item in entries if Decimal(item["amount"]) < 0)
    credit = next(item for item in entries if Decimal(item["amount"]) > 0)
    expense = next(item for item in Store.candidates(debit["id"]) if item["id"] == purchase.entity_id)
    source_invoice = next(item for item in Store.candidates(credit["id"]) if item["id"] == invoice.entity_id)
    Store.match(debit["id"], [("Expense", purchase.entity_id, "58", expense["hash"])], debit["token"])
    Store.match(credit["id"], [("Invoice", invoice.entity_id, "100", source_invoice["hash"])], credit["token"])
    page = frame.reconciliation_page
    frame.select_calendar_month(2026, 1)
    frame.winfo_toplevel().geometry("1000x850")
    frame.notebook.select(frame.reconciliation_tab)
    page.refresh()
    frame.update()
    positions = page.board._positions
    e, d = positions[("Expense", purchase.entity_id)], positions[("Bank", debit["id"])]
    c, i = positions[("Bank", credit["id"])], positions[("Invoice", invoice.entity_id)]
    assert d[0] - e[2] == 104 and i[0] - c[2] == 104
    assert d[1] == e[1] and c[1] == i[1]
    canvas = page.board.canvas
    canvas.xview_moveto(1)
    frame.update()
    assert canvas.canvasx(canvas.winfo_width()) >= i[2]
    canvas.xview_moveto(0)
    assert canvas.canvasx(0) <= e[0]


def test_board_centers_expense_between_split_bank_payments(frame, transactions, tmp_path):
    from finance.reconciliation import ReconciliationStore as Store, parse_statement

    purchase, *_ = transactions
    account = Store.add_account("Synthetic bank", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "0", "-58")
    path = tmp_path / "bank.csv"
    path.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                    "2026-01-20,Second payment,-33,-58\n2026-01-19,First payment,-25,-25\n", encoding="utf-8")
    Store.import_csv(account, parse_statement(path), path)
    entries = Store.report(period)["entries"]
    for entry in entries:
        candidate = next(item for item in Store.candidates(entry["id"]) if item["id"] == purchase.entity_id)
        Store.match(entry["id"], [("Expense", purchase.entity_id, str(abs(Decimal(entry["amount"]))),
                                    candidate["hash"])], entry["token"])
    page = frame.reconciliation_page
    frame.select_calendar_month(2026, 1)
    frame.notebook.select(frame.reconciliation_tab)
    page.refresh()
    frame.update()
    positions = page.board._positions
    source = positions[("Expense", purchase.entity_id)]
    first, second = [positions[("Bank", entry["id"])] for entry in entries]
    assert first[1] < second[1]
    assert source[1] == (first[1] + second[1]) / 2
    assert second[1] - first[3] == 4
    lines = [item for item in page.board.canvas.find_all() if page.board.canvas.type(item) == "line"]
    assert len(lines) == 2 and all(not page.board.canvas.itemcget(item, "dash") for item in lines)


def test_board_realigns_only_after_confirming_link(frame, transactions, tmp_path, monkeypatch):
    from expense_tracker.expense_model import ExpenseLine, Purchase
    from expense_tracker.persistence import ExpenseStore
    from finance import reconciliation_page
    from finance.reconciliation import ReconciliationStore as Store, parse_statement

    purchase, *_ = transactions
    other = Purchase(supplier_id=purchase.supplier_id, expense_date="2026-01-01", reference="Earlier",
                     lines=[ExpenseLine(category_id=purchase.lines[0].category_id, description="Earlier",
                                        pricing_mode="Flat Amount", quantity=None, price=Decimal("10"))])
    ExpenseStore.save(other)
    account = Store.add_account("Synthetic bank", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "0", "-58")
    path = tmp_path / "bank.csv"
    path.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                    "2026-01-20,Purchase,-58,-58\n", encoding="utf-8")
    Store.import_csv(account, parse_statement(path), path)
    page = frame.reconciliation_page
    page.refresh()
    identity = Store.report(period)["entries"][0]["id"]
    before_source = page.board._positions[("Expense", purchase.entity_id)]
    before_bank = page.board._positions[("Bank", identity)]
    assert before_source[1] != before_bank[1]
    monkeypatch.setattr(reconciliation_page.simpledialog, "askstring", lambda *args, **kwargs: "58")
    monkeypatch.setattr(reconciliation_page.messagebox, "askyesno", lambda *args, **kwargs: False)
    page.link_board(identity, ("Expense", purchase.entity_id))
    assert page.board._positions[("Expense", purchase.entity_id)][1] == before_source[1]
    monkeypatch.setattr(reconciliation_page.messagebox, "askyesno", lambda *args, **kwargs: True)
    page.link_board(identity, ("Expense", purchase.entity_id))
    assert page.board._positions[("Expense", purchase.entity_id)][1] == page.board._positions[("Bank", identity)][1]


def test_board_search_keeps_selected_and_matched_context(frame, transactions, tmp_path):
    from finance.reconciliation import ReconciliationStore as Store, parse_statement

    purchase, *_ = transactions
    account = Store.add_account("Synthetic bank", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "0", "-58")
    path = tmp_path / "debit.csv"
    path.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                    "2026-01-20,Special bank charge,-58,-58\n", encoding="utf-8")
    Store.import_csv(account, parse_statement(path), path)
    entry = Store.report(period)["entries"][0]
    candidate = next(item for item in Store.candidates(entry["id"]) if item["id"] == purchase.entity_id)
    Store.match(entry["id"], [("Expense", purchase.entity_id, "58", candidate["hash"])], entry["token"])
    page = frame.reconciliation_page
    page.refresh()
    page.board.search.set("special bank")
    assert ("Bank", entry["id"]) in page.board._positions
    assert ("Expense", purchase.entity_id) in page.board._positions
    page.board.search.set("no records match")
    assert ("Bank", entry["id"]) not in page.board._positions
    page.board.selected_bank = entry["id"]
    page.board.render()
    assert ("Bank", entry["id"]) in page.board._positions
    assert ("Expense", purchase.entity_id) in page.board._positions


def test_board_search_keeps_entire_connected_group(frame, transactions, tmp_path):
    from expense_tracker.expense_model import ExpenseLine, Purchase
    from expense_tracker.persistence import ExpenseStore
    from finance.reconciliation import ReconciliationStore as Store, parse_statement

    purchase, *_ = transactions
    other = Purchase(supplier_id=purchase.supplier_id, expense_date="2026-01-06", reference="chain-end",
                     lines=[ExpenseLine(category_id=purchase.lines[0].category_id,
                                        description="Second purchase", pricing_mode="Flat Amount",
                                        quantity=None, price=Decimal("20"))])
    ExpenseStore.save(other)
    account = Store.add_account("Synthetic bank", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "0", "-78")
    path = tmp_path / "bank.csv"
    path.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                    "2026-01-20,Second payment,-53,-78\n2026-01-19,First payment,-25,-25\n", encoding="utf-8")
    Store.import_csv(account, parse_statement(path), path)
    first, second = Store.report(period)["entries"]
    candidate = next(item for item in Store.candidates(first["id"]) if item["id"] == purchase.entity_id)
    Store.match(first["id"], [("Expense", purchase.entity_id, "25", candidate["hash"])], first["token"])
    candidates = {item["id"]: item for item in Store.candidates(second["id"])}
    Store.match(second["id"], [
        ("Expense", purchase.entity_id, "33", candidates[purchase.entity_id]["hash"]),
        ("Expense", other.entity_id, "20", candidates[other.entity_id]["hash"]),
    ], second["token"])
    page = frame.reconciliation_page
    page.refresh()
    page.board.search.set("chain-end")
    assert {("Bank", first["id"]), ("Bank", second["id"]),
            ("Expense", purchase.entity_id), ("Expense", other.entity_id)} <= page.board._positions.keys()


def test_blue_suggestion_requires_confirmation(frame, transactions, tmp_path, monkeypatch):
    from finance import reconciliation_page
    from finance.reconciliation import ReconciliationStore as Store, parse_statement

    purchase, *_ = transactions
    account = Store.add_account("Synthetic bank", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "0", "-58")
    csv_path = tmp_path / "debit.csv"
    csv_path.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                        "2026-01-20,Purchase,-58,-58\n", encoding="utf-8")
    Store.import_csv(account, parse_statement(csv_path), csv_path)
    page = frame.reconciliation_page
    frame.select_calendar_month(2026, 1)
    frame.winfo_toplevel().geometry("1500x900")
    frame.notebook.select(frame.reconciliation_tab)
    page.refresh()
    frame.update()
    bank_id = page.report["entries"][0]["id"]
    canvas = page.board.canvas
    assert len(page.board._suggestions) == 1
    blue_line = next(iter(page.board._suggestions))
    assert canvas.itemcget(blue_line, "fill") == "#347cf4"
    source = page.board._positions[("Expense", purchase.entity_id)]
    bank = page.board._positions[("Bank", bank_id)]
    x = int((source[2] + bank[0]) / 2)
    y = int((source[1] + source[3]) / 2)
    monkeypatch.setattr(reconciliation_page.simpledialog, "askstring", lambda *args, **kwargs: "58")
    prompts = []
    monkeypatch.setattr(reconciliation_page.messagebox, "askyesno",
                        lambda title, *args, **kwargs: prompts.append(title) or False)
    canvas.event_generate("<ButtonPress-1>", x=x, y=y)
    canvas.event_generate("<ButtonRelease-1>", x=x, y=y)
    assert prompts == ["Confirm Link"] and not Store.report(period)["entries"][0]["allocations"]
    monkeypatch.setattr(reconciliation_page.messagebox, "askyesno", lambda *args, **kwargs: True)
    canvas.event_generate("<ButtonPress-1>", x=x, y=y)
    canvas.event_generate("<ButtonRelease-1>", x=x, y=y)
    assert Store.report(period)["entries"][0]["status"] == "Matched"
    assert not page.board._suggestions


def test_board_card_text_fits_within_cards(frame, transactions, tmp_path):
    from finance.reconciliation import ReconciliationStore as Store, parse_statement

    account = Store.add_account("Synthetic bank", "Checking")
    Store.save_period(account, "2026-01-01", "2026-01-31", "0", "-58")
    csv_path = tmp_path / "debit.csv"
    csv_path.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                        "2026-01-20,A long bank description for a synthetic recurring supplier charge,-58,-58\n",
                        encoding="utf-8")
    Store.import_csv(account, parse_statement(csv_path), csv_path)
    page = frame.reconciliation_page
    frame.notebook.select(frame.reconciliation_tab)
    page.refresh()
    frame.update()
    canvas = page.board.canvas
    heights = []
    for tag in [key for key in page.board._cards if isinstance(key, str)]:
        items = canvas.find_withtag(tag)
        rectangle = next(item for item in items if canvas.type(item) == "rectangle")
        text = next(item for item in items if canvas.type(item) == "text")
        bounds = canvas.bbox(text)
        card = canvas.coords(rectangle)
        heights.append(card[3] - card[1])
        assert bounds[2] <= card[2] and bounds[3] <= card[3], canvas.itemcget(text, "text")
    assert heights and max(heights) <= 90


def test_board_reports_linked_expense_outside_period(frame, transactions, tmp_path):
    from expense_tracker.persistence import ExpenseStore
    from finance.reconciliation import ReconciliationStore as Store, parse_statement

    purchase, *_ = transactions
    purchase.expense_date = "2025-12-31"
    ExpenseStore.save(purchase)
    account = Store.add_account("Synthetic bank", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "0", "-58")
    csv_path = tmp_path / "debit.csv"
    csv_path.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                        "2026-01-20,Purchase,-58,-58\n", encoding="utf-8")
    Store.import_csv(account, parse_statement(csv_path), csv_path)
    entry = Store.report(period)["entries"][0]
    page = frame.reconciliation_page
    page.refresh()
    assert ("Expense", purchase.entity_id) in page.board._positions
    source = next(item for item in Store.candidates(entry["id"]) if item["id"] == purchase.entity_id)
    Store.match(entry["id"], [("Expense", purchase.entity_id, "58", source["hash"])], entry["token"])
    page.refresh()
    assert ("Expense", purchase.entity_id) not in page.board._positions
    bank = page.board._cards[("Bank", entry["id"])]
    assert bank["status"] == "Matched" and len(bank["outside_expense_links"]) == 1
    tag = next(key for key, value in page.board._cards.items()
               if isinstance(key, str) and value == ("Bank", entry["id"]))
    label = next(item for item in page.board.canvas.find_withtag(tag)
                 if page.board.canvas.type(item) == "text")
    assert "Outside period: 1" in page.board.canvas.itemcget(label, "text")
    page.select_bank(entry["id"])
    assert "Expense outside selected period: 2025-12-31" in page.detail.get()
    assert purchase.reference in page.detail.get()


def test_owner_paid_board_action_handles_expense_and_invoice_cards(frame, transactions, tmp_path, monkeypatch):
    from expense_tracker.expense_model import BUSINESS_FUNDS, OWNER_FUNDS
    from finance.reconciliation import ReconciliationStore as Store, parse_statement
    from invoicing.persistence import OWNER_ACCOUNT, InvoiceStore

    purchase, _po, invoice, _categories = transactions
    account = Store.add_account("Synthetic bank", "Checking")
    Store.save_period(account, "2026-01-01", "2026-01-31", "0", "-58")
    csv_path = tmp_path / "debit.csv"
    csv_path.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                        "2026-01-20,Purchase,-58,-58\n", encoding="utf-8")
    Store.import_csv(account, parse_statement(csv_path), csv_path)
    page = frame.reconciliation_page
    page.refresh()
    assert ("Expense", purchase.entity_id) in page.board._positions
    errors, asked = [], []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda _title, message, **_kw: errors.append(message))
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda _title, message, **_kw: asked.append(message) or False)
    button = find_widget(page.board, "Owner Paid...")
    button.invoke()
    assert errors == ["Select an expense or invoice card first."] and not asked
    page.board.selected_source = ("Expense", purchase.entity_id)
    button.invoke()
    assert "owner contribution" in asked[0]
    assert ExpenseStore.load(purchase.entity_id).paid_from == BUSINESS_FUNDS
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *_args, **_kw: True)
    button.invoke()
    assert ExpenseStore.load(purchase.entity_id).paid_from == OWNER_FUNDS
    assert ("Expense", purchase.entity_id) not in page.board._positions and len(errors) == 1

    page.board.selected_source = ("Invoice", invoice.entity_id)
    button.invoke()
    assert "no paid date" in errors[-1]
    InvoiceStore.set_paid_date(invoice.entity_id, "2026-01-25")
    page.refresh()
    assert ("Invoice", invoice.entity_id) in page.board._positions
    page.board.selected_source = ("Invoice", invoice.entity_id)
    button.invoke()
    assert InvoiceStore.load(invoice.entity_id).payment_method == OWNER_ACCOUNT
    assert ("Invoice", invoice.entity_id) not in page.board._positions and len(errors) == 2


def test_board_keeps_full_warning_list_accessible(frame, tmp_path):
    from finance.reconciliation import ReconciliationStore as Store, parse_statement

    account = Store.add_account("Synthetic bank", "Checking")
    Store.save_period(account, "2026-01-01", "2026-01-31", "0", "30")
    path = tmp_path / "deposits.csv"
    path.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                    "2026-01-03,Third,10,30\n2026-01-02,Second,10,20\n"
                    "2026-01-01,First,10,10\n", encoding="utf-8")
    Store.import_csv(account, parse_statement(path), path)
    page = frame.reconciliation_page
    page.refresh()
    assert "more warnings" in page.summary.get()
    page.show_warnings()
    dialog = next(child for child in page.winfo_children() if isinstance(child, tk.Toplevel))
    body = dialog.winfo_children()[0]
    text = next(child for child in body.winfo_children() if isinstance(child, tk.Text))
    content = text.get("1.0", "end")
    assert all(description in content for description in ("First", "Second", "Third"))
    dialog.destroy()


def test_board_grouped_invoices_preserves_links_and_offers_payment(frame, transactions, tmp_path, monkeypatch):
    from finance import reconciliation_page
    from finance.reconciliation import ReconciliationStore as Store, parse_statement
    from invoicing.invoice_model import Invoice
    from invoicing.persistence import InvoiceStore

    _, po, invoice, _ = transactions
    second = Invoice(invoice_number="SECOND", date="2026-01-12", customer=po.customer,
                     purchase_order_id=po.entity_id, terms="NET30")
    second.add_line_item(po.line_items[0].entity_id, "TEST-PART", "A", 2, 25)
    InvoiceStore.save(second)
    account = Store.add_account("Synthetic bank", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "0", "150")
    csv_path = tmp_path / "deposit.csv"
    csv_path.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                        "2026-01-20,Grouped deposit,150,150\n", encoding="utf-8")
    Store.import_csv(account, parse_statement(csv_path), csv_path)
    page = frame.reconciliation_page
    page.refresh()
    identity = page.report["entries"][0]["id"]
    prompts = []
    monkeypatch.setattr(reconciliation_page.simpledialog, "askstring",
                        lambda *args, **kwargs: kwargs["initialvalue"])
    monkeypatch.setattr(reconciliation_page.messagebox, "askyesno",
                        lambda title, *args, **kwargs: prompts.append(title) or title == "Confirm Link")
    page.link_board(identity, ("Invoice", invoice.entity_id))
    assert "Explicit Invoice Payment" not in prompts
    page.link_board(identity, ("Invoice", second.entity_id))
    entry = Store.report(period)["entries"][0]
    assert entry["status"] == "Matched" and len(entry["allocations"]) == 2
    assert prompts[-1] == "Explicit Invoice Payment"
    assert not InvoiceStore.load(invoice.entity_id).paid_date
    assert not InvoiceStore.load(second.entity_id).paid_date
    monkeypatch.setattr(reconciliation_page.messagebox, "askyesno", lambda *args, **kwargs: True)
    page.pay()
    assert InvoiceStore.load(invoice.entity_id).paid_date == "2026-01-20"
    assert InvoiceStore.load(second.entity_id).paid_date == "2026-01-20"


def test_board_partial_invoice_and_cancel_do_not_record_payment(frame, transactions, tmp_path, monkeypatch):
    from finance import reconciliation_page
    from finance.reconciliation import ReconciliationStore as Store, parse_statement
    from invoicing.persistence import InvoiceStore

    _, _po, invoice, _ = transactions
    account = Store.add_account("Synthetic bank", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "0", "50")
    csv_path = tmp_path / "deposit.csv"
    csv_path.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                        "2026-01-20,Deposit,50,50\n", encoding="utf-8")
    Store.import_csv(account, parse_statement(csv_path), csv_path)
    page = frame.reconciliation_page
    page.refresh()
    identity = page.report["entries"][0]["id"]
    monkeypatch.setattr(reconciliation_page.simpledialog, "askstring", lambda *args, **kwargs: "50")
    prompts = []
    monkeypatch.setattr(reconciliation_page.messagebox, "askyesno",
                        lambda title, *args, **kwargs: prompts.append(title) or False)
    page.link_board(identity, ("Invoice", invoice.entity_id))
    assert not Store.report(period)["entries"][0]["allocations"]
    monkeypatch.setattr(reconciliation_page.messagebox, "askyesno",
                        lambda title, *args, **kwargs: prompts.append(title) or True)
    page.link_board(identity, ("Invoice", invoice.entity_id))
    assert len(Store.report(period)["entries"][0]["allocations"]) == 1
    assert "Explicit Invoice Payment" not in prompts
    assert not InvoiceStore.load(invoice.entity_id).paid_date


def test_board_rejects_source_changed_since_display(frame, transactions, tmp_path):
    from expense_tracker.persistence import ExpenseStore
    from finance.reconciliation import ReconciliationStore as Store, parse_statement

    purchase, *_ = transactions
    account = Store.add_account("Synthetic bank", "Checking")
    period = Store.save_period(account, "2026-01-01", "2026-01-31", "0", "-58")
    csv_path = tmp_path / "debit.csv"
    csv_path.write_text("Transaction Date,Transaction Description,Amount,Balance\n"
                        "2026-01-20,Purchase,-58,-58\n", encoding="utf-8")
    Store.import_csv(account, parse_statement(csv_path), csv_path)
    entry = Store.report(period)["entries"][0]
    source = next(item for item in Store.candidates(entry["id"]) if item["id"] == purchase.entity_id)
    Store.match(entry["id"], [("Expense", purchase.entity_id, "20", source["hash"])], entry["token"])
    page = frame.reconciliation_page
    page.refresh()
    before = Store.report(period)["entries"][0]["allocations"]
    purchase.reference = "Changed after board display"
    ExpenseStore.save(purchase)
    with pytest.raises(ValueError, match="changed since the board"):
        page.link_board(entry["id"], ("Expense", purchase.entity_id))
    assert Store.report(period)["entries"][0]["allocations"] == before


def test_reconciled_cash_selection_updates_tax_breakdowns_and_export(frame, tmp_path, monkeypatch):
    from finance.reconciliation import ReconciliationStore as Store, parse_statement
    account = Store.add_account("Cash test", "Checking")
    Store.save_period(account, "2026-01-01", "2026-01-31", "0", "40")
    path = tmp_path / "cash.csv"
    path.write_text("Transaction Date,Transaction Description,Amount,Balance\n2026-01-20,Bonus,40,40\n",
                    encoding="utf-8")
    Store.import_csv(account, parse_statement(path), path.name)
    period = Store.periods(account)[0]
    e = Store.report(period["id"])["entries"][0]
    Store.classify(e["id"], "Other Income", "Confirmed", "", e["token"])
    frame.revenue_basis_var.set("Reconciled Cash")
    assert frame.refresh()
    assert "Revenue: $40.00" in frame.overview_summary.get()
    assert "Expenses: $0.00" in frame.overview_summary.get()
    assert frame.tax_page.pnl_net == Decimal("40")
    assert "PROVISIONAL cash" in frame.tax_page.planning_status.get()
    assert "PROVISIONAL" in frame.overview_note.get()
    frame.view_var.set("Expenses")
    frame._change_view()
    assert not frame._detail_rows
    frame.notebook.select(frame.overview_tab)
    target = tmp_path / "export.csv"
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", lambda **k: str(target))
    frame.export_current()
    text = target.read_text(encoding="utf-8-sig")
    assert "Reconciled Cash" in text and "PROVISIONAL" in text and "No confirmed bank payment" in text


def test_tax_page_mapping_filters_and_source_navigation(frame, transactions):
    from finance.tax import UNMAPPED

    page = frame.tax_page
    frame.notebook.select(frame.tax_tab)
    frame.period_var.set("February")
    assert frame.refresh()
    # Tax review always uses the full selected calendar year through today.
    assert len(page.report.rows) == 4
    assert page.report.totals == {UNMAPPED: Decimal("58")}
    assert "not deduction approval" in page.summary.get()
    index = next(i for i, category in enumerate(page.report.categories) if category["name"] == "OFFICE")
    page.category_combo.current(index)
    page.select_mapping()
    assert page.tax_combo.get() == UNMAPPED
    page.tax_combo.set("Office expenses")
    page.save()
    assert page.report.totals["Office expenses"] == Decimal("10")
    assert page.category_combo.current() == index
    page.review_only.set(True)
    page.render()
    assert len(page.detail_tree.get_children()) == 3
    opened = []
    frame.on_open_source = lambda source, identity: opened.append((source, identity))
    page.detail_tree.selection_set(page.detail_tree.get_children()[0])
    page.open_source()
    assert opened == [("Expense", transactions[0].entity_id)]
    assert "Expenses: $0.00" in frame.overview_summary.get()


def test_simple_tax_row_matches_overview_and_recalculates_rates(frame):
    page = frame.tax_page
    assert page.net_display.get() == "$42.00"
    assert page.federal_percent.get() == "16.5"
    assert page.state_percent.get() == "3.07"
    assert page.tax_display.get() == "$8.22"
    page.federal_percent.set("25")
    page.state_percent.set("4")
    assert page.tax_display.get() == "$12.18"
    assert frame.refresh()
    assert page.federal_percent.get() == "25"
    page.federal_percent.set("invalid")
    assert page.tax_display.get() == "Invalid percentage"
    assert "enter a number" in page.planning_status.get()
    page.suggest_federal()
    assert page.federal_percent.get() == "16.5"
    frame.period_var.set("February")
    assert frame.refresh()
    assert page.net_display.get() == "$0.00"
    assert page.federal_percent.get() == "0"
    assert page.tax_display.get() == "$0.00"
    page.set_planning_net(Decimal("-100"), "Loss")
    assert page.net_display.get() == "$-100.00"
    assert page.tax_display.get() == "$0.00"
    page.set_planning_net(Decimal("200001"), "High net")
    assert page.federal_percent.get() == "26.4"
    assert "placeholder" in page.planning_status.get()
    assert "does not verify" in page.planning_status.get()


def test_simple_tax_row_follows_overview_timing_basis(frame):
    frame.revenue_basis_var.set("PO Received Date")
    assert frame.refresh()
    assert frame.tax_page.pnl_net == sum((row.net for row in frame._actual_months), Decimal(0))
    assert "PO Received Date" in frame.tax_page.planning_status.get()
    assert "not actual P&L" in frame.tax_page.planning_status.get()


def test_tax_export_current_tab_has_assumptions_and_all_details(frame, transactions, monkeypatch, tmp_path):
    import csv

    destination = tmp_path / "tax-review.csv"
    frame.notebook.select(frame.tax_tab)
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", lambda **kwargs: str(destination))
    frame.tax_page.review_only.set(True)
    frame.export_current()
    with destination.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert rows[0]["Record Type"] == "NOTICE"
    assert "payment is not verified" in rows[0]["Notes / Assumptions"]
    assert len([row for row in rows if row["Record Type"] == "DETAIL"]) == 4
    assert len([row for row in rows if row["Record Type"] == "MAPPING"]) == len(frame.tax_page.report.categories)


def test_tax_estimate_uses_selected_year_and_reloads_report(frame, monkeypatch):
    from finance import tax_page

    opened = []
    monkeypatch.setattr(tax_page, "TaxEstimateDialog", lambda parent, report: opened.append(report))
    previous = frame.tax_page.report
    frame.tax_page.estimate()
    assert opened[0] is not previous
    assert opened[0].year == 2026
    assert opened[0].through == "2026-10-02"
    assert len(opened[0].rows) == 4
    frame.year_var.set("2025")
    assert frame.refresh()
    frame.tax_page.estimate()
    assert opened[-1].year == 2025
    assert opened[-1].through == "2025-12-31"


def test_tax_estimate_dialog_calculates_invalidates_exports_and_guards_close(frame, monkeypatch, tmp_path):
    import csv
    from finance.tax import TaxReport
    from finance.tax_estimate_dialog import TaxEstimateDialog

    dialog = TaxEstimateDialog(frame, TaxReport(2026, "2026-10-02", [], {}, []))
    assert "2026 Tax Estimate" in dialog.title()
    assert "2025 Rules Basis" in dialog.title()
    dialog.inputs["receipts"].set("100000")
    dialog.inputs["pa_other_income"].set("0")
    dialog.confirmed.set(True)
    assert dialog.preview()
    assert "INCOMPLETE" in dialog.status.get()
    dialog.inputs["local_wages"].set("0")
    assert not dialog.results.get_children()
    dialog.inputs["eit_percent"].set("1")
    dialog.inputs["lst"].set("52")
    assert dialog.preview()
    result = {dialog.results.item(item, "values")[0]: dialog.results.item(item, "values")[1]
              for item in dialog.results.get_children()}
    assert result["Combined baseline liability"] == "$26,750.15"
    destination = tmp_path / "tax-estimate.csv"
    export_options = []
    def choose_export(**kwargs):
        export_options.append(kwargs)
        return str(destination)
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", choose_export)
    dialog.export()
    assert dialog.exported
    assert export_options[0]["initialfile"] == "tax-estimate-2026.csv"
    with destination.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert any(row["Item"] == "Combined baseline liability" and row["Amount / Value"] == "26750.15"
               for row in rows)
    assert any(row["Item"] == "Tax year" and row["Amount / Value"] == "2026" for row in rows)
    assert any(row["Item"] == "Tax rules basis year" and row["Amount / Value"] == "2025" for row in rows)
    dialog.inputs["receipts"].set("90000")
    assert not dialog.exported
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: False)
    dialog.close()
    assert dialog.winfo_exists()
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)
    dialog.close()
    assert not dialog.winfo_exists()


def test_tax_estimate_dialog_never_exports_unconfirmed_or_invalid_inputs(frame, monkeypatch):
    from finance.tax import TaxReport
    from finance.tax_estimate_dialog import TaxEstimateDialog

    dialog = TaxEstimateDialog(frame, TaxReport(2025, "2025-12-31", [], {}, []))
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename",
                        lambda **kwargs: pytest.fail("Invalid estimate must not prompt for a file"))
    dialog.export()
    assert errors and not dialog.results.get_children()
    dialog.inputs["receipts"].set("1000")
    dialog.inputs["pa_other_income"].set("0")
    assert not dialog.preview()
    assert "Confirm" in errors[-1][1]
    dialog.confirmed.set(True)
    dialog.inputs["eit_percent"].set("NaN")
    assert not dialog.preview()
    assert not dialog.results.get_children()
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)
    dialog.close()


def test_receivables_aging_and_collection_summary(frame, transactions):
    frame._show_receivables()
    assert frame.view_var.get() == "Receivables"
    assert "across all invoice years" in frame.breakdown_hint.get()
    assert "All unpaid invoices" in frame.receivable_summary.get()
    frame.group_var.set("Aging")
    frame._render_breakdown()
    assert "90+ Days" in frame._groups


def test_unsaved_scenario_yes_saves_no_discards_and_a_refused_save_stays(frame, monkeypatch):
    frame.baseline_var.set("2500")
    monkeypatch.setattr("qms_common.unsaved_changes.messagebox.askyesnocancel", lambda *a, **k: True)
    assert frame.confirm_discard()
    assert ScenarioStore.load(frame.scenario.entity_id).monthly_revenue == Decimal(2500)
    frame.baseline_var.set("3000")
    monkeypatch.setattr("qms_common.unsaved_changes.messagebox.askyesnocancel", lambda *a, **k: False)
    assert frame.confirm_discard()
    assert ScenarioStore.load(frame.scenario.entity_id).monthly_revenue == Decimal(2500)
    frame.baseline_var.set("not a number")
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: errors.append(a))
    monkeypatch.setattr("qms_common.unsaved_changes.messagebox.askyesnocancel", lambda *a, **k: True)
    assert not frame.confirm_discard()
    assert errors and frame.baseline_var.get() == "not a number"


def test_forecast_preview_save_new_scenario_and_unsaved_guard(frame, monkeypatch):
    assert frame.budget_total_var.get().endswith("$0.00")
    frame.baseline_var.set("1000")
    frame.preview_scenario()
    assert frame.scenario.monthly_revenue == Decimal(1000)
    assert "Preview" in frame.scenario_status.get()
    assert not frame._snapshot() == frame._saved_snapshot
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *args, **kwargs: None)
    assert not frame.confirm_discard()
    frame.save_scenario()
    assert ScenarioStore.load(frame.scenario.entity_id).monthly_revenue == Decimal(1000)
    assert frame.confirm_discard()
    original_id = frame.scenario.entity_id
    frame.new_scenario()
    assert frame.scenario.entity_id != original_id
    assert not frame.confirm_discard()
    frame.name_var.set("Alternative")
    frame.save_scenario()
    assert len(ScenarioStore.list_summaries()) == 2


def test_budget_editor_updates_only_planning_and_removal(frame, monkeypatch, transactions):
    from expense_tracker.persistence import ExpenseStore
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)
    item = frame.scenario.budgets[0]

    class Dialog:
        def __init__(self, parent, budget, categories):
            self.result = replace(budget, amount=Decimal(600))

    monkeypatch.setattr(gui, "_AssumptionDialog", Dialog)
    frame.budget_tree.selection_set(item.entity_id)
    frame.edit_budget()
    assert frame.scenario.budgets[0].monthly_equivalent == Decimal(50)
    frame.budget_tree.selection_set(item.entity_id)
    frame.remove_budget()
    assert item.entity_id not in [b.entity_id for b in frame.scenario.budgets]
    assert len(ExpenseStore.all_purchases()) == 1


def test_export_selected_group_preserved(frame, tmp_path, monkeypatch):
    path = tmp_path / "group.csv"
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", lambda **kwargs: str(path))
    frame.notebook.select(frame.breakdown_tab)
    group = frame.group_tree.get_children()[0]
    frame.group_tree.selection_set(group)
    frame._group_selected()
    frame.export_current()
    assert frame._selected_group == "MATERIALS"
    assert path.exists()
    text = path.read_text(encoding="utf-8-sig")
    assert "Synthetic material" in text and "Synthetic office" not in text


def test_all_controls_reachable_and_charts_theme(frame):
    root = frame.winfo_toplevel()
    for geometry in ("1300x800", "1000x600"):
        root.geometry(geometry)
        for tab in frame.tabs:
            frame.notebook.select(tab)
            root.update()
            assert all(child.winfo_ismapped() for child in tab.content.winfo_children())
            tab.canvas.yview_moveto(1)
            root.update()
            bottom = tab.content.winfo_children()[-1]
            assert bottom.winfo_rooty() + bottom.winfo_height() <= tab.winfo_rooty() + tab.winfo_height()
    apply_theme(root, DARK)
    assert frame.forecast_chart.canvas.cget("background") == palette()["field"]
    assert frame.rank_chart.canvas.cget("background") == palette()["field"]
    apply_theme(root, LIGHT)


def test_assumption_dialogs_validate_and_apply(frame, monkeypatch):
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
    from finance.finance_model import Adjustment
    budget = gui._AssumptionDialog(frame, frame.scenario.budgets[-1], frame.data.categories)
    budget.variables["amount"].set("25")
    budget._apply()
    assert budget.result.monthly_equivalent == Decimal(1000)
    adjustment = gui._AssumptionDialog(frame, Adjustment(month=11), frame.data.categories)
    adjustment.variables["name"].set("Synthetic anticipated revenue")
    adjustment.variables["amount"].set("500")
    adjustment._apply()
    assert adjustment.result.month == 11 and adjustment.result.amount == Decimal(500)


def test_scenario_switch_respects_unsaved_header(frame, monkeypatch):
    original = frame.scenario.entity_id
    frame.new_scenario()
    frame.name_var.set("Alternative")
    frame.save_scenario()
    alternative = frame.scenario.entity_id
    frame.baseline_var.set("200")
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *args, **kwargs: None)
    frame.scenario_var.set("Base Plan")
    frame._select_scenario()
    assert frame.scenario.entity_id == alternative
    assert frame.scenario_var.get() == "Alternative"
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *args, **kwargs: False)
    frame.scenario_var.set("Base Plan")
    frame._select_scenario()
    assert frame.scenario.entity_id == original
    assert Decimal(frame.baseline_var.get()) == 0


def test_adjustment_editor_uses_current_forecast_start_without_preview(frame, monkeypatch):
    from finance.finance_model import Adjustment
    frame.start_var.set("January")

    class Dialog:
        def __init__(self, parent, item, categories):
            assert item.month == 1
            self.result = Adjustment("Synthetic revenue", 6, amount=Decimal(100))

    monkeypatch.setattr(gui, "_AssumptionDialog", Dialog)
    frame.edit_adjustment(new=True)
    assert frame.scenario.start_month == 1
    assert frame.scenario.adjustments[0].month == 6


def test_shell_finance_navigation_and_close_guard(transactions, monkeypatch):
    from master_front_end.shell import MasterShell
    purchase, po, invoice, _ = transactions
    root = tk.Tk()
    try:
        shell = MasterShell(root)
        shell.open_module("finance")
        root.update()
        frame = shell._containers["finance"].winfo_children()[0]
        assert isinstance(frame, FinanceFrame)
        labels = [child.cget("text") for child in shell.menu_ribbon.winfo_children()
                  if child.winfo_class() == "TMenubutton"]
        assert "Finance" in labels
        frame.on_open_source("Expense", purchase.entity_id)
        expense_frame = shell._containers["expense_tracker"].winfo_children()[0]
        assert expense_frame.purchase.entity_id == purchase.entity_id
        expense_frame.notes_var.set("Unsaved expense")
        monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: False)
        monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *args, **kwargs: None)
        frame.on_open_source("Expense", purchase.entity_id)
        assert expense_frame.notes_var.get() == "Unsaved expense"
        frame.on_open_source("Invoice", invoice.entity_id)
        invoice_frame = shell._containers["invoicing"].winfo_children()[0]
        assert invoice_frame.current_invoice_id == invoice.entity_id
        invoice_frame.attn_var.set("Unsaved attention")
        frame.on_open_source("Invoice", invoice.entity_id)
        assert invoice_frame.attn_var.get() == "Unsaved attention"
        frame.on_open_source("PO", po.entity_id)
        po_frame = shell._containers["po_builder"].winfo_children()[0]
        assert po_frame.current_po_id == po.entity_id
        po_frame.po_number_var.set("Unsaved PO")
        frame.on_open_source("PO", po.entity_id)
        assert po_frame.po_number_var.get() == "Unsaved PO"
        expense_frame.notes_var.set(purchase.notes)
        shell.open_module("finance")
        frame.baseline_var.set("200")
        shell._close()
        assert root.winfo_exists()
        for geometry in ("1300x800", "1000x600"):
            root.geometry(geometry)
            for tab in frame.tabs:
                frame.notebook.select(tab)
                root.update()
                tab.canvas.yview_moveto(1)
                root.update()
                bottom = tab.content.winfo_children()[-1]
                assert bottom.winfo_rooty() + bottom.winfo_height() <= tab.winfo_rooty() + tab.winfo_height()
    finally:
        root.destroy()


def test_revenue_timing_updates_graphs_details_and_export(frame, transactions, tmp_path, monkeypatch):
    import csv
    purchase, po, invoice, _ = transactions
    frame.revenue_basis_var.set("PO Line Due Date")
    frame.refresh()
    assert "Order Value: $250.00" in frame.overview_summary.get()
    assert "Timing Difference: $192.00" in frame.overview_summary.get()
    assert frame.comparison_chart.series[0][1][10] == Decimal(250)
    assert frame.month_tree.item("11", "values")[1] == "$250.00"
    assert "not actual P&L" in frame.month_tree.item("11", "values")[-1]
    assert "Not actual P&L" in frame.overview_note.get()
    forecast_net = frame._forecast.net
    path = tmp_path / "overview.csv"
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", lambda **kwargs: str(path))
    frame.notebook.select(frame.overview_tab)
    frame.export_current()
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert rows[10]["Timing Value"] == "250.00"
    assert rows[10]["Revenue Timing"] == "PO Line Due Date"
    assert rows[10]["Source"] == "Timing - not actual P&L"
    frame._open_month(10)
    assert frame.view_var.get() == "Revenue"
    assert len(frame._detail_rows) == 1
    assert frame._detail_rows[0].source == "PO"
    assert frame._detail_rows[0].entity_id == po.entity_id
    assert frame._detail_rows[0].amount == Decimal(250)
    assert "PO Line Due Date" in frame.breakdown_hint.get()
    frame.revenue_basis_var.set("Invoice Date")
    frame.period_var.set("Full Year")
    frame.refresh()
    assert "Revenue: $100.00" in frame.overview_summary.get()
    assert frame._forecast.net == forecast_net
    frame.revenue_basis_var.set("Expected Payment Date")
    frame.refresh()
    assert frame.comparison_chart.series[0][1][11] == Decimal(250)


def test_blanket_remainder_appears_in_next_year_chart_detail_and_export(frame, tmp_path, monkeypatch):
    import csv
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder

    CustomerStore.save(Customer(name="Blanket Test", default_terms="NET45"))
    blanket = PurchaseOrder(customer="Blanket Test", po_number="BL-CHART", order_type="Blanket",
                            date_received="2026-10-01")
    blanket.add_line_item("PART", "", 100, "2026-12-16", unit_price=10)
    PurchaseOrderStore.save(blanket)
    release = PurchaseOrder(customer=blanket.customer, po_number=blanket.po_number,
                            order_type="Release", blanket_order_id=blanket.entity_id,
                            date_received="2026-10-02")
    release.add_line_item("PART", "", 30, "2026-10-10", unit_price=10)
    PurchaseOrderStore.save(release)
    frame.year_var.set("2027")
    frame.period_var.set("Full Year")
    frame.revenue_basis_var.set("Expected Payment Date")
    assert frame.refresh()
    assert frame.comparison_chart.series[0][1][0] == Decimal(700)
    assert frame.month_tree.item("1", "values")[1] == "$700.00"
    assert "Blanket remainders are assumed due" in frame.overview_note.get()
    frame.view_var.set("Revenue")
    frame._change_view()
    assert len(frame._detail_rows) == 1
    assert frame._detail_rows[0].entity_id == blanket.entity_id
    assert "Unreleased blanket remainder: 70 pieces" in frame._detail_rows[0].description
    path = tmp_path / "blanket-detail.csv"
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", lambda **kwargs: str(path))
    frame.notebook.select(frame.breakdown_tab)
    frame.export_current()
    with path.open(encoding="utf-8-sig", newline="") as stream:
        exported = list(csv.DictReader(stream))
    assert len(exported) == 1
    assert any("2027-01-30" == value for value in exported[0].values())
    assert any("Unreleased blanket remainder: 70 pieces" in value for value in exported[0].values())
