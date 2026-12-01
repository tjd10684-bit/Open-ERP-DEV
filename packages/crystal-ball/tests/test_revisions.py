from datetime import date

import pytest

from qms_common import database as suite_database
from qms_common.database import create_database_file, open_connection

from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder

from crystal_ball.persistence import CrystalBallStore, ensure_schema
from crystal_ball.revisions import PAID_INVOICE_LINES_KEPT, combine_revisions, revision_usage

TODAY = date(2026, 6, 1)


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", path)
    with open_connection(path) as connection:
        ensure_schema(connection)
    return path


@pytest.fixture
def split_part(selected_database):
    """CB-1 entered as rev '' (two POs, an invoice, stock/notes) and rev 'B' (one PO, stock) this year."""
    blank = PurchaseOrder(po_number="100", customer="Sampleton", date_received="2026-02-01")
    blank.add_line_item("CB-1", "", 50, "2026-03-01")
    PurchaseOrderStore.save(blank)
    other = PurchaseOrder(po_number="101", customer="SAMPLETON", date_received="2026-03-01")
    other.add_line_item("cb-1", "", 20, "2026-04-01")
    other.add_line_item("OTHER", "", 5, "2026-04-01")
    PurchaseOrderStore.save(other)
    rev_b = PurchaseOrder(po_number="200", customer="Sampleton", date_received="2026-04-01")
    rev_b.add_line_item("CB-1", "B", 30, "2026-05-01")
    PurchaseOrderStore.save(rev_b)
    invoice = Invoice(invoice_number="SMT1", date="2026-03-20", purchase_order_id=blank.entity_id)
    invoice.add_line_item(blank.line_items[0].entity_id, "CB-1", "", quantity_invoiced=50, price_each=2.0)
    InvoiceStore.save(invoice, as_new=True)
    CrystalBallStore.save_part_info("Sampleton", "CB-1", "", "Anodize", "blank row note")
    CrystalBallStore.set_stock("Sampleton", "CB-1", "", 4)
    CrystalBallStore.set_stock("Sampleton", "CB-1", "B", 6)
    CrystalBallStore.set_history("Sampleton", "CB-1", "", 2026, 10, None)
    CrystalBallStore.set_history("Sampleton", "CB-1", "B", 2026, 5, 50.0)
    return selected_database


def _revisions(path, part_number="CB-1"):
    with open_connection(path) as connection:
        return {
            "po": sorted(r[0] for r in connection.execute(
                "SELECT revision FROM purchase_order_line_items WHERE part_number = ? COLLATE NOCASE", (part_number,))),
            "invoice": sorted(r[0] for r in connection.execute(
                "SELECT revision FROM invoice_line_items WHERE part_number = ? COLLATE NOCASE", (part_number,))),
        }


def test_usage_lists_each_revision_with_counts(split_part):
    usages = revision_usage("sampleton ", "cb-1", TODAY)

    assert [usage.revision for usage in usages] == ["", "B"]
    blank, rev_b = usages
    assert blank.counts == {"PO lines": 2, "Invoice lines": 1, "Crystal Ball": 1}
    assert rev_b.counts == {"PO lines": 1, "Crystal Ball": 1}
    assert not blank.locked and not rev_b.locked


def test_combine_rewrites_every_record_and_merges_crystal_ball(split_part):
    changed = combine_revisions("Sampleton", "CB-1", [""], "B", TODAY)

    assert changed == {"PO lines": 2, "Invoice lines": 1}
    assert _revisions(split_part) == {"po": ["B", "B", "B"], "invoice": ["B"]}
    assert _revisions(split_part, "OTHER")["po"] == [""]
    parts = [part for part in CrystalBallStore.load_parts() if part.part_number.upper() == "CB-1"]
    assert len(parts) == 1
    part = parts[0]
    assert part.revision == "B"
    assert part.stock == 10
    assert part.treatment == "Anodize"
    assert part.notes == "blank row note"
    assert part.history[2026].quantity == 15
    assert part.history[2026].revenue == 50.0
    assert part.quantity(2026) == 50 + 20 + 30 + 15


def test_combine_leaves_paid_invoice_lines_as_billed(split_part):
    with open_connection(split_part) as connection:
        invoice_id = connection.execute("SELECT id FROM invoices WHERE invoice_number = 'SMT1'").fetchone()[0]
    InvoiceStore.set_paid_date(invoice_id, "2026-04-15")

    changed = combine_revisions("Sampleton", "CB-1", [""], "B", TODAY)

    assert changed == {"PO lines": 2, PAID_INVOICE_LINES_KEPT: 1}
    assert _revisions(split_part) == {"po": ["B", "B", "B"], "invoice": [""]}


def test_single_revision_renames(split_part):
    combine_revisions("Sampleton", "CB-1", ["B"], "C", TODAY)

    assert _revisions(split_part)["po"] == ["", "", "C"]
    assert {usage.revision for usage in revision_usage("Sampleton", "CB-1", TODAY)} == {"", "C"}


def test_prior_year_history_blocks_and_writes_nothing(split_part):
    CrystalBallStore.set_history("Sampleton", "CB-1", "", 2024, 100, None)

    usages = {usage.revision: usage for usage in revision_usage("Sampleton", "CB-1", TODAY)}
    assert usages[""].prior_years == [2024]
    with pytest.raises(ValueError, match="previous years"):
        combine_revisions("Sampleton", "CB-1", [""], "B", TODAY)
    with pytest.raises(ValueError, match="previous years"):
        combine_revisions("Sampleton", "CB-1", ["B"], "", TODAY)
    assert _revisions(split_part)["po"] == ["", "", "B"]


def test_prior_year_po_blocks(split_part):
    old = PurchaseOrder(po_number="50", customer="Sampleton", date_received="2025-11-01")
    old.add_line_item("CB-1", "B", 10, "2025-12-01")
    PurchaseOrderStore.save(old)

    with pytest.raises(ValueError, match="2025"):
        combine_revisions("Sampleton", "CB-1", [""], "B", TODAY)


def test_nothing_to_change_is_rejected(split_part):
    with pytest.raises(ValueError):
        combine_revisions("Sampleton", "CB-1", [], "B", TODAY)
    with pytest.raises(ValueError):
        combine_revisions("Sampleton", "CB-1", ["B"], "B", TODAY)
