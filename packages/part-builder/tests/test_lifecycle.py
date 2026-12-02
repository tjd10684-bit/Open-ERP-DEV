import json
import sqlite3
import tkinter as tk
from tkinter import messagebox

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from part_builder import lifecycle
from part_builder.folders import ensure_part_build_folder
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from qms_common import database, document_store
from qms_common.record_folders import PART_BUILD, get_record_folder


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setenv("OPEN_ERP_DISABLE_DRAG_AND_DROP", "1")
    db = database.create_database_file(tmp_path / "shop.sqlite3")
    monkeypatch.setattr(database, "_database_path", db)
    CustomerStore.save(Customer(name="Example Machining", customer_code="EXM"))
    build = PartBuild(
        part_number="P-10", revision="A", customer="Example Machining",
        operation_lines=[OperationLine(op_type="Mill", total_minutes=5)],
        expense_lines=[ExpenseLine(name="Material", cost=2)],
    )
    PartBuildStore.save(build)
    return build, db


@pytest.fixture
def screen(shop, monkeypatch):
    from part_builder.gui import PartBuilderFrame

    root = tk.Tk()
    monkeypatch.setattr(tk, "_default_root", root)
    root.withdraw()
    errors, infos = [], []
    monkeypatch.setattr(messagebox, "showerror", lambda *a, **k: errors.append(a))
    monkeypatch.setattr(messagebox, "showinfo", lambda *a, **k: infos.append(a))
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: True)
    frame = PartBuilderFrame(root)
    assert frame._load_part_build(shop[0].entity_id)
    yield frame, errors, infos
    root.destroy()


def test_migration_defaults_old_parts_to_active_without_losing_costs(shop):
    build, _db = shop
    with database.open_connection() as connection:
        for name in ("status", "status_changed_at", "status_changed_by", "status_reason"):
            connection.execute(f"ALTER TABLE part_builds DROP COLUMN {name}")
    restored = PartBuildStore.load(build.entity_id)
    assert restored.status == "Active"
    assert restored.operation_lines == build.operation_lines
    assert restored.expense_lines == build.expense_lines
    with database.open_connection() as connection:
        assert connection.execute(
            "SELECT version FROM schema_migrations WHERE module='part_builder'",
        ).fetchone()[0] == 10


def test_retire_reactivate_rejects_stale_save_and_round_trip(shop):
    build, _db = shop
    PartBuildStore.set_status(build.entity_id, "Obsolete", "Superseded by revision B")
    retired = PartBuildStore.load(build.entity_id)
    assert retired.is_obsolete and retired.status_changed_at and retired.status_changed_by
    assert PartBuild.from_dict(retired.to_dict()) == retired
    assert PartBuildStore.list_summaries(include_obsolete=False) == []
    assert PartBuildStore.find_id(build.customer, build.part_number, build.revision) == build.entity_id
    build.description = "Saved from an older open window"
    with pytest.raises(ValueError, match="changed after you opened it"):
        PartBuildStore.save(build)
    build = PartBuildStore.load(build.entity_id)
    build.description = "Saved after reloading the retired part"
    PartBuildStore.save(build)
    assert build.is_obsolete
    assert PartBuildStore.load(build.entity_id).status_reason == "Superseded by revision B"
    PartBuildStore.set_status(build.entity_id, "Active", "Approved again")
    restored = PartBuildStore.load(build.entity_id)
    assert not restored.is_obsolete and restored.status_reason == "Approved again"
    assert len(PartBuildStore.list_summaries(include_obsolete=False)) == 1
    assert restored.operation_lines == retired.operation_lines
    with pytest.raises(ValueError):
        PartBuildStore.set_status(build.entity_id, "Deleted")


def test_status_change_rejects_a_stale_editor(shop):
    build, _db = shop
    first_editor = PartBuildStore.load(build.entity_id)
    stale_editor = PartBuildStore.load(build.entity_id)
    PartBuildStore.set_status(
        build.entity_id,
        "Obsolete",
        "Replaced",
        expected_version=first_editor.loaded_version,
    )

    with pytest.raises(ValueError, match="changed after you opened it"):
        PartBuildStore.set_status(
            build.entity_id,
            "Active",
            expected_version=stale_editor.loaded_version,
        )

    assert PartBuildStore.load(build.entity_id).status == "Obsolete"


