from datetime import date
import tkinter as tk
from tkinter import messagebox

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from job_traveler import po_review
from job_traveler.app import build_content
from job_traveler.persistence import (
    JobStore, JobTravelerStore,
)
from job_traveler.review_screen import POReviewFrame
from master_schedule.persistence import ScheduleStore
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.po_model import PurchaseOrder
from po_builder.persistence import DueDateChange, PurchaseOrderStore
from qms_common import database


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setenv("OPEN_ERP_DISABLE_DRAG_AND_DROP", "1")
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "shop.sqlite3"))
    CustomerStore.save(Customer(name="Example", customer_code="EX"))
    build = PartBuild(
        customer="Example", part_number="P-1", revision="A",
        operation_lines=[OperationLine(op_type="Mill", description="Original instructions", total_minutes=5)],
    )
    PartBuildStore.save(build)
    po = PurchaseOrder(po_number="PO-1", customer=build.customer)
    po.add_line_item(build.part_number, build.revision, 5, "2026-11-20", build.entity_id)
    po.add_line_item(build.part_number, build.revision, 9, "2026-11-21", build.entity_id)
    PurchaseOrderStore.save(po)
    return po, build


@pytest.fixture
def screen(shop, monkeypatch):
    root = tk.Tk()
    monkeypatch.setattr(tk, "_default_root", root)
    root.withdraw()
    errors, infos = [], []
    monkeypatch.setattr(messagebox, "showerror", lambda *a, **k: errors.append(a))
    monkeypatch.setattr(messagebox, "showinfo", lambda *a, **k: infos.append(a))
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: True)
    monkeypatch.setattr("job_traveler.review_screen.offer_folder_move", lambda *a: None)
    frame = build_content(root)
    yield frame, errors, infos
    root.destroy()


def create(po, index=0):
    line = po.line_items[index]
    return po_review.save_reviewed(
        po.entity_id, line.entity_id, reviewed_version=po_review.source_version(po.entity_id, line.entity_id),
    )


