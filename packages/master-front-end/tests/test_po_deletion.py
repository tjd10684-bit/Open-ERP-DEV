import tkinter as tk

import pytest

from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from master_schedule.persistence import ensure_schema as ensure_schedule_schema
from po_builder import deletion
from po_builder.persistence import OrderAction, PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database
from qms_common.database import create_database_file, open_connection
from qms_common.document_store import DocumentRootRegistry, setup_document_root
from qms_common.record_folders import JOB, PURCHASE_ORDER, ensure_record_folder, set_record_folder

ACTION = OrderAction("E1", "Employee One", "Duplicate entry", "DELETE")


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "delete.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    monkeypatch.setattr(deletion, "create_recovery_snapshot", lambda _target: tmp_path / "snapshot.sqlite3")
    with open_connection() as connection:
        ensure_schedule_schema(connection)
    return path


def saved_order(number="79549"):
    order = PurchaseOrder(po_number=number, customer="SAMPLETON MATERIALS")
    order.add_line_item("SMT410120", "B", 6, "2026-11-13")
    PurchaseOrderStore.save(order)
    return order


def make_job(order):
    from job_traveler import po_review
    from part_builder.part_model import PartBuild
    from part_builder.persistence import PartBuildStore

    line = order.line_items[0]
    build = PartBuild(customer=order.customer, part_number=line.part_number, revision=line.revision)
    PartBuildStore.save(build)
    line.part_build_id = build.entity_id
    PurchaseOrderStore.save(order)
    return po_review.save_reviewed(order.entity_id, line.entity_id,
                                   reviewed_version=po_review.source_version(order.entity_id, line.entity_id))


def count(sql, *values):
    with open_connection() as connection:
        return connection.execute(sql, values).fetchone()[0]


def test_delete_removes_the_po_and_everything_made_only_from_it(selected_database, tmp_path):
    order, keep = saved_order(), saved_order("78549")
    job, traveler = make_job(order)
    line_id = order.line_items[0].entity_id
    with open_connection() as connection:
        connection.execute("INSERT INTO shop_board_cards VALUES (?, 'Outsource', 1, 'test', 'now')", (line_id,))
        connection.execute("INSERT INTO shop_board_steps VALUES (?, 0, 'Saw', 'op', 'cut', 1, 0, 10)", (line_id,))
        connection.execute("INSERT INTO shop_board_assignments VALUES (?, 0, 'machine')", (line_id,))
        connection.execute("INSERT INTO shop_board_events (line_id, happened_at, action, detail)"
                           " VALUES (?, 'now', 'move', '')", (line_id,))
        connection.execute("INSERT INTO master_schedule_line_notes VALUES (?, '', 'note', 'now')", (line_id,))
    PurchaseOrderStore.set_line_closed(line_id, True)
    set_record_folder(PURCHASE_ORDER, order.entity_id, "ORDERS/PO 79549")
    set_record_folder(JOB, job.entity_id, "ORDERS/PO 79549/JOB")

    blockers, version = deletion.references(order.entity_id)
    assert blockers == []
    snapshot, folder = deletion.delete_order(order.entity_id, version, ACTION)

    assert snapshot == tmp_path / "snapshot.sqlite3" and folder == "ORDERS/PO 79549"
    assert PurchaseOrderStore.load(order.entity_id) is None
    assert PurchaseOrderStore.load(keep.entity_id) is not None
    for table, column, value in (
        ("purchase_order_line_items", "purchase_order_id", order.entity_id),
        ("jobs", "id", job.entity_id), ("job_travelers", "id", traveler.entity_id),
        ("job_traveler_operation_steps", "traveler_id", traveler.entity_id),
        ("shop_board_cards", "line_id", line_id), ("shop_board_steps", "line_id", line_id),
        ("shop_board_events", "line_id", line_id), ("shop_board_assignments", "line_id", line_id),
        ("master_schedule_line_notes", "purchase_order_line_item_id", line_id),
        ("purchase_order_line_closures", "purchase_order_line_item_id", line_id),
        ("record_folders", "record_id", order.entity_id), ("record_folders", "record_id", job.entity_id),
    ):
        assert count(f"SELECT COUNT(*) FROM {table} WHERE {column}=?", value) == 0, table