def test_assembly_new_work_checks_retired_components(screen, monkeypatch):
    frame, _errors, _infos = screen
    component = frame.part_build
    step = OperationLine(op_type="Sub Component")
    assembly = PartBuild(part_number="UNIT-100", operation_lines=[step], expense_lines=[
        ExpenseLine(name="Component", linked_operation_id=step.entity_id,
                    component_build_id=component.entity_id),
    ])
    PartBuildStore.save(assembly)
    PartBuildStore.set_status(component.entity_id, "Obsolete", "New revision available")
    prompts = []
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: prompts.append(a) or False)
    assert not lifecycle.confirm_part_use(frame, assembly)
    assert "P-10 Rev A" in prompts[0][1]
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: True)
    assert lifecycle.confirm_part_use(frame, assembly)
    assert PartBuildStore.load(component.entity_id).is_obsolete


def test_deletion_backs_up_json_and_database_cascades_children_and_keeps_files(shop, tmp_path):
    build, db = shop
    root = document_store.setup_document_root(tmp_path / "Documents")
    folder = ensure_part_build_folder(root, build)
    pdf = folder / "DRAWINGS" / "drawing.pdf"
    pdf.write_bytes(b"%PDF test")
    assert lifecycle.references(build.entity_id) == []
    snapshot = lifecycle.delete_unused(build.entity_id)
    assert PartBuildStore.load(build.entity_id) is None
    assert get_record_folder(PART_BUILD, build.entity_id) is None
    assert pdf.read_bytes() == b"%PDF test"
    with database.open_connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM part_build_steps").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM part_build_expenses").fetchone()[0] == 0
    with sqlite3.connect(snapshot / db.name) as connection:
        assert connection.execute("SELECT id FROM part_builds").fetchone()[0] == build.entity_id
    export = json.loads((snapshot / "part_builder.json").read_text(encoding="utf-8"))
    assert export["tables"]["part_builds"][0]["status"] == "Active"


def test_failed_snapshot_prevents_deletion(shop, monkeypatch):
    build, _db = shop

    def fail():
        raise database.DatabaseError("Backup disk unavailable")

    monkeypatch.setattr(lifecycle, "create_recovery_snapshot", fail)
    with pytest.raises(database.DatabaseError, match="Backup disk"):
        lifecycle.delete_unused(build.entity_id)
    assert PartBuildStore.load(build.entity_id)


def test_unused_part_without_created_folder_can_be_deleted_with_document_root_configured(shop, tmp_path):
    build, _db = shop
    document_store.setup_document_root(tmp_path / "Documents")
    assert lifecycle.document_folder(build) is None
    assert not lifecycle.references(build.entity_id)
    lifecycle.delete_unused(build.entity_id)
    assert PartBuildStore.load(build.entity_id) is None


def test_unused_mistake_without_customer_has_no_managed_folder_and_can_be_deleted(shop, tmp_path):
    document_store.setup_document_root(tmp_path / "Documents")
    build = PartBuild(part_number="MISTAKE")
    PartBuildStore.save(build)
    assert not lifecycle.references(build.entity_id)
    lifecycle.delete_unused(build.entity_id)
    assert PartBuildStore.load(build.entity_id) is None


