import tkinter as tk

import fitz
import pytest

from tooling_library import gui
from tooling_library.fusion import apply_import, read_library
from tooling_library.gui import ImportDialog, ToolingLibraryFrame
from tooling_library.model import Component, SupplierPrice, ToolAssembly, ToolItem
from tooling_library.persistence import ToolingStore
from tooling_library.report import write_build_sheets


@pytest.fixture
def root():
    try:
        window = tk.Tk()
    except tk.TclError as error:
        pytest.skip(f"Tk unavailable: {error}")
    window.withdraw()
    yield window
    window.destroy()


@pytest.fixture
def no_dialogs(monkeypatch):
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *args, **kwargs: errors.append(args[1]))
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda *args, **kwargs: None)
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)
    # Discarding unsaved work is the "No" answer of the shared Save? question.
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *args, **kwargs: False)
    return errors


def test_supplier_picker_excludes_inactive_choices_without_losing_saved_price(selected_database, root, no_dialogs):
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore

    contact = Customer(name="Former Supplier", customer_code="OLD", is_supplier=True, inactive=True)
    CustomerStore.save(contact)
    CustomerStore.save(Customer(name="Active Supplier", customer_code="ACT", is_customer=False, is_supplier=True))
    CustomerStore.save(Customer(name="Customer only"))
    saved = SupplierPrice(supplier=contact.name, supplier_part="SUP-1", price=9)
    dialog = gui.SupplierDialog(root, saved)
    try:
        combo = dialog.supplier_combo
        combo.tk.call(combo.cget("postcommand"))
        assert list(combo.cget("values")) == ["Active Supplier"]
        assert combo.suggestions.search("OLD") == []
        assert dialog.supplier.get() == saved.supplier
        assert dialog.build() == saved
        contact.inactive = False
        CustomerStore.save(contact)
        combo.tk.call(combo.cget("postcommand"))
        assert [result.value for result in combo.suggestions.search("OLD")] == [contact.name]
        assert dialog.build() == saved
        assert no_dialogs == []
    finally:
        dialog.window.destroy()


def test_import_picker_refreshes_shared_machines_and_resolves_former_names(
    selected_database, root, no_dialogs, library_file,
):
    from dataclasses import replace
    from qms_common.machines import Machine, MachineStore

    machine = Machine("Shared CNC", "", 0, ())
    MachineStore.save(machine)
    dialog = ImportDialog(root, library_file, [])
    try:
        assert MachineStore.find("SYIL X7") is None
        assert "New machine" in dialog.summary.get()
        MachineStore.save(replace(machine, name="Renamed CNC"))
        dialog.machine_box.tk.call(dialog.machine_box.cget("postcommand"))
        assert list(dialog.machine_box.cget("values")) == ["Renamed CNC"]
        dialog.machine.set("Shared CNC")
        dialog.render()
        assert dialog.machine.get() == "Renamed CNC"
        assert "Shared machine: Renamed CNC" in dialog.summary.get()
        dialog.accept()
        assert all(assembly.machine_id == machine.entity_id for assembly in ToolingStore.assemblies())
        assert len(MachineStore.load()) == 1
        assert not no_dialogs
    finally:
        if dialog.window.winfo_exists():
            dialog.window.destroy()


def test_catalog_save_and_session_draft(selected_database, root, no_dialogs):
    frame = ToolingLibraryFrame(root)
    catalog = frame.catalog
    assert not frame.has_unsaved_changes()
    catalog.vars["description"].set('1/4" 3FL')
    assert "manufacturer" not in catalog.vars and "manufacturer_part" not in catalog.vars
    catalog.vars["diameter_in"].set("1/4")
    catalog.suppliers.append(SupplierPrice(supplier="Lakeshore", supplier_part="360014X", price=30,
                                           is_preferred=True))
    assert frame.has_unsaved_changes()
    draft = catalog.session_draft()
    assert catalog.save(), no_dialogs
    saved = ToolingStore.items()[catalog.item.entity_id]
    assert saved.diameter_in == 0.25 and saved.suppliers[0].price == 30
    assert not frame.has_unsaved_changes()
    assert catalog.tree.exists(saved.entity_id)
    assert catalog.tree.set(saved.entity_id, "part") == "360014X"

    catalog.session_restore(draft)
    assert catalog.vars["description"].get() == '1/4" 3FL'
    assert catalog.suppliers[0].supplier == "Lakeshore"

    catalog.vars["diameter_in"].set("abc")
    assert not catalog.save()
    assert no_dialogs