def test_traveler_pdf_is_saved_in_erp_job_folder_and_downloads(screen, shop, tmp_path, monkeypatch):
    from job_traveler.folders import ensure_job_folder_by_id
    from job_traveler.report_generator import default_report_filename
    from qms_common import generated_files
    from qms_common.document_store import setup_document_root

    frame, errors, _infos = screen
    po, _build = shop
    root = setup_document_root(tmp_path / "ERP")
    create(po)
    frame._load_purchase_order_for_review(po.entity_id)
    notices = []
    monkeypatch.setattr(generated_files, "downloads_folder", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(generated_files, "show_generated_files",
                        lambda *args, **kwargs: notices.append((args, kwargs)))
    frame._generate_report()
    original = ensure_job_folder_by_id(root, frame.job.entity_id) / default_report_filename(frame.traveler, po.display_number)
    assert not errors
    copy = notices[-1][0][2]
    assert original.read_bytes() == copy.read_bytes()
    assert copy.parent == tmp_path / "Downloads" / "Open ERP - Travelers"


def test_po_pickers_leave_out_pos_whose_lines_are_all_closed(shop, screen, monkeypatch):
    po, build = shop
    other = PurchaseOrder(po_number="PO-2", customer=build.customer)
    other.add_line_item(build.part_number, build.revision, 1, "2026-11-22", build.entity_id)
    PurchaseOrderStore.save(other)
    for line in other.line_items:
        PurchaseOrderStore.set_line_closed(line.entity_id, True)
    PurchaseOrderStore.set_line_closed(po.line_items[0].entity_id, True)  # one of two: PO-1 stays
    shown = []
    monkeypatch.setattr("job_traveler.review_screen.RecordPicker",
                        lambda parent, title, records, *a, **k: shown.extend(records) or type("P", (), {"result": None})())
    frame, _errors, _infos = screen
    frame._choose_po()
    assert [row["po_number"] for row in shown] == ["PO-1"]
    find_po = frame.po_selector.suggestions.search
    find_po.reset()
    assert [result.value for result in find_po("PO")] == ["PO-1"]

def test_current_job_schema_checks_do_not_repeat_migrations_or_writes(shop):
    from job_traveler.persistence import ensure_schema

    with database.open_connection() as connection:
        ensure_schema(connection)
        connection.commit()
        statements = []
        connection.set_trace_callback(statements.append)
        ensure_schema(connection)
        ensure_schema(connection)
        assert statements
        assert all(statement.lstrip().upper().startswith(("SELECT", "PRAGMA")) for statement in statements)


def test_job_schema_still_migrates_stale_or_different_database(shop, tmp_path):
    from job_traveler.persistence import ensure_schema, SCHEMA_VERSION

    with database.open_connection() as connection:
        ensure_schema(connection)
        connection.execute("UPDATE schema_migrations SET version=0 WHERE module='job_traveler'")
    with database.open_connection() as connection:
        ensure_schema(connection)
        assert connection.execute(
            "SELECT version FROM schema_migrations WHERE module='job_traveler'",
        ).fetchone()[0] == SCHEMA_VERSION
    other = database.create_database_file(tmp_path / "other.sqlite3")
    with database.open_connection(other) as connection:
        ensure_schema(connection)
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_review_fingerprints_are_readonly_after_initialization(shop):
    po, _build = shop
    po_review.source_version(po.entity_id, po.line_items[0].entity_id)
    with database.open_connection() as connection:
        before = connection.execute("SELECT module,version,applied_at FROM schema_migrations ORDER BY module").fetchall()
    po_review.source_version(po.entity_id, po.line_items[0].entity_id)
    po_review.source_version(po.entity_id, po.line_items[0].entity_id)
    with database.open_connection() as connection:
        after = connection.execute("SELECT module,version,applied_at FROM schema_migrations ORDER BY module").fetchall()
    assert [tuple(row) for row in before] == [tuple(row) for row in after]

def test_operation_preview_loads_classifications_once_for_many_steps(shop, monkeypatch):
    from job_traveler.traveler_factory import build_job_and_traveler
    from part_builder.operation_rates import OperationRates

    _po, build = shop
    build.operation_lines = [
        OperationLine(op_type="Mill", description=f"Step {index}", total_minutes=1)
        for index in range(20)
    ]
    build.operation_lines.append(OperationLine(op_type="Unknown", description="Unknown type"))
    build.operation_lines.append(OperationLine(op_type="", description="Production note"))
    calls = []
    original = OperationRates.load

    def load(self):
        calls.append(self)
        return original(self)

    monkeypatch.setattr(OperationRates, "load", load)
    _job, traveler = build_job_and_traveler(build, 5, "2026-12-01", build.customer)
    assert len(calls) == 1 and len(traveler.operation_steps) == 22
    assert all(step.value_add for step in traveler.operation_steps[:20])
    assert not any(step.value_add for step in traveler.operation_steps[20:])


def test_po_screen_is_readonly_and_browsing_has_no_persistence(screen, shop):
    frame, errors, _infos = screen
    po, _build = shop
    assert isinstance(frame, POReviewFrame)
    assert frame._load_purchase_order_for_review(po.entity_id)
    frame.master.update()
    assert len(frame.po_lines.tree.get_children()) == 2
    frame.po_lines.tree.selection_set(po.line_items[1].entity_id)
    frame.master.update()
    assert frame.quantity_var.get() == "9"
    assert frame.po_number_var.get() == po.po_number
    assert frame._review_line_id == po.line_items[1].entity_id
    assert frame.current_traveler_id is None
    assert not JobStore.list_summaries() and not JobTravelerStore.list_summaries()
    assert not frame.has_unsaved_changes()
    assert str(frame.report_button.cget("state")) == "disabled"
    assert str(frame.save_button.cget("state")) == "normal"
    assert not errors

    def descendants(widget):
        for child in widget.winfo_children():
            yield child
            yield from descendants(child)

    fields = {str(variable) for variable in frame._session_variables().values()}
    widgets = list(descendants(frame))
    for widget in widgets:
        if widget.winfo_class() == "TEntry" and str(widget.cget("textvariable")) in fields:
            assert str(widget.cget("state")) == "readonly"
    assert not any(widget.winfo_class() == "TSpinbox" for widget in widgets)
    labels = {widget.cget("text") for widget in widgets if widget.winfo_class() == "TButton"}
    assert not labels & {"Save", "Save As...", "New Traveler", "Preview Traveler", "Create from PO...", "Load Part Build..."}


class _FakeStockDialog:
    """Stands in for the modal count dialog: 'types' ``count`` and presses OK."""

    count = 20
    asked = []

    def __init__(self, parent, title, prompt, current):
        type(self).asked.append(current)
        self.accepted, self.count = True, type(self).count

    def wait(self):
        return self


def test_stock_shows_beside_each_po_line_and_in_job_info(screen, shop):
    from qms_common.part_stock import set_stock

    frame, errors, _infos = screen
    po, _build = shop
    assert frame._load_purchase_order_for_review(po.entity_id)
    assert frame.po_lines.tree.set(po.line_items[0].entity_id, "stock") == "No count"
    assert "no count" in frame.stock_label.cget("text")

    set_stock("example", "p-1", "a", 7)
    frame._load_purchase_order_for_review(po.entity_id, po.line_items[0].entity_id)
    tree = frame.po_lines.tree
    assert tree.set(po.line_items[0].entity_id, "stock") == "7 - covers"
    assert tree.set(po.line_items[1].entity_id, "stock") == "7 - part"
    assert "covers all 5" in frame.stock_label.cget("text")
    frame._review_line(po.line_items[1].entity_id)
    assert "covers 7 of 9" in frame.stock_label.cget("text")
    assert str(frame.stock_button.cget("state")) == "normal"
    assert not errors


def test_update_stock_from_job_builder_is_the_crystal_ball_count(screen, shop, monkeypatch):
    from crystal_ball.persistence import CrystalBallStore

    frame, errors, infos = screen
    po, _build = shop
    monkeypatch.setattr("job_traveler.review_screen.StockDialog", _FakeStockDialog)
    frame._load_purchase_order_for_review(po.entity_id)

    frame.stock_update_allowed = lambda: False
    frame._update_stock()
    assert infos and "access" in infos[-1][1]
    assert not CrystalBallStore.stock_counts()

    frame.stock_update_allowed = lambda: True
    _FakeStockDialog.asked.clear()
    frame._update_stock()
    assert _FakeStockDialog.asked == [None]
    assert CrystalBallStore.stock_counts()[("example", "p-1", "a")] == (20, date.today().isoformat())
    assert frame.po_lines.tree.set(po.line_items[1].entity_id, "stock") == "20 - covers"
    assert "covers all 5" in frame.stock_label.cget("text")
    assert frame._review_line_id == po.line_items[0].entity_id
    assert not errors

    frame._update_stock()
    assert _FakeStockDialog.asked[-1] == 20


def test_session_timeout_never_autosaves_but_restores_legacy_drafts_to_po_review(screen, shop):
    from qms_common.session import autosave, is_participant

    frame, errors, infos = screen
    po, _build = shop
    frame._load_purchase_order_for_review(po.entity_id, po.line_items[1].entity_id)
    assert is_participant(frame) and autosave(frame) is None
    assert not JobStore.list_summaries()
    frame.session_draft()

    legacy_draft = {
        "job": {"purchase_order_id": po.entity_id, "purchase_order_line_item_id": po.line_items[1].entity_id},
        "fields": {"quantity": "999"},
    }
    frame._load_purchase_order_for_review(po.entity_id)
    frame.session_restore(legacy_draft)
    assert frame._review_line_id == po.line_items[1].entity_id
    assert frame.quantity_var.get() == "9"
    assert infos and infos[-1][0] == "Legacy Job Draft"
    assert not JobStore.list_summaries() and not errors

    with pytest.raises(ValueError, match="no saved PO"):
        frame.session_restore({"job": {}, "fields": {"quantity": "3"}})


def test_explicit_save_once_then_updates_same_traveler(screen, shop, monkeypatch):
    frame, errors, _infos = screen
    po, build = shop
    frame._load_purchase_order_for_review(po.entity_id)
    frame._save_selected()
    saved_id = frame.current_traveler_id
    assert saved_id and len(JobTravelerStore.list_summaries()) == 1
    build.operation_lines[0].description = "Later build instructions"
    PartBuildStore.save(build)
    frame._refresh_review()
    assert frame.traveler.operation_steps[0].description == "Original instructions"
    opened = []
    monkeypatch.setattr("job_traveler.review_screen.open_record_documents", lambda *a: opened.append(a))
    frame._documents()
    assert opened and frame._saved_job_id()
    frame._save_selected()
    assert not errors and len(JobTravelerStore.list_summaries()) == 1
    assert frame.current_traveler_id == saved_id


@pytest.mark.parametrize("fail", [False, True])
def test_inspection_callback_runs_after_traveler_save_and_reports_partial_failure(screen, shop, fail):
    frame, errors, _infos = screen
    po, _build = shop
    called = []
    def sync(job, traveler):
        assert JobTravelerStore.load(traveler.entity_id) is not None
        called.append(job.entity_id)
        if fail:
            raise PermissionError("Workbook open in Excel")
        return None, "Inspection setup needed: save a plan."
    frame.on_traveler_saved = sync
    frame._load_purchase_order_for_review(po.entity_id)
    frame._save_selected()
    assert called and frame.current_traveler_id
    if fail:
        assert errors and "traveler was saved" in errors[-1][1]
        assert "Excel" in errors[-1][1]
    else:
        assert not errors and "setup needed" in frame.review_status.cget("text")


def test_three_actions_switch_save_mode_and_keep_pdf_generation_separate(screen, shop, tmp_path, monkeypatch):
    frame, errors, _infos = screen
    po, _build = shop
    frame._load_purchase_order_for_review(po.entity_id)
    assert [button.cget("text") for button in frame._review_buttons] == [
        "Create Traveler", "Generate PDF", "Component PDF...", "Traveler Packet...",
    ]
    assert frame.save_tooltip.text == "Saves record to database."
    generated = []
    from job_traveler.report_generator import generate_report

    def report(traveler, destination, **kwargs):
        generated.append(destination)
        return generate_report(traveler, destination, **kwargs)

    monkeypatch.setattr("job_traveler.review_screen.generate_report", report)
    frame.save_button.invoke()
    identity = frame.current_traveler_id
    assert identity and not generated
    assert frame.save_button.cget("text") == "Update Traveler"
    assert str(frame.save_button.cget("state")) == "normal"
    frame.save_button.invoke()
    assert frame.current_traveler_id == identity
    assert len(JobStore.list_summaries()) == 1 and not generated
    destination = tmp_path / "traveler.pdf"
    monkeypatch.setattr("job_traveler.review_screen.generated_destination",
                        lambda *args, **kwargs: (destination, True))
    from qms_common import generated_files
    monkeypatch.setattr(generated_files, "downloads_folder", lambda: tmp_path / "Downloads")
    frame.report_button.invoke()
    assert generated == [destination] and destination.is_file()
    assert (tmp_path / "Downloads" / "Open ERP - Travelers" / destination.name).read_bytes() == destination.read_bytes()
    assert len(JobStore.list_summaries()) == 1 and not errors
    frame._review_line(po.line_items[1].entity_id)
    assert frame.save_button.cget("text") == "Create Traveler"
    assert str(frame.report_button.cget("state")) == "disabled"


def test_date_change_flags_only_the_selected_line_without_rewriting_traveler(shop):
    po, _ = shop
    job, traveler = create(po)
    create(po, index=1)
    line = po.line_items[0]
    change = DueDateChange(line.due_date, "2026-12-12", "E1", "Employee", [])
    PurchaseOrderStore.change_due_date(po.entity_id, line.entity_id, change)
    rows = {row.line_id: row for row in ScheduleStore.load_rows()}
    assert rows[line.entity_id].due_date == change.new_date
    assert rows[line.entity_id].traveler_out_of_sync
    assert not rows[po.line_items[1].entity_id].traveler_out_of_sync
    assert JobStore.load(job.entity_id).due_date == line.due_date
    assert JobTravelerStore.load(traveler.entity_id).due_date == line.due_date


def test_header_update_preserves_steps_flags_schedule_and_clears_after_update(screen, shop):
    frame, errors, _infos = screen
    po, build = shop
    job, traveler = create(po)
    build.operation_lines[0].description = "Changed build"
    PartBuildStore.save(build)
    po.line_items[0].quantity = 12
    po.line_items[0].due_date = "2026-12-15"
    po.po_number = "PO-RENAMED"
    PurchaseOrderStore.save(po)
    frame._load_purchase_order_for_review(po.entity_id)
    assert frame.current_traveler_id == traveler.entity_id
    assert frame.quantity_var.get() == "12" and frame.due_date_var.get() == "2026-12-15"
    assert frame.traveler.quantity == 5
    assert "OUT OF SYNC" in frame.review_status.cget("text")
    rows = {row.line_id: row for row in ScheduleStore.load_rows()}
    row = rows[po.line_items[0].entity_id]
    assert row.traveler_out_of_sync and row.status == "NEW"
    assert row.tag(date(2026, 10, 14)) == "traveler_out_of_sync"
    assert not rows[po.line_items[1].entity_id].traveler_out_of_sync
    assert str(frame.report_button.cget("state")) == "disabled"
    frame._save_selected()
    assert not errors
    assert frame.current_traveler_id == traveler.entity_id
    assert frame.job.entity_id == job.entity_id
    assert frame.traveler.quantity == 12
    assert frame.traveler.operation_steps[0].description == "Original instructions"
    assert len(JobStore.list_summaries()) == 1
    assert not ScheduleStore.load_rows()[0].traveler_out_of_sync
    po_review.require_current(traveler.entity_id)


def test_part_revision_update_rebuilds_only_after_confirmation(screen, shop, monkeypatch):
    frame, errors, _infos = screen
    po, _build = shop
    job, traveler = create(po)
    replacement = PartBuild(
        customer=po.customer, part_number="P-2", revision="B",
        operation_lines=[OperationLine(op_type="Turn", description="Replacement instructions", total_minutes=2)],
    )
    PartBuildStore.save(replacement)
    line = po.line_items[0]
    line.part_number, line.revision, line.part_build_id = replacement.part_number, replacement.revision, replacement.entity_id
    PurchaseOrderStore.save(po)
    frame._load_purchase_order_for_review(po.entity_id)
    assert frame.part_number_var.get() == "P-2"
    assert frame.traveler.part_number == "P-1"
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: False)
    frame._save_selected()
    assert JobTravelerStore.load(traveler.entity_id).part_number == "P-1"
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: True)
    frame._save_selected()
    assert not errors
    assert frame.job.entity_id == job.entity_id
    assert frame.traveler.part_number == "P-2"
    assert frame.traveler.operation_steps[0].description == "Replacement instructions"


