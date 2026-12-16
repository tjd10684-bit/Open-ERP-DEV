import tkinter as tk
from datetime import date, datetime

import fitz
import pytest

from crystal_ball.persistence import CrystalBallStore
from master_schedule import blanket_traveler, gui
from master_schedule.blanket_traveler import (
    DOWNLOADS_SUBFOLDER,
    load_fresh_blanket,
    plan_blanket_traveler,
    save_to_downloads,
    validate_run_quantity,
)
from master_schedule.gui import MasterScheduleFrame
from part_builder.part_model import OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.po_model import PurchaseOrder
from po_builder.persistence import PurchaseOrderStore
from qms_common import database
from qms_common.database import open_connection


@pytest.fixture
def blanket(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "erp.sqlite3"))
    monkeypatch.setattr(blanket_traveler, "downloads_folder", lambda: tmp_path / "Downloads")
    build = PartBuild(customer="Acme", part_number="BRKT", revision="B", operation_lines=[
        OperationLine(op_type="Saw Cut", description="Cut blanks", total_minutes=1),
        OperationLine(description="Deburr all edges"),
        OperationLine(description="Setup charge", line_charge=40),
        OperationLine(op_type="Mill", description="Mill slots", total_minutes=3),
    ])
    PartBuildStore.save(build)
    order = PurchaseOrder(po_number="BL-7", customer="Acme", order_type="Blanket")
    order.add_line_item("BRKT", "B", 100, "2027-06-30", build.entity_id)
    PurchaseOrderStore.save(order)
    release = PurchaseOrder(po_number="REL-7", customer="Acme", order_type="Release",
                            blanket_order_id=order.entity_id)
    release.add_line_item("BRKT", "B", 30, "2026-11-01", build.entity_id)
    PurchaseOrderStore.save(release)
    CrystalBallStore.set_stock("Acme", "BRKT", "B", 25, date(2026, 9, 15))
    key = "\x1f".join((order.entity_id, "brkt", "b"))
    return key, order, tmp_path


def dump():
    """Every stored business row; lazily created tables and their migration stamps are not data changes."""
    with open_connection() as connection:
        return [line for line in connection.iterdump()
                if line.startswith("INSERT") and '"schema_migrations"' not in line]


def test_plan_snapshots_blanket_numbers_and_shop_steps(blanket):
    key, _order, _tmp = blanket
    plan = plan_blanket_traveler(*load_fresh_blanket(key))
    snapshot = plan.snapshot
    assert (snapshot.blanket_quantity, snapshot.released, snapshot.open_releases, snapshot.remaining) == (100, 30, 30, 70)
    assert (snapshot.needed, snapshot.stock, snapshot.to_make) == (100, 25, 75)
    assert snapshot.stock_text == "25 (counted 2026-09-15)"
    assert [(step.step_kind, step.description) for step in plan.steps] == [
        ("operation", "Cut blanks"), ("note", "Deburr all edges"), ("operation", "Mill slots"),
    ]
    assert snapshot.overrun(75) == 0 and snapshot.overrun(120) == 20


def test_temporary_traveler_uses_injected_stock_store(blanket, monkeypatch):
    key, _order, _tmp = blanket

    class StockStore:
        def stock_counts(self):
            return {("acme", "brkt", "b"): (40, "2026-10-01")}

    monkeypatch.setattr(
        CrystalBallStore, "stock_counts",
        lambda: pytest.fail("API mode must not read stock from the local database"),
    )
    plan = plan_blanket_traveler(*load_fresh_blanket(key, stock_store=StockStore()))
    assert plan.snapshot.stock == 40
    assert plan.snapshot.stock_checked == "2026-10-01"


