import json
import tkinter as tk

import pytest

from part_builder.part_model import PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.gui import POBuilderFrame
from po_builder.persistence import SCHEMA_VERSION, PurchaseOrderStore, ensure_schema
from po_builder.po_model import PurchaseOrder, optional_unit_price
from qms_common import database
from quote_builder.persistence import QuoteStore
from quote_builder.quote_model import Quote, QuoteLineItem


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    path = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


@pytest.fixture
def frame(selected_database):
    root = tk.Tk()
    root.withdraw()
    screen = POBuilderFrame(root)
    root.update()
    yield screen
    root.destroy()


@pytest.mark.parametrize("value, expected", [("", None), ("  ", None), (None, None),
                                          ("0", 0), ("12.3456", 12.3456)])
def test_optional_price_preserves_blank_zero_and_precision(value, expected):
    assert optional_unit_price(value) == expected


@pytest.mark.parametrize("value", ["invalid", "-1", "NaN", "inf", "-inf", "1e999"])
def test_invalid_price_is_rejected(value):
    with pytest.raises(ValueError, match="Unit Price"):
        optional_unit_price(value)


def test_prices_round_trip_and_invalid_resave_keeps_saved_data(selected_database):
    po = PurchaseOrder(customer="Acme", po_number="P1")
    for price in (None, 0, 12.3456):
        po.add_line_item("PART", "A", 10, "2026-12-01", unit_price=price)
    PurchaseOrderStore.save(po)
    loaded = PurchaseOrderStore.load(po.entity_id)
    assert loaded == po
    loaded.line_items[2].unit_price = float("nan")
    with pytest.raises(ValueError, match="Unit Price"):
        PurchaseOrderStore.save(loaded)
    assert PurchaseOrderStore.load(po.entity_id) == po
    original_ids = [line.entity_id for line in po.line_items]
    PurchaseOrderStore.save(po, as_new=True)
    assert [line.entity_id for line in po.line_items] != original_ids
    assert [line.unit_price for line in PurchaseOrderStore.load(po.entity_id).line_items] == [None, 0, 12.3456]


def test_legacy_schema_migrates_prices_to_null_without_rewriting_lines(selected_database):
    po = PurchaseOrder(customer="Acme", po_number="OLD")
    po.add_line_item("PART", "A", 10, "2026-12-01")
    PurchaseOrderStore.save(po)
    with database.open_connection() as connection:
        connection.execute("ALTER TABLE purchase_order_line_items DROP COLUMN unit_price")
        before = dict(connection.execute("SELECT * FROM purchase_order_line_items").fetchone())
        ensure_schema(connection)
        ensure_schema(connection)
        after = dict(connection.execute("SELECT * FROM purchase_order_line_items").fetchone())
        assert after.pop("unit_price") is None
        assert after == before
        assert connection.execute(
            "SELECT version FROM schema_migrations WHERE module='po_builder'"
        ).fetchone()[0] == SCHEMA_VERSION


def stage_part(frame, quantity="10"):
    part = PartBuild(customer="Acme", part_number="PART", revision="A")
    PartBuildStore.save(part)
    frame.customer_var.set("Acme")
    assert frame._stage_part_build_id(part.entity_id)
    frame.line_quantity_var.set(quantity)
    frame.line_due_date_var.set("2026-12-01")
    return part


def quote(price=15, quantity=10, customer="Acme", part="PART", revision="A"):
    QuoteStore.save(Quote(
        customer=customer, quote_number=f"Q-{price}",
        line_items=[QuoteLineItem(part_number=part, revision=revision, quantity=quantity, price_each=price)],
    ))


def test_price_and_part_lookups_use_injected_stores(frame, monkeypatch):
    part = PartBuild(entity_id="remote-part", customer="Acme", part_number="PART", revision="A")
    quote_calls = []

    class RemotePartStore:
        def list_summaries(self, *, include_obsolete=True):
            return []

        def load(self, entity_id):
            return part if entity_id == part.entity_id else None

    class RemoteQuoteStore:
        def find_line_item(self, customer, part_number, revision, quantity):
            quote_calls.append((customer, part_number, revision, quantity))
            return {"price_each": "18.25"}

    monkeypatch.setattr(
        PartBuildStore, "load",
        lambda *_args, **_kwargs: pytest.fail("PO Builder bypassed its injected Part Builder store"),
    )
    monkeypatch.setattr(
        QuoteStore, "find_line_item",
        lambda *_args, **_kwargs: pytest.fail("PO Builder bypassed its injected Quote store"),
    )
    frame._part_store = RemotePartStore()
    frame._quote_store = RemoteQuoteStore()
    frame.customer_var.set("Acme")
    assert frame._stage_part_build_id(part.entity_id)
    frame.line_quantity_var.set("8")

    assert frame.line_unit_price_var.get() == "18.25"
    assert quote_calls == [("Acme", "PART", "A", 8)]

    frame.line_due_date_var.set("2026-12-01")
    frame._add_to_po()
    assert frame.purchase_order.line_items[0].part_build_id == part.entity_id
    frame.po_number_var.set("PO-1")
    monkeypatch.setattr("po_builder.gui.is_registered", lambda *_args: True)
    monkeypatch.setattr(frame._store, "save", lambda order, as_new: order.entity_id)
    frame._save_po()
    assert frame.current_po_id == frame.purchase_order.entity_id


