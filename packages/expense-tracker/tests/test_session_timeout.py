"""Session timeout: unattended save and draft recovery for the purchase editor."""

import json
import tkinter as tk
from decimal import Decimal

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from expense_tracker.gui import ExpenseTrackerFrame
from expense_tracker.persistence import ExpenseStore
from qms_common.session import autosave, find_participants, is_participant
from qms_common.theme import LIGHT, apply_theme


@pytest.fixture
def frame(references):
    root = tk.Tk()
    apply_theme(root, LIGHT)
    screen = ExpenseTrackerFrame(root)
    screen.pack(fill="both", expand=True)
    root.update()
    yield screen
    root.destroy()


def test_untouched_screen_has_nothing_to_save(frame):
    assert is_participant(frame)
    assert find_participants(frame.master) == [frame]
    assert autosave(frame) is None


def test_complete_purchase_saves_unattended_including_pending_item(frame):
    frame.supplier_var.set("McMaster-Carr")
    frame.date_var.set("2026-09-21")
    frame.reference_var.set("T-1")
    frame.description.insert("1.0", "Pending stock")
    frame.category_var.set("MATERIALS")
    frame.qty_var.set("2")
    frame.price_var.set("5")

    result = autosave(frame)

    assert result is not None and result.status == "saved"
    assert ExpenseStore.load(frame.purchase.entity_id).total == Decimal("10")
    assert not frame.has_unsaved_changes()


def test_registry_supplier_purchase_saves_unattended_without_new_payee_prompt(frame):
    CustomerStore.save(Customer(name="MSI Viking", customer_code="MSV", is_customer=False, is_supplier=True))
    frame.supplier_var.set("MSI Viking")
    frame.description.insert("1.0", "Calibration service")
    frame.category_var.set("MATERIALS")
    frame.qty_var.set("1")
    frame.price_var.set("25")
    result = autosave(frame)
    assert result is not None and result.status == "saved"
    assert ExpenseStore.load(frame.purchase.entity_id).total == Decimal("25")
    assert not frame.has_unsaved_changes()


def test_incomplete_purchase_becomes_a_draft_that_restores(frame, references):
    frame.supplier_var.set("Brand New Supplier Co")
    frame.reference_var.set("T-2")
    frame.tax_var.set("not money")
    frame.description.insert("1.0", "Half typed")
    frame.category_var.set("MATERIALS")
    frame.price_var.set("abc")

    result = autosave(frame)

    assert result is not None and result.status == "draft"
    assert "Price" in result.reason
    assert ExpenseStore.load(frame.purchase.entity_id) is None
    draft = json.loads(json.dumps(result.draft))

    frame._saved_snapshot = frame._snapshot()
    frame._new()
    frame.session_restore(draft)

    assert frame.supplier_var.get() == "Brand New Supplier Co"
    assert frame.tax_var.get() == "not money"
    assert frame.price_var.get() == "abc"
    assert frame.description.get("1.0", "end-1c") == "Half typed"
    assert frame.has_unsaved_changes()
    assert "Brand New Supplier Co" not in {row["name"] for row in ExpenseStore.references("suppliers")}


def test_draft_keeps_added_lines(frame):
    frame.supplier_var.set("Not A Known Supplier")
    frame.description.insert("1.0", "Stock")
    frame.category_var.set("MATERIALS")
    frame.qty_var.set("3")
    frame.price_var.set("1.50")
    assert frame._commit_line()

    result = autosave(frame)

    assert result.status == "draft"
    assert "Add 'Not A Known Supplier'" in result.reason
    frame._saved_snapshot = frame._snapshot()
    frame._new()
    frame.session_restore(json.loads(json.dumps(result.draft)))
    assert len(frame.purchase.lines) == 1
    assert frame.purchase.lines[0].quantity == Decimal("3")
    assert frame.purchase.items_total == Decimal("4.50")
