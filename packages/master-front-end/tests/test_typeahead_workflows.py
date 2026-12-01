import tkinter as tk
from tkinter import messagebox

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from customer_registry.picker import customer_combobox
from part_builder.part_model import PartBuild, OperationLine
from part_builder.persistence import PartBuildStore
from po_builder.po_model import PurchaseOrder
from po_builder.persistence import PurchaseOrderStore
from qms_common import database


@pytest.fixture
def shop(tmp_path, monkeypatch):
    path = database.create_database_file(tmp_path / "search.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setenv("OPEN_ERP_DISABLE_DRAG_AND_DROP", "1")
    errors = []
    monkeypatch.setattr(messagebox, "showerror", lambda *a, **k: errors.append(a))
    monkeypatch.setattr(messagebox, "showinfo", lambda *a, **k: None)
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: True)
    monkeypatch.setattr(messagebox, "askyesnocancel", lambda *a, **k: False)
    customer = Customer(name="Northwind Robotics", customer_code="NWR")
    CustomerStore.save(customer)
    CustomerStore.save(Customer(name="Robotics Supply", is_customer=False, is_supplier=True))
    part = PartBuild(
        part_number="P-101", revision="B", customer=customer.name, description="Mounting Bracket",
        operation_lines=[OperationLine(op_type="Mill", total_minutes=10)],
    )
    PartBuildStore.save(part)
    po = PurchaseOrder(po_number="PO-100", customer=customer.name)
    po.add_line_item(part.part_number, part.revision, 10, "2026-11-01", part_build_id=part.entity_id)
    PurchaseOrderStore.save(po)
    root = tk.Tk()
    monkeypatch.setattr(tk, "_default_root", root)
    root.geometry("1200x900")
    yield root, part, po, errors
    root.destroy()


@pytest.mark.parametrize("module,cls", [
    ("quote_builder.gui", "QuoteBuilderFrame"),
    ("po_builder.gui", "POBuilderFrame"),
])
def test_part_typeahead_loads_costs_or_relationships_and_clears_on_edit(shop, module, cls):
    from importlib import import_module

    root, part, _po, errors = shop
    screen = getattr(import_module(module), cls)(root)
    screen.pack(fill="both", expand=True)
    root.update()
    controller = screen.part_search.suggestions
    matches = controller.search("bracket Northwind B")
    assert [match.id for match in matches] == [part.entity_id]
    assert controller.on_pick(matches[0]) is True
    assert screen.part_number_var.get() == part.part_number
    if module.startswith("quote"):
        assert screen.quote.part_build_id == part.entity_id
        assert screen.quote.part_cost_snapshot > 0
    else:
        assert screen._staged_part_build_id == part.entity_id
    screen.part_number_var.set("new search")
    assert screen.revision_var.get() == ""
    if module.startswith("quote"):
        assert screen.quote.part_build_id == "" and screen.quote.part_number == ""
        assert screen.quote.part_cost_snapshot == 0
    else:
        assert screen._staged_part_build_id == ""
        count = len(screen.purchase_order.line_items)
        screen.line_quantity_var.set("1")
        screen.line_due_date_var.set("2026-11-01")
        screen._add_to_po()
        assert len(screen.purchase_order.line_items) == count
    assert not errors


def test_customer_contains_search_excludes_supplier_only_and_keeps_manual_names(shop):
    root, _part, _po, _errors = shop
    variable = tk.StringVar(root)
    selected = []
    combo = customer_combobox(root, variable, on_selected=selected.append)
    combo.pack()
    controller = combo.suggestions
    matches = controller.search("robot")
    assert [match.value for match in matches] == ["Northwind Robotics"]
    assert controller.on_pick(matches[0])
    assert variable.get() == "Northwind Robotics"
    assert selected[0].customer_code == "NWR"
    variable.set("Walk-in customer")
    assert variable.get() == "Walk-in customer"
    assert controller.selected is None


