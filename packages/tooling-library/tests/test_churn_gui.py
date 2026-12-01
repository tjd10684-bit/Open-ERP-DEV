import copy
import tkinter as tk

import pytest

from tooling_library.churn import ChurnProfile, WearLine
from tooling_library.churn_gui import ChurnEditor, WearLineDialog
from tooling_library.churn_store import ChurnProfileStore
from tooling_library.gui import ToolingLibraryFrame
from tooling_library.model import SupplierPrice, ToolItem
from tooling_library.persistence import ToolingStore
from qms_common.session import find_participants, autosave


@pytest.fixture
def root():
    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def no_dialogs(monkeypatch):
    from tkinter import messagebox

    errors = []
    monkeypatch.setattr(messagebox, "askyesno", lambda *args, **kwargs: True)
    # Discarding unsaved work is the "No" answer of the shared Save? question.
    monkeypatch.setattr(messagebox, "askyesnocancel", lambda *args, **kwargs: False)
    monkeypatch.setattr(messagebox, "showerror", lambda title, text, **kwargs: errors.append(text))
    monkeypatch.setattr(messagebox, "showinfo", lambda *args, **kwargs: None)
    return errors


def estimate():
    return ChurnProfile(name="Standard Mill", op_type="Mill", fusion_total_minutes=5, lines=[
        WearLine(description="End mill", fusion_minutes=4, usage_percent=80, life_minutes=600, unit_cost=30),
    ])


def test_editor_calculator_and_manual_percentage_marker(root, no_dialogs):
    editor = ChurnEditor(root, estimate(), operation_minutes=7)
    editor.profile.lines[0].usage_percent = 60
    editor.render()
    line_id = editor.profile.lines[0].entity_id
    assert editor.tree.set(line_id, "percent") == "60.00 *"
    assert editor.tree.set(line_id, "minutes") == "4.200"
    editor.calculate()
    assert editor.profile.lines[0].usage_percent == 80
    assert editor.tree.set(line_id, "minutes") == "5.600"
    assert editor.tree.set(line_id, "cost") == "$0.2800"
    assert editor.tree.set(line_id, "percent") == "80.00"
    editor.total.set("0")
    editor.calculate()
    assert editor.profile.lines[0].usage_percent == 80
    assert no_dialogs


def test_wear_dialog_units_pack_price_and_insert_edges(selected_database, root):
    insert = ToolItem(item_type="Insert", description="Insert", pack_qty=10, suppliers=[
        SupplierPrice(supplier="Shop", supplier_part="INS-1", price=80),
    ])
    holder = ToolItem(item_type="Holder", description="Holder")
    items = {item.entity_id: item for item in (insert, holder)}
    dialog = WearLineDialog(root, items)
    assert not dialog.tree.exists(holder.entity_id)
    dialog.tree.selection_set(insert.entity_id)
    dialog.pick_item()
    assert dialog.vars["price"].get() == "8.0"
    dialog.vars["life"].set("10")
    dialog.life_unit.set("Hours")
    dialog.vars["usage"].set("80")
    dialog.vars["fusion"].set("4")
    dialog.vars["quantity"].set("4")
    dialog.vars["edges"].set("4")
    dialog.vars["price"].set("7")
    dialog.listing.sort_by("price")
    root.update()
    assert dialog.vars["price"].get() == "7"
    dialog.vars["price"].set("8")
    result = dialog.build()
    assert result.life_minutes == 600 and result.unit_cost == 8
    assert result.cost(15) == pytest.approx(0.16)
    dialog.window.destroy()


def test_update_prices_is_explicit_and_atomic(selected_database, root, no_dialogs):
    item = ToolItem(description="Mill", suppliers=[SupplierPrice(supplier="New supplier", price=50)])
    ToolingStore.save_item(item)
    profile = estimate()
    profile.lines[0].item_id = item.entity_id
    editor = ChurnEditor(root, profile)
    assert editor.collect().lines[0].unit_cost == 30
    editor.update_prices()
    assert editor.collect().lines[0].unit_cost == 50
    assert editor.collect().lines[0].supplier == "New supplier"
    item.suppliers[0].price = 60
    ToolingStore.save_item(item)
    editor.profile.lines.append(WearLine(description="Missing item", unit_cost=5, life_minutes=100))
    before = copy.deepcopy(editor.profile.lines)
    editor.update_prices()
    assert editor.profile.lines == before
    assert no_dialogs


def test_profiles_tab_save_duplicate_and_session_recovery(selected_database, root, no_dialogs):
    library = ToolingLibraryFrame(root)
    tab = library.churn_tab
    assert len(library.notebook.tabs()) == 3
    assert not library.has_unsaved_changes()
    tab.editor.display(estimate())
    assert library.has_unsaved_changes()
    assert tab.save()
    assert not library.has_unsaved_changes()
    assert len(ChurnProfileStore.profiles()) == 1
    assert tab in find_participants(root)
    tab.editor.name.set("Changed")
    draft = tab.session_draft()
    tab.new()
    tab.session_restore(draft)
    assert tab.editor.name.get() == "Changed"
    assert tab.has_unsaved_changes()
    result = autosave(tab)
    assert result.status == "saved"
    assert ChurnProfileStore.profiles()[0].name == "Changed"
    tab.duplicate()
    assert tab.save()
    assert len(ChurnProfileStore.profiles()) == 2
    first, second = ChurnProfileStore.profiles()
    assert first.entity_id != second.entity_id
    assert first.lines[0].entity_id != second.lines[0].entity_id
    assert no_dialogs == []


def test_wear_dialog_lists_custom_cutters_not_custom_components(selected_database, root):
    gun = ToolItem(item_type="Gun Drill", description="Gun drill")
    sleeve = ToolItem(item_type="Sleeve", description="Sleeve")
    items = {item.entity_id: item for item in (gun, sleeve)}
    dialog = WearLineDialog(root, items, component_types={"Sleeve"})
    assert dialog.tree.exists(gun.entity_id)
    assert not dialog.tree.exists(sleeve.entity_id)
    dialog.window.destroy()
