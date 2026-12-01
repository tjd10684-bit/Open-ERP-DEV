import tkinter as tk
from decimal import Decimal

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from expense_tracker import gui
from expense_tracker.gui import ExpenseTrackerFrame
from expense_tracker.persistence import ExpenseStore
from qms_common.theme import DARK, LIGHT, apply_theme


@pytest.fixture
def frame(references, monkeypatch):
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda *args, **kwargs: None)
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *args, **kwargs: pytest.fail(str(args)))
    root = tk.Tk()
    root.geometry("1200x850+0+0")
    apply_theme(root, LIGHT)
    screen = ExpenseTrackerFrame(root)
    screen.pack(fill="both", expand=True)
    root.update()
    yield screen
    root.destroy()


def test_entry_toolbar_keeps_save_after_new(frame):
    toolbar = frame.entry_tab.content.winfo_children()[0]
    buttons = [child for child in toolbar.winfo_children() if child.winfo_class() == "TButton"]
    assert [button.cget("text") for button in buttons] == [
        "New Expense", "Save", "Open Expense...", "Duplicate...", "New Supplier Credit",
    ]
    buttons[2].invoke()
    assert frame.notebook.select() == str(frame.overview_tab)


def test_supplier_credit_entry_save_draft_reopen_and_negative_chart(frame):
    from expense_tracker.expense_model import CreditAllocation
    frame._new_credit()
    assert frame.purchase.kind == "Supplier Credit"
    assert not frame.credit_button.instate(["disabled"])
    frame.supplier_var.set("McMaster-Carr")
    frame.date_var.set("2026-09-21")
    frame.reference_var.set("CREDIT-01")
    add_item(frame, description="Tooling credit", category="TOOLING", qty="1", price="20")
    frame.tax_var.set("1.20")
    draft = frame.session_draft()
    frame.session_restore(draft)
    assert frame.purchase.kind == "Supplier Credit"
    frame._save()
    identity = frame.purchase.entity_id
    assert ExpenseStore.load(identity).signed_total == Decimal("-21.20")
    frame._clear_filters()
    assert frame.register_tree.item(identity, "values")[-1] == "$-21.20"
    assert "remaining $21.20" in frame.credit_summary.get()
    frame._draw_chart()
    assert frame.chart.find_all()
    frame._new()
    assert frame.credit_button.instate(["disabled"])
    assert frame.open_purchase_id(identity)
    assert frame.purchase.kind == "Supplier Credit"
    frame.purchase.credit_allocations = [CreditAllocation("target", Decimal("1"))]
    draft = frame.session_draft()
    frame.session_restore(draft)
    assert frame.purchase.credit_allocations[0].amount == Decimal("1")
    assert frame.has_unsaved_changes()


def test_credit_allocation_dialog_add_replace_remove_and_cancel_safe(frame):
    from expense_tracker.expense_model import CreditAllocation, ExpenseLine, Purchase
    category = next(c["id"] for c in frame.categories if c["name"] == "TOOLING")
    purchase = Purchase(lines=[ExpenseLine(category_id=category, description="Synthetic", price=Decimal(10))])
    original = [CreditAllocation(purchase.entity_id, Decimal("2"))]
    dialog = gui._CreditAllocationDialog.__new__(gui._CreditAllocationDialog)
    tk.Toplevel.__init__(dialog, frame)
    dialog.purchases = {"Synthetic purchase": purchase}
    dialog.allocations = list(original)
    try:
        dialog.body(dialog)
        dialog.target.set("Synthetic purchase")
        dialog.value.set("3")
        dialog.add()
        assert len(dialog.allocations) == 1 and dialog.allocations[0].amount == 3
        assert original[0].amount == 2
        dialog.purpose.set("Applied to Purchase")
        dialog.when.set("2026-10-27")
        dialog.value.set("4")
        dialog.add()
        assert len(dialog.allocations) == 2
        assert dialog.allocations[1].applied_date == "2026-10-27"
        dialog.listing.selection_set(0)
        dialog.remove()
        dialog.apply()
        assert len(dialog.result) == 1
        assert dialog.result[0].purpose == "Applied to Purchase"
    finally:
        dialog.destroy()