def test_assembly_editor_saves_components_and_opens_catalog(selected_database, root, no_dialogs):
    cutter = ToolItem(description='1/4" 3FL', manufacturer_part="360014X")
    holder = ToolItem(item_type="Holder", description="ER16 X 60mm")
    for item in (cutter, holder):
        ToolingStore.save_item(item)
    frame = ToolingLibraryFrame(root)
    tab = frame.assemblies_tab
    tab.vars["name"].set("1/4 3FL")
    tab.vars["machine"].set("SYIL X7")
    tab.vars["tool_number"].set("T7")
    tab.vars["stick_out"].set("1-1/4")
    tab.components = [Component(item_id=holder.entity_id, role="Holder"), Component(item_id=cutter.entity_id)]
    tab.render_components()
    tab.component_tree.selection_set(tab.components[1].entity_id)
    tab.move_component(-1)
    assert [c.role for c in tab.components] == ["Cutter", "Holder"]
    assert "Stick-out: 1.25\" (override)" in tab.totals.get()
    assert tab.save(), no_dialogs
    saved = ToolingStore.assemblies()[0]
    assert (saved.tool_number, saved.stick_out_override_in) == (7, 1.25)
    assert frame.catalog.title_label.cget("text") == "(new catalog item)"
    tab.component_tree.selection_set(tab.components[0].entity_id)
    tab.open_in_catalog()
    assert frame.notebook.select() == str(frame.catalog)
    assert frame.catalog.item.entity_id == cutter.entity_id or frame.catalog.tree.selection() == (cutter.entity_id,)


def test_component_picker_search_sort_preserves_custom_role(root):
    item = ToolItem(item_type="Drill", description="Test cutter", suppliers=[
        SupplierPrice(supplier="Contoso", supplier_part="D-10", price=10),
    ])
    dialog = gui.ComponentDialog(root, {item.entity_id: item}, None)
    dialog.search.set("Contoso D-10")
    assert dialog.tree.get_children() == (item.entity_id,)
    dialog.tree.selection_set(item.entity_id)
    dialog._picked()
    dialog.role.set("Custom role")
    dialog.listing.sort_by("part")
    root.update()
    assert dialog.tree.selection() == (item.entity_id,)
    assert dialog.role.get() == "Custom role"
    assert dialog.build().item_id == item.entity_id
    dialog.window.destroy()


def test_import_dialog_previews_then_imports(selected_database, root, no_dialogs, library_file):
    frame = ToolingLibraryFrame(root)
    dialog = ImportDialog(frame, library_file, frame.machines)
    assert dialog.machine.get() == "SYIL X7"
    assert len(dialog.tree.get_children("")) == 7
    assert ToolingStore.items() == {}
    dialog.accept()
    assert dialog.result is not None and len(ToolingStore.assemblies()) == 3