def saved_blanket(price):
    blanket = PurchaseOrder(customer="Acme", po_number="B-1", order_type="Blanket")
    blanket.add_line_item("PART", "A", 100, "2026-12-31", unit_price=price)
    PurchaseOrderStore.save(blanket)
    return blanket


def select_parent(frame, blanket):
    frame._refresh_blanket_choices()
    frame.blanket_var.set(next(
        label for label, identity in frame._blanket_choices.items() if identity == blanket.entity_id
    ))


def test_release_inherits_blanket_price_and_freezes_each_override_independently(frame):
    blanket = PurchaseOrder(customer="ACME", po_number="B-100", order_type="Blanket")
    blanket.add_line_item("OTHER", "A", 100, "", unit_price=80)
    blanket.add_line_item("PART", "B", 100, "", unit_price=90)
    blanket.add_line_item(" part ", " a ", 100, "", unit_price=23.4567)
    PurchaseOrderStore.save(blanket)
    quote(price=40, quantity=10)
    frame.order_type_var.set("Release")
    select_parent(frame, blanket)
    stage_part(frame, quantity="")
    assert float(frame.line_unit_price_var.get()) == 23.4567

    frame.line_quantity_var.set("10")
    frame._add_to_po()
    for override in ("12.3456", ""):
        assert float(frame.line_unit_price_var.get()) == 23.4567
        frame.line_unit_price_var.set(override)
        frame.line_quantity_var.set("5")
        frame.line_due_date_var.set("2026-12-10")
        assert frame.line_unit_price_var.get() == override
        frame._add_to_po()
    frame.po_number_var.set("B-100")
    frame._read_header_into_po()
    release_id = PurchaseOrderStore.save(frame.purchase_order)
    blanket.line_items[-1].unit_price = 17
    PurchaseOrderStore.save(blanket)
    assert [line.unit_price for line in PurchaseOrderStore.load(release_id).line_items] == [
        23.4567, 12.3456, None,
    ]


def test_changing_parent_or_order_type_refreshes_the_staged_price(frame):
    free = saved_blanket(0)
    priced = saved_blanket(27)
    quote(15)
    stage_part(frame)
    frame.order_type_var.set("Release")
    select_parent(frame, priced)
    assert float(frame.line_unit_price_var.get()) == 27
    select_parent(frame, free)
    assert float(frame.line_unit_price_var.get()) == 0
    frame.customer_var.set("Other")
    assert frame.line_unit_price_var.get() == ""
    frame.customer_var.set("Acme")
    frame.order_type_var.set("Standard")
    assert float(frame.line_unit_price_var.get()) == 15
    frame.order_type_var.set("Release")
    assert float(frame.line_unit_price_var.get()) == 0
    frame.blanket_var.set("")
    assert float(frame.line_unit_price_var.get()) == 15


def test_unpriced_blanket_tries_its_quantity_quote_then_the_release_quote(frame):
    blanket = saved_blanket(None)
    earlier = PurchaseOrder(customer="Acme", order_type="Release", blanket_order_id=blanket.entity_id)
    earlier.add_line_item("PART", "A", 5, "", unit_price=99)
    PurchaseOrderStore.save(earlier)
    quote(15, quantity=10)
    stage_part(frame)
    frame.order_type_var.set("Release")
    select_parent(frame, blanket)
    assert float(frame.line_unit_price_var.get()) == 15
    frame.line_quantity_var.set("5")
    assert frame.line_unit_price_var.get() == ""

    quote(24.75, quantity=100)
    frame.blanket_var.set("")
    select_parent(frame, blanket)
    frame.line_quantity_var.set("10")
    assert float(frame.line_unit_price_var.get()) == 24.75


def test_restored_blanket_override_survives_entering_the_release_quantity(frame):
    blanket = saved_blanket(50)
    frame.order_type_var.set("Release")
    select_parent(frame, blanket)
    stage_part(frame, quantity="")
    frame.line_unit_price_var.set("41.25")
    draft = json.loads(json.dumps(frame.session_draft()))
    frame.order_type_var.set("Standard")
    frame.session_restore(draft)
    frame.line_quantity_var.set("10")
    assert frame.line_unit_price_var.get() == "41.25"


