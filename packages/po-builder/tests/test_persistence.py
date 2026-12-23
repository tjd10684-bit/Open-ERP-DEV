import pytest

from qms_common import database as suite_database
from qms_common.database import create_database_file

from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", path)
    return path


def test_closing_lines_survives_po_resave_and_hides_fully_closed_pos(selected_database):
    po = PurchaseOrder(po_number="100", customer="Acme")
    first = po.add_line_item("P1", "A", 5, "2026-10-01")
    second = po.add_line_item("P2", "A", 5, "2026-10-01")
    PurchaseOrderStore.save(po)
    empty = PurchaseOrder(po_number="200", customer="Acme")
    PurchaseOrderStore.save(empty)

    PurchaseOrderStore.set_line_closed(first.entity_id, True)
    PurchaseOrderStore.set_line_closed(first.entity_id, True)
    PurchaseOrderStore.save(PurchaseOrderStore.load(po.entity_id))

    assert PurchaseOrderStore.closed_line_ids() == {first.entity_id}
    open_numbers = {row["po_number"] for row in PurchaseOrderStore.list_summaries(exclude_fully_closed=True)}
    assert open_numbers == {"100", "200"}

    PurchaseOrderStore.set_line_closed(second.entity_id, True)
    open_numbers = {row["po_number"] for row in PurchaseOrderStore.list_summaries(exclude_fully_closed=True)}
    assert open_numbers == {"200"}
    assert len(PurchaseOrderStore.list_summaries()) == 2

    PurchaseOrderStore.set_line_closed(second.entity_id, False)
    assert PurchaseOrderStore.closed_line_ids() == {first.entity_id}


def test_newest_id_returns_the_most_recently_created_po(selected_database):
    assert PurchaseOrderStore.newest_id() is None
    first = PurchaseOrder(po_number="500", customer="Acme")
    PurchaseOrderStore.save(first)
    internal = PurchaseOrder(po_number="INT261002-01", customer="Acme")
    PurchaseOrderStore.save(internal)

    assert PurchaseOrderStore.newest_id() == internal.entity_id
    assert PurchaseOrderStore.newest_id(exclude_prefix="INT") == first.entity_id

    second = PurchaseOrder(po_number="100", customer="Acme")
    PurchaseOrderStore.save(second)
    PurchaseOrderStore.save(PurchaseOrderStore.load(first.entity_id))  # re-saving isn't "newer"
    assert PurchaseOrderStore.newest_id(exclude_prefix="INT") == second.entity_id