@pytest.mark.parametrize("change", ["po", "part", "existing_job", "removed_line"])
def test_guarded_creation_refuses_changes_since_review(shop, change):
    po, build = shop
    line = po.line_items[0]
    version = po_review.source_version(po.entity_id, line.entity_id)
    if change == "po":
        po.line_items[0].quantity += 1
        PurchaseOrderStore.save(po)
    elif change == "part":
        build.operation_lines[0].description = "Changed"
        PartBuildStore.save(build)
    elif change == "existing_job":
        create(po)
    else:
        po.line_items.pop(0)
        PurchaseOrderStore.save(po)
    with pytest.raises(ValueError, match="changed"):
        po_review.save_reviewed(po.entity_id, line.entity_id, reviewed_version=version)
    assert len(JobStore.list_summaries()) == (1 if change == "existing_job" else 0)


def test_printing_rechecks_database_after_loading(screen, shop, monkeypatch):
    frame, errors, _infos = screen
    po, _build = shop
    _job, traveler = create(po)
    frame._load_purchase_order_for_review(po.entity_id)
    assert frame._print_ready()
    po.line_items[0].quantity = 22
    PurchaseOrderStore.save(po)
    destinations = []
    monkeypatch.setattr("job_traveler.review_screen.generated_destination",
                        lambda *args, **kwargs: destinations.append(kwargs))
    frame._generate_report()
    assert not destinations and errors
    assert "OUT OF SYNC" in frame.review_status.cget("text")
    with pytest.raises(ValueError, match="OUT OF SYNC"):
        po_review.require_current(traveler.entity_id)