def test_invoiced_po_and_blanket_with_releases_are_refused(selected_database):
    order = saved_order()
    invoice = Invoice(customer=order.customer, customer_po_number="79549",
                      purchase_order_id=order.entity_id, invoice_number="SMT261101-2")
    invoice.add_line_item(order.line_items[0].entity_id, "SMT410120", "B", 6, 10)
    InvoiceStore.save(invoice)
    blockers, version = deletion.references(order.entity_id)
    assert blockers == ["Invoice SMT261101-2"]
    with pytest.raises(ValueError, match="SMT261101-2"):
        deletion.delete_order(order.entity_id, version, ACTION)

    blanket = PurchaseOrder(po_number="BL-1", customer="Acme", order_type="Blanket")
    blanket.add_line_item("PART", "A", 100, "2027-01-01")
    PurchaseOrderStore.save(blanket)
    release = PurchaseOrder(po_number="REL-1", customer="Acme", order_type="Release",
                            blanket_order_id=blanket.entity_id)
    release.add_line_item("PART", "A", 10, "2026-11-01")
    PurchaseOrderStore.save(release)
    assert deletion.references(blanket.entity_id)[0] == ["Release REL-1-R01"]
    assert count("SELECT COUNT(*) FROM purchase_orders") == 3


def test_cancellation_hold_stops_traveler_and_stale_board_actions_without_removing_records(selected_database):
    from job_traveler import po_review
    from job_traveler.persistence import JobStore, JobTravelerStore
    from master_schedule.board_store import BoardStore
    from master_schedule.persistence import ScheduleStore

    order = saved_order()
    job, traveler = make_job(order)
    line_id = order.line_items[0].entity_id
    _, (stale_card,) = BoardStore.load(ScheduleStore.load_rows())
    _, version = deletion.references(order.entity_id)
    action = OrderAction("E1", "Employee One", "Customer withdrew the order", "CANCEL")
    pending = PurchaseOrderStore.cancel_line(order.entity_id, line_id, version, action)
    assert pending.action == "cancellation_pending"
    assert "Linked job or traveler" in pending.review_reasons
    assert BoardStore.load(ScheduleStore.load_rows())[1] == []
    with pytest.raises(ValueError, match="cancellation hold"):
        BoardStore.relocate(stale_card, "Delivered")
    with pytest.raises(ValueError, match="cancellation hold"):
        po_review.require_current(traveler.entity_id)
    with pytest.raises(ValueError, match="cancellation hold"):
        JobStore.save(job)
    assert JobStore.load(job.entity_id) is not None
    assert JobTravelerStore.load(traveler.entity_id) is not None
    with pytest.raises(ValueError, match="Recorded customer cancellation"):
        deletion.delete_order(order.entity_id, deletion.references(order.entity_id)[1], ACTION)


def test_po_saved_elsewhere_after_confirming_is_not_deleted(selected_database):
    order = saved_order()
    _, version = deletion.references(order.entity_id)
    with open_connection() as connection:
        connection.execute("UPDATE purchase_orders SET updated_at='later' WHERE id=?", (order.entity_id,))
    with pytest.raises(ValueError, match="changed on another computer"):
        deletion.delete_order(order.entity_id, version, ACTION)
    assert PurchaseOrderStore.load(order.entity_id) is not None