def test_newest_id_follows_save_order_within_one_clock_tick(selected_database, monkeypatch):
    from datetime import datetime, timezone
    from po_builder import persistence

    class SameClockTick(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(persistence, "datetime", SameClockTick)
    # Their ids sort opposite to save order, so a timestamp tie would pick the older PO.
    older = PurchaseOrder(po_number="100", customer="Acme", entity_id="ffffffff-ffff-4fff-bfff-ffffffffffff")
    newer = PurchaseOrder(po_number="200", customer="Acme", entity_id="00000000-0000-4000-8000-000000000000")
    PurchaseOrderStore.save(older)
    PurchaseOrderStore.save(newer)
    PurchaseOrderStore.save(PurchaseOrderStore.load(older.entity_id))
    assert PurchaseOrderStore.newest_id() == newer.entity_id


def test_newest_id_can_skip_fully_closed_orders(selected_database):
    older = PurchaseOrder(po_number="100", customer="Acme")
    older.add_line_item("PART", "A", 5, "2027-01-01")
    PurchaseOrderStore.save(older)
    newer = PurchaseOrder(po_number="200", customer="Acme")
    newer.add_line_item("PART", "A", 5, "2027-01-01")
    second_line = newer.add_line_item("PART", "B", 5, "2027-01-01")
    PurchaseOrderStore.save(newer)
    empty = PurchaseOrder(po_number="300", customer="Acme")
    PurchaseOrderStore.save(empty)

    assert PurchaseOrderStore.newest_id(exclude_fully_closed=True) == empty.entity_id
    PurchaseOrderStore.set_line_closed(newer.line_items[0].entity_id, True)
    PurchaseOrderStore.set_line_closed(second_line.entity_id, True)
    PurchaseOrderStore.save(empty)
    PurchaseOrderStore.set_line_closed(older.line_items[0].entity_id, True)
    assert PurchaseOrderStore.newest_id() == empty.entity_id
    # A PO with no lines counts as open, as in the pickers; closed ones are skipped.
    assert PurchaseOrderStore.newest_id(exclude_fully_closed=True) == empty.entity_id
    PurchaseOrderStore.set_line_closed(newer.line_items[0].entity_id, False)
    only_closed = PurchaseOrderStore.newest_id(exclude_prefix="3", exclude_fully_closed=True)
    assert only_closed == newer.entity_id


def blanket_order(number="78051"):
    order = PurchaseOrder(po_number=number, customer="Acme", order_type="Blanket")
    order.add_line_item("PART", "A", 100, "2027-01-01")
    PurchaseOrderStore.save(order)
    return order


def release_order(parent, due="2026-11-01"):
    order = PurchaseOrder(po_number=parent.po_number, customer=parent.customer,
                          order_type="Release", blanket_order_id=parent.entity_id)
    order.add_line_item("PART", "A", 10, due)
    PurchaseOrderStore.save(order)
    return order


def test_line_summaries_match_loaded_orders_with_one_connection(selected_database, monkeypatch):
    from contextlib import contextmanager
    from po_builder import persistence

    parent = blanket_order()
    release = release_order(parent)
    standard = PurchaseOrder(po_number="78051", customer="Acme")
    first = standard.add_line_item("PART", "A", 4, "2026-11-01")
    standard.add_line_item("PART", "A", 7, "2026-11-02")
    PurchaseOrderStore.save(standard)
    duplicate = PurchaseOrder(po_number="78051", customer="Acme")
    duplicate.add_line_item("OTHER", "", 3, "2026-11-03")
    PurchaseOrderStore.save(duplicate)
    blank = PurchaseOrder(po_number="TEMP", customer="Acme")
    blank.add_line_item("BLANK", "", 1, "2026-11-04")
    PurchaseOrderStore.save(blank)
    PurchaseOrderStore.set_line_closed(first.entity_id, True)
    with suite_database.open_connection() as connection:
        connection.execute("UPDATE purchase_orders SET po_number='' WHERE id=?", (blank.entity_id,))
        connection.execute("UPDATE purchase_order_line_items SET position=position+10 WHERE purchase_order_id=?",
                           (standard.entity_id,))
        connection.execute("UPDATE purchase_orders SET po_number='PARENT-NEW' WHERE id=?", (parent.entity_id,))
    closed = PurchaseOrderStore.closed_line_ids()
    expected = []
    for summary in PurchaseOrderStore.list_summaries(exclude_blankets=True):
        order = PurchaseOrderStore.load(summary["id"])
        for position, line in enumerate(order.line_items, 1):
            expected.append({
                "order_id": order.entity_id, "line_id": line.entity_id, "display_number": order.display_number,
                "customer": order.customer, "part_number": line.part_number, "revision": line.revision,
                "quantity": line.quantity, "position": position, "closed": line.entity_id in closed,
            })
    assert any(row["display_number"] == "PARENT-NEW-R01" for row in expected)
    assert any(row["display_number"] == "" for row in expected)
    assert len(expected) == 5

    calls = []
    real_open = persistence.open_connection

    @contextmanager
    def counting_connection(*args, **kwargs):
        calls.append(1)
        with real_open(*args, **kwargs) as connection:
            yield connection

    monkeypatch.setattr(persistence, "open_connection", counting_connection)
    actual = PurchaseOrderStore.list_line_summaries()
    assert {row["line_id"]: row for row in actual} == {row["line_id"]: row for row in expected}
    assert len(calls) == 1
    assert release.line_items[0].entity_id in {row["line_id"] for row in actual}
    with suite_database.open_connection() as connection:
        connection.execute("UPDATE purchase_orders SET po_number='' WHERE id=?", (parent.entity_id,))
    fallback = {row["line_id"]: row for row in PurchaseOrderStore.list_line_summaries()}
    assert fallback[release.line_items[0].entity_id]["display_number"] == "78051-R01"


def test_release_numbers_are_per_blanket_permanent_and_not_reused(selected_database):
    from qms_common.database import open_connection

    parent = blanket_order()
    first = release_order(parent, "2026-12-01")
    second = release_order(parent, "2026-11-01")
    other = release_order(blanket_order("78101"))
    assert (first.release_number, second.release_number, other.release_number) == (1, 2, 1)
    assert parent.display_number == "78051 - Blanket"
    assert first.po_number == second.po_number == "78051"
    assert first.display_number == "78051-R01"
    identity, line_identity = first.entity_id, first.line_items[0].entity_id
    first.release_number = 99  # Editor/draft values cannot renumber a saved release.
    first.line_items[0].due_date = "2026-10-01"
    first.line_items[0].quantity = 12
    PurchaseOrderStore.save(first)
    assert first.release_number == 1
    assert (first.entity_id, first.line_items[0].entity_id) == (identity, line_identity)
    PurchaseOrderStore.save(parent)  # Saving the parent must preserve its counter.
    with open_connection() as connection:
        connection.execute("DELETE FROM purchase_orders WHERE id=?", (second.entity_id,))
    third = release_order(parent)
    assert third.release_number == 3
    assert PurchaseOrderStore.load(first.entity_id).display_number == "78051-R01"
    summaries = {row["id"]: row for row in PurchaseOrderStore.list_summaries()}
    assert summaries[first.entity_id]["display_number"] == "78051-R01"
    assert summaries[parent.entity_id]["display_number"] == "78051 - Blanket"


def test_failed_release_does_not_consume_number_and_new_copy_gets_new_number(selected_database):
    parent = blanket_order()
    first = release_order(parent)
    bad = PurchaseOrder(customer="Acme", po_number="78051", order_type="Release",
                        blanket_order_id=parent.entity_id)
    bad.add_line_item("PART", "A", 1000, "2026-11-01")
    with pytest.raises(ValueError, match="exceeds"):
        PurchaseOrderStore.save(bad)
    assert bad.release_number == 0
    second = release_order(parent)
    assert second.release_number == 2
    original_id = first.entity_id
    PurchaseOrderStore.save(first, as_new=True)
    assert first.entity_id != original_id and first.release_number == 3


@pytest.mark.parametrize("change", ["parent", "type"])
def test_numbered_release_cannot_change_parent_or_type(selected_database, change):
    parent = blanket_order()
    order = release_order(parent)
    if change == "parent":
        order.blanket_order_id = blanket_order("78101").entity_id
    else:
        order.order_type = "Standard"
        order.blanket_order_id = ""
    with pytest.raises(ValueError, match="numbered Release"):
        PurchaseOrderStore.save(order)
    saved = PurchaseOrderStore.load(order.entity_id)
    assert saved.order_type == "Release" and saved.blanket_order_id == parent.entity_id
    assert saved.release_number == 1


def test_legacy_migration_numbers_by_earliest_due_date_without_changing_old_fields(selected_database):
    from qms_common.database import open_connection
    from po_builder.persistence import ensure_schema, migrate_release_numbers

    parent = blanket_order()
    late = release_order(parent, "2026-12-01")
    early = release_order(parent, "2026-09-18")
    middle = release_order(parent, "2026-10-02")
    with open_connection() as connection:
        connection.execute("DROP INDEX purchase_order_release_number_idx")
        connection.execute("ALTER TABLE purchase_orders DROP COLUMN release_number")
        connection.execute("ALTER TABLE purchase_orders DROP COLUMN release_counter")
        old_columns = [row["name"] for row in connection.execute("PRAGMA table_info(purchase_orders)")]
        old = [tuple(row) for row in connection.execute("SELECT * FROM purchase_orders ORDER BY id")]
        lines = [tuple(row) for row in connection.execute("SELECT * FROM purchase_order_line_items ORDER BY id")]
        ensure_schema(connection)
        select = ",".join(old_columns)
        assert [tuple(row) for row in connection.execute(f"SELECT {select} FROM purchase_orders ORDER BY id")] == old
        assert [tuple(row) for row in connection.execute("SELECT * FROM purchase_order_line_items ORDER BY id")] == lines
        once = [tuple(row) for row in connection.execute("SELECT * FROM purchase_orders ORDER BY id")]
        migrate_release_numbers(connection)
        assert [tuple(row) for row in connection.execute("SELECT * FROM purchase_orders ORDER BY id")] == once
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
    assert PurchaseOrderStore.load(early.entity_id).display_number == "78051-R01"
    assert PurchaseOrderStore.load(middle.entity_id).display_number == "78051-R02"
    assert PurchaseOrderStore.load(late.entity_id).display_number == "78051-R03"
    assert release_order(parent).release_number == 4


def test_release_number_database_constraint_rejects_duplicate_sequence(selected_database):
    from qms_common.database import DatabaseError, open_connection

    parent = blanket_order()
    first, second = release_order(parent), release_order(parent)
    with pytest.raises(DatabaseError):
        with open_connection() as connection:
            connection.execute("UPDATE purchase_orders SET release_number=? WHERE id=?",
                               (first.release_number, second.entity_id))
    assert PurchaseOrderStore.load(second.entity_id).release_number == 2


def test_concurrent_release_saves_allocate_distinct_numbers(selected_database):
    from concurrent.futures import ThreadPoolExecutor

    parent = blanket_order()
    with ThreadPoolExecutor(max_workers=4) as workers:
        numbers = list(workers.map(lambda _: release_order(parent).release_number, range(4)))
    assert sorted(numbers) == [1, 2, 3, 4]


def test_failed_line_write_rolls_back_release_counter(selected_database):
    from qms_common.database import DatabaseError

    parent = blanket_order()
    invalid = PurchaseOrder(customer=parent.customer, po_number=parent.po_number,
                            order_type="Release", blanket_order_id=parent.entity_id)
    invalid.add_line_item("PART", "A", 0, "2026-11-01")
    with pytest.raises(DatabaseError):
        PurchaseOrderStore.save(invalid)
    assert invalid.release_number == 0
    assert PurchaseOrderStore.load(invalid.entity_id) is None
    assert release_order(parent).release_number == 1


def test_saving_a_po_without_a_line_a_job_uses_is_refused(selected_database):
    from qms_common.database import open_connection

    po = PurchaseOrder(po_number="300", customer="Acme")
    used = po.add_line_item("P1", "A", 5, "2026-10-01")
    spare = po.add_line_item("P2", "A", 5, "2026-10-01")
    PurchaseOrderStore.save(po)
    with open_connection() as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, purchase_order_line_item_id TEXT)"
        )
        connection.execute("INSERT INTO jobs VALUES ('J1', ?)", (used.entity_id,))

    assert PurchaseOrderStore.line_usage([used.entity_id, spare.entity_id]) == {used.entity_id: "a Job"}
    stale = PurchaseOrderStore.load(po.entity_id)
    stale.line_items = [line for line in stale.line_items if line.entity_id != used.entity_id]
    with pytest.raises(ValueError, match="P1 Rev A"):
        PurchaseOrderStore.save(stale)
    assert [line.entity_id for line in PurchaseOrderStore.load(po.entity_id).line_items] == [
        used.entity_id, spare.entity_id
    ]

    unused_removed = PurchaseOrderStore.load(po.entity_id)
    unused_removed.line_items = [line for line in unused_removed.line_items if line.entity_id != spare.entity_id]
    PurchaseOrderStore.save(unused_removed)
    assert [line.entity_id for line in PurchaseOrderStore.load(po.entity_id).line_items] == [used.entity_id]