def test_packet_blocks_source_changes_while_checklist_open(screen, shop):
    frame, _errors, _infos = screen
    po, _build = shop
    create(po)
    frame._load_purchase_order_for_review(po.entity_id)
    frame._validate_packet()
    po.line_items[0].due_date = "2027-01-01"
    PurchaseOrderStore.save(po)
    with pytest.raises(ValueError):
        frame._validate_packet()


def test_typing_unmatched_po_disables_actions_without_creating_anything(screen, shop):
    frame, _errors, _infos = screen
    po, _build = shop
    frame._load_purchase_order_for_review(po.entity_id)
    frame.po_lookup_var.set("not a selected order")
    assert not frame._selection_valid
    frame._save_selected()
    assert not JobStore.list_summaries()


def test_unmatched_lookup_blocks_document_drop_for_previous_saved_job(screen, shop, monkeypatch):
    frame, errors, _infos = screen
    po, _build = shop
    create(po)
    frame._load_purchase_order_for_review(po.entity_id)
    opened = []
    monkeypatch.setattr("job_traveler.review_screen.open_record_documents", lambda *a: opened.append(a))
    frame.po_lookup_var.set("another order")
    frame._documents(["drawing.pdf"])
    assert errors and not opened


def test_duplicate_picker_cancel_does_not_reenter(screen, shop, monkeypatch):
    from job_traveler.persistence import save_job_and_traveler

    frame, _errors, _infos = screen
    po, _build = shop
    job, traveler = create(po)
    save_job_and_traveler(job, traveler, as_new=True)
    prompts = []

    class CancelPicker:
        def __init__(self, *args, **kwargs):
            prompts.append(args)
            frame.master.update()
            self.result = None

    monkeypatch.setattr("job_traveler.review_screen.RecordPicker", CancelPicker)
    assert not frame._load_purchase_order_for_review(po.entity_id)
    frame.master.update()
    assert len(prompts) == 1 and not frame._selection_valid


@pytest.mark.parametrize("owner", ["job", "traveler"])
@pytest.mark.parametrize("field,value", [
    ("po_number", "OTHER"), ("customer", "Changed"), ("part_number", "OTHER"),
    ("revision", "Z"), ("quantity", 50), ("due_date", "2027-02-01"),
])
def test_schedule_compares_both_saved_headers(shop, owner, field, value):
    po, _build = shop
    job, traveler = create(po)
    from job_traveler.persistence import save_job_and_traveler
    setattr(job if owner == "job" else traveler, field, value)
    save_job_and_traveler(job, traveler)
    assert field in po_review.differences(po, po.line_items[0], job, traveler)
    row = next(row for row in ScheduleStore.load_rows() if row.line_id == po.line_items[0].entity_id)
    assert row.traveler_out_of_sync and row.status == "NEW"


def test_concurrent_update_rejected_without_replacing_saved_steps(shop):
    po, _build = shop
    job, traveler = create(po)
    version = po_review.source_version(po.entity_id, po.line_items[0].entity_id)
    po.line_items[0].quantity = 99
    PurchaseOrderStore.save(po)
    with pytest.raises(ValueError, match="changed"):
        po_review.save_reviewed(po.entity_id, po.line_items[0].entity_id, traveler.entity_id,
                                reviewed_version=version)
    assert JobStore.load(job.entity_id).quantity == 5
    assert JobTravelerStore.load(traveler.entity_id).quantity == 5


def test_packet_reuses_gather_logic_and_warns_when_saved_traveler_missing(screen, shop, tmp_path, monkeypatch):
    import fitz
    from qms_common import pdf_packet

    frame, errors, _infos = screen
    po, build = shop
    create(po)
    frame._load_purchase_order_for_review(po.entity_id)

    def pdf(name):
        path = tmp_path / name
        with fitz.open() as document:
            document.new_page().insert_text((72, 72), name)
            document.save(path)
        return path

    drawing, po_pdf = pdf("clean-drawing.pdf"), pdf("selected-po.pdf")
    historical = pdf("old-traveler.pdf")
    monkeypatch.setattr("qms_common.document_store.current_document_root", lambda: tmp_path)
    from qms_common.document_gathering import GatheredDocuments

    def gather(root, customer, parts, purchase_order_id):
        assert root == tmp_path and customer == po.customer
        assert purchase_order_id == po.entity_id
        assert len(parts) == 1 and parts[0].part_build_id == build.entity_id
        assert parts[0].line_id == po.line_items[0].entity_id
        return GatheredDocuments(
            [drawing, po_pdf, historical], ["Review historical PDFs"],
            {drawing: "Manufacturing Drawings", po_pdf: "PO Attachments", historical: "Travelers"},
        )

    monkeypatch.setattr("job_traveler.document_gathering.collect_documents", gather)
    monkeypatch.setattr(
        "job_traveler.review_screen.generate_report",
        lambda *args, **kwargs: pytest.fail("Packet must not generate a temporary traveler"),
    )
    collected = []

    class Packet:
        def __init__(self, parent, documents, **kwargs):
            self.documents = documents
            self.validate = kwargs["before_output"]
            assert kwargs["warnings"][0] == "Review historical PDFs"
            assert "No saved PDF for this traveler" in kwargs["warnings"][1]

        def show(self):
            self.validate()
            paths = [document.path for document in self.documents]
            assert paths == [drawing, po_pdf, historical]
            assert all(path.is_file() for path in paths)
            collected.extend(paths)

    monkeypatch.setattr(pdf_packet, "PdfPacketDialog", Packet)
    frame._traveler_packet()
    assert not errors and collected
    assert historical.exists() and drawing.exists() and po_pdf.exists()


