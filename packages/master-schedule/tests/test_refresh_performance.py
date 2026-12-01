"""Synthetic query-count checks; never open the selected business database."""

from contextlib import contextmanager
from time import perf_counter

from master_schedule import board_store, persistence
from master_schedule.board_store import BoardStore
from master_schedule.board_view import ShopBoard
from master_schedule.persistence import ScheduleStore
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database


def test_refresh_query_counts(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    path = database.create_database_file(tmp_path / "synthetic.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    build = PartBuild(part_number="SYNTHETIC", operation_lines=[
        OperationLine("Turn", "First pass", 2), OperationLine("Mill", "Flats", 3),
        OperationLine("Turn", "Finish", 1),
    ])
    PartBuildStore.save(build)
    po = PurchaseOrder(customer="Synthetic", po_number="PERF")
    for _ in range(100):
        po.add_line_item("SYNTHETIC", "", 10, "2026-12-01", build.entity_id)
    PurchaseOrderStore.save(po)
    # Twice: on a brand-new file the first refresh creates schemas, and that DDL makes every
    # module's setup check once more (see qms_common.database.schema_setup).
    ScheduleStore.load_rows()
    ScheduleStore.load_rows()
    statements = []
    connections = []
    original = database.open_connection

    @contextmanager
    def tracked(*args, **kwargs):
        with original(*args, **kwargs) as connection:
            connections.append(connection)
            connection.set_trace_callback(statements.append)
            yield connection

    monkeypatch.setattr(persistence, "open_connection", tracked)
    # Catch legacy per-customer lookups as well as the primary schedule connection.
    monkeypatch.setattr("customer_registry.persistence.open_connection", tracked)
    started = perf_counter()
    rows = ScheduleStore.load_rows()
    schedule_count, schedule_connections = len(statements), len(connections)
    schedule_time = perf_counter() - started
    statements.clear()
    connections.clear()
    started = perf_counter()
    stages, cards = BoardStore.load(rows)
    board_time = perf_counter() - started
    print(f"\n100 lines: schedule {schedule_count} SQL / {schedule_connections} connections / "
          f"{schedule_time:.3f}s; board {len(statements)} SQL / {len(connections)} connections / {board_time:.3f}s")
    assert len(cards) == 100
    assert [step.station for step in cards[0].steps] == ["Lathe", "Mill", "Lathe"]
    assert "Mill" in stages
    assert schedule_connections == 1
    assert schedule_count < 40
    assert len(statements) < 180

    # Scaling beyond a parameter batch must not restore per-card database reads.
    po.line_items.clear()
    for _ in range(450):
        po.add_line_item("SYNTHETIC", "", 10, "2026-12-01", build.entity_id)
    PurchaseOrderStore.save(po)
    rows = ScheduleStore.load_rows()
    statements.clear()
    stages, cards = BoardStore.load(rows)
    assert len(cards) == 450
    assert len(statements) < 190
    with original() as connection:
        for card in (cards[0], cards[-1]):
            source, steps, warning = board_store._source(connection, card.row.line_id)
            assert (card.source, card.steps) == (source, steps)
            assert not warning


def test_board_filtering_reuses_snapshot_until_explicit_refresh(tmp_path, monkeypatch):
    import tkinter as tk
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "test.sqlite3"))
    po = PurchaseOrder(customer="Synthetic", po_number="FILTER")
    po.add_line_item("ONE", "", 1, "2026-12-01")
    po.add_line_item("TWO", "", 1, "2026-12-01")
    PurchaseOrderStore.save(po)
    rows = ScheduleStore.load_rows()
    original = BoardStore.load_state
    reads = []

    def tracked(rows):
        reads.append(len(rows))
        return original(rows)
    monkeypatch.setattr(BoardStore, "load_state", tracked)
    root = tk.Tk()
    root.withdraw()
    try:
        board = ShopBoard(root, lambda: None, lambda row: None)
        board.set_rows(rows[:1], reload=False, source_rows=rows)
        assert reads == [2] and len(board.cards) == 1
        board.set_rows([], reload=False, source_rows=rows)
        board.set_rows(rows, reload=False, source_rows=rows)
        assert reads == [2] and len(board.cards) == 2
        board.invalidate()
        board.set_rows(rows, reload=False, source_rows=rows)
        assert reads == [2, 2]
        board.set_rows(rows)
        assert reads == [2, 2, 2]
    finally:
        root.destroy()


def test_nested_assembly_refresh_uses_bulk_reads(tmp_path, monkeypatch):
    from job_traveler.persistence import save_job_tree
    from job_traveler.traveler_factory import build_job_tree

    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "assembly-perf.sqlite3"))
    leaf = PartBuild(part_number="SYNTH-INSERT", operation_lines=[OperationLine("Turn", "Insert", 1)])
    PartBuildStore.save(leaf)
    component_step = OperationLine(op_type="Sub Component", description="Fit insert")
    component = PartBuild(
        part_number="SYNTH-HOUSING",
        operation_lines=[OperationLine("Mill", "Housing", 2), component_step],
        expense_lines=[ExpenseLine(name="Insert", component_build_id=leaf.entity_id,
                                  component_quantity=3, linked_operation_id=component_step.entity_id)],
    )
    PartBuildStore.save(component)
    assembly_step = OperationLine(op_type="Sub Component", description="Fit housing")
    assembly = PartBuild(
        part_number="SYNTH-UNIT",
        operation_lines=[OperationLine("Assembly", "Fit", 1, work_center="Inspection"), assembly_step],
        expense_lines=[ExpenseLine(name="Housing", component_build_id=component.entity_id,
                                  component_quantity=2, linked_operation_id=assembly_step.entity_id)],
    )
    PartBuildStore.save(assembly)
    po = PurchaseOrder(customer="Synthetic", po_number="ASSEMBLY-PERF")
    for _ in range(150):
        po.add_line_item(assembly.part_number, "", 10, "2026-12-20", assembly.entity_id)
    PurchaseOrderStore.save(po)
    for line in po.line_items:
        save_job_tree(build_job_tree(
            assembly, line.quantity, line.due_date, po.customer, po.po_number, po.entity_id, line.entity_id,
        ))
    ScheduleStore.load_rows(include_components=True)
    ScheduleStore.load_rows(include_components=True)
    statements, connections = [], []
    original = database.open_connection

    @contextmanager
    def tracked(*args, **kwargs):
        with original(*args, **kwargs) as connection:
            connections.append(connection)
            connection.set_trace_callback(statements.append)
            yield connection

    monkeypatch.setattr(persistence, "open_connection", tracked)
    rows = ScheduleStore.load_rows(include_components=True)
    schedule_count = len(statements)
    assert len(rows) == 450 and schedule_count < 40 and len(connections) == 1
    assert all(not row.traveler_out_of_sync for row in rows)
    assert len({row.job_id for row in rows}) == 450
    statements.clear()
    connections.clear()
    cards = BoardStore.load(rows)[1]
    assert len(cards) == 450 and len(connections) == 1
    assert len(statements) < 190
    assert all(card.can_advance and not card.warning for card in cards)
    print(f"\n450 assembly jobs: schedule {schedule_count} SQL; board {len(statements)} SQL; one connection each")