def test_pdf_goes_to_downloads_without_any_database_change(blanket):
    key, _order, tmp_path = blanket
    load_fresh_blanket(key)  # Opening the Blankets tab already seeds lazy schema defaults.
    before = dump()
    plan = plan_blanket_traveler(*load_fresh_blanket(key))
    generated = datetime(2026, 10, 2, 13, 45, 7)
    path = save_to_downloads(plan, 120, generated=generated)
    second = save_to_downloads(plan, 80, generated=generated)
    assert dump() == before
    assert path.parent == tmp_path / "Downloads" / DOWNLOADS_SUBFOLDER
    assert path.name == "TEMP BLANKET TRAVELER BRKT REV B PO BL-7 - Blanket 2026-10-02 134507.pdf"
    assert second != path and second.exists()
    with fitz.open(path) as document:
        text = " ".join(page.get_text() for page in document).replace("\n", " ")
        images = sum(len(page.get_images()) for page in document)
    for expected in ("TEMPORARY BLANKET TRAVELER", "NOT AN APPROVED JOB", "QTY TO RUN", "120",
                     "20 over blanket need", "Suggested: 75", "Blanket Total", "Stock on Hand",
                     "25 (counted 2026-09-15)", "Material Cert #", "Cut blanks", "Deburr all edges", "Mill slots"):
        assert expected in text
    assert "Setup charge" not in text and "Scan in Quality Builder" not in text
    assert images == 0  # No traveler QR code.


def test_uncounted_stock_and_blocked_requests(blanket):
    key, order, _tmp = blanket
    CrystalBallStore.set_stock("Acme", "BRKT", "B", None)
    plan = plan_blanket_traveler(*load_fresh_blanket(key))
    assert plan.snapshot.stock is None and plan.snapshot.to_make == 100
    assert plan.snapshot.stock_text == "Not counted"

    order.line_items[0].part_build_id = ""
    PurchaseOrderStore.save(order)
    with pytest.raises(ValueError, match="no available part build"):
        plan_blanket_traveler(*load_fresh_blanket(key))
    with pytest.raises(ValueError, match="no longer exists"):
        load_fresh_blanket("missing")


@pytest.mark.parametrize("text, expected", [("75", 75), (" 1,200 ", 1200)])
def test_run_quantity_accepts_whole_numbers(text, expected):
    assert validate_run_quantity(text) == expected


@pytest.mark.parametrize("text", ["", "0", "-5", "2.5", "ten"])
def test_run_quantity_rejects_bad_values(text):
    with pytest.raises(ValueError):
        validate_run_quantity(text)


@pytest.fixture
def root():
    window = tk.Tk()
    yield window
    window.destroy()


def test_blanket_tab_creates_temporary_traveler(blanket, root, monkeypatch):
    key, _order, tmp_path = blanket
    shown = []
    monkeypatch.setattr(gui, "show_generated_files", lambda *args, **kwargs: shown.append((args, kwargs)))
    screen = MasterScheduleFrame(root)
    screen.refresh()
    screen._populate_blankets()
    assert screen.blanket_traveler_button.instate(["disabled"])
    screen.blanket_tree.selection_set(key)
    screen._update_blanket_buttons()
    assert screen.blanket_traveler_button.instate(["!disabled"])

    def respond(quantity, cancel=False):
        def run():
            dialog = next(child for child in screen.winfo_children() if isinstance(child, tk.Toplevel))
            try:
                frame = dialog.winfo_children()[0]
                entry = next(widget for widget in frame.winfo_children() if widget.winfo_class() == "TEntry")
                seen.append(entry.get())
                entry.delete(0, tk.END)
                entry.insert(0, quantity)
                buttons = frame.winfo_children()[-1].winfo_children()
                label = "Cancel" if cancel else "Create PDF"
                next(button for button in buttons if button.cget("text") == label).invoke()
            finally:
                if dialog.winfo_exists():  # Never leave a modal dialog blocking the test run.
                    dialog.destroy()
        root.after(50, run)

    seen = []

    respond("90", cancel=True)
    screen._create_blanket_traveler()
    assert shown == []
    respond("110")
    screen._create_blanket_traveler()
    assert seen == ["75", "75"]
    assert len(shown) == 1
    assert shown[0][0][2].parent == tmp_path / "Downloads" / DOWNLOADS_SUBFOLDER
    assert shown[0][1]["folder"] == shown[0][0][2].parent