def test_imported_item_editor_keeps_identity_and_searches_all_suppliers(
    selected_database, root, no_dialogs, library_file,
):
    apply_import(read_library(library_file), "SYIL X7")
    frame = ToolingLibraryFrame(root)
    catalog = frame.catalog
    item = next(item for item in frame.items.values() if item.manufacturer_part == "360014X")
    catalog.load_item(item.entity_id)
    catalog.suppliers[0].supplier = "Updated vendor"
    catalog.suppliers[0].supplier_part = "Updated part"
    catalog.suppliers.append(SupplierPrice(supplier="Another source", supplier_part="ALT-123", price=12))
    assert catalog.save(), no_dialogs
    catalog.search.set("ALT-123")
    assert catalog.visible_items() == [item.entity_id]
    assert catalog.tree.set(item.entity_id, "part") == "Updated part"
    draft = catalog.session_draft()
    catalog.session_restore(draft)
    assert catalog.collect().manufacturer_part == "360014X"
    assert catalog.save(), no_dialogs
    apply_import(read_library(library_file), "SYIL X7")
    assert len(ToolingStore.items()) == 4
    saved = ToolingStore.items()[item.entity_id]
    assert [(s.supplier, s.supplier_part) for s in saved.suppliers] == [
        ("Updated vendor", "Updated part"), ("Another source", "ALT-123"),
    ]


def test_build_sheet_pdf(selected_database, tmp_path, library_file):
    apply_import(read_library(library_file), "SYIL X7")
    items = ToolingStore.items()
    cutter = next(item for item in items.values() if item.manufacturer_part == "360014X")
    cutter.suppliers = [SupplierPrice(supplier="Lakeshore", supplier_part="LS-1", price=31.5)]
    items[cutter.entity_id] = cutter
    assemblies = [a for a in ToolingStore.assemblies() if a.fusion_guid in ("g1", "g2")]
    path = write_build_sheets(assemblies, items, tmp_path / "sheet.pdf", include_cost=True)
    with fitz.open(path) as document:
        assert document.page_count == 2
        text = document[0].get_text() + document[1].get_text()
    assert "LS-1" in text and "SYIL X7" in text and "Lakeshore" in text and "$31.50" in text
    assert "Manufacturer" not in text and "360014X" not in text
    assert "Measured stick-out" in text
    plain = write_build_sheets([ToolAssembly(name="Empty")], {}, tmp_path / "plain.pdf")
    with fitz.open(plain) as document:
        assert "$" not in document[0].get_text()