def test_quantity_changes_are_all_or_nothing_and_respect_billing_and_cancellations(selected_database):
    from qms_common.database import open_connection

    from po_builder import deletion
    from po_builder.persistence import OrderAction, QuantityChange

    po = PurchaseOrder(po_number="400", customer="Acme")
    billed = po.add_line_item("P1", "A", 10, "2026-10-01", unit_price=2.5)
    other = po.add_line_item("P2", "A", 20, "2026-10-01")
    held = po.add_line_item("P3", "A", 5, "2026-10-01")
    PurchaseOrderStore.save(po)
    stale = PurchaseOrderStore.load(po.entity_id)
    with open_connection() as connection:
        connection.execute("CREATE TABLE invoice_line_items "
                           "(purchase_order_line_item_id TEXT, quantity_invoiced INTEGER, quantity_shipped INTEGER)")
        connection.execute("INSERT INTO invoice_line_items VALUES (?, 4, 6)", (billed.entity_id,))
    _, version = deletion.references(po.entity_id)
    PurchaseOrderStore.cancel_line(po.entity_id, held.entity_id, version,
                                   OrderAction("E1", "Employee One", "Withdrawn", "CANCEL"))

    def change(line, old, new):
        return line.entity_id, QuantityChange(old, new, "E1", "Employee One", ["revised-po.pdf"])

    with pytest.raises(ValueError, match="P1 Rev A has 6 already shipped or invoiced, so its quantity can't go below 6"):
        PurchaseOrderStore.change_quantities(po.entity_id, [change(other, 20, 25), change(billed, 10, 5)])
    with pytest.raises(ValueError, match="Reopen the PO"):
        PurchaseOrderStore.change_quantities(po.entity_id, [change(other, 20, 25), change(billed, 9, 12)])
    with pytest.raises(ValueError, match="P3 Rev A is on cancellation hold or has been cancelled"):
        PurchaseOrderStore.change_quantities(po.entity_id, [change(held, 5, 3)])
    assert [line.quantity for line in PurchaseOrderStore.load(po.entity_id).line_items] == [10, 20, 5]

    PurchaseOrderStore.change_quantities(po.entity_id, [change(billed, 10, 6), change(other, 20, 25)])
    saved = PurchaseOrderStore.load(po.entity_id)
    assert [(line.quantity, line.unit_price) for line in saved.line_items] == [(6, 2.5), (25, None), (5, None)]
    entry, = PurchaseOrderStore.quantity_history(po.entity_id, billed.entity_id)
    assert (entry.old_quantity, entry.new_quantity, entry.employee_name, entry.documents) == (
        10, 6, "Employee One", ["revised-po.pdf"])
    assert PurchaseOrderStore.line_usage([other.entity_id]) == {other.entity_id: "quantity history"}
    with pytest.raises(ValueError, match="recorded quantity change"):
        PurchaseOrderStore.save(stale)
    PurchaseOrderStore.save(saved)
    assert [line.quantity for line in PurchaseOrderStore.load(po.entity_id).line_items] == [6, 25, 5]


def test_quantity_changes_keep_blanket_and_release_limits(selected_database):
    from po_builder.persistence import QuantityChange

    parent = blanket_order()
    release = release_order(parent)

    def change(order, old, new):
        return [(order.line_items[0].entity_id, QuantityChange(old, new, "E1", "", []))]

    with pytest.raises(ValueError, match="exceeds the remaining Blanket quantity"):
        PurchaseOrderStore.change_quantities(release.entity_id, change(release, 10, 101))
    with pytest.raises(ValueError, match="cannot fall below linked releases"):
        PurchaseOrderStore.change_quantities(parent.entity_id, change(parent, 100, 9))
    PurchaseOrderStore.change_quantities(release.entity_id, change(release, 10, 100))
    PurchaseOrderStore.change_quantities(parent.entity_id, change(parent, 100, 120))
    assert [PurchaseOrderStore.load(order.entity_id).line_items[0].quantity for order in (parent, release)] == [
        120, 100]