def test_po_typeahead_and_draft_keep_the_selected_part(shop):
    from po_builder.gui import POBuilderFrame

    root, part, po, errors = shop
    screen = POBuilderFrame(root)
    match = screen.po_search.suggestions.search("PO-100 Northwind")[0]
    assert screen.po_search.suggestions.on_pick(match)
    assert screen.current_po_id == po.entity_id
    assert screen._stage_part_build_id(part.entity_id)
    draft = screen.session_draft()
    screen._new_po()
    screen.session_restore(draft)
    assert screen._staged_part_build_id == part.entity_id
    assert screen.part_number_var.get() == part.part_number
    assert not errors


def test_quote_revision_choice_and_search_edits_preserve_frozen_lines(shop):
    import copy
    from quote_builder.gui import QuoteBuilderFrame

    root, part, _po, errors = shop
    other_revision = copy.deepcopy(part)
    other_revision.revision = "C"
    other_revision.entity_id = PartBuildStore.save(other_revision, as_new=True)
    screen = QuoteBuilderFrame(root)
    controller = screen.part_search.suggestions
    results = controller.search(part.part_number)
    assert {row.id for row in results} == {part.entity_id, other_revision.entity_id}
    controller.on_pick(next(row for row in results if row.id == other_revision.entity_id))
    screen.quote.add_line_item(4, screen.rounding_increment)
    frozen = copy.deepcopy(screen.quote.line_items)
    assert screen.quote.revision == "C"
    screen.part_number_var.set("another part search")
    assert screen.quote.part_build_id == ""
    assert screen.quote.line_items == frozen
    assert not errors


def test_invoice_po_display_is_readonly_and_picker_rejects_blankets(shop):
    from invoicing.gui import InvoicingFrame

    root, _part, po, errors = shop
    blanket = PurchaseOrder(po_number="BLANKET", customer=po.customer, order_type="Blanket")
    PurchaseOrderStore.save(blanket)
    screen = InvoicingFrame(root)
    assert str(screen.customer_po_entry.cget("state")) == "readonly"
    assert not screen._pick_po_id(blanket.entity_id)
    errors.clear()
    assert screen._pick_po_id(po.entity_id)
    screen.customer_po_entry.insert(0, "manual")
    assert screen.customer_po_var.get() == po.po_number
    assert screen.invoice.purchase_order_id == po.entity_id
    screen.customer_po_var.set("unselected search")
    assert not screen._lookup_selection_valid()
    assert errors
    assert screen.customer_po_var.get() == po.po_number
    assert screen.invoice.purchase_order_id == po.entity_id


def test_invoice_actions_reject_unselected_queries_and_restore_current_numbers(shop):
    from invoicing.gui import InvoicingFrame

    root, _part, po, errors = shop
    screen = InvoicingFrame(root)
    screen._pick_po_id(po.entity_id)
    for index, action in enumerate((
        screen._add_to_invoice, screen._remove_invoice_line, screen._edit_price_each,
        screen._edit_quantity_shipped, screen._write_to, screen._generate_report,
        screen._gather_documents, screen._mark_paid, screen._clear_paid,
    ), start=1):
        screen.invoice_number_var.set("unselected invoice")
        action()
        assert len(errors) == index
        assert screen.invoice_number_var.get() == "(assigned on save)"
        assert screen.invoice.purchase_order_id == po.entity_id


def test_expense_supplier_search_and_category_keep_existing_values(shop):
    from expense_tracker.gui import ExpenseTrackerFrame
    from expense_tracker.persistence import ExpenseStore

    root, _part, _po, errors = shop
    ExpenseStore.save_reference("suppliers", "Contoso Metals")
    screen = ExpenseTrackerFrame(root)
    matches = screen.supplier_search.search("metals")
    assert [row.value for row in matches] == ["Contoso Metals"]
    categories = screen.category_combo.suggestions.search("tool")
    assert any(row.value == "TOOLING" for row in categories)
    screen.supplier_var.set("Manual Supplier")
    assert screen.supplier_var.get() == "Manual Supplier"
    assert not errors