def add_item(frame, description="Synthetic stock", category="MATERIALS", qty="2", price="10.125"):
    frame.description.insert("1.0", description)
    frame.category_var.set(category)
    frame.qty_var.set(qty)
    frame.price_var.set(price)
    assert frame._commit_line()


def test_paid_from_saves_reopens_drafts_and_is_disabled_for_credits(frame):
    from expense_tracker.expense_model import BUSINESS_FUNDS, OWNER_FUNDS
    assert frame.paid_from_var.get() == BUSINESS_FUNDS
    frame.supplier_var.set("McMaster-Carr")
    frame.date_var.set("2026-09-21")
    add_item(frame)
    frame.paid_from_var.set(OWNER_FUNDS)
    frame.session_restore(frame.session_draft())
    assert frame.paid_from_var.get() == OWNER_FUNDS
    frame._save()
    identity = frame.purchase.entity_id
    assert ExpenseStore.load(identity).paid_from == OWNER_FUNDS
    frame._new()
    assert frame.paid_from_var.get() == BUSINESS_FUNDS
    assert frame.open_purchase_id(identity)
    assert frame.paid_from_var.get() == OWNER_FUNDS and not frame.has_unsaved_changes()
    frame._new_credit()
    assert frame.paid_from_combo.instate(["disabled"])


def test_entry_save_reopen_edit_duplicate_and_overview(frame, monkeypatch):
    frame.supplier_var.set("McMaster-Carr")
    frame.date_var.set("2026-09-21")
    frame.reference_var.set("0001")
    add_item(frame)
    first_id = frame.purchase.lines[0].entity_id
    frame.mode_var.set("Flat Amount")
    frame.description.insert("1.0", "Synthetic subscription")
    frame.category_var.set("OFFICE")
    frame.price_var.set("20")
    assert frame.qty_entry.instate(["disabled"])
    frame._commit_line()
    frame.tax_var.set("3")
    frame.shipping_var.set("0")
    frame._save()
    assert frame.status_var.get() == "Saved"
    assert ExpenseStore.load(frame.purchase.entity_id).total == Decimal("43.25")
    frame._clear_filters()
    assert len(frame.register_tree.get_children()) == 1
    frame.filter_category_var.set("MATERIALS")
    frame.refresh_overview()
    register = frame.register_tree.get_children()[0]
    assert frame.register_tree.item(register, "values")[-2:] == ("$20.25", "$43.25")
    frame.register_tree.selection_set(register)
    frame._show_details()
    assert len(frame.details_tree.get_children()) == 4
    frame._new()
    frame._open_selected()
    assert frame.reference_var.get() == "0001"
    frame.lines_tree.selection_set(first_id)
    frame._edit_line()
    frame.price_var.set("12")
    frame._commit_line()
    assert frame.purchase.lines[0].entity_id == first_id
    frame._save()
    assert ExpenseStore.load(frame.purchase.entity_id).total == Decimal("47")
    original_id = frame.purchase.entity_id
    frame._duplicate_current()
    assert frame.purchase.entity_id != original_id
    assert frame.reference_var.get() == ""
    assert len(ExpenseStore.all_purchases()) == 1
    frame._save()
    assert len(ExpenseStore.all_purchases()) == 2


def test_unsaved_item_and_header_discard_guard(frame, monkeypatch):
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *args, **kwargs: None)
    original_id = frame.purchase.entity_id
    frame.description.insert("1.0", "Pending item")
    frame._new()
    assert frame.purchase.entity_id == original_id
    assert not frame.confirm_discard()
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *args, **kwargs: False)
    frame._new()
    assert frame.purchase.entity_id != original_id
    assert frame.confirm_discard()
    frame.notes_var.set("Unsaved header")
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *args, **kwargs: None)
    assert not frame.confirm_discard()