@pytest.mark.parametrize("delete_whole_order", [False, True])
def test_assembly_removal_cleans_component_board_notes_and_links_not_files(
    selected_database, tmp_path, delete_whole_order,
):
    from job_traveler import po_review
    from job_traveler.persistence import JobStore
    from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
    from part_builder.persistence import PartBuildStore

    order = saved_order()
    component = PartBuild(part_number="CAP-100", expense_lines=[
        ExpenseLine(name="Fasteners", package_quantity=10, assembly_quantity=2, cost_per_package=1),
    ])
    PartBuildStore.save(component)
    step = OperationLine(op_type="Sub Component", description="Fit cap")
    line = order.line_items[0]
    assembly = PartBuild(part_number=line.part_number, revision=line.revision, operation_lines=[step],
                         expense_lines=[ExpenseLine(
                             name="Cap", component_build_id=component.entity_id, component_quantity=2,
                             linked_operation_id=step.entity_id,
                         )])
    PartBuildStore.save(assembly)
    line.part_build_id = assembly.entity_id
    PurchaseOrderStore.save(order)
    job, traveler = po_review.save_reviewed(
        order.entity_id, line.entity_id, reviewed_version=po_review.source_version(order.entity_id, line.entity_id),
    )
    child = JobStore.children(job.entity_id)[0]
    document_root = setup_document_root(
        tmp_path / "documents", database_path=selected_database,
        registry=DocumentRootRegistry(tmp_path / "document-roots.json"),
    )
    child_folder = ensure_record_folder(document_root, JOB, child.entity_id, "COMPONENT FILES")
    preserved = child_folder / "component-document.txt"
    preserved.write_text("Keep the existing inspection and traveler documents.", encoding="utf-8")
    with open_connection() as connection:
        connection.execute("INSERT INTO shop_board_cards VALUES (?, 'Complete', 1, 'test', 'now')", (child.entity_id,))
        connection.execute("INSERT INTO shop_board_steps VALUES (?, 0, 'Saw', 'op', 'cut', 1, 1, 1)", (child.entity_id,))
        connection.execute("INSERT INTO shop_board_events(line_id,happened_at,action,detail) VALUES (?, 'now','finish','')",
                           (child.entity_id,))
        connection.execute("INSERT INTO master_schedule_line_notes VALUES (?, '', 'component note', 'now')",
                           (child.entity_id,))
    if delete_whole_order:
        _, version = deletion.references(order.entity_id)
        deletion.delete_order(order.entity_id, version, ACTION)
        assert PurchaseOrderStore.load(order.entity_id) is None
    else:
        assembly.operation_lines.clear()
        assembly.expense_lines.clear()
        PartBuildStore.save(assembly)
        version = po_review.source_version(order.entity_id, line.entity_id)
        with pytest.raises(ValueError, match="Confirm removal"):
            po_review.save_reviewed(order.entity_id, line.entity_id, traveler.entity_id, reviewed_version=version)
        assert JobStore.load(child.entity_id) is not None
        po_review.save_reviewed(order.entity_id, line.entity_id, traveler.entity_id,
                                reviewed_version=version, allow_component_removal=True)
        assert JobStore.load(job.entity_id) is not None
    assert JobStore.load(child.entity_id) is None
    assert preserved.read_text(encoding="utf-8") == "Keep the existing inspection and traveler documents."
    for table, key in (
        ("shop_board_cards", "line_id"), ("shop_board_steps", "line_id"), ("shop_board_events", "line_id"),
        ("master_schedule_line_notes", "purchase_order_line_item_id"), ("record_folders", "record_id"),
        ("job_purchased_component_requirements", "parent_job_id"),
    ):
        assert count(f"SELECT COUNT(*) FROM {table} WHERE {key}=?", child.entity_id) == 0


def test_menu_item_follows_open_po_and_gui_flow_deletes(selected_database, monkeypatch):
    from po_builder import gui
    from po_builder.app import add_menu, build_content

    order = saved_order()
    root = tk.Tk()
    root.withdraw()
    try:
        frame = build_content(root)
        menu_bar = tk.Menu(root)
        add_menu(menu_bar, root, frame)
        menu = root.nametowidget(menu_bar.entrycget("PO Builder", "menu"))
        menu.tk.call(menu.cget("postcommand"))
        assert menu.entrycget("Delete PO...", "state") == "disabled"

        frame.open_po_id(order.entity_id)
        menu.tk.call(menu.cget("postcommand"))
        assert menu.entrycget("Delete PO...", "state") == "normal"

        shown = []
        monkeypatch.setattr(gui.messagebox, "showinfo", lambda *args, **kwargs: shown.append(args))
        from types import SimpleNamespace

        monkeypatch.setattr(gui, "signed_in_employee", lambda _: SimpleNamespace(employee_id="E1", name="Employee One"))
        monkeypatch.setattr(gui.messagebox, "showerror", lambda *args, **kwargs: shown.append(args))
        typed = iter(["Duplicate", "delete", "Duplicate", "DELETE"])
        monkeypatch.setattr(gui.simpledialog, "askstring", lambda *args, **kwargs: next(typed))
        frame.delete_po()
        assert PurchaseOrderStore.load(order.entity_id) is not None

        frame.delete_po()
        assert PurchaseOrderStore.load(order.entity_id) is None
        assert frame.current_po_id is None and not frame.has_unsaved_changes()
        assert shown and shown[-1][0] == "PO Deleted"
    finally:
        root.destroy()