def test_part_builder_free_text_and_cancelled_open_are_preserved(shop, monkeypatch):
    from part_builder.gui import PartBuilderFrame

    root, part, _po, errors = shop
    screen = PartBuilderFrame(root)
    screen.part_number_var.set("MY-NEW-PART")
    monkeypatch.setattr(messagebox, "askyesnocancel", lambda *a, **k: None)
    match = screen.part_search.suggestions.search("P-101")[0]
    assert screen.part_search.suggestions.on_pick(match) is False
    assert screen.part_number_var.get() == "MY-NEW-PART"
    assert screen.current_build_id is None
    assert not errors


def test_customer_selection_rechecks_current_contact_role(shop):
    root, _part, _po, errors = shop
    variable = tk.StringVar(root, value="robot")
    combo = customer_combobox(root, variable)
    controller = combo.suggestions
    result = controller.search("robot")[0]
    customer = CustomerStore.load(result.id)
    customer.is_customer = False
    customer.is_supplier = True
    CustomerStore.save(customer)
    assert controller.on_pick(result) is False
    assert variable.get() == "robot"
    assert errors


@pytest.mark.parametrize("module,cls,field", [
    ("quote_builder.gui", "QuoteBuilderFrame", "quote_search"),
    ("po_builder.gui", "POBuilderFrame", "po_search"),
])
def test_saved_record_search_respects_cancelled_discard(shop, monkeypatch, module, cls, field):
    from importlib import import_module
    from quote_builder.persistence import QuoteStore
    from quote_builder.quote_model import Quote

    root, _part, _po, errors = shop
    QuoteStore.save(Quote(quote_number="Q-100", customer="Northwind Robotics"))
    screen = getattr(import_module(module), cls)(root)
    screen.customer_var.set("Unsaved customer")
    query = "Q-100" if module.startswith("quote") else "PO-100"
    monkeypatch.setattr(messagebox, "askyesnocancel", lambda *a, **k: None)
    search = getattr(screen, field)
    controller = search.suggestions if hasattr(search, "suggestions") else search
    result = controller.search(query)[0]
    assert controller.on_pick(result) is False
    assert screen.has_unsaved_changes()
    assert not errors


def test_inspection_certificate_rechecks_availability_and_restores_selection(shop, tmp_path):
    from inspection_front_end.gui.inspection import InspectionFrame
    from inspection_front_end.gui.job_info import JobInfoFrame
    from inspection_front_end.gui.plan_setup import PlanSetupFrame
    from material_certificates.persistence import Certificate, CertificateStore
    from qms_common import document_store

    root, _part, _po, errors = shop
    document_store.setup_document_root(tmp_path / "Documents")
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF test")
    record = Certificate(cert_number="CERT-100", supplier="Contoso Metals", heat_number="HEAT-42")
    CertificateStore.register(record, source)
    screen = JobInfoFrame(root, PlanSetupFrame(root), InspectionFrame(root))
    result = screen.cert_search.search("metals 42")[0]
    screen._pick_certificate(result)
    assert screen.certificate_id == record.entity_id
    draft = screen.session_draft()
    screen.clear_job_fields()
    screen.session_restore(draft)
    screen.material_cert_number_var.set(record.cert_number)
    assert screen.certificate_id == record.entity_id
    screen.material_cert_number_var.set("unselected")
    assert screen.certificate_id is None and screen.cert_path_var.get() == ""
    record.is_finished = True
    CertificateStore.save_metadata(record)
    screen.cert_search.search.reset()  # clicking back into the field re-reads
    assert not screen.cert_search.search("CERT-100")
    with pytest.raises(ValueError, match="finished|Finished"):
        screen._pick_certificate(result)
    assert not errors


def test_inspection_po_search_obeys_plan_revision_and_rechecks_changes(shop):
    from inspection_front_end.gui.inspection import InspectionFrame
    from inspection_front_end.gui.job_info import JobInfoFrame
    from inspection_front_end.gui.plan_setup import PlanSetupFrame

    root, part, po, errors = shop
    plan = PlanSetupFrame(root)
    plan.part_number_var.set(part.part_number)
    plan.revision_var.set(part.revision)
    plan.customer_var.set(part.customer)
    screen = JobInfoFrame(root, plan, InspectionFrame(root))
    result = screen.po_search.search("PO-100 10")[0]
    assert screen._pick_po_line(result)
    assert screen.po_number_var.get() == po.po_number
    assert screen.quantity_var.get() == "10"
    po.line_items[0].revision = "C"
    PurchaseOrderStore.save(po)
    assert screen.po_search.search("PO-100")  # same visit: filtered from memory
    screen.po_search.search.reset()
    assert not screen.po_search.search("PO-100")
    with pytest.raises(ValueError, match="no longer matches"):
        screen._pick_po_line(result)
    assert not errors


