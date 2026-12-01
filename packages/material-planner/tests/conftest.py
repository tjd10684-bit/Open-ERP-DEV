import pytest

from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database, document_store

CUSTOMER = "SAMPLETON MATERIALS"


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    path = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    document_store.setup_document_root(tmp_path / "ERP", database_path=path)
    return path


def _save_build(part, cut, bar_ft=6.0, bar_in=0.0, *, extra_bar=False, stock_note=""):
    stock = [ExpenseLine(name="Op1 - Purchase Stock", stock_kind="bar", bar_length_ft=bar_ft,
                         bar_length_in=bar_in, cut_length_in=cut)]
    if extra_bar:
        stock.append(ExpenseLine(name="Second stock", stock_kind="bar", bar_length_ft=12, cut_length_in=9))
    steps = [
        OperationLine(op_type="Purchase Stock", description="316L STAINLESS STEEL 3/4 SQ"),
        OperationLine(description=stock_note or f"MMC {part} >> 6FT"),
        OperationLine(op_type="Saw Cut", description=f"CUT TO {cut}"),
    ]
    return PartBuildStore.save(PartBuild(part_number=part, revision="A", customer=CUSTOMER,
                                         expense_lines=stock, operation_lines=steps))


@pytest.fixture
def save_build():
    return _save_build


@pytest.fixture
def orders(selected_database):
    _save_build("SHORT", 0.85)
    _save_build("LONG", 1.4, extra_bar=True)
    blanket = PurchaseOrder(po_number="78511", customer=CUSTOMER, order_type="Blanket")
    blanket.add_line_item("SHORT", "A", 48, "2027-01-01")
    blanket.add_line_item("LONG", "A", 96, "2027-01-01")
    blanket.add_line_item("NOBUILD", "A", 10, "2027-01-01")
    PurchaseOrderStore.save(blanket)
    release = PurchaseOrder(po_number="R-1", customer=CUSTOMER, order_type="Release",
                            blanket_order_id=blanket.entity_id)
    release.add_line_item("SHORT", "A", 10, "2026-11-01")
    PurchaseOrderStore.save(release)
    standard = PurchaseOrder(po_number="S-1", customer=CUSTOMER, order_type="Standard")
    standard.add_line_item("LONG", "A", 5, "2026-12-01")
    standard.add_line_item("SHORT", "A", 7, "2026-12-01")
    PurchaseOrderStore.save(standard)
    return blanket, release, standard