def test_standalone_packet_keeps_inspection_levels_warnings_and_user_choice(
    screen, shop, tmp_path, monkeypatch,
):
    import builtins
    import fitz
    from inspection_front_end.modules.excel_storage import (
        Batch, InspectionPlan, InspectionWorkbook, Measurement, create_workbook,
    )
    from inspection_front_end.modules.report_generator import generate_report, generate_summary_report
    from job_traveler.folders import ensure_job_folder
    from job_traveler.report_generator import default_report_filename, generate_report as generate_traveler
    from part_builder.folders import ensure_part_build_folder
    from qms_common import pdf_packet
    from qms_common.company_profile import CompanyProfile
    from qms_common.document_store import setup_document_root

    frame, errors, _infos = screen
    po, build = shop
    root = setup_document_root(tmp_path / "ERP")
    folder = ensure_part_build_folder(root, build)
    workbook = folder / "P-1 INSPECTION PO PO-1 - QTY 5.xlsx"
    create_workbook(workbook, InspectionWorkbook(
        plan=InspectionPlan(customer=po.customer, part_number=build.part_number, revision=build.revision),
        batch=Batch(batch_id="batch", po_number=po.display_number),
        measurements=[Measurement("M1", "batch", "P1", 1, result="PASS", gauge_equipment="UNCERTIFIED")],
    ))
    full = generate_report(workbook, company=CompanyProfile())
    summary = generate_summary_report(workbook, company=CompanyProfile())
    job, traveler = create(po)
    job_folder = ensure_job_folder(root, job)
    saved_traveler = generate_traveler(
        traveler, job_folder / default_report_filename(traveler, po.display_number),
        order_reference=po.display_number,
    )
    assert frame._load_purchase_order_for_review(po.entity_id)
    output = tmp_path / "chosen-packet.pdf"

    class Packet:
        def __init__(self, parent, documents, **kwargs):
            assert parent is frame
            self.documents = documents
            self.validate = kwargs["before_output"]
            assert {full, summary, saved_traveler} <= {document.path for document in documents}
            assert kwargs["categories"][full] == kwargs["categories"][summary] == "Inspection Reports"
            assert kwargs["warnings"] == [
                f"No calibration certificate PDF recorded for asset UNCERTIFIED when the measurements were saved in "
                f"{workbook.name}. Check its calibration record in Metrology Library."
            ]

        def show(self):
            self.validate()
            # The checklist, not the gathering service, decides which report level to include.
            chosen = [document for document in self.documents if document.path in {summary, saved_traveler}]
            pdf_packet.combine_pdfs(chosen, output)

    monkeypatch.setattr(pdf_packet, "PdfPacketDialog", Packet)
    original_import = builtins.__import__

    def standalone_import(name, *args, **kwargs):
        if name.split(".")[0] in {"invoicing", "inspection_front_end"}:
            raise AssertionError(f"Traveler packet must not import {name}")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", standalone_import)
    frame._traveler_packet()
    assert not errors and output.is_file()
    assert saved_traveler.exists()
    assert full.is_file() and summary.is_file()
    with fitz.open(output) as document:
        text = "".join(page.get_text() for page in document)
        assert "Original instructions" in text and "INSPECTION REPORT" in text
        assert "BATCH ASSET LIST" not in text and "PART ID: P1" not in text


def test_blanket_and_missing_build_cannot_create_travelers(screen, shop):
    frame, errors, _infos = screen
    po, _build = shop
    po.order_type = "Blanket"
    PurchaseOrderStore.save(po)
    assert not frame._load_purchase_order_for_review(po.entity_id)
    assert errors
    po.order_type = "Standard"
    po.line_items[0].part_build_id = ""
    PurchaseOrderStore.save(po)
    assert not frame._load_purchase_order_for_review(po.entity_id)
    assert str(frame.save_button.cget("state")) == "disabled"
    assert not JobStore.list_summaries()


def test_missing_link_offers_single_exact_build_and_relinks_without_creating(screen, shop):
    frame, errors, _infos = screen
    po, build = shop
    line = po.line_items[0]
    line.part_build_id = ""
    PurchaseOrderStore.save(po)
    assert not frame._load_purchase_order_for_review(po.entity_id)
    assert frame._relink_candidates[0]["id"] == build.entity_id
    assert frame.relink_link.winfo_manager() == "pack"
    assert frame.relink_choice.winfo_manager() == ""
    frame._relink_selected()
    saved = PurchaseOrderStore.load(po.entity_id)
    assert saved.line_items[0].entity_id == line.entity_id
    assert saved.line_items[0].part_build_id == build.entity_id
    assert saved.line_items[0].quantity == line.quantity
    assert saved.line_items[0].due_date == line.due_date
    assert not errors and not JobStore.list_summaries()
    assert frame._selection_valid and frame.relink_frame.winfo_manager() == ""
    assert str(frame.save_button.cget("state")) == "normal"
    assert frame.traveler.operation_steps[0].description == "Original instructions"


def test_relink_multiple_active_matches_requires_dropdown_choice(screen, shop):
    frame, errors, _infos = screen
    po, build = shop
    other = PartBuild(part_number=build.part_number, revision=build.revision, customer="Another shop")
    PartBuildStore.save(other)
    po.line_items[0].part_build_id = ""
    PurchaseOrderStore.save(po)
    frame._load_purchase_order_for_review(po.entity_id)
    assert len(frame._relink_candidates) == 2
    assert frame.relink_choice.winfo_manager() == "pack"
    assert frame.relink_link.winfo_manager() == ""
    frame._relink_selected()
    assert not PurchaseOrderStore.load(po.entity_id).line_items[0].part_build_id
    index = next(i for i, item in enumerate(frame._relink_candidates) if item["id"] == other.entity_id)
    frame.relink_choice.current(index)
    frame._relink_selected()
    assert PurchaseOrderStore.load(po.entity_id).line_items[0].part_build_id == other.entity_id
    assert not errors