@pytest.mark.parametrize("kind", [
    "quote", "frozen-quote-line", "po", "job", "invoice", "material-plan", "crystal-ball",
])
def test_deletion_refuses_references_by_uuid_or_part_identity(shop, kind):
    from crystal_ball.persistence import CrystalBallStore
    from invoicing.invoice_model import Invoice
    from invoicing.persistence import InvoiceStore
    from job_traveler.traveler_factory import build_job_and_traveler
    from job_traveler.persistence import save_job_and_traveler
    from material_planner.model import MaterialPlan, PlanLine
    from material_planner.persistence import MaterialPlanStore
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder
    from quote_builder.persistence import QuoteStore
    from quote_builder.quote_model import Quote, QuoteLineItem

    build, _db = shop
    if kind == "quote":
        QuoteStore.save(Quote(quote_number="Q-1", part_build_id=build.entity_id, part_number="RENAMED"))
    elif kind == "frozen-quote-line":
        QuoteStore.save(Quote(customer=build.customer, quote_number="Q-2", line_items=[
            QuoteLineItem(part_number=build.part_number, revision=build.revision),
        ]))
    elif kind == "po":
        po = PurchaseOrder(customer=build.customer, po_number="PO-1")
        po.add_line_item(build.part_number, build.revision, 1, "2026-11-01")
        PurchaseOrderStore.save(po)
    elif kind == "job":
        job, traveler = build_job_and_traveler(build, 1, "2026-11-01", build.customer, "PO-1")
        save_job_and_traveler(job, traveler)
    elif kind == "invoice":
        invoice = Invoice(invoice_number="INV-1", customer=build.customer)
        invoice.add_line_item("", build.part_number, build.revision, 1, 10)
        InvoiceStore.save(invoice)
    elif kind == "material-plan":
        MaterialPlanStore.save(MaterialPlan(name="Plan 1", lines=[PlanLine(part_build_id=build.entity_id)]))
    else:
        CrystalBallStore.set_stock(build.customer, build.part_number, build.revision, 4)
    used = lifecycle.references(build.entity_id)
    assert used
    with pytest.raises(ValueError, match="cannot be deleted"):
        lifecycle.delete_unused(build.entity_id)
    assert PartBuildStore.load(build.entity_id)


def test_inspection_workbooks_and_offline_folders_prevent_deletion(shop, tmp_path):
    build, _db = shop
    root = document_store.setup_document_root(tmp_path / "Documents")
    folder = ensure_part_build_folder(root, build)
    workbook = folder / "INSPECTION PLAN" / "inspection_plan_A.xlsx"
    workbook.write_bytes(b"saved inspection history")
    assert "workbook" in lifecycle.references(build.entity_id)[0]
    with pytest.raises(ValueError, match="cannot be deleted"):
        lifecycle.delete_unused(build.entity_id)
    folder.rename(folder.with_name("Moved revision"))
    with pytest.raises(document_store.DocumentStoreError, match="unavailable"):
        lifecycle.delete_unused(build.entity_id)


def test_reference_created_after_preflight_is_rechecked(shop):
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder

    build, _db = shop
    assert not lifecycle.references(build.entity_id)
    po = PurchaseOrder(customer=build.customer, po_number="PO-LATE")
    po.add_line_item("RENAMED", "Z", 1, "2026-11-01", part_build_id=build.entity_id)
    PurchaseOrderStore.save(po)
    with pytest.raises(ValueError, match="cannot be deleted"):
        lifecycle.delete_unused(build.entity_id)


def test_gui_retirement_banner_reactivation_and_unsaved_guard(screen, monkeypatch):
    frame, errors, infos = screen
    monkeypatch.setattr("part_builder.gui.simpledialog.askstring", lambda *a, **k: "Superseded")
    frame._change_status()
    assert frame.part_build.is_obsolete
    assert "OBSOLETE" in frame.lifecycle_label.cget("text")
    assert frame.lifecycle_button.cget("text") == "Reactivate..."
    frame.description_var.set("Unsaved edit")
    frame._change_status()
    assert infos and frame.part_build.is_obsolete
    frame._save_part_build()
    frame._change_status()
    assert not frame.part_build.is_obsolete and not errors


def test_gui_delete_requires_typed_confirmation_and_referenced_part_offers_retirement(screen, monkeypatch):
    from quote_builder.persistence import QuoteStore
    from quote_builder.quote_model import Quote

    frame, errors, _infos = screen
    entity_id = frame.current_build_id
    monkeypatch.setattr("part_builder.gui.simpledialog.askstring", lambda *a, **k: "cancel")
    frame._delete_part_build()
    assert PartBuildStore.load(entity_id)
    QuoteStore.save(Quote(quote_number="Q-1", part_build_id=entity_id))
    frame._delete_part_build()
    assert PartBuildStore.load(entity_id).is_obsolete
    assert not errors


def test_gui_delete_success_clears_editor(screen, monkeypatch):
    frame, errors, infos = screen
    entity_id = frame.current_build_id
    monkeypatch.setattr("part_builder.gui.simpledialog.askstring", lambda *a, **k: "DELETE")
    frame._delete_part_build()
    assert not PartBuildStore.load(entity_id)
    assert frame.current_build_id is None and not frame.part_number_var.get()
    assert infos and not errors