def test_master_schedule_searches_across_columns_and_selects_matching_line(shop):
    from master_schedule.gui import MasterScheduleFrame

    root, _part, po, errors = shop
    screen = MasterScheduleFrame(root)
    controller = screen.search_entry.suggestions
    result = controller.search("Northwind P-101 PO-100")[0]
    controller.on_pick(result)
    assert screen.tree.selection() == (po.line_items[0].entity_id,)
    assert screen.notebook.index(screen.notebook.select()) == 0
    assert not errors


def test_tooling_catalog_and_assembly_suggestions_keep_filters_and_unsaved_guards(shop, monkeypatch):
    from tooling_library.gui import SupplierDialog, ToolingLibraryFrame
    from tooling_library.model import Component, SupplierPrice, ToolAssembly, ToolItem
    from tooling_library.persistence import ToolingStore

    root, _part, _po, errors = shop
    supplier_dialog = SupplierDialog(root, None)
    suppliers = supplier_dialog.supplier_combo.suggestions.search("robotics")
    assert [row.value for row in suppliers] == ["Robotics Supply"]
    supplier_dialog.window.destroy()
    item = ToolItem(item_type="Drill", description="Jobber drill", diameter_in=0.201,
                    suppliers=[SupplierPrice(supplier="Contoso", supplier_part="D-201", price=12)])
    ToolingStore.save_item(item)
    assembly = ToolAssembly(name="Test drilling", machine="Mill",
                            components=[Component(item_id=item.entity_id)])
    ToolingStore.save_assembly(assembly)
    screen = ToolingLibraryFrame(root)
    catalog = screen.catalog
    result = catalog.search_entry.suggestions.search(".201")[0]
    assert catalog.search_entry.suggestions.on_pick(result)
    assert catalog.item.entity_id == item.entity_id
    catalog.type_filter.set("Holder")
    assert not catalog.search_entry.suggestions.search("drill")
    assemblies = screen.assemblies_tab
    result = assemblies.search_entry.suggestions.search("Contoso D-201")[0]
    assemblies.vars["name"].set("Unsaved assembly")
    monkeypatch.setattr(messagebox, "askyesnocancel", lambda *a, **k: None)
    assert assemblies.search_entry.suggestions.on_pick(result) is False
    assert assemblies.vars["name"].get() == "Unsaved assembly"
    monkeypatch.setattr(messagebox, "askyesnocancel", lambda *a, **k: False)
    assert assemblies.search_entry.suggestions.on_pick(result)
    assert assemblies.assembly.entity_id == assembly.entity_id
    assert assemblies.tree.selection() == (assembly.entity_id,)
    assert not errors


def test_crystal_ball_part_suggestions_follow_customer_filters(shop):
    from crystal_ball.gui import CrystalBallFrame

    root, part, _po, errors = shop
    screen = CrystalBallFrame(root)
    result = screen._search_parts("Northwind P-101")[0]
    screen._pick_part(result)
    assert screen._selected_part().part_number == part.part_number
    screen.customer_var.set("Different customer")
    assert not screen._search_parts("P-101")
    assert not errors


def test_document_inbox_record_search_selects_exact_target(shop, tmp_path):
    from master_front_end.document_inbox import DocumentInboxDialog, PART_BUILD
    from qms_common import document_store

    root, part, _po, errors = shop
    document_root = document_store.setup_document_root(tmp_path / "Documents")
    dialog = DocumentInboxDialog(root, document_root)
    dialog.kind_var.set(PART_BUILD)
    dialog.load_records()
    controller = dialog.record_search.suggestions
    result = controller.search("bracket Northwind B")[0]
    assert controller.on_pick(result)
    assert dialog.records.selection() == (part.entity_id,)
    dialog.window.destroy()
    assert not errors