def test_retired_part_requires_approval_before_creating_traveler(screen, shop, monkeypatch):
    frame, errors, _infos = screen
    po, build = shop
    PartBuildStore.set_status(build.entity_id, "Obsolete", "Replaced")
    frame._load_purchase_order_for_review(po.entity_id)
    prompts = []

    def answer(result):
        def ask(*args, **kwargs):
            prompts.append(args[0])
            return result
        return ask

    monkeypatch.setattr(messagebox, "askyesno", answer(False))
    frame._save_selected()
    assert prompts == ["Obsolete Part"]
    assert not JobStore.list_summaries() and frame.current_traveler_id is None
    monkeypatch.setattr(messagebox, "askyesno", answer(True))
    frame._save_selected()
    assert prompts == ["Obsolete Part", "Obsolete Part"]
    assert len(JobStore.list_summaries()) == 1 and frame.current_traveler_id
    assert PartBuildStore.load(build.entity_id).is_obsolete
    assert not errors


def test_relink_no_active_exact_match_shows_instruction_only(screen, shop):
    frame, _errors, _infos = screen
    po, build = shop
    PartBuildStore.set_status(build.entity_id, "Obsolete")
    PartBuildStore.save(PartBuild(part_number="P-10", revision="A"))
    PartBuildStore.save(PartBuild(part_number="P-1", revision="B"))
    po.line_items[0].part_build_id = ""
    PurchaseOrderStore.save(po)
    frame._load_purchase_order_for_review(po.entity_id)
    assert not frame._relink_candidates
    assert frame.relink_frame.winfo_manager() == ""
    assert "Link a saved build in PO Builder first" in frame.review_status.cget("text")


def test_relink_cancel_or_changed_po_does_not_write(screen, shop, monkeypatch):
    frame, errors, _infos = screen
    po, _build = shop
    po.line_items[0].part_build_id = ""
    PurchaseOrderStore.save(po)
    frame._load_purchase_order_for_review(po.entity_id)
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: False)
    frame._relink_selected()
    assert not PurchaseOrderStore.load(po.entity_id).line_items[0].part_build_id
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: True)
    po.line_items[0].quantity = 30
    PurchaseOrderStore.save(po)
    frame._relink_selected()
    assert errors and "changed" in errors[-1][1]
    saved = PurchaseOrderStore.load(po.entity_id)
    assert not saved.line_items[0].part_build_id and saved.line_items[0].quantity == 30


@pytest.mark.parametrize("change", ["obsolete", "revision", "deleted"])
def test_relink_rechecks_candidate_before_writing(shop, change):
    po, build = shop
    line = po.line_items[0]
    line.part_build_id = ""
    PurchaseOrderStore.save(po)
    version = po_review.source_version(po.entity_id, line.entity_id)
    if change == "deleted":
        with database.open_connection() as connection:
            connection.execute("DELETE FROM part_build_steps WHERE part_build_id=?", (build.entity_id,))
            # The other PO line still references this build; removing it tests an unavailable candidate.
            connection.execute("UPDATE purchase_order_line_items SET part_build_id=NULL")
            connection.execute("DELETE FROM part_builds WHERE id=?", (build.entity_id,))
    else:
        if change == "obsolete":
            PartBuildStore.set_status(build.entity_id, "Obsolete")
        else:
            build.revision = "B"
            PartBuildStore.save(build)
    with pytest.raises(ValueError, match="active exact"):
        po_review.relink_build(po.entity_id, line.entity_id, build.entity_id, reviewed_version=version)
    assert not PurchaseOrderStore.load(po.entity_id).line_items[0].part_build_id


def test_relink_wrong_revision_keeps_existing_traveler_until_explicit_update(screen, shop):
    frame, errors, _infos = screen
    po, build = shop
    job, traveler = create(po)
    replacement = PartBuild(part_number=build.part_number, revision="B", customer=build.customer,
                            operation_lines=[OperationLine(op_type="Mill", description="Revision B", total_minutes=2)])
    PartBuildStore.save(replacement)
    po.line_items[0].revision = "B"
    PurchaseOrderStore.save(po)
    frame._load_purchase_order_for_review(po.entity_id)
    assert len(frame._relink_candidates) == 1
    frame._relink_selected()
    assert not errors and frame.current_traveler_id == traveler.entity_id
    assert JobStore.load(job.entity_id).part_build_id == build.entity_id
    assert JobTravelerStore.load(traveler.entity_id).revision == "A"
    assert "OUT OF SYNC" in frame.review_status.cget("text")
    assert str(frame.save_button.cget("state")) == "normal"
    frame._save_selected()
    assert JobStore.load(job.entity_id).part_build_id == replacement.entity_id
    assert JobTravelerStore.load(traveler.entity_id).operation_steps[0].description == "Revision B"
    assert len(JobStore.list_summaries()) == 1


def test_leaving_missing_line_or_editing_lookup_hides_repair(screen, shop):
    frame, _errors, _infos = screen
    po, _build = shop
    po.line_items[0].part_build_id = ""
    PurchaseOrderStore.save(po)
    frame._load_purchase_order_for_review(po.entity_id)
    assert frame._relink_candidates
    frame._review_line(po.line_items[1].entity_id)
    assert not frame._relink_candidates
    frame._review_line(po.line_items[0].entity_id)
    frame.po_lookup_var.set("unselected")
    assert not frame._relink_candidates