def test_lifecycle_actions_remain_visible_on_narrow_windows(screen):
    frame, _errors, _infos = screen
    frame.master.geometry("1000x800")
    frame.master.deiconify()
    frame.pack(fill=tk.BOTH, expand=True)
    frame.master.update()
    for button in (frame.lifecycle_button,):
        assert button.winfo_ismapped()
        assert button.winfo_rootx() >= frame.winfo_rootx()
        assert button.winfo_rootx() + button.winfo_width() <= frame.winfo_rootx() + frame.winfo_width()
    assert frame.lifecycle_button.grid_info()["row"] == 1
    assert frame.lifecycle_button.grid_info()["column"] == 3


def test_part_builder_screen_cleanup_and_menu_actions(screen, monkeypatch):
    from part_builder.app import add_menu

    frame, _errors, _infos = screen
    calls = []
    monkeypatch.setattr(frame, "_delete_part_build", lambda: calls.append("delete"))
    menu_bar = tk.Menu(frame.master)
    add_menu(menu_bar, frame, frame)
    menu = menu_bar.nametowidget(menu_bar.entrycget(0, "menu"))
    labels = [
        menu.entrycget(i, "label") for i in range(menu.index("end") + 1)
        if menu.type(i) != "separator"
    ]
    assert labels == [
        "Manage Operation Rates...", "Show obsolete in part search", "Delete Part Build...",
    ]
    menu.invoke("Show obsolete in part search")
    assert frame.show_obsolete_var.get()
    menu.invoke("Show obsolete in part search")
    assert not frame.show_obsolete_var.get()
    menu.invoke("Delete Part Build...")
    assert calls == ["delete"]
    frame.current_build_id = None
    frame.tk.call(menu.cget("postcommand"))
    assert menu.entrycget("Delete Part Build...", "state") == "disabled"

    def descendants(widget):
        for child in widget.winfo_children():
            yield child
            yield from descendants(child)

    widgets = list(descendants(frame))
    buttons = {widget.cget("text"): widget for widget in widgets if widget.winfo_class() == "TButton"}
    assert "Delete..." not in buttons and "Manage Operation Rates..." not in buttons
    churn = buttons["Tooling Churn..."]
    assert churn.master.master.cget("text") == "Additional Expenses"
    assert any(
        widget.winfo_class() == "TLabel" and widget.cget("text") == "Manufacturing\nDrawings"
        for widget in widgets
    )


def test_deletion_offers_to_show_retained_document_folder(screen, tmp_path, monkeypatch):
    frame, errors, _infos = screen
    root = document_store.setup_document_root(tmp_path / "Documents")
    folder = ensure_part_build_folder(root, frame.part_build)
    shown = []
    monkeypatch.setattr("part_builder.gui.simpledialog.askstring", lambda *a, **k: "DELETE")
    monkeypatch.setattr("part_builder.gui.show_in_file_manager", shown.append)
    frame._delete_part_build()
    assert shown == [folder]
    assert folder.is_dir() and not errors


def test_part_picker_defaults_active_and_can_reveal_obsolete(screen, monkeypatch):
    from part_builder.gui import _PartBuildPicker

    frame, _errors, _infos = screen
    entity_id = frame.current_build_id
    PartBuildStore.set_status(entity_id, "Obsolete")
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
    picker = _PartBuildPicker(frame)
    assert not picker.tree.get_children()
    picker.show_all.set(True)
    check = next(child for child in picker.listing.master.winfo_children()
                 if child.winfo_class() == "TCheckbutton")
    check.invoke()
    assert not picker.tree.get_children()
    check.invoke()
    assert picker.tree.get_children() == (entity_id,)
    assert picker.tree.set(entity_id, "status") == "Obsolete"
    picker._dialog.destroy()


