import tkinter as tk
import threading
from types import SimpleNamespace
from tkinter import ttk

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from inspection_front_end.app import build_content
from inspection_front_end.gui import plan_setup
from inspection_front_end.gui.job_info import JobInfoFrame
from inspection_front_end.gui.plan_setup import PlanSetupFrame
from inspection_front_end.modules.excel_storage import (
    Characteristic, InspectionPlan, create_plan_workbook, load_plan_workbook, load_workbook_data,
)
from part_builder import gui as part_gui
from part_builder.folders import ensure_part_build_folder
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database
from qms_common import record_picker
from qms_common.document_store import DocumentStoreError, setup_document_root


@pytest.fixture
def editor(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setenv("OPEN_ERP_DISABLE_DRAG_AND_DROP", "1")
    path = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    document_root = setup_document_root(tmp_path / "ERP", database_path=path)
    CustomerStore.save(Customer(name="Acme", customer_code="ACM"))
    build = PartBuild(customer="Acme", part_number="PART-1", revision="A", description="Selected part")
    PartBuildStore.save(build)
    folder = ensure_part_build_folder(document_root, build)
    window = tk.Tk()
    window.withdraw()
    notebook = build_content(window)
    frames = [notebook.nametowidget(tab) for tab in notebook.tabs()]
    plan = next(frame for frame in frames if isinstance(frame, PlanSetupFrame))
    job = next(frame for frame in frames if isinstance(frame, JobInfoFrame))
    info, errors, warnings = [], [], []
    monkeypatch.setattr(plan_setup, "choose_part_build", lambda parent, **_kwargs: build.entity_id)
    monkeypatch.setattr(plan_setup.messagebox, "showinfo", lambda *args, **kwargs: info.append(args))
    monkeypatch.setattr(plan_setup.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    monkeypatch.setattr(plan_setup.messagebox, "showwarning", lambda *args, **kwargs: warnings.append(args))
    monkeypatch.setattr(plan_setup.messagebox, "askyesno", lambda *args, **kwargs: True)
    result = SimpleNamespace(
        plan=plan, job=job, folder=folder, build=build, window=window,
        info=info, errors=errors, warnings=warnings,
    )
    yield result
    window.destroy()


def widgets(parent):
    for child in parent.winfo_children():
        yield child
        yield from widgets(child)


def test_picker_uses_same_search_sort_and_saved_identity(editor, monkeypatch):
    def choose(dialog, parent):
        assert dialog.title() == "Select Part"
        tree = next(widget for widget in widgets(dialog) if isinstance(widget, ttk.Treeview))
        assert tree.item(editor.build.entity_id, "values")[:3] == ("Acme", "PART-1", "A")
        tree.selection_set(editor.build.entity_id)
        dialog.after_idle(lambda: next(
            widget for widget in widgets(dialog)
            if isinstance(widget, ttk.Button) and widget.cget("text") == "Select"
        ).invoke())

    monkeypatch.setattr(record_picker, "center_window", choose)
    assert part_gui.choose_part_build(editor.plan) == editor.build.entity_id


@pytest.mark.parametrize("legacy", [False, True])
def test_select_loads_saved_plan_characteristics_pdf_and_preserves_path(editor, legacy):
    directory = editor.folder / "INSPECTION PLAN" if legacy else editor.folder
    directory.mkdir(exist_ok=True)
    pdf = editor.folder / "PART-1 REV A BALLOONED.pdf"
    pdf.write_bytes(b"drawing")
    path = directory / "inspection_plan_A.xlsx"
    create_plan_workbook(path, InspectionPlan(
        customer="Acme", part_number="PART-1", revision="A", inspection_pdf=str(pdf),
        characteristics=[Characteristic(1, description="Diameter", nominal=2, pdf_page=1, pdf_x=0.2)],
    ))
    before = path.read_bytes()
    editor.job.po_number_var.set("OLD-PO")
    editor.plan.pending_dimensions = [{"old": "scan"}]
    editor.plan.select_part()
    assert editor.plan.current_plan_file == str(path)
    assert editor.plan.current_folder == str(directory)
    assert editor.plan.pdf_source_path == pdf
    assert editor.plan.get_current_plan().characteristics[0].description == "Diameter"
    assert editor.plan.get_current_plan().characteristics[0].pdf_x == 0.2
    assert editor.plan.pending_dimensions == []
    assert editor.job.po_number_var.get() == ""
    assert not editor.plan.has_unsaved_changes()
    assert path.read_bytes() == before
    assert not editor.errors


def test_new_plan_prefills_details_offers_copy_and_can_save_without_folder_browse(editor):
    drawing = editor.folder / "DRAWINGS" / "customer.pdf"
    drawing.write_bytes(b"clean drawing")
    next(widget for widget in widgets(editor.plan)
         if isinstance(widget, ttk.Button) and widget.cget("text") == "Select Part...").invoke()
    assert editor.plan.part_number_var.get() == "PART-1"
    assert editor.plan.revision_var.get() == "A"
    assert editor.plan.customer_var.get() == "Acme"
    assert editor.plan.pdf_source_path == editor.folder / "PART-1 REV A BALLOONED.pdf"
    assert editor.plan.pdf_source_path.read_bytes() == drawing.read_bytes() == b"clean drawing"
    assert editor.plan.has_unsaved_changes()
    path = editor.folder / "inspection_plan_A.xlsx"
    assert not path.exists()
    editor.plan.save_plan()
    assert not editor.errors
    saved = load_plan_workbook(path)
    assert (saved.part_number, saved.revision, saved.customer) == ("PART-1", "A", "Acme")
    assert saved.inspection_pdf == str(editor.plan.pdf_source_path)
    assert not editor.plan.has_unsaved_changes()


def test_select_without_drawing_keeps_manual_attachment_available(editor):
    editor.plan.select_part()
    assert editor.plan.pdf_var.get() == ""
    assert editor.plan.current_folder == str(editor.folder)
    assert editor.plan.has_unsaved_changes()
    assert "No PDF drawing" in editor.info[-1][1]
    assert not editor.errors


def test_declining_drawing_keeps_prefilled_plan_and_clean_pdf(editor, monkeypatch):
    drawing = editor.folder / "DRAWINGS" / "drawing.pdf"
    drawing.write_bytes(b"clean")
    monkeypatch.setattr(plan_setup.messagebox, "askyesno", lambda *args, **kwargs: False)
    editor.plan.select_part()
    assert editor.plan.part_number_var.get() == "PART-1"
    assert editor.plan.pdf_var.get() == ""
    assert drawing.read_bytes() == b"clean"
    assert not list(editor.folder.glob("*BALLOONED.pdf"))


def test_multiple_drawings_let_user_choose(editor, monkeypatch):
    for name in ("first.pdf", "second.pdf"):
        (editor.folder / "DRAWINGS" / name).write_bytes(name.encode())
    chosen = editor.folder / "DRAWINGS" / "second.pdf"
    monkeypatch.setattr(plan_setup.filedialog, "askopenfilename", lambda **kwargs: str(chosen))
    editor.plan.select_part()
    assert editor.plan.pdf_source_path.read_bytes() == b"second.pdf"


def test_cancelling_part_picker_or_plan_change_preserves_plan_and_job(editor, monkeypatch):
    editor.plan.part_number_var.set("CURRENT")
    editor.job.po_number_var.set("CURRENT-PO")
    snapshot = editor.plan._session_snapshot()
    monkeypatch.setattr(plan_setup, "choose_part_build", lambda parent, **_kwargs: None)
    editor.plan.select_part()
    assert editor.plan._session_snapshot() == snapshot
    monkeypatch.setattr(plan_setup, "choose_part_build", lambda parent, **_kwargs: editor.build.entity_id)
    monkeypatch.setattr(plan_setup.messagebox, "askyesno", lambda *args, **kwargs: False)
    editor.plan.select_part()
    assert editor.plan._session_snapshot() == snapshot
    assert editor.job.po_number_var.get() == "CURRENT-PO"


@pytest.mark.parametrize("problem", ["deleted", "root", "corrupt", "mismatch"])
def test_errors_preserve_existing_plan_and_job(editor, monkeypatch, problem):
    editor.plan.part_number_var.set("CURRENT")
    editor.job.po_number_var.set("CURRENT-PO")
    snapshot = editor.plan._session_snapshot()
    if problem == "deleted":
        monkeypatch.setattr(PartBuildStore, "load", lambda _: None)
    elif problem == "root":
        def unavailable():
            raise DocumentStoreError("Document root unavailable")
        monkeypatch.setattr(plan_setup, "current_document_root", unavailable)
    elif problem == "corrupt":
        (editor.folder / "inspection_plan_A.xlsx").write_bytes(b"invalid workbook")
    else:
        create_plan_workbook(editor.folder / "inspection_plan_A.xlsx", InspectionPlan(
            customer="Another", part_number="OTHER", revision="B",
        ))
    editor.plan.select_part()
    assert editor.errors
    assert editor.plan._session_snapshot() == snapshot
    assert editor.job.po_number_var.get() == "CURRENT-PO"


def test_flat_plan_wins_over_legacy_and_missing_pdf_warns(editor):
    for directory, description in ((editor.folder, "FLAT"), (editor.folder / "INSPECTION PLAN", "OLD")):
        directory.mkdir(exist_ok=True)
        create_plan_workbook(directory / "inspection_plan_A.xlsx", InspectionPlan(
            customer="Acme", part_number="PART-1", revision="A",
            inspection_pdf=str(editor.folder / "missing.pdf"),
            characteristics=[Characteristic(1, description=description)],
        ))
    editor.plan.select_part()
    assert editor.plan.get_current_plan().characteristics[0].description == "FLAT"
    assert "missing.pdf" in editor.warnings[0][1]
    assert not editor.errors


def test_selected_new_plan_survives_session_draft(editor):
    editor.plan.select_part()
    draft = editor.plan.session_draft()
    restored = PlanSetupFrame(editor.window)
    restored.session_restore(draft)
    assert restored.part_number_var.get() == "PART-1"
    assert restored.current_folder == str(editor.folder)
    assert restored.has_unsaved_changes()
    restored.destroy()


def make_order(customer="Acme", part="PART-1", revision="A", number="PO-1", quantity=10):
    order = PurchaseOrder(customer=customer, po_number=number, date_received="2026-10-08")
    order.add_line_item(part, revision, quantity, "2026-11-01")
    PurchaseOrderStore.save(order)
    return order


def scanned_traveler(editor, quantity=8):
    from job_traveler import po_review
    from job_traveler.scanning import scan_payload

    po = PurchaseOrder(customer="Acme", po_number="78051")
    po.add_line_item("PART-1", "A", quantity, "2026-11-01", editor.build.entity_id)
    PurchaseOrderStore.save(po)
    _job, traveler = po_review.save_reviewed(
        po.entity_id, po.line_items[0].entity_id,
        reviewed_version=po_review.source_version(po.entity_id, po.line_items[0].entity_id),
    )
    editor.job.traveler_scan_var.set(scan_payload(traveler.entity_id))
    return po, traveler


def test_po_picker_opens_existing_inspection_for_closed_line(editor, monkeypatch):
    from inspection_front_end.traveler_jobs import sync_traveler_inspection
    from job_traveler import po_review

    create_plan_workbook(editor.folder / "inspection_plan_A.xlsx", InspectionPlan(
        customer="Acme", part_number="PART-1", revision="A",
        characteristics=[Characteristic(1, description="Diameter", nominal=2)],
    ))
    po, traveler = scanned_traveler(editor)
    job, _ = po_review.require_current(traveler.entity_id)
    inspection_path, _ = sync_traveler_inspection(job, traveler)
    PurchaseOrderStore.set_line_closed(po.line_items[0].entity_id, True)
    open_order = make_order(number="OPEN")

    def pick(dialog, parent):
        assert dialog.title() == "Choose PO / Inspection"
        tree = next(widget for widget in widgets(dialog) if isinstance(widget, ttk.Treeview))
        hide = next(widget for widget in widgets(dialog)
                    if isinstance(widget, ttk.Checkbutton) and widget.cget("text") == "Hide closed lines")
        assert "selected" in hide.state()
        assert not tree.exists(po.line_items[0].entity_id)
        assert tree.exists(open_order.line_items[0].entity_id)
        hide.invoke()
        assert tree.exists(po.line_items[0].entity_id)
        values = tree.item(po.line_items[0].entity_id, "values")
        assert values[0] == po.display_number and values[-1] == "Closed"
        hide.invoke()
        assert not tree.exists(po.line_items[0].entity_id)
        assert tree.exists(open_order.line_items[0].entity_id)
        hide.invoke()
        assert tree.exists(po.line_items[0].entity_id)
        tree.selection_set(po.line_items[0].entity_id)
        dialog.after_idle(lambda: next(
            widget for widget in widgets(dialog)
            if isinstance(widget, ttk.Button) and widget.cget("text") == "Open / Prepare"
        ).invoke())

    monkeypatch.setattr(record_picker, "center_window", pick)
    editor.job.choose_po_inspection()
    assert not editor.errors
    assert editor.job.current_job_path == inspection_path
    assert editor.job.po_number_var.get() == po.display_number
    assert editor.job.quantity_var.get() == "8"
    assert editor.plan.part_number_var.get() == "PART-1"
    assert editor.plan.get_current_plan().characteristics[0].description == "Diameter"


def test_po_picker_prepares_job_without_existing_inspection(editor, monkeypatch):
    from inspection_front_end.gui import job_info

    po, _traveler = scanned_traveler(editor)
    monkeypatch.setattr(
        job_info, "RecordPicker",
        lambda parent, title, records, columns, **kwargs: SimpleNamespace(result=po.line_items[0].entity_id),
    )
    editor.job.choose_po_inspection()
    assert not editor.errors
    assert editor.job.current_job_path is None
    assert editor.job.po_number_var.get() == po.display_number
    assert editor.job.quantity_var.get() == "8"
    assert editor.plan.part_number_var.get() == "PART-1"
    assert editor.job._selected_po_line == (po.entity_id, po.line_items[0].entity_id)


def test_po_picker_refuses_to_create_inspection_for_closed_line(editor, monkeypatch):
    from inspection_front_end.gui import job_info

    po, _traveler = scanned_traveler(editor)
    PurchaseOrderStore.set_line_closed(po.line_items[0].entity_id, True)
    monkeypatch.setattr(
        job_info, "RecordPicker",
        lambda parent, title, records, columns, **kwargs: SimpleNamespace(result=po.line_items[0].entity_id),
    )
    editor.job.choose_po_inspection()
    assert editor.errors and "closed PO line" in editor.errors[-1][1]
    assert editor.job.current_job_path is None


def test_po_picker_preserves_current_work_when_change_is_cancelled(editor, monkeypatch):
    from inspection_front_end.gui import job_info
    from inspection_front_end.traveler_jobs import sync_traveler_inspection
    from job_traveler import po_review

    create_plan_workbook(editor.folder / "inspection_plan_A.xlsx", InspectionPlan(
        customer="Acme", part_number="PART-1", revision="A",
        characteristics=[Characteristic(1, description="Diameter", nominal=2)],
    ))
    po, traveler = scanned_traveler(editor)
    job, _ = po_review.require_current(traveler.entity_id)
    path, _ = sync_traveler_inspection(job, traveler)
    editor.job.po_number_var.set("unsaved")
    monkeypatch.setattr(job_info, "RecordPicker", lambda *args, **kwargs: SimpleNamespace(
        result=po.line_items[0].entity_id,
    ))
    monkeypatch.setattr(job_info.messagebox, "askyesno", lambda *args, **kwargs: False)
    editor.job.choose_po_inspection()
    assert editor.job.po_number_var.get() == "unsaved"
    assert editor.job.current_job_path is None and path.is_file()


def test_po_picker_loading_is_responsive_and_can_be_cancelled(editor, monkeypatch):
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    picker_opened = []

    def slow_load(_path):
        started.set()
        try:
            assert release.wait(5)
            return []
        finally:
            finished.set()

    from inspection_front_end.gui import job_info
    monkeypatch.setattr(PurchaseOrderStore, "list_line_summaries", slow_load)
    monkeypatch.setattr(job_info, "RecordPicker", lambda *args, **kwargs: picker_opened.append(True))

    def cancel():
        assert started.is_set()
        dialog = next(w for w in widgets(editor.window)
                      if isinstance(w, tk.Toplevel) and w.title() == "Choose PO / Inspection")
        next(w for w in widgets(dialog) if isinstance(w, ttk.Button) and w.cget("text") == "Cancel").invoke()

    editor.window.after(100, cancel)
    try:
        editor.job.choose_po_inspection()
        assert not finished.is_set()
        assert not picker_opened and not editor.errors
    finally:
        release.set()
        assert finished.wait(5)
    editor.window.update()


def test_po_picker_loading_reports_worker_errors(editor, monkeypatch):
    def fail(_path):
        raise database.DatabaseError("database unavailable")

    monkeypatch.setattr(PurchaseOrderStore, "list_line_summaries", fail)
    editor.job.choose_po_inspection()
    assert editor.errors and "database unavailable" in editor.errors[-1][1]


def test_po_picker_rejects_database_change_during_load(editor, monkeypatch, tmp_path):
    started = threading.Event()
    release = threading.Event()
    other = database.create_database_file(tmp_path / "other.sqlite3")

    def slow_load(_path):
        started.set()
        assert release.wait(5)
        return []

    monkeypatch.setattr(PurchaseOrderStore, "list_line_summaries", slow_load)

    def switch_database():
        assert started.is_set()
        monkeypatch.setattr(database, "_database_path", other)
        release.set()

    editor.window.after(100, switch_database)
    editor.job.choose_po_inspection()
    assert editor.errors and "database changed" in editor.errors[-1][1]


def test_po_picker_rejects_database_change_after_loading(editor, monkeypatch, tmp_path):
    from inspection_front_end.gui import job_info

    po = make_order()
    other = database.create_database_file(tmp_path / "other.sqlite3")

    def switch_database(*args, **kwargs):
        monkeypatch.setattr(database, "_database_path", other)
        return SimpleNamespace(result=po.line_items[0].entity_id)

    monkeypatch.setattr(job_info, "RecordPicker", switch_database)
    editor.job.choose_po_inspection()
    assert editor.errors and "database changed" in editor.errors[-1][1]


def test_load_job_file_picker_starts_at_document_root(editor, monkeypatch):
    from inspection_front_end.gui import job_info
    from qms_common.document_store import current_document_root

    calls = []
    monkeypatch.setattr(job_info.filedialog, "askopenfilename", lambda **kwargs: calls.append(kwargs) or "")
    assert not editor.job.load_job()
    assert calls[0]["initialdir"] == str(current_document_root())


def test_traveler_scan_loads_exact_line_and_saved_plan_pdf(editor):
    pdf = editor.folder / "ballooned.pdf"
    pdf.write_bytes(b"inspection drawing")
    plan_file = editor.folder / "inspection_plan_A.xlsx"
    create_plan_workbook(plan_file, InspectionPlan(
        customer="Acme", part_number="PART-1", revision="A", inspection_pdf=str(pdf),
        characteristics=[Characteristic(1, description="Diameter", nominal=2)],
    ))
    po, _traveler = scanned_traveler(editor)
    make_order(number="78051", quantity=99)
    before = plan_file.read_bytes()
    assert editor.job.scan_traveler() == "break"
    assert not editor.errors
    assert editor.job.po_number_var.get() == "78051"
    assert editor.job.quantity_var.get() == "8"
    assert editor.job._selected_po_line == (po.entity_id, po.line_items[0].entity_id)
    assert editor.plan.part_number_var.get() == "PART-1"
    assert editor.plan.revision_var.get() == "A"
    assert editor.plan.customer_var.get() == "Acme"
    assert editor.plan.pdf_source_path == pdf
    assert editor.plan.get_current_plan().characteristics[0].description == "Diameter"
    assert editor.job.current_job_path is None and plan_file.read_bytes() == before
    assert not editor.job.traveler_scan_var.get()


def test_component_traveler_scan_creates_inspection_linked_to_component_job(editor, monkeypatch):
    from inspection_front_end.document_folders import inspection_line_id
    from inspection_front_end.gui import job_info
    from job_traveler.persistence import JobStore, JobTravelerStore
    from job_traveler.scanning import scan_payload
    from qms_common.document_store import current_document_root

    monkeypatch.setattr(job_info.messagebox, "showerror", lambda *a, **k: editor.errors.append(a))
    monkeypatch.setattr(job_info.messagebox, "showinfo", lambda *a, **k: editor.info.append(a))
    component = PartBuild(customer="Acme", part_number="COMP-1", revision="B")
    PartBuildStore.save(component)
    component_folder = ensure_part_build_folder(current_document_root(), component)
    create_plan_workbook(component_folder / "inspection_plan_B.xlsx", InspectionPlan(
        customer="Acme", part_number="COMP-1", revision="B",
        characteristics=[Characteristic(1, description="Diameter", nominal=2)],
    ))
    component_step = OperationLine(op_type="Sub Component", description="Install component")
    editor.build.operation_lines.append(component_step)
    editor.build.expense_lines.append(ExpenseLine(
        name="Component", component_build_id=component.entity_id, component_quantity=1,
        linked_operation_id=component_step.entity_id,
    ))
    PartBuildStore.save(editor.build)
    po, root_traveler = scanned_traveler(editor)
    root_job = JobStore.load(root_traveler.job_id)
    component_job = JobStore.children(root_job.entity_id)[0]
    component_traveler = JobTravelerStore.list_for_job(component_job.entity_id)[0]
    editor.job.traveler_scan_var.set(scan_payload(component_traveler.entity_id))

    assert editor.job.scan_traveler() == "break"
    assert editor.job._selected_po_line == (po.entity_id, po.line_items[0].entity_id)
    assert editor.job._component_job_id == component_job.entity_id
    assert editor.job.quantity_var.get() == str(component_job.quantity)
    assert editor.job._validated_po_line_id() == component_job.entity_id
    draft = editor.job.session_draft()
    editor.job._component_job_id = ""
    editor.job.session_restore(draft)
    assert editor.job._component_job_id == component_job.entity_id

    editor.job.create_job()

    assert not editor.errors
    assert editor.job.current_job_path
    assert inspection_line_id(editor.job.current_job_path) == component_job.entity_id


def test_traveler_scan_reuses_attached_drawing_when_no_saved_plan(editor):
    drawing = editor.folder / "DRAWINGS" / "drawing.pdf"
    drawing.write_bytes(b"clean")
    scanned_traveler(editor)
    editor.job.scan_traveler()
    assert editor.job.quantity_var.get() == "8"
    assert editor.plan.pdf_source_path.read_bytes() == b"clean"
    assert drawing.read_bytes() == b"clean" and not editor.errors


def test_ctrl_s_saves_active_plan_and_unfinished_cell_without_creating_hidden_job(editor):
    editor.plan.select_part()
    notebook = editor.plan.master
    notebook.pack(fill="both", expand=True)
    notebook.select(editor.plan)
    editor.window.geometry("1200x800")
    editor.window.deiconify()
    item = editor.plan.tree.insert(
        "", "end", values=(1, 0.75, 0.002, 0.0, "direct", "Bore", "in", "", ""),
    )
    editor.window.update()
    editor.plan.open_cell_editor(item, "description")
    entry = editor.plan._cell_editor[0]
    entry.delete(0, "end")
    entry.insert(0, "Still typing this description")
    entry.focus_force()
    editor.window.update()

    entry.event_generate("<Control-s>")

    assert not editor.errors
    assert editor.plan._cell_editor is None
    saved = load_plan_workbook(editor.plan.current_plan_file)
    assert saved.characteristics[0].description == "Still typing this description"
    assert editor.job.current_job_path is None
    assert not editor.plan.has_unsaved_changes()


def test_one_job_button_creates_incomplete_plan_then_saves_updates(editor):
    from inspection_front_end.modules.excel_storage import Measurement, save_workbook_data

    scanned_traveler(editor)
    editor.job.scan_traveler()
    path = editor.folder / "inspection_plan_A.xlsx"
    assert not path.exists()
    buttons = [widget for widget in widgets(editor.job) if isinstance(widget, ttk.Button)]
    assert [button.cget("text") for button in buttons].count("Create Job") == 1
    assert not any(button.cget("text") == "Save Job" for button in buttons)
    assert not any(
        isinstance(widget, ttk.Button) and widget.cget("text") == "Save As"
        for widget in widgets(editor.plan)
    )
    editor.job.save_job_button.invoke()
    assert not editor.errors
    assert path.is_file()
    assert load_plan_workbook(path).characteristics == []
    job_path = editor.job.current_job_path
    assert job_path.is_file()
    assert editor.job.save_job_button.cget("text") == "Save Job"
    data = load_workbook_data(job_path)
    measurement = Measurement("measurement-1", data.batch.batch_id, "part-1", 1, raw_measurement=2)
    data.measurements.append(measurement)
    save_workbook_data(job_path, data)
    editor.plan.tree.insert("", "end", values=(1, 2, .1, .1, "direct", "Diameter", "mm", "Caliper", ""))
    editor.job.inspector_var.set("Pat")
    editor.job.save_job_button.invoke()
    assert not editor.errors
    assert load_plan_workbook(path).characteristics[0].description == "Diameter"
    updated = load_workbook_data(job_path)
    assert updated.batch.inspector == "Pat"
    assert updated.plan.characteristics[0].description == "Diameter"
    assert updated.measurements == [measurement]
    assert not editor.plan.has_unsaved_changes()
    assert not editor.job.has_unsaved_changes()
    editor.job.clear_job_fields()
    assert editor.job.save_job_button.cget("text") == "Create Job"
    editor.job.po_number_var.set(data.batch.po_number)
    editor.job.quantity_var.set(str(data.batch.expected_quantity))
    assert editor.job.save_job_button.cget("text") == "Save Job"
    editor.job.save_job_button.invoke()
    assert not editor.errors
    assert load_workbook_data(job_path).measurements == [measurement]
    assert editor.job.current_job_path == job_path
    editor.job.clear_job_fields()
    editor.job.load_job(job_path)
    assert editor.job.save_job_button.cget("text") == "Save Job"


def test_plan_save_failure_does_not_create_job_or_report_success(editor, monkeypatch):
    scanned_traveler(editor)
    editor.job.scan_traveler()
    def fail(*args):
        raise OSError("Plan folder is read-only")
    monkeypatch.setattr(plan_setup, "save_plan_workbook", fail)
    editor.info.clear()
    editor.job.save_job_button.invoke()
    assert editor.errors and "read-only" in editor.errors[-1][1]
    assert editor.job.current_job_path is None
    assert not list(editor.folder.glob("* INSPECTION PO *.xlsx"))
    assert not editor.info


def test_save_job_uses_current_plan_edits_not_older_saved_plan(editor):
    editor.plan.select_part()
    editor.plan.save_plan()
    editor.plan.tree.insert("", "end", values=(1, 2, .1, .1, "direct", "New dimension", "mm", "", ""))
    editor.job.po_number_var.set("NEW")
    editor.job.quantity_var.set("2")
    editor.job.save_job_button.invoke()
    assert not editor.errors
    assert load_plan_workbook(editor.plan.current_plan_file).characteristics[0].description == "New dimension"
    assert load_workbook_data(editor.job.current_job_path).plan.characteristics[0].description == "New dimension"


def test_loading_job_switches_plan_save_target_without_touching_previous_plan(editor, tmp_path):
    from inspection_front_end.modules.excel_storage import Batch, InspectionWorkbook, create_workbook

    editor.plan.select_part()
    editor.plan.save_plan()
    previous = editor.folder / "inspection_plan_A.xlsx"
    original = previous.read_bytes()
    other_folder = tmp_path / "other-plan"
    other_folder.mkdir()
    job_path = other_folder / "job.xlsx"
    create_workbook(job_path, InspectionWorkbook(
        plan=InspectionPlan(part_number="OTHER", revision="B", customer="Acme"),
        batch=Batch(batch_id="PO-OTHER", po_number="OTHER", expected_quantity=2),
    ))
    editor.job.load_job(job_path)
    editor.job.save_job_button.invoke()
    assert not editor.errors
    assert load_plan_workbook(other_folder / "inspection_plan_B.xlsx").part_number == "OTHER"
    assert previous.read_bytes() == original


def test_save_plan_without_save_as_uses_managed_folder_and_keeps_metadata(editor):
    editor.plan.part_number_var.set("PART-1")
    editor.plan.revision_var.set("A")
    editor.plan.customer_var.set("Acme")
    path = editor.folder / "inspection_plan_A.xlsx"
    create_plan_workbook(path, InspectionPlan(
        part_number="PART-1", revision="A", customer="Acme",
        plan_created="2026-09-01", plan_notes="Keep these notes",
    ))
    editor.plan.save_plan()
    assert not editor.errors
    assert editor.plan.current_plan_file == str(path)
    saved = load_plan_workbook(path)
    assert saved.plan_created == "2026-09-01" and saved.plan_notes == "Keep these notes"


@pytest.mark.parametrize("replace_report", [False, True])
def test_inspection_report_reuses_job_filename_and_confirms_replacement(editor, monkeypatch, replace_report):
    from inspection_front_end.gui import results
    from inspection_front_end.modules.report_generator import default_report_path
    from qms_common import generated_files

    scanned_traveler(editor)
    editor.job.scan_traveler()
    editor.job.save_job_button.invoke()
    path = editor.job.current_job_path
    workbook = load_workbook_data(path)
    target = default_report_path(path, workbook)
    summary = target.with_name(target.name.replace(" INSPECTION REPORT PO ", " INSPECTION SUMMARY REPORT PO "))
    target.write_bytes(b"previous report")
    assert default_report_path(path, workbook) == target
    workbook.batch.expected_quantity = 4
    assert default_report_path(path, workbook) == target
    other = path.with_name(path.name.replace("PO 78051", "PO 78052"))
    assert default_report_path(other, workbook) != target
    calls, confirmations = [], []
    monkeypatch.setattr(results.messagebox, "askyesno",
                        lambda *a, **k: confirmations.append((a, k)) or replace_report)
    def report(source, destination, **kwargs):
        calls.append((source, destination))
        destination.write_bytes(b"updated report")
        return destination
    monkeypatch.setattr(results, "generate_report", report)
    monkeypatch.setattr(results, "generate_summary_report", report)
    monkeypatch.setattr(generated_files, "downloads_folder", lambda: editor.folder / "test-downloads")
    monkeypatch.setattr(results.messagebox, "showinfo", lambda *a, **k: None)
    editor.job.results_frame.generate_report()
    assert confirmations and confirmations[0][1]["default"] == "no"
    assert calls == ([(path, target), (path, summary)] if replace_report else [])
    assert target.read_bytes() == (b"updated report" if replace_report else b"previous report")
    assert summary.exists() == replace_report
    assert not list(target.parent.glob("* (2).pdf"))


def test_traveler_scanner_enter_and_po_controls_have_no_redundant_dropdown(editor):
    scanned_traveler(editor)
    root = editor.window
    root.geometry("1200x900+0+0")
    notebook = editor.job.master
    notebook.pack(fill="both", expand=True)
    notebook.select(editor.job)
    root.deiconify()
    root.update()
    editor.job.traveler_scan_entry.focus_force()
    root.update()
    editor.job.traveler_scan_entry.event_generate("<Return>")
    root.update()
    assert not editor.errors and editor.job.quantity_var.get() == "8"
    button = next(widget for widget in widgets(editor.job)
                  if isinstance(widget, ttk.Button) and widget.cget("text") == "Choose PO / Inspection...")
    po_frame = button.master
    po_entry = next(child for child in po_frame.winfo_children() if isinstance(child, ttk.Entry)
                    and not isinstance(child, ttk.Combobox))
    assert po_entry.grid_info()["row"] == 0
    assert button.grid_info()["row"] == 0
    assert not any(isinstance(child, ttk.Combobox) for child in po_frame.winfo_children())
    assert editor.job.current_job_path is None


@pytest.mark.parametrize("problem", ["invalid", "missing", "out_of_sync", "closed", "loaded_job"])
def test_rejected_traveler_scan_preserves_current_form(editor, problem):
    from job_traveler.scanning import scan_payload
    from uuid import uuid4

    po, _traveler = scanned_traveler(editor)
    editor.job.po_number_var.set("KEEP")
    editor.plan.part_number_var.set("KEEP-PART")
    if problem == "invalid":
        editor.job.traveler_scan_var.set("78051")
    elif problem == "missing":
        editor.job.traveler_scan_var.set(scan_payload(str(uuid4())))
    elif problem == "out_of_sync":
        po.line_items[0].quantity += 1
        PurchaseOrderStore.save(po)
    elif problem == "closed":
        PurchaseOrderStore.set_line_closed(po.line_items[0].entity_id, True)
    else:
        editor.job.current_job_path = editor.folder / "job.xlsx"
    editor.job.scan_traveler()
    assert editor.errors
    assert editor.job.po_number_var.get() == "KEEP"
    assert editor.plan.part_number_var.get() == "KEEP-PART"


def test_canceling_plan_change_on_scan_keeps_current_form(editor, monkeypatch):
    scanned_traveler(editor)
    editor.job.po_number_var.set("KEEP")
    editor.plan.part_number_var.set("KEEP-PART")
    monkeypatch.setattr(plan_setup.messagebox, "askyesno", lambda *a, **k: False)
    editor.job.scan_traveler()
    assert editor.job.po_number_var.get() == "KEEP"
    assert editor.plan.part_number_var.get() == "KEEP-PART"
    assert not editor.errors


def test_changed_po_during_scan_does_not_apply_stale_quantity(editor, monkeypatch):
    po, _traveler = scanned_traveler(editor)
    select = editor.plan.select_part_build

    def load_and_change(build_id):
        result = select(build_id)
        po.line_items[0].quantity = 50
        PurchaseOrderStore.save(po)
        return result

    monkeypatch.setattr(editor.plan, "select_part_build", load_and_change)
    editor.job.scan_traveler()
    assert editor.errors
    assert not editor.job.po_number_var.get() and not editor.job.quantity_var.get()


def test_po_typeahead_filters_exact_identity_closed_lines_and_blankets(editor):
    editor.plan.select_part()
    matching = make_order()
    make_order(customer="Another")
    make_order(part="OTHER")
    make_order(revision="B")
    closed = make_order(number="CLOSED")
    PurchaseOrderStore.set_line_closed(closed.line_items[0].entity_id, True)
    blanket = PurchaseOrder(customer="Acme", po_number="BLANKET", order_type="Blanket")
    blanket.add_line_item("PART-1", "A", 100, "2027-01-01")
    PurchaseOrderStore.save(blanket)
    records = editor.job._po_line_records()
    assert [row["id"] for row in records] == [matching.line_items[0].entity_id]
    assert "Qty 10" in records[0]["label"]
    assert editor.job.po_number_var.get() == ""
    assert editor.job.quantity_var.get() == ""
    editor.job._select_po_line(matching.entity_id, matching.line_items[0].entity_id)
    assert editor.job.po_number_var.get() == "PO-1"
    assert editor.job.quantity_var.get() == "10"
    editor.job.quantity_var.set("4")
    assert editor.job._selected_po_line == (matching.entity_id, matching.line_items[0].entity_id)
    assert editor.job.po_number_var.get() == "PO-1"
    assert editor.job.has_unsaved_changes()


def test_same_po_number_releases_and_repeated_lines_select_exact_quantity(editor):
    editor.plan.select_part()
    order = make_order(number="SAME", quantity=6)
    order.add_line_item("PART-1", "A", 8, "2026-11-02")
    PurchaseOrderStore.save(order)
    blanket = PurchaseOrder(customer="Acme", po_number="SAME", order_type="Blanket")
    blanket.add_line_item("PART-1", "A", 100, "2027-01-01")
    PurchaseOrderStore.save(blanket)
    release = PurchaseOrder(
        customer="Acme", po_number="SAME", order_type="Release", blanket_order_id=blanket.entity_id,
    )
    release.add_line_item("PART-1", "A", 12, "2026-11-03")
    PurchaseOrderStore.save(release)
    labels = [row["label"] for row in editor.job._po_line_records()]
    assert len(labels) == len(set(labels)) == 3
    for expected_order, expected_line in [
        (order, order.line_items[0]), (order, order.line_items[1]), (release, release.line_items[0]),
    ]:
        editor.job._select_po_line(expected_order.entity_id, expected_line.entity_id)
        assert editor.job.po_number_var.get() == expected_order.display_number
        assert editor.job.quantity_var.get() == str(expected_line.quantity)
    assert not editor.errors


def test_po_selection_clears_after_plan_change_and_manual_po_stays_available(editor):
    editor.plan.select_part()
    matching = make_order()
    editor.job._select_po_line(matching.entity_id, matching.line_items[0].entity_id)
    assert editor.job._selected_po_line == (matching.entity_id, matching.line_items[0].entity_id)
    editor.plan.revision_var.set("B")
    assert not editor.job._selected_po_line
    assert not editor.job._po_line_records()
    assert editor.job.po_number_var.get() == matching.po_number
    editor.job.po_number_var.set("MANUAL-PO")
    assert editor.job._selected_po_line is None
    editor.plan.part_number_var.set("")
    assert not editor.job._po_line_records()


@pytest.mark.parametrize("change", ["closed", "deleted", "revision", "plan"])
def test_stale_po_selection_preserves_existing_fields(editor, change, monkeypatch):
    editor.plan.select_part()
    order = make_order()
    editor.job.po_number_var.set("CURRENT")
    editor.job.quantity_var.set("3")
    if change == "closed":
        PurchaseOrderStore.set_line_closed(order.line_items[0].entity_id, True)
    elif change == "deleted":
        monkeypatch.setattr(PurchaseOrderStore, "load", lambda _: None)
    elif change == "revision":
        order.line_items[0].revision = "B"
        PurchaseOrderStore.save(order)
    else:
        editor.plan.part_number_var.set("OTHER")
    with pytest.raises(ValueError):
        editor.job._select_po_line(order.entity_id, order.line_items[0].entity_id)
    assert editor.job.po_number_var.get() == "CURRENT"
    assert editor.job.quantity_var.get() == "3"


def test_loaded_job_requires_new_job_before_po_selection(editor):
    editor.plan.select_part()
    order = make_order()
    editor.job.current_job_path = editor.folder / "saved.xlsx"
    editor.job.po_number_var.set("OLD")
    editor.job.quantity_var.set("2")
    with pytest.raises(ValueError, match="New Job"):
        editor.job._select_po_line(order.entity_id, order.line_items[0].entity_id)
    assert editor.job.po_number_var.get() == "OLD"
    assert editor.job.quantity_var.get() == "2"


def test_po_search_database_failure_is_reported(editor, monkeypatch):
    editor.plan.select_part()
    make_order()
    assert editor.job._po_line_records()

    def failure(**kwargs):
        raise database.DatabaseError("Database unavailable")

    monkeypatch.setattr(PurchaseOrderStore, "list_summaries", failure)
    with pytest.raises(database.DatabaseError, match="Database unavailable"):
        editor.job._po_line_records()


def test_po_selection_keeps_line_and_partial_quantity_in_session_draft(editor):
    from inspection_front_end.document_folders import inspection_line_id

    editor.plan.select_part()
    order = make_order()
    editor.job._select_po_line(order.entity_id, order.line_items[0].entity_id)
    editor.job.quantity_var.set("4")
    draft = editor.job.session_draft()
    editor.job.clear_job_fields()
    editor.job.session_restore(draft)
    assert editor.job.po_number_var.get() == "PO-1"
    assert editor.job.quantity_var.get() == "4"
    assert editor.job._selected_po_line == (order.entity_id, order.line_items[0].entity_id)
    assert editor.job.has_unsaved_changes()
    editor.job.po_number_var.set("PO-1")
    editor.job.save_job()
    assert not editor.errors
    assert inspection_line_id(editor.job.current_job_path) == order.line_items[0].entity_id


def test_closed_selected_line_cannot_be_saved_after_draft_restore(editor):
    editor.plan.select_part()
    editor.plan.save_plan()
    order = make_order()
    editor.job._select_po_line(order.entity_id, order.line_items[0].entity_id)
    editor.job.quantity_var.set("4")
    draft = editor.job.session_draft()
    editor.job.clear_job_fields()
    editor.job.session_restore(draft)
    PurchaseOrderStore.set_line_closed(order.line_items[0].entity_id, True)
    editor.job.save_job()
    assert editor.errors and "closed" in editor.errors[-1][1]
    assert editor.job.current_job_path is None
    assert not list(editor.folder.glob("*INSPECTION PO*.xlsx"))


def test_selected_po_creates_partial_inspection_without_changing_order(editor):
    editor.plan.select_part()
    editor.plan.save_plan()
    order = make_order(number="SELECTED-PO", quantity=10)
    editor.job._select_po_line(order.entity_id, order.line_items[0].entity_id)
    editor.job.quantity_var.set("4")
    editor.job.create_job()
    assert not editor.errors
    assert editor.job.current_job_path == editor.folder / "PART-1 INSPECTION PO SELECTED-PO.xlsx"
    workbook = load_workbook_data(editor.job.current_job_path)
    assert workbook.batch.po_number == "SELECTED-PO"
    assert workbook.batch.expected_quantity == 4
    assert workbook.plan.part_number == "PART-1"
    from inspection_front_end.document_folders import inspection_line_id
    assert inspection_line_id(editor.job.current_job_path) == order.line_items[0].entity_id
    assert PurchaseOrderStore.load(order.entity_id).line_items[0].quantity == 10