def test_reviewed_assembly_saves_and_updates_component_tree_atomically(shop):
    po, assembly = shop
    component = PartBuild(
        customer=assembly.customer, part_number="COMP-100", revision="A",
        operation_lines=[OperationLine(op_type="Turn", description="Component work", total_minutes=2)],
    )
    PartBuildStore.save(component)
    component_step = OperationLine(op_type="Sub Component", description="Install component")
    assembly.operation_lines.append(component_step)
    assembly.expense_lines.extend([
        ExpenseLine(
            name="Component", component_build_id=component.entity_id, component_quantity=2,
            linked_operation_id=component_step.entity_id,
        ),
        ExpenseLine(name="Fasteners", package_quantity=20, assembly_quantity=3, cost_per_package=5),
    ])
    PartBuildStore.save(assembly)
    line = po.line_items[0]
    tree_due_date = "2026-11-18"
    job, traveler = po_review.save_reviewed(
        po.entity_id, line.entity_id,
        reviewed_version=po_review.source_version(po.entity_id, line.entity_id),
        due_date_overrides={(component.entity_id,): tree_due_date},
    )
    child = JobStore.children(job.entity_id)[0]
    requirement = JobStore.purchased_requirements(job.entity_id)[0]
    assert child.quantity == 10 and child.due_date == tree_due_date
    assert child.purchase_order_line_item_id == ""
    assert requirement.required_quantity == 15
    line.quantity = 7
    line.due_date = "2026-11-25"
    PurchaseOrderStore.save(po)
    updated_job, updated_traveler = po_review.save_reviewed(
        po.entity_id, line.entity_id, traveler.entity_id,
        reviewed_version=po_review.source_version(po.entity_id, line.entity_id),
        received_overrides={(requirement.source_expense_id,): True},
    )
    updated_child = JobStore.children(updated_job.entity_id)[0]
    assert updated_job.entity_id == job.entity_id and updated_traveler.entity_id == traveler.entity_id
    assert updated_child.entity_id == child.entity_id
    assert (updated_child.quantity, updated_child.due_date) == (14, tree_due_date)
    assert JobStore.purchased_requirements(updated_job.entity_id)[0].required_quantity == 21
    assert JobStore.purchased_requirements(updated_job.entity_id)[0].received is True


def test_component_traveler_pdf_is_available_from_the_component_tree(screen, shop, tmp_path, monkeypatch):
    import fitz
    import job_traveler.review_screen as review_screen

    frame, _errors, _infos = screen
    po, assembly = shop
    component = PartBuild(customer="Example", part_number="COMP-100", revision="B")
    PartBuildStore.save(component)
    component_step = OperationLine(op_type="Sub Component", description="Install component")
    assembly.operation_lines.append(component_step)
    assembly.expense_lines.append(ExpenseLine(
        name="Component", component_build_id=component.entity_id, component_quantity=1,
        linked_operation_id=component_step.entity_id,
    ))
    PartBuildStore.save(assembly)
    line = po.line_items[0]
    frame._load_purchase_order_for_review(po.entity_id, line.entity_id)
    frame._save_selected()

    node_id = f"job:{component.entity_id}"
    frame.component_tree.selection_set(node_id)
    frame._component_selection_changed()
    assert str(frame.component_report_button["state"]) == "normal"

    destination = tmp_path / "component.pdf"
    monkeypatch.setattr(review_screen, "generated_destination", lambda *a, **k: (destination, False))
    monkeypatch.setattr(review_screen, "confirm_generated_replacement", lambda *a, **k: True)
    monkeypatch.setattr(review_screen, "complete_generated_files", lambda *a, **k: None)
    monkeypatch.setattr(review_screen, "ensure_job_folder_by_id", lambda root, job_id: tmp_path / job_id)
    frame._generate_component_report()

    with fitz.open(destination) as document:
        text = document[0].get_text()
    assert "COMP-100" in text
    assert "Assembly:" in text and "P-1" in text


def test_component_traveler_rejects_a_bom_changed_since_its_job_was_saved(shop, screen):
    po, assembly = shop
    component = PartBuild(customer="Example", part_number="COMP-100", revision="B")
    PartBuildStore.save(component)
    component_step = OperationLine(op_type="Sub Component", description="Install component")
    assembly.operation_lines.append(component_step)
    assembly.expense_lines.append(ExpenseLine(
        name="Component", component_build_id=component.entity_id, component_quantity=1,
        linked_operation_id=component_step.entity_id,
    ))
    PartBuildStore.save(assembly)
    line = po.line_items[0]
    root_job, root_traveler = po_review.save_reviewed(
        po.entity_id, line.entity_id,
        reviewed_version=po_review.source_version(po.entity_id, line.entity_id),
    )
    component_job = JobStore.children(root_job.entity_id)[0]
    component_traveler = JobTravelerStore.list_for_job(component_job.entity_id)[0]

    assembly = PartBuildStore.load(assembly.entity_id)
    assembly.expense_lines[0].component_quantity = 2
    PartBuildStore.save(assembly)

    with pytest.raises(ValueError, match="component job structure"):
        po_review.require_current(component_traveler.entity_id)
    with pytest.raises(ValueError, match="component job structure"):
        po_review.require_current(root_traveler.entity_id)
    frame, errors, _ = screen
    assert frame.open_po_line(po.entity_id, line.entity_id)
    assert "OUT OF SYNC" in frame.review_status["text"]
    assert frame.report_button.instate(["disabled"])
    assert frame.component_report_button.instate(["disabled"])
    assert not errors


def _assembly_components(assembly):
    child = PartBuild(
        customer=assembly.customer, part_number="COMP-200", revision="A",
        operation_lines=[OperationLine(op_type="Mill", description="Component work", total_minutes=2)],
    )
    leaf = PartBuild(customer=assembly.customer, part_number="COMP-300", revision="A")
    PartBuildStore.save(leaf)
    nested_step = OperationLine(op_type="Sub Component", description="Install nested part")
    child.operation_lines.append(nested_step)
    child.expense_lines.append(ExpenseLine(
        name="Nested part", component_build_id=leaf.entity_id, component_quantity=2,
        linked_operation_id=nested_step.entity_id,
    ))
    PartBuildStore.save(child)
    child_step = OperationLine(op_type="Sub Component", description="Install component")
    assembly.operation_lines.append(child_step)
    assembly.expense_lines.extend([
        ExpenseLine(name="Component", component_build_id=child.entity_id, component_quantity=3,
                    linked_operation_id=child_step.entity_id),
        ExpenseLine(name="Fasteners", package_quantity=10, assembly_quantity=2, cost_per_package=1),
    ])
    PartBuildStore.save(assembly)
    return child, leaf