@pytest.mark.parametrize("module,cls", [
    ("quote_builder.gui", "QuoteBuilderFrame"),
    ("po_builder.gui", "POBuilderFrame"),
])
def test_new_work_search_hides_retired_part_and_selection_requires_warning(screen, monkeypatch, module, cls):
    from importlib import import_module

    frame, errors, _infos = screen
    build = frame.part_build
    target = getattr(import_module(module), cls)(frame.master)
    PartBuildStore.set_status(build.entity_id, "Obsolete", "Replaced")
    target.part_search.suggestions.search.reset()  # suggestions re-read when the field is focused
    assert not target.part_search.suggestions.search(build.part_number)
    prompts = []

    def decline(*args, **kwargs):
        prompts.append(args)
        return False

    monkeypatch.setattr(messagebox, "askyesno", decline)
    assert target._stage_part_build_id(build.entity_id) is False
    assert prompts and prompts[0][0] == "Obsolete Part"
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: True)
    assert target._stage_part_build_id(build.entity_id)
    assert PartBuildStore.load(build.entity_id).is_obsolete
    PartBuildStore.set_status(build.entity_id, "Active")
    target.part_search.suggestions.search.reset()
    assert target.part_search.suggestions.search(build.part_number)
    assert not errors


@pytest.mark.parametrize("module,cls", [
    ("quote_builder.gui", "QuoteBuilderFrame"),
    ("po_builder.gui", "POBuilderFrame"),
])
def test_retired_after_staging_cannot_create_new_work_without_approval(screen, monkeypatch, module, cls):
    from importlib import import_module

    frame, errors, _infos = screen
    build = frame.part_build
    target = getattr(import_module(module), cls)(frame.master)
    assert target._stage_part_build_id(build.entity_id)
    PartBuildStore.set_status(build.entity_id, "Obsolete")
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: False)
    if module.startswith("quote"):
        target.line_item_quantity_var.set("4")
        target._add_line_item()
        assert not target.quote.line_items
    else:
        target.line_quantity_var.set("4")
        target.line_due_date_var.set("2026-11-01")
        target._add_to_po()
        assert not target.purchase_order.line_items
    assert not errors


def test_existing_po_history_saves_but_save_as_requires_obsolete_approval(screen, monkeypatch):
    from po_builder.gui import POBuilderFrame
    from po_builder.persistence import PurchaseOrderStore
    from po_builder.po_model import PurchaseOrder

    frame, errors, _infos = screen
    build = frame.part_build
    po = PurchaseOrder(po_number="PO-1", customer=build.customer)
    po.add_line_item(build.part_number, build.revision, 4, "2026-11-01", part_build_id=build.entity_id)
    PurchaseOrderStore.save(po)
    target = POBuilderFrame(frame.master)
    assert target._load_po(po.entity_id)
    PartBuildStore.set_status(build.entity_id, "Obsolete")
    prompts = []
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: prompts.append(a) or False)
    target._write_to(as_new=False)
    assert not prompts
    target._write_to(as_new=True)
    assert prompts and prompts[-1][0] == "Obsolete Part"
    assert len(PurchaseOrderStore.list_summaries()) == 1
    assert not errors


def test_inspection_part_choice_warns_and_can_cancel(screen, monkeypatch):
    from types import SimpleNamespace
    from part_builder import gui

    frame, errors, _infos = screen
    entity_id = frame.current_build_id
    PartBuildStore.set_status(entity_id, "Obsolete")
    monkeypatch.setattr(gui, "_PartBuildPicker", lambda *a, **k: SimpleNamespace(result=entity_id))
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: False)
    assert gui.choose_part_build(frame) is None
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: True)
    assert gui.choose_part_build(frame) == entity_id
    assert not errors


def test_lifecycle_is_preserved_in_recovery_exports_and_drafts(screen, tmp_path):
    from master_front_end.recovery import restore_database_from_exports

    frame, errors, _infos = screen
    entity_id = frame.current_build_id
    PartBuildStore.set_status(entity_id, "Obsolete", "Retired")
    frame._load_part_build(entity_id)
    draft = frame.session_draft()
    frame.session_restore(draft)
    assert frame.part_build.is_obsolete and "OBSOLETE" in frame.lifecycle_label.cget("text")
    snapshot = database.create_recovery_snapshot()
    restored_db = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    with database.open_connection(restored_db) as connection:
        row = connection.execute("SELECT status,status_reason FROM part_builds WHERE id=?", (entity_id,)).fetchone()
        assert tuple(row) == ("Obsolete", "Retired")
    assert not errors