def test_quote_autofill_manual_override_and_changed_lookup(frame):
    quote(15)
    quote(16)
    stage_part(frame)
    assert float(frame.line_unit_price_var.get()) == 16
    frame.line_unit_price_var.set("12.3456")
    frame._refresh_unit_price()
    assert frame.line_unit_price_var.get() == "12.3456"
    frame._add_to_po()
    assert frame.purchase_order.line_items[0].unit_price == 12.3456
    assert frame.line_unit_price_var.get() == ""
    frame.line_quantity_var.set("10")
    assert float(frame.line_unit_price_var.get()) == 16
    frame.line_quantity_var.set("9")
    assert frame.line_unit_price_var.get() == ""
    frame.line_quantity_var.set("10")
    frame.customer_var.set("Other")
    assert frame.line_unit_price_var.get() == ""
    frame.customer_var.set("Acme")
    assert float(frame.line_unit_price_var.get()) == 16
    frame.part_number_var.set("OTHER")
    assert frame.line_unit_price_var.get() == ""
    assert frame.purchase_order.line_items[0].unit_price == 12.3456


def test_blank_manual_price_does_not_refill_until_lookup_changes(frame):
    quote()
    stage_part(frame)
    frame.line_unit_price_var.set("")
    frame._refresh_unit_price()
    frame._add_to_po()
    assert frame.purchase_order.line_items[0].unit_price is None


def test_unquoted_optional_price_and_invalid_input_reporting(frame, monkeypatch):
    stage_part(frame)
    assert frame.line_unit_price_var.get() == ""
    errors = []
    monkeypatch.setattr("po_builder.gui.messagebox.showerror", lambda *a, **k: errors.append(a))
    frame.line_unit_price_var.set("NaN")
    frame._add_to_po()
    assert not frame.purchase_order.line_items
    assert errors and "Unit Price" in errors[0][1]
    frame.line_unit_price_var.set("")
    frame._add_to_po()
    assert frame.purchase_order.line_items[0].unit_price is None


def test_edit_price_keeps_line_identity_and_tracks_unsaved_changes(frame, monkeypatch):
    stage_part(frame)
    frame._add_to_po()
    line = frame.purchase_order.line_items[0]
    identity = line.entity_id
    frame._saved_snapshot = frame._current_snapshot()
    frame.line_items_tree.selection_set("0")
    monkeypatch.setattr("po_builder.gui.simpledialog.askstring", lambda *a, **k: "23.456")
    frame._edit_unit_price()
    assert line.unit_price == 23.456
    assert line.entity_id == identity
    assert frame.has_unsaved_changes()
    PurchaseOrderStore.save(frame.purchase_order)
    assert PurchaseOrderStore.load(frame.purchase_order.entity_id).line_items[0].unit_price == 23.456
    monkeypatch.setattr("po_builder.gui.simpledialog.askstring", lambda *a, **k: None)
    frame._edit_unit_price()
    assert line.unit_price == 23.456
    monkeypatch.setattr("po_builder.gui.simpledialog.askstring", lambda *a, **k: "")
    frame._edit_unit_price()
    assert line.unit_price is None and line.entity_id == identity


@pytest.mark.parametrize("price", ["", "17.25", "invalid draft"])
def test_draft_retains_staged_price_even_with_matching_quote(frame, price):
    quote()
    stage_part(frame)
    frame.line_unit_price_var.set("9.75")
    frame._add_to_po()
    frame.line_quantity_var.set("10")
    frame.line_unit_price_var.set(price)
    draft = json.loads(json.dumps(frame.session_draft()))
    frame.line_unit_price_var.set("999")
    frame.session_restore(draft)
    assert frame.line_unit_price_var.get() == price
    assert frame.purchase_order.line_items[0].unit_price == 9.75
    frame._refresh_unit_price()
    assert frame.line_unit_price_var.get() == price


def test_legacy_draft_has_blank_unit_prices(frame):
    stage_part(frame)
    frame._add_to_po()
    draft = frame.session_draft()
    draft["fields"].pop("line_unit_price")
    draft["purchase_order"]["line_items"][0].pop("unit_price")
    frame.line_unit_price_var.set("123")
    frame.session_restore(draft)
    assert frame.line_unit_price_var.get() == ""
    assert frame.purchase_order.line_items[0].unit_price is None


def test_price_field_is_above_due_date_and_fits_compact_form(frame):
    root = frame.winfo_toplevel()
    root.geometry("950x740")
    root.deiconify()
    frame.pack(fill=tk.BOTH, expand=True)
    root.update()
    price = frame.line_unit_price_entry
    due = frame.line_due_date_entry
    panel = frame.part_search.master
    assert price.winfo_ismapped()
    assert price.winfo_rooty() + price.winfo_height() <= due.winfo_rooty()
    assert price.winfo_rootx() + price.winfo_width() <= panel.winfo_rootx() + panel.winfo_width()
    assert frame.line_items_tree.heading("unit_price")["text"] == "Unit Price"


def test_quote_lookup_failure_is_reported_and_previous_price_cleared(frame, monkeypatch):
    stage_part(frame)
    frame.line_unit_price_var.set("99")
    errors = []
    monkeypatch.setattr("po_builder.gui.messagebox.showerror", lambda *a, **k: errors.append(a))

    def fail(*args):
        raise RuntimeError("Database unavailable")

    monkeypatch.setattr("po_builder.gui.QuoteStore.find_line_item", fail)
    frame.line_quantity_var.set("20")
    assert frame.line_unit_price_var.get() == ""
    assert errors and "Database unavailable" in errors[0][1]