def test_component_preview_preserves_manual_dates_and_moves_only_defaults(screen, shop):
    frame, errors, _ = screen
    po, assembly = shop
    child, leaf = _assembly_components(assembly)
    line = po.line_items[0]
    job, traveler = po_review.save_reviewed(
        po.entity_id, line.entity_id, reviewed_version=po_review.source_version(po.entity_id, line.entity_id),
        due_date_overrides={(child.entity_id, leaf.entity_id): "2026-11-12"},
    )
    line.due_date = "2026-11-30"
    PurchaseOrderStore.save(po)
    assert frame.open_po_line(po.entity_id, line.entity_id)
    preview = frame.job_tree.children[0]
    assert preview.job.due_date == "2026-11-25"
    assert preview.children[0].job.due_date == "2026-11-12"
    frame._save_selected()
    saved_child = JobStore.children(job.entity_id)[0]
    saved_leaf = JobStore.children(saved_child.entity_id)[0]
    assert saved_child.due_date == "2026-11-25" and not saved_child.due_date_override
    assert saved_leaf.due_date == "2026-11-12" and saved_leaf.due_date_override
    po_review.require_current(traveler.entity_id)
    assert not errors


@pytest.mark.parametrize("saved", [False, True])
def test_received_preview_is_staged_survives_rebuild_and_saves_together(screen, shop, monkeypatch, saved):
    from types import SimpleNamespace

    frame, errors, _ = screen
    po, assembly = shop
    child, _ = _assembly_components(assembly)
    if saved:
        create(po)
    assert frame.open_po_line(po.entity_id, po.line_items[0].entity_id)
    original_version = frame._reviewed_version
    requirement = frame.job_tree.purchased_requirements[0]
    iid = next(key for key, record in frame._component_rows.items() if record[1] is requirement)
    monkeypatch.setattr(frame.component_tree, "identify_row", lambda _y: iid)
    monkeypatch.setattr(frame.component_tree, "identify_column", lambda _x: "#6")
    frame._edit_component_cell(SimpleNamespace(x=1, y=1))
    assert frame.has_unsaved_changes()
    assert frame._reviewed_version == original_version
    if saved:
        assert not JobStore.purchased_requirements(frame.job.entity_id)[0].received
    frame._due_date_overrides[(child.entity_id,)] = "2026-11-19"
    frame._refresh_job_tree()
    assert frame.job_tree.purchased_requirements[0].received
    frame._save_selected()
    assert not errors and not frame.has_unsaved_changes()
    assert JobStore.purchased_requirements(frame.job.entity_id)[0].received
    assert frame.job_tree.children[0].job.due_date == "2026-11-19"


def test_pending_component_changes_block_print_and_do_not_acknowledge_concurrent_edits(screen, shop):
    frame, errors, _ = screen
    po, assembly = shop
    child, _ = _assembly_components(assembly)
    create(po)
    assert frame.open_po_line(po.entity_id, po.line_items[0].entity_id)
    frame._due_date_overrides[(child.entity_id,)] = "2026-11-18"
    frame._refresh_job_tree()
    frame.component_tree.selection_set(f"job:{child.entity_id}")
    frame._generate_component_report()
    assert "Save" in errors[-1][1] and "component" in errors[-1][1]
    assert frame.has_unsaved_changes()
    po.line_items[0].quantity = 8
    PurchaseOrderStore.save(po)
    frame._save_selected()
    assert "changed since review" in errors[-1][1]
    assert JobStore.children(frame.job.entity_id)[0].quantity == 15
    assert frame.has_unsaved_changes()


def test_component_navigation_and_draft_restore_select_the_nested_job(screen, shop):
    frame, errors, _ = screen
    po, assembly = shop
    child, leaf = _assembly_components(assembly)
    job, _ = create(po)
    nested = JobStore.children(JobStore.children(job.entity_id)[0].entity_id)[0]
    assert frame.open_po_line(po.entity_id, nested.entity_id)
    iid = f"job:{child.entity_id}/{leaf.entity_id}"
    assert frame.component_tree.selection() == (iid,)
    assert frame.component_tree.item(frame.component_tree.parent(iid), "open")
    frame._due_date_overrides[(child.entity_id, leaf.entity_id)] = "2026-11-13"
    draft = frame.session_draft()
    other = POReviewFrame(frame.winfo_toplevel())
    other.session_restore(draft)
    assert other.has_unsaved_changes()
    assert other.job_tree.children[0].children[0].job.due_date == "2026-11-13"
    assert not errors
    other.destroy()


def test_shell_inspection_sync_visits_each_saved_component(screen, shop, monkeypatch):
    from master_front_end import module_registry

    frame, errors, _ = screen
    po, assembly = shop
    child, leaf = _assembly_components(assembly)
    called = []
    monkeypatch.setattr(module_registry, "_content", {})

    def sync(job, traveler):
        called.append((job.part_build_id, job.entity_id, traveler.job_id))
        return None, "Inspection setup needed: save a plan."

    monkeypatch.setattr("inspection_front_end.traveler_jobs.sync_traveler_inspection", sync)
    frame.on_traveler_saved = module_registry._sync_traveler_inspection
    assert frame.open_po_line(po.entity_id, po.line_items[0].entity_id)
    frame._save_selected()
    assert not errors
    assert {build_id for build_id, _, _ in called} == {assembly.entity_id, child.entity_id, leaf.entity_id}
    assert all(job_id == traveler_job_id for _, job_id, traveler_job_id in called)
    assert "Component inspections ready: 0 of 2" in frame.review_status["text"]


def test_cancel_navigation_and_retry_failed_save_preserve_component_edits(screen, shop, monkeypatch):
    frame, errors, _ = screen
    po, assembly = shop
    child, _ = _assembly_components(assembly)
    frame.open_po_line(po.entity_id, po.line_items[0].entity_id)
    frame._due_date_overrides[(child.entity_id,)] = "2026-11-18"
    frame._refresh_job_tree()
    frame.po_lookup_var.set("another PO")
    assert not frame._selection_valid
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: False)
    assert not frame._load_purchase_order_for_review(po.entity_id, po.line_items[1].entity_id)
    assert frame._review_line_id == po.line_items[0].entity_id
    assert frame._selection_valid and frame.save_button.instate(["!disabled"])
    original_save = po_review.save_reviewed

    def fail(*args, **kwargs):
        raise database.DatabaseError("Database is busy")

    monkeypatch.setattr(po_review, "save_reviewed", fail)
    frame._save_selected()
    assert errors[-1][1] == "Database is busy"
    assert frame.has_unsaved_changes() and frame.save_button.instate(["!disabled"])
    assert not JobStore.list_summaries()
    monkeypatch.setattr(po_review, "save_reviewed", original_save)
    frame._save_selected()
    assert not frame.has_unsaved_changes()
    assert JobStore.children(frame.job.entity_id)[0].due_date == "2026-11-18"