def test_build_sheet_is_saved_in_production_and_downloads(
    selected_database, tmp_path, root, no_dialogs, library_file, monkeypatch,
):
    from qms_common import generated_files
    from qms_common.document_store import current_document_root, setup_document_root

    setup_document_root(tmp_path / "ERP")
    apply_import(read_library(library_file), "SYIL X7")
    frame = ToolingLibraryFrame(root)
    tab = frame.assemblies_tab
    tab.tree.selection_set(frame.assemblies[0].entity_id)
    notices, opened = [], []
    monkeypatch.setattr(generated_files, "downloads_folder", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(generated_files, "show_generated_files",
                        lambda *args, **kwargs: notices.append((args, kwargs)))
    monkeypatch.setattr(generated_files, "open_file", opened.append)
    tab.build_sheets()
    assert not no_dialogs
    originals = list((current_document_root() / "400 PRODUCTION" / "TOOL BUILD SHEETS").glob("*.pdf"))
    assert len(originals) == 1
    copy = notices[-1][0][2]
    assert copy.parent == tmp_path / "Downloads" / "Open ERP - Tool Build Sheets"
    assert copy.read_bytes() == originals[0].read_bytes() and opened == [copy]


def test_supplier_price_date_uses_picker(root, monkeypatch):
    calls = []

    def fake_picker(parent, initial, on_select, title=""):
        calls.append((initial, title))
        on_select("2026-10-14")

    monkeypatch.setattr(gui, "DatePicker", fake_picker)
    dialog = gui.SupplierDialog(root, SupplierPrice(supplier="Lakeshore", price_date="2026/10/13"))
    try:
        dialog.choose_price_date()
        assert calls == [("2026/10/13", "Price Date")]
        assert dialog.price_date.get() == "2026-10-14"
        assert dialog.build().price_date == "2026-10-14"
    finally:
        dialog.window.destroy()


def test_used_item_delete_offers_jump_and_catalog_menu_lists_assemblies(
    selected_database, root, no_dialogs, monkeypatch,
):
    cutter = ToolItem(description='1/4" 3FL')
    unused = ToolItem(description="Spare drill")
    for item in (cutter, unused):
        ToolingStore.save_item(item)
    first = ToolAssembly(name="Rougher", machine="SYIL X7", tool_number=3,
                         components=[Component(item_id=cutter.entity_id, quantity=2)])
    second = ToolAssembly(name="Finisher", machine="Haas", components=[Component(item_id=cutter.entity_id)])
    for assembly in (first, second):
        ToolingStore.save_assembly(assembly)
    frame = ToolingLibraryFrame(root)
    catalog, tab = frame.catalog, frame.assemblies_tab
    assert [a.entity_id for a in frame.assemblies_using(cutter.entity_id)] == [
        a.entity_id for a in frame.assemblies if a.entity_id in (first.entity_id, second.entity_id)]

    shown = []

    class FakeDialog:
        def __init__(self, parent, message, assemblies, item_id):
            shown.append((message, [a.name for a in assemblies], item_id))

        def show(self, parent):
            return second.entity_id

    monkeypatch.setattr(gui, "WhereUsedDialog", FakeDialog)
    tab.machine_filter.set("SYIL X7")
    catalog.load_item(cutter.entity_id)
    catalog.delete()
    assert "can't be deleted" in shown[0][0] and "2 tool assemblies" in shown[0][0]
    assert sorted(shown[0][1]) == ["Finisher", "Rougher"]
    assert cutter.entity_id in ToolingStore.items()
    assert frame.notebook.select() == str(tab)
    assert tab.assembly.entity_id == second.entity_id
    assert tab.tree.selection() == (second.entity_id,)
    assert tab.machine_filter.get() == gui._ALL_MACHINES

    menu = catalog.item_menu(cutter.entity_id)
    assert menu.entrycget(0, "label") == "Used In (2)"
    cascade = root.nametowidget(menu.entrycget(0, "menu"))
    labels = [cascade.entrycget(index, "label") for index in range(cascade.index("end") + 1)]
    assert any("Rougher" in label and "SYIL X7" in label for label in labels)
    first_index = next(index for index, label in enumerate(labels) if "Rougher" in label)
    cascade.invoke(first_index)
    assert tab.assembly.entity_id == first.entity_id

    empty = catalog.item_menu(unused.entity_id)
    assert empty.entrycget(0, "label") == "Not used in any assembly"
    assert str(empty.entrycget(0, "state")) == "disabled"


def test_jump_to_assembly_keeps_unsaved_edits_when_declined(selected_database, root, monkeypatch):
    cutter = ToolItem(description="Cutter")
    ToolingStore.save_item(cutter)
    used = ToolAssembly(name="Used", components=[Component(item_id=cutter.entity_id)])
    ToolingStore.save_assembly(used)
    frame = ToolingLibraryFrame(root)
    tab = frame.assemblies_tab
    tab.vars["name"].set("Draft in progress")
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *args, **kwargs: None)
    assert not frame.show_assembly(used.entity_id)
    assert tab.vars["name"].get() == "Draft in progress"


def test_where_used_dialog_lists_quantities(selected_database, root):
    cutter = ToolItem(description="Cutter")
    assembly = ToolAssembly(name="Twin", tool_number=4, components=[
        Component(item_id=cutter.entity_id, quantity=2), Component(item_id=cutter.entity_id)])
    dialog = gui.WhereUsedDialog(root, "msg", [assembly], cutter.entity_id)
    try:
        assert dialog.tree.item(assembly.entity_id, "values") == ("T4", "Twin", "", "3")
        dialog.accept()
        assert dialog.result == assembly.entity_id
    finally:
        if dialog.window.winfo_exists():
            dialog.window.destroy()