def test_pending_item_is_applied_on_save_and_cancel_keeps_it(frame, monkeypatch):
    frame.supplier_var.set("McMaster-Carr")
    frame.description.insert("1.0", "Pending item")
    frame.category_var.set("MATERIALS")
    frame.price_var.set("10")
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *args, **kwargs: None)
    frame._save()
    assert ExpenseStore.all_purchases() == []
    assert frame.price_var.get() == "10"
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *args, **kwargs: True)
    frame._save()
    assert len(ExpenseStore.load(frame.purchase.entity_id).lines) == 1


def test_move_remove_lines_and_duplicate_dirty_guard(frame, monkeypatch):
    frame.supplier_var.set("McMaster-Carr")
    add_item(frame, description="First")
    add_item(frame, description="Second")
    second = frame.purchase.lines[1]
    frame.lines_tree.selection_set(second.entity_id)
    frame._move_line(-1)
    assert frame.purchase.lines[0] == second
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)
    frame._remove_line()
    assert len(frame.purchase.lines) == 1
    frame._save()
    frame._duplicate_current()
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *args, **kwargs: None)
    assert not frame.confirm_discard()


def test_empty_overview_and_theme_recolor_chart(frame):
    assert "Total Recorded: $0.00" in frame.summary_var.get()
    assert frame.register_tree.get_children() == ()
    apply_theme(frame.winfo_toplevel(), DARK)
    assert frame.chart.cget("background") == gui.palette()["field"]
    apply_theme(frame.winfo_toplevel(), LIGHT)


def test_item_register_and_breakdown_drilldown(frame):
    frame.supplier_var.set("McMaster-Carr")
    add_item(frame)
    frame._save()
    frame._clear_filters()
    frame.show_lines_var.set(True)
    frame._render_register()
    assert len(frame.register_tree.get_children()) == 1
    item = frame.breakdown_tree.get_children()[0]
    frame.breakdown_tree.selection_set(item)
    frame._filter_breakdown()
    assert frame.filter_category_var.get() == "MATERIALS"


def test_unknown_supplier_add_and_duplicate_reference_warning(frame, monkeypatch):
    frame.supplier_var.set("Synthetic Supplier")
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)
    frame.reference_var.set("TEST-1")
    add_item(frame)
    frame._save()
    assert any(row["name"] == "Synthetic Supplier" for row in ExpenseStore.references("suppliers"))
    frame._duplicate_current()
    frame.reference_var.set("TEST-1")
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: False)
    frame._save()
    assert len(ExpenseStore.all_purchases()) == 1


def test_registry_supplier_added_after_open_refreshes_search_and_saves_without_add_prompt(frame, monkeypatch):
    contact = Customer(name="MSI Viking", customer_code="MSV", is_customer=False, is_supplier=True)
    frame.supplier_var.set("Pending supplier")
    frame.notes_var.set("Keep my unsaved header")
    CustomerStore.save(contact)
    frame.supplier_combo.tk.call(frame.supplier_combo.cget("postcommand"))
    assert "MSI Viking" in frame.supplier_combo.cget("values")
    assert frame.supplier_var.get() == "Pending supplier"
    assert frame.notes_var.get() == "Keep my unsaved header"
    frame.supplier_search.search.reset()
    matches = frame.supplier_search.search("MSV")
    assert [result.value for result in matches] == ["MSI Viking"]
    frame.supplier_var.set(matches[0].value)
    add_item(frame)
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: pytest.fail(str(args)))
    frame._save()
    assert frame.status_var.get() == "Saved"
    saved = ExpenseStore.load(frame.purchase.entity_id)
    payee = next(row for row in ExpenseStore.references("suppliers") if row["id"] == saved.supplier_id)
    assert payee["name"] == "MSI Viking"
    assert saved.supplier_id != contact.entity_id
    assert CustomerStore.load(contact.entity_id) == contact
    frame._new()
    assert frame.open_purchase_id(saved.entity_id)
    assert frame.supplier_var.get() == "MSI Viking"


def test_registry_supplier_save_rechecks_list_without_opening_dropdown(frame, monkeypatch):
    CustomerStore.save(Customer(name="MSI Viking", is_customer=False, is_supplier=True))
    frame.supplier_var.set("msi viking")
    add_item(frame)
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: pytest.fail(str(args)))
    frame._save()
    assert frame.status_var.get() == "Saved"
    assert frame.supplier_var.get() == "MSI Viking"


