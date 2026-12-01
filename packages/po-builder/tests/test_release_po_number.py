"""Saving a Release whose PO # already ends in a typed release reference (e.g. 78051-R04)."""

import tkinter as tk

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from part_builder.part_model import PartBuild
from part_builder.persistence import PartBuildStore
from po_builder import gui as po_gui
from po_builder.gui import POBuilderFrame
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder, without_typed_release_suffix
from qms_common import database
from qms_common.session import autosave


@pytest.mark.parametrize("typed, base", [
    ("78051-R04", "78051"),
    ("78051 - r4", "78051"),
    ("ABC-123-R12", "ABC-123"),
    ("78051", None),
    ("R04", None),
    ("-R04", None),
    ("ABC-RUSH", None),
    ("78051-R", None),
])
def test_typed_release_suffix_detection(typed, base):
    assert without_typed_release_suffix(typed) == base


@pytest.fixture
def frame(tmp_path, monkeypatch):
    path = database.create_database_file(tmp_path / "open_erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    CustomerStore.save(Customer(name="Acme Co", customer_code="ACM"))
    build = PartBuild(part_number="P-1", revision="A", customer="Acme Co")
    PartBuildStore.save(build)
    blanket = PurchaseOrder(po_number="78051", customer="Acme Co", order_type="Blanket")
    blanket.add_line_item("P-1", "A", 100, "2026-12-01", part_build_id=build.entity_id)
    PurchaseOrderStore.save(blanket)
    monkeypatch.setattr(po_gui, "confirm_part_id", lambda *args, **kwargs: True)
    root = tk.Tk()
    root.withdraw()
    screen = POBuilderFrame(root)
    screen.test_blanket, screen.test_build = blanket, build
    root.update()
    yield screen
    root.destroy()


def _enter_release(frame, po_number, order_type="Release"):
    frame.order_type_var.set(order_type)
    frame._refresh_blanket_choices()
    if order_type == "Release":
        frame.blanket_var.set(next(
            name for name, identity in frame._blanket_choices.items() if identity == frame.test_blanket.entity_id
        ))
    frame.po_number_var.set(po_number)
    frame.customer_var.set("Acme Co")
    frame.date_received_var.set("2026-11-01")
    frame.purchase_order.add_line_item("P-1", "A", 10, "2026-12-01", part_build_id=frame.test_build.entity_id)


def _answer(monkeypatch, answer):
    asked = []
    monkeypatch.setattr(po_gui.messagebox, "askyesnocancel", lambda title, text, **kwargs: asked.append(text) or answer)
    return asked


def test_yes_saves_the_plain_customer_po_number(frame, monkeypatch):
    asked = _answer(monkeypatch, True)
    _enter_release(frame, "78051-R01")
    frame._save_po()
    saved = PurchaseOrderStore.load(frame.current_po_id)
    assert len(asked) == 1 and '"78051-R01"' in asked[0] and '"78051"' in asked[0]
    assert saved.po_number == "78051" and frame.po_number_var.get() == "78051"
    assert saved.display_number == "78051-R01"


def test_no_keeps_the_typed_number_and_does_not_ask_again(frame, monkeypatch):
    asked = _answer(monkeypatch, False)
    _enter_release(frame, "CUST-R7")
    frame._save_po()
    assert PurchaseOrderStore.load(frame.current_po_id).po_number == "CUST-R7"
    frame._save_po()  # unchanged since the last save: no second question
    assert len(asked) == 1
    frame.po_number_var.set("CUST-R8")  # a newly typed suffix is questioned again
    frame._save_po()
    assert len(asked) == 2


def test_cancel_saves_nothing(frame, monkeypatch):
    _answer(monkeypatch, None)
    _enter_release(frame, "78051-R01")
    frame._save_po()
    assert frame.current_po_id is None
    assert [row["order_type"] for row in PurchaseOrderStore.list_summaries()] == ["Blanket"]


@pytest.mark.parametrize("po_number, order_type", [("78051", "Release"), ("78051-R04", "Standard")])
def test_plain_numbers_and_non_releases_are_not_questioned(frame, monkeypatch, po_number, order_type):
    asked = _answer(monkeypatch, True)
    monkeypatch.setattr(po_gui.messagebox, "askyesno", lambda *args, **kwargs: True)
    _enter_release(frame, po_number, order_type)
    frame._save_po()
    assert asked == []
    assert PurchaseOrderStore.load(frame.current_po_id).po_number == po_number


def test_unattended_timeout_save_keeps_a_draft_instead_of_guessing(frame):
    _enter_release(frame, "78051-R01")
    result = autosave(frame)
    assert result is not None and result.status == "draft"
    assert frame.current_po_id is None