def _drill(description, diameter, series="Jobber - HSS", part="", price=None, item_type="Drill"):
    return ToolItem(item_type=item_type, series=series, description=description, diameter_in=diameter,
                    suppliers=[SupplierPrice(supplier="McMaster-Carr", supplier_part=part or description,
                                             price=price, is_preferred=True)])


def test_catalog_groups_by_type_and_series_sorted_by_diameter(selected_database, root, no_dialogs):
    items = [
        _drill('Jobber Drill - 13/64"', 0.2031, part="8870A21", price=3.0),
        _drill('Jobber Drill - #7', 0.201, part="30585A47", price=2.5),
        _drill("Jobber Drill - 5.0 mm", 0.1969, part="2951A51", price=2.0),
        _drill('Stub Drill - 1/4"', 0.25, series="Stub - Cobalt"),
        _drill('ER16 - 1/8"', 0.125, series="", item_type="Collet"),
    ]
    for item in items:
        ToolingStore.save_item(item)
    frame = ToolingLibraryFrame(root)
    catalog = frame.catalog
    tree = catalog.tree

    types = tree.get_children("")
    assert [tree.item(iid, "text") for iid in types] == ["Collet  (1)", "Drill  (4)"]
    assert not any(tree.item(iid, "open") for iid in types)
    drill_series = tree.get_children(types[1])
    assert [tree.item(iid, "text") for iid in drill_series] == ["Jobber - HSS  (3)", "Stub - Cobalt  (1)"]
    assert tree.get_children(types[0]) == (items[4].entity_id,)
    jobbers = tree.get_children(drill_series[0])
    assert [tree.item(iid, "text") for iid in jobbers] == [
        "Jobber Drill - 5.0 mm", "Jobber Drill - #7", 'Jobber Drill - 13/64"']
    assert tree.heading("size", "text") == "Size \u25b2"

    # Group rows aren't catalog items: selecting one leaves the editor alone.
    tree.selection_set(drill_series[0])
    tree.event_generate("<<TreeviewSelect>>")
    root.update()
    assert catalog.title_label.cget("text") == "(new catalog item)"

    catalog.sort_by("price")
    assert [tree.item(iid, "text") for iid in tree.get_children(tree.get_children(tree.get_children("")[1])[0])] == [
        "Jobber Drill - 5.0 mm", "Jobber Drill - #7", 'Jobber Drill - 13/64"']
    catalog.sort_by("price")
    assert tree.heading("price", "text") == "Price \u25bc"
    assert catalog.visible_items()[1:4] == [items[0].entity_id, items[1].entity_id, items[2].entity_id]

    tree.item(tree.get_children("")[1], open=True)
    catalog.sort_by("size")
    assert tree.item(tree.get_children("")[1], "open")
    catalog.expand_all(False)
    assert not tree.item(tree.get_children("")[1], "open")

    catalog.series_filter.set("Stub - Cobalt")
    assert catalog.visible_items() == [items[3].entity_id]
    catalog.type_filter.set("Collet")
    assert catalog.series_filter.get() == "All series"
    assert catalog.visible_items() == [items[4].entity_id]


def test_size_search_finds_nearby_diameters(selected_database, root, no_dialogs):
    items = [
        _drill('Jobber Drill - 13/64"', 0.2031), _drill("Jobber Drill - #7", 0.201),
        _drill("Jobber Drill - 5.0 mm", 0.1969), _drill('Jobber Drill - 1/4"', 0.25),
    ]
    for item in items:
        ToolingStore.save_item(item)
    catalog = ToolingLibraryFrame(root).catalog
    assert gui.search_size(".201") == 0.201
    assert gui.search_size("13/64") == 0.20312
    assert gui.search_size("5 mm") == round(5 / 25.4, 5)
    assert gui.search_size("16") is None and gui.search_size("ER16") is None

    catalog.search.set(".201")
    assert set(catalog.visible_items()) == {items[0].entity_id, items[1].entity_id, items[2].entity_id}
    assert all(catalog.tree.item(iid, "open") for iid in catalog._group_ids())
    assert "nearest to 0.201\": Jobber Drill - #7" in catalog.list_info.get()
    catalog.search.set("1/4")
    assert catalog.visible_items() == [items[3].entity_id]
    items[3].notes = "clamps .201-.25"
    ToolingStore.save_item(items[3])
    catalog.library.reload()
    catalog.search.set(".201")
    assert items[3].entity_id not in catalog.visible_items()