def test_registry_supplier_matching_existing_payee_keeps_purchase_identities(frame, monkeypatch):
    frame.supplier_var.set("McMaster-Carr")
    add_item(frame)
    frame._save()
    original = ExpenseStore.load(frame.purchase.entity_id)
    suppliers_before = ExpenseStore.references("suppliers")
    CustomerStore.save(Customer(name="mcmaster-carr", customer_code="MCM", is_supplier=True))
    frame._new()
    frame.supplier_var.set("mcmaster-carr")
    add_item(frame)
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: pytest.fail(str(args)))
    frame._save()
    assert frame.status_var.get() == "Saved"
    assert frame.purchase.supplier_id == original.supplier_id
    assert ExpenseStore.load(original.entity_id) == original
    assert ExpenseStore.references("suppliers") == suppliers_before


def test_registry_supplier_changes_refresh_unused_choices_and_preserve_expense_history(frame, monkeypatch):
    contact = Customer(name="MSI Viking", is_customer=False, is_supplier=True)
    CustomerStore.save(contact)
    frame.supplier_combo.tk.call(frame.supplier_combo.cget("postcommand"))
    contact.inactive = True
    CustomerStore.save(contact)
    frame.supplier_combo.tk.call(frame.supplier_combo.cget("postcommand"))
    assert "MSI Viking" not in frame.supplier_combo.cget("values")
    contact.inactive = False
    contact.is_customer, contact.is_supplier = True, False
    CustomerStore.save(contact)
    frame.supplier_combo.tk.call(frame.supplier_combo.cget("postcommand"))
    assert "MSI Viking" not in frame.supplier_combo.cget("values")
    contact.is_supplier = True
    contact.name = "MSI Viking Renamed"
    CustomerStore.save(contact)
    frame.supplier_combo.tk.call(frame.supplier_combo.cget("postcommand"))
    assert "MSI Viking Renamed" in frame.supplier_combo.cget("values")
    assert "MSI Viking" not in frame.supplier_combo.cget("values")
    frame.supplier_var.set(contact.name)
    add_item(frame)
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: pytest.fail(str(args)))
    frame._save()
    purchase_id, supplier_id = frame.purchase.entity_id, frame.purchase.supplier_id
    CustomerStore.delete(contact.entity_id)
    frame.supplier_combo.tk.call(frame.supplier_combo.cget("postcommand"))
    assert "MSI Viking Renamed" in frame.supplier_combo.cget("values")
    frame._new()
    assert frame.open_purchase_id(purchase_id)
    assert frame.purchase.supplier_id == supplier_id
    assert frame.supplier_var.get() == "MSI Viking Renamed"
    frame.notes_var.set("History remains editable")
    frame._save()
    assert ExpenseStore.load(purchase_id).supplier_id == supplier_id


def test_supplier_dropdown_reports_registry_read_errors(frame, monkeypatch):
    def fail():
        raise gui.DatabaseError("Cannot read supplier registry")
    errors = []
    monkeypatch.setattr(ExpenseStore, "supplier_choices", fail)
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    frame.supplier_combo.tk.call(frame.supplier_combo.cget("postcommand"))
    assert errors == [("Supplier List Failed", "Cannot read supplier registry")]
    assert frame.supplier_combo.cget("values") in ("", ())


def test_reference_dialog_add_rename_and_preserve_pending_header(frame, monkeypatch):
    frame.supplier_var.set("Amazon")
    add_item(frame)
    frame._save()
    frame.supplier_var.set("Uline")  # unsaved header change must survive managing categories

    def manage(parent, kind):
        identity = next(row["id"] for row in ExpenseStore.references(kind) if row["name"] == "MATERIALS")
        ExpenseStore.save_reference(kind, "RAW STOCK", entity_id=identity)

    monkeypatch.setattr(gui, "_ReferenceDialog", manage)
    frame.manage_references("categories")
    assert frame.supplier_var.get() == "Uline"
    assert frame.lines_tree.item(frame.purchase.lines[0].entity_id, "values")[-1] == "RAW STOCK"