def test_supplier_pack_line_sets_its_own_pack_qty(root):
    dialog = gui.SupplierDialog(root, SupplierPrice(supplier="McMaster-Carr", pack_qty=12))
    try:
        assert dialog.pack_qty.get() == "12"
        dialog.part.set("8870A127")
        dialog.price.set("37.20")
        assert dialog.build().pack_qty == 12
        dialog.pack_qty.set("")
        assert dialog.build().pack_qty is None
        dialog.pack_qty.set("0")
        with pytest.raises(ValueError):
            dialog.build()
    finally:
        dialog.window.destroy()


def test_types_and_series_dialog(selected_database, root, no_dialogs, monkeypatch):
    jobber = ToolItem(item_type="Drill", series="HSS Jobber", description="1/4 jobber")
    stub = ToolItem(item_type="Drill", series="HSS Stub", description="1/4 stub")
    for item in (jobber, stub):
        ToolingStore.save_item(item)
    frame = ToolingLibraryFrame(root)
    dialog = gui.ManageTypesDialog(frame)
    assert dialog.type_tree.set("Holder", "kind") == "Component (built-in)"
    assert dialog.add_type("Gun Drill", False) and dialog.add_type("Sleeve", True)
    assert dialog.selected_type() == "Sleeve"
    assert dialog.type_tree.set("Sleeve", "kind") == "Component"
    assert not dialog.add_type("gun drill", True)
    assert no_dialogs.pop().startswith("The type gun drill already exists")
    assert not dialog.remove_type("Drill") and "built-in" in no_dialogs.pop()

    dialog.type_tree.selection_set("Drill")
    dialog.render_series()
    assert dialog.series_tree.get_children("") == ("HSS Jobber", "HSS Stub")
    assert dialog.add_series("Drill", "Cobalt")
    assert dialog.series_tree.get_children("") == ("Cobalt", "HSS Jobber", "HSS Stub")
    asked = []
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: asked.append(args[1]) or False)
    assert not dialog.rename_series("Drill", "HSS Stub", "hss jobber")
    assert "Merge HSS Stub into HSS Jobber" in asked.pop()
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: asked.append(args[1]) or True)
    assert dialog.rename_series("Drill", "HSS Stub", "hss jobber")
    assert ToolingStore.items()[stub.entity_id].series == "HSS Jobber"
    assert dialog.series_tree.set("HSS Jobber", "items") == "2"
    assert dialog.remove_series("Drill", "HSS Jobber")
    assert "2 catalog items stay in Drill" in asked.pop()
    assert ToolingStore.items()[jobber.entity_id].series == ""
    assert dialog.changed and not no_dialogs
    dialog.window.destroy()

    frame.reload()
    catalog = frame.catalog
    assert frame.item_types.index("Gun Drill") < frame.item_types.index("Holder") < frame.item_types.index("Sleeve")
    assert "Gun Drill" in catalog.type_combo.cget("values")
    assert str(catalog.type_entry.cget("state")) == "readonly"
    catalog.vars["item_type"].set("Drill")
    catalog._refresh_series_entry()
    assert catalog.series_entry.cget("values") == ("Cobalt",)
    catalog._refresh_series_choices()
    assert "Cobalt" not in catalog.series_combo.cget("values")
