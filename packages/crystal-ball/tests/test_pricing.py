from dataclasses import replace
from datetime import date
from decimal import Decimal
import json

import pymupdf
import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from crystal_ball import pricing
from crystal_ball.pricing import load_analysis, margin, margin_band, proposed_price, save_analysis
from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from part_builder.operation_rates import OperationRate, OperationRates
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database, document_store
from qms_common.database import create_database_file, open_connection


@pytest.fixture
def shop(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "pricing.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    CustomerStore.save(Customer(name="Fictional Customer", customer_code="FC"))
    rates = OperationRates()
    rates.save(120, [
        OperationRate("Hand Work", 1, value_add=True),
        OperationRate("Purchase Component", 0, value_add=False, markup=1.15),
    ])
    build = PartBuild(
        customer="Fictional Customer", part_number="TEST-REPORT", revision="B",
        operation_lines=[
            OperationLine("Purchase Component", "Buy <blank> & finish"),
            OperationLine("Hand Work", "Deburr", total_minutes=0.5),
        ],
        expense_lines=[ExpenseLine("Inspection", cost=1.0)],
    )
    build.sync_non_value_add_expenses(rates)
    component = build.expense_lines[-1]
    component.package_quantity = 1
    component.assembly_quantity = 1
    component.cost_per_package = 4
    PartBuildStore.save(build)
    po = PurchaseOrder(po_number="TEST-100", customer=build.customer, date_received="2025-12-01")
    po.add_line_item(build.part_number, "B", 2, "2026-01-05")
    po.add_line_item(build.part_number, "B", 6, "2026-11-05")
    po.add_line_item(build.part_number, "B", 3, "2027-01-05")
    for line, price in zip(po.line_items, [23, 17, 100]):
        line.unit_price = price
    PurchaseOrderStore.save(po)
    PurchaseOrderStore.set_line_closed(po.line_items[0].entity_id, True)
    # Initialize the normal screen's tables before checking that pricing itself never writes.
    from crystal_ball.persistence import CrystalBallStore
    CrystalBallStore.load_parts()
    return path, build, po


def analysis_for(build):
    return load_analysis(build.customer, build.part_number, build.revision, 2026)


def test_due_year_po_prices_distinct_orders_and_read_only_costs(shop, monkeypatch):
    path, build, po = shop
    # A quote price must never stand in for an order's selling price.
    with open_connection() as connection:
        connection.execute(
            "INSERT INTO quotes (id, customer, quote_number, created_at, updated_at) VALUES ('q', ?, 'TEST-Q', 'x', 'x')",
            (build.customer,),
        )
        connection.execute(
            """INSERT INTO quote_line_items
               (id, quote_id, position, part_number, revision, quantity, price_each)
               VALUES ('ql', 'q', 0, ?, 'B', 2, 999)""", (build.part_number,),
        )
    before = path.read_bytes()
    monkeypatch.setattr(OperationRates, "_load_database", lambda self: pytest.fail("Unsafe rate initialization"))
    report = analysis_for(build)
    assert path.read_bytes() == before
    assert report.quantity == 8
    assert report.order_count == 1  # two lines on one PO
    assert report.average_quantity == 8
    assert report.sales == 148
    assert report.weighted_price == Decimal("18.5")
    assert report.build_cost == Decimal("6.6")  # 1 labor + 1 inspection + 4 * 1.15 component
    assert sum(row.contribution for row in report.costs) == report.build_cost
    assert len(report.orders) == 2  # includes the closed line; excludes the 2027 due line
    assert [order.price_source for order in report.orders] == ["PO", "PO"]
    assert report.to_dict()["price_source"].startswith("invoice_line_items.price_each")
    assert any("Buy <blank>" in row.description for row in report.costs)
    # Traveler order; the linked purchase expense is costed on its own step, not as a separate row.
    assert [(row.kind, row.step, row.op_type, row.description, row.contribution) for row in report.costs] == [
        ("operation", 1, "Purchase Component", "Buy <blank> & finish", Decimal("4.6")),
        ("operation", 2, "Hand Work", "Deburr", Decimal("1.0")),
        ("expense", None, "Expense", "Inspection", Decimal("1.0")),
    ]
    assert report.costs[0].basis == "Linked expense: 1 of 1 @ $4.00/pkg x1.15 markup"
    assert report.costs[1].minutes == Decimal("0.5") and report.costs[1].rate_per_minute == 2
    assert pricing.step_table(report)[-1] == ("total", ("", "", "Total build cost", "", "$6.60"))


def test_step_without_saved_rate_is_costed_like_part_builder_with_a_warning(shop):
    _, build, _ = shop
    build.operation_lines[1:1] = [
        OperationLine("", "Check the drawing notes"),
        OperationLine("Fictional Check", "Final look", total_minutes=3, line_charge=0.5),
    ]
    rates = OperationRates()
    build.sync_non_value_add_expenses(rates)
    PartBuildStore.save(build)
    report = analysis_for(build)
    assert report.build_cost == Decimal("7.1")
    assert float(report.build_cost) == pytest.approx(build.part_cost(rates))
    note, unrated = report.costs[1:3]
    assert (note.kind, note.step, note.op_type, note.unit_cost) == ("note", 2, "Note", 0)
    assert unrated.rate_missing and unrated.minutes == 3 and unrated.contribution == Decimal("0.5")
    assert "No saved rate" in unrated.basis and "Linked expense: Flat $0.50" in unrated.basis
    assert pricing.step_table(report)[2][1][3:] == ("3", "$0.50")
    assert any('Op 3: Op Type "Fictional Check" is not in Operation Rates' in warning
               for warning in report.warnings)


def test_missing_price_is_not_zero_and_no_other_customer_build_fallback(shop):
    _, build, po = shop
    with open_connection() as connection:
        connection.execute("UPDATE purchase_order_line_items SET unit_price = NULL WHERE id = ?",
                           (po.line_items[0].entity_id,))
    report = analysis_for(build)
    assert report.quantity == 8
    assert report.sales is None and report.weighted_price is None
    assert report.to_dict()["current_profit_per_part"] is None
    assert report.to_dict()["proposed_profit_per_part"] is None
    assert {order.line_id: order.price_source for order in report.orders}[po.line_items[0].entity_id] == ""
    assert any("missing selling price" in warning for warning in report.warnings)
    other = load_analysis("Other fictional customer", build.part_number, "B", 2026)
    assert other.build_cost is None and other.build_id is None and other.costs == ()
    assert other.quantity == 0
    assert any("Found 0" in warning for warning in other.warnings)
    empty = load_analysis(build.customer, build.part_number, "B", 2024)
    assert empty.quantity == 0 and empty.weighted_price is None and empty.average_quantity is None


def test_active_build_is_priced_ahead_of_an_obsolete_duplicate(shop):
    _, build, _ = shop
    duplicate = PartBuild(
        customer=build.customer, part_number=build.part_number, revision="B",
        operation_lines=[OperationLine("Hand Work", "Duplicate step", total_minutes=9)],
    )
    PartBuildStore.save(duplicate)
    assert any("Found 2 Active" in warning for warning in analysis_for(build).warnings)

    PartBuildStore.set_status(duplicate.entity_id, "Obsolete", "DUPLICATE REVISION")
    report = analysis_for(build)
    assert report.build_id == build.entity_id and report.build_cost == Decimal("6.6")
    assert "Duplicate step" not in [row.description for row in report.costs]

    PartBuildStore.set_status(build.entity_id, "Obsolete", "OLD REVISION")
    retired = analysis_for(build)
    assert retired.build_cost is None and any("Found 2 Obsolete" in warning for warning in retired.warnings)


def test_selling_price_is_invoiced_then_imported_then_po_unit_price(shop):
    _, build, po = shop
    unpriced, repriced = po.line_items[0].entity_id, po.line_items[1].entity_id
    with open_connection() as connection:
        connection.execute("UPDATE purchase_order_line_items SET unit_price = NULL WHERE id = ?", (unpriced,))
        connection.execute(
            "INSERT INTO historical_order_line_prices"
            "(line_id,purchase_order_id,unit_price,batch_id,source_reference) VALUES (?,?,?,?,?)",
            (unpriced, po.entity_id, "21", "TEST", "source"),
        )
    for number, price in [("TEST-INV-1", 18.0), ("TEST-INV-2", 20.0)]:
        invoice = Invoice(invoice_number=number, date="2026-02-01", purchase_order_id=po.entity_id)
        invoice.add_line_item(repriced, build.part_number, "B", quantity_invoiced=3, price_each=price)
        InvoiceStore.save(invoice, as_new=True)
    report = analysis_for(build)
    prices = {order.line_id: (order.unit_price, order.price_source) for order in report.orders}
    assert prices[unpriced] == (Decimal("21"), "Imported")
    assert prices[repriced] == (Decimal("19"), "Invoice")  # quantity-weighted over both invoices, not PO $17
    assert report.weighted_price == Decimal("19.5")  # (2 x 21 + 6 x 19) / 8
    assert not any("selling price" in warning for warning in report.warnings)


def test_chart_years_stack_stored_history_and_leave_unpriced_years_without_a_price(shop):
    from crystal_ball.persistence import CrystalBallStore

    _, build, _ = shop
    assert not pricing.chart_needs_note(analysis_for(build).years)  # every year with quantity is priced
    for year, quantity, revenue in [(2001, 1, None), (2023, 5, None), (2024, 10, 150.0), (2025, 4, 64.0),
                                    (2026, 4, 60.0)]:
        CrystalBallStore.set_history(build.customer, build.part_number, "B", year, quantity, revenue)
    report = analysis_for(build)
    assert pricing.chart_needs_note(report.years)
    assert report.quantity == 8 and report.weighted_price == Decimal("18.5")  # summary stays PO lines only
    years = {item.year: item for item in report.years}
    assert list(years) == list(range(2013, 2027))  # at most 14 years, like Projections
    assert (years[2023].quantity, years[2023].weighted_price) == (5, None)  # history without revenue
    assert years[2024].weighted_price == 15 and years[2025].weighted_price == 16
    assert (years[2026].po_quantity, years[2026].history_quantity, years[2026].sales) == (8, 4, Decimal("208"))
    assert years[2026].weighted_price == Decimal("208") / 12
    assert report.to_dict()["years"][-1]["quantity"] == 12

    recent = tuple(item for item in report.years if item.year >= 2022)
    layout = pricing.chart_layout(recent, 600, 160)
    assert [kind for *_box, kind in layout["bars"]] == ["history", "history", "history", "po", "history"]
    po_bar, stacked = layout["bars"][3:]
    assert stacked[3] == po_bar[1] and stacked[1] < po_bar[1]  # history sits on top of the PO quantity
    assert [label for *_xy, label in layout["quantities"]] == ["5", "10", "4", "12"]
    assert [label for *_xy, label in layout["points"]] == ["$15.00", "$16.00", "$17.33"]
    assert len(layout["segments"]) == 2  # 2023 has no price, so the line starts at 2024
    assert layout["points"][2][1] < layout["points"][0][1]  # the higher price plots higher
    assert [selected for *_xy, _label, selected in layout["years"]] == [False] * 4 + [True]
    crowded = pricing.chart_layout(report.years, 300, 160)
    assert [label for *_xy, label in crowded["points"]] == ["$15.00", "", "$17.33"]
    assert not any(pricing.chart_layout(recent, 60, 160, Decimal(1)).values())


def test_chart_plots_price_minus_build_cost_on_the_price_scale(shop):
    from crystal_ball.persistence import CrystalBallStore

    _, build, _ = shop
    for year, quantity, revenue in [(2024, 10, 150.0), (2025, 4, 64.0)]:
        CrystalBallStore.set_history(build.customer, build.part_number, "B", year, quantity, revenue)
    report = analysis_for(build)  # 2022-2026: $15.00, $16.00, $18.50 against a $6.60 build cost
    plain = pricing.chart_layout(report.years, 600, 160)
    assert plain["profit_points"] == plain["legend"] == plain["zero"] == []  # no build cost, no second line

    healthy = pricing.chart_layout(report.years, 600, 160, report.build_cost)
    assert [label for *_xy, label in healthy["profit_points"]] == ["$8.40", "$9.40", "$11.90"]
    assert len(healthy["profit_segments"]) == 2 and healthy["zero"] == []
    assert [(kind, text) for *_xy, kind, text in healthy["legend"]] == [
        ("price", "Weighted price"), ("profit", "Price - build cost")]
    assert min(box[0] for box in healthy["bars"]) > max(x for x, *_rest in healthy["legend"]) + 40
    assert min(box[0] for box in healthy["bars"]) > min(box[0] for box in plain["bars"])

    losing = pricing.chart_layout(report.years, 600, 160, Decimal(16))
    assert [label for *_xy, label in losing["points"]] == ["$15.00", "$16.00", "$18.50"]
    assert [label for *_xy, label in losing["profit_points"]] == ["-$1.00", "$0.00", "$2.50"]
    pairs = list(zip(losing["points"], losing["profit_points"]))
    assert all(price[0] == profit[0] for price, profit in pairs)
    gaps = {round(profit[1] - price[1], 6) for price, profit in pairs}
    assert len(gaps) == 1 and gaps.pop() > 0  # one dollar scale: each year sits the build cost lower
    (x0, y0, x1, y1), = losing["zero"]
    assert y0 == y1 == pytest.approx(losing["profit_points"][1][1])  # 2025 broke even
    assert x0 <= min(box[0] for box in losing["bars"]) and x1 >= max(box[2] for box in losing["bars"])

    drawing = pricing._pdf_chart(report.years, 600, 160, Decimal(16))
    texts = [getattr(item, "text", None) for item in drawing.contents]
    assert {"$0", "-$1.00", "$2.50", "Weighted price", "Price - build cost"} <= set(texts)
    years = report.to_dict()["years"]
    assert [None if item["price_less_build_cost"] is None else Decimal(item["price_less_build_cost"])
            for item in years] == [None, None, Decimal("8.4"), Decimal("9.4"), Decimal("11.9")]


def test_cpi_adjustment_restates_only_completed_years_with_published_cpi(shop):
    from crystal_ball.inflation import CPI_ANNUAL
    from crystal_ball.persistence import CrystalBallStore

    _, build, _ = shop
    today = date(2026, 11, 30)
    for year, quantity, revenue in [(2024, 10, 150.0), (2025, 4, 64.0)]:
        CrystalBallStore.set_history(build.customer, build.part_number, "B", year, quantity, revenue)
    nominal = analysis_for(build)
    report = pricing.adjust_for_inflation(nominal, today)
    years = {item.year: item for item in report.years}
    assert report.base_year == 2025 and pricing.dollar_basis(report) == "2025 dollars (CPI-U)"
    assert years[2024].adjusted_price == 15 * Decimal(str(CPI_ANNUAL[2025] / CPI_ANNUAL[2024]))
    assert years[2025].adjusted_price == 16
    assert years[2026].cpi_factor is None and years[2026].adjusted_price == years[2026].weighted_price
    assert [item.quantity for item in report.years] == [item.quantity for item in nominal.years]
    # The unfinished selected year has no annual CPI, so it stays as charged, like Rankings.
    assert report.adjusted_price == nominal.weighted_price == Decimal("18.5")
    assert pricing.price_text(report) == "Weighted price: $18.50"
    assert pricing.current_heading(report) == "Current pricing"
    assert "2026 as charged (no annual CPI yet)" in pricing.chart_note(report)
    labels = [label for *_xy, label in pricing.chart_layout(report.years, 600, 160)["points"]]
    assert labels == [pricing.money(years[2024].adjusted_price), "$16.00", "$18.50"]

    old = PurchaseOrder(po_number="TEST-300", customer=build.customer, date_received="2023-01-10")
    old.add_line_item(build.part_number, "B", 4, "2023-06-01")
    old.line_items[0].unit_price = 20
    PurchaseOrderStore.save(old)
    past = pricing.adjust_for_inflation(load_analysis(build.customer, build.part_number, "B", 2023), today)
    factor = Decimal(str(CPI_ANNUAL[2025] / CPI_ANNUAL[2023]))
    assert past.weighted_price == 20 and past.adjusted_price == 20 * factor
    assert pricing.price_text(past) == f"Weighted price: {pricing.money(20 * factor)}"
    assert pricing.current_heading(past) == "Current pricing (2025 dollars)"
    data = past.to_dict()
    assert data["inflation_adjusted"] and data["cpi"]["base_year"] == 2025
    assert Decimal(data["weighted_price"]) == 20 and Decimal(data["adjusted_weighted_price"]) == 20 * factor
    assert Decimal(data["current_margin"]) == margin(20 * factor, past.build_cost)
    assert Decimal(data["nominal_current_margin"]) == margin(Decimal(20), past.build_cost)
    assert Decimal(data["current_profit_per_part"]) == 20 * factor - past.build_cost

    ancient = PurchaseOrder(po_number="TEST-400", customer=build.customer, date_received="1999-01-10")
    ancient.add_line_item(build.part_number, "B", 2, "1999-06-01")
    ancient.line_items[0].unit_price = 10
    PurchaseOrderStore.save(ancient)
    missing = pricing.adjust_for_inflation(load_analysis(build.customer, build.part_number, "B", 1999), today)
    assert missing.weighted_price == 10 and missing.adjusted_price is None
    assert missing.to_dict()["current_profit_per_part"] is None
    assert pricing.price_text(missing) == "Weighted price: unavailable (no 1999 CPI)"
    assert pricing.chart_layout(missing.years, 600, 160)["points"] == []  # never a guessed price
    assert "no CPI for 1999, so no price point" in pricing.chart_note(missing)
    with pytest.raises(ValueError, match="2030 is unavailable"):
        pricing.adjust_for_inflation(nominal, date(2031, 1, 15))


def test_nested_component_costs_use_read_only_loader_and_show_each_process(shop, monkeypatch):
    path, build, _ = shop
    child = PartBuild(customer=build.customer, part_number="TEST-CHILD", revision="A",
                      operation_lines=[OperationLine("Hand Work", "Child deburr", total_minutes=2)])
    PartBuildStore.save(child)
    step = OperationLine("Sub Component")
    build.operation_lines.append(step)
    build.expense_lines.append(ExpenseLine("Child", component_build_id=child.entity_id,
                                          component_quantity=2, linked_operation_id=step.entity_id))
    PartBuildStore.save(build)
    before = path.read_bytes()
    original = PartBuildStore.load

    def checked_load(entity_id, *, connection=None, prepare=True):
        assert connection is not None and not prepare
        return original(entity_id, connection=connection, prepare=prepare)

    monkeypatch.setattr(PartBuildStore, "load", checked_load)
    report = analysis_for(build)
    assert report.build_cost == Decimal("14.6")
    assert sum(row.contribution for row in report.costs) == report.build_cost
    assert any(row.part_number == child.part_number and row.quantity_per_assembly == 2 for row in report.costs)
    sub_step = next(row for row in report.costs if row.kind == "sub_component")
    assert sub_step.contribution == 0 and sub_step.basis == "2 x TEST-CHILD REV A; itemized below"
    headings = [values for kind, values in pricing.step_table(report) if kind == "component"]
    assert [values[2] for values in headings] == [
        "TEST-REPORT REV B (finished part) - subtotal $6.60",
        "TEST-CHILD REV A (2 per finished part) - subtotal $8.00",
    ]
    assert all(values[4] == "" for values in headings)  # Cost / part stays a column that adds up
    assert path.read_bytes() == before


def test_margin_bands_and_proposed_price_validation():
    assert margin(Decimal("18.16"), Decimal("7.54")) == Decimal("10.62") / Decimal("18.16")
    assert margin_band(margin(Decimal("10"), Decimal("11"))) == "Red"
    for value, expected in [("0.24999", "Red"), ("0.25", "Yellow"),
                            ("0.255", "Yellow"), ("0.5", "Yellow"), ("0.50001", "Green")]:
        assert margin_band(Decimal(value)) == expected
    assert margin(None, Decimal("1")) is None
    assert proposed_price("") is None
    assert proposed_price("13") == 13
    for value in ("0", "-1", "nan", "inf", "not a price"):
        with pytest.raises(ValueError):
            proposed_price(value)


class FixedDate(date):
    @classmethod
    def today(cls):
        return cls(2026, 11, 30)


def test_shop_margin_limits_color_the_pricing_tab_and_the_saved_report(shop, tmp_path, monkeypatch):
    import tkinter as tk
    from crystal_ball import gui, pricing_gui
    from quote_builder.margin import MarginLimits, save_margin_limits
    from quote_builder.margin_settings import notify_margin_limits_changed

    monkeypatch.setattr(pricing_gui, "date", FixedDate)
    _, build, _ = shop
    document_store.setup_document_root(tmp_path / "Documents")
    save_margin_limits(MarginLimits(Decimal("0.7"), Decimal("0.8")))
    report = replace(analysis_for(build), proposed=Decimal("13"))
    assert report.margin_limits == MarginLimits(Decimal("0.7"), Decimal("0.8"))
    payload = report.to_dict()
    assert (payload["current_band"], payload["proposed_band"]) == ("Red", "Red")  # 64.32% and 49.23%
    assert payload["margin_thresholds"] == {"red_below": "0.7", "green_above": "0.8"}
    assert "margin_limits" not in payload
    pdf, _ = save_analysis(report)
    with pymupdf.open(pdf) as document:
        text = document[0].get_text()
    assert "< 70%" in text and "70-80%" in text and "> 80%" in text and "< 25%" not in text
    root = tk.Tk()
    root.geometry("1100x850")
    try:
        screen = gui.CrystalBallFrame(root)
        screen.pack(fill=tk.BOTH, expand=True)
        screen.year_var.set("2026")
        screen.tree.selection_set(screen.tree.get_children()[0])
        screen.notebook.select(3)
        root.update()
        tab = screen.pricing
        chips = lambda: [chip.cget("text") for chip in tab.key_chips]
        assert chips() == ["< 70%", "70-80%", "> 80%"]
        assert tab.current_margin.cget("bg") == pricing.MARGIN_FILLS["Red"]
        tab.proposed_var.set("13")
        assert tab.proposed_margin.cget("bg") == pricing.MARGIN_FILLS["Red"]
        tab.dollars_var.set("CPI-adjusted")
        save_margin_limits(MarginLimits(Decimal("0.3"), Decimal("0.6")))
        notify_margin_limits_changed()
        assert chips() == ["< 30%", "30-60%", "> 60%"]
        assert tab.analysis.base_year is not None  # recoloring keeps the chosen dollars
        assert tab.analysis.margin_limits == MarginLimits(Decimal("0.3"), Decimal("0.6"))
        assert tab.current_margin.cget("bg") == pricing.MARGIN_FILLS[
            margin_band(margin(tab.analysis.adjusted_price, tab.analysis.build_cost), tab.analysis.margin_limits)]
        assert tab.proposed_margin.cget("bg") == pricing.MARGIN_FILLS["Yellow"]  # 13 against $6.80
        assert tab.proposed_var.get() == "13"
    finally:
        root.destroy()


def test_pdf_json_pair_contents_history_and_partial_collision(shop, tmp_path):
    _, build, _ = shop
    root = document_store.setup_document_root(tmp_path / "Documents")
    from part_builder.folders import ensure_part_build_folder

    report = replace(analysis_for(build), proposed=Decimal("13"))
    pdf, sidecar = save_analysis(report, part_folder=ensure_part_build_folder(root, build))
    assert pdf.parent.name == "PRICING ANALYSIS"
    assert pdf.with_suffix(".json") == sidecar
    payload = json.loads(sidecar.read_text())
    assert payload["schema_version"] == 1
    assert payload["build_cost"] == "6.6"
    assert payload["weighted_price"] == "18.5"
    assert payload["proposed"] == "13"
    assert Decimal(payload["current_profit_per_part"]) == Decimal("11.9")
    assert Decimal(payload["proposed_profit_per_part"]) == Decimal("6.4")
    assert payload["current_band"] == "Green"
    assert payload["orders"][0]["line_id"]
    assert payload["costs"][0]["inputs"]["linked_expenses"][0]["cost_per_package"] == 4
    revision = pdf.parent.parent
    assert pdf in document_store.list_documents(revision)
    assert sidecar in document_store.list_documents(revision)
    with pymupdf.open(pdf) as document:
        text = "\n".join(page.get_text() for page in document)
    assert "TEST-REPORT" in text and "Buy <blank> & finish" in text
    assert "Build steps (traveler order)" in text and "Total build cost" in text
    assert "$18.50" in text and "$13.00" in text and "Margin: 64.32%" in text
    assert "Profit per part: $11.90" in text and "Profit per part: $6.40" in text
    assert "Green" not in text and "Price source" not in text and "$/Min" not in text
    assert pricing.CHART_TITLE in text and "Customer PO lines due in 2026" in text and "'26" in text
    assert "Price - build cost" in text and "$11.90" in text
    first_bytes = pdf.read_bytes(), sidecar.read_bytes()
    second_pdf, second_json = save_analysis(report)
    assert second_pdf.stem.endswith("-02") and second_json.stem == second_pdf.stem
    second_pdf.unlink()  # a preexisting orphan JSON must also reserve its name
    third_pdf, third_json = save_analysis(report)
    assert third_pdf.stem.endswith("-03") and third_json.stem == third_pdf.stem
    assert (pdf.read_bytes(), sidecar.read_bytes()) == first_bytes
    assert list(root.rglob(".pricing-*")) == []


def test_pair_write_failure_removes_only_new_pair(shop, tmp_path, monkeypatch):
    _, build, _ = shop
    document_store.setup_document_root(tmp_path / "Documents")
    report = analysis_for(build)
    pdf, sidecar = save_analysis(report)
    original_fsync = pricing.os.fsync
    calls = []

    def fail_second(handle):
        calls.append(handle)
        if len(calls) == 2:
            raise OSError("fictional write failure")
        original_fsync(handle)

    monkeypatch.setattr(pricing.os, "fsync", fail_second)
    with pytest.raises(OSError, match="fictional write failure"):
        save_analysis(report)
    assert sorted(path.name for path in pdf.parent.iterdir()) == sorted([pdf.name, sidecar.name])


def test_pricing_frame_uses_its_own_tk_interpreter(shop, monkeypatch):
    import tkinter as tk
    from crystal_ball.pricing_gui import PricingFrame
    from crystal_ball.projection_model import PartRecord

    _, build, _ = shop
    root = tk.Tk()
    monkeypatch.setattr(tk, "_support_default_root", False)
    monkeypatch.delattr(tk, "_default_root", raising=False)
    try:
        frame = PricingFrame(root)
        frame.load(PartRecord(build.customer, build.part_number, "B"), 2026)
        frame.proposed_var.set("13")
        assert frame.proposed_entry.get() == "13"
        assert frame.proposed_profit.cget("text") == "Profit per part: $6.40"
        assert frame.cost_tree.get_children()
    finally:
        root.destroy()


def test_pricing_tab_selection_live_margin_validation_and_save(shop, tmp_path, monkeypatch):
    import tkinter as tk
    from crystal_ball import gui, pricing_gui

    _, build, _ = shop
    document_store.setup_document_root(tmp_path / "Documents")
    messages = []
    monkeypatch.setattr(pricing_gui, "show_generated_files", lambda *args, **kwargs: messages.append((args, kwargs)))
    root = tk.Tk()
    root.geometry("1100x850")
    try:
        screen = gui.CrystalBallFrame(root)
        screen.pack(fill=tk.BOTH, expand=True)
        screen.year_var.set("2026")
        selected = screen.tree.get_children()[0]
        screen.tree.selection_set(selected)
        screen.notebook.select(3)
        root.update()
        tab = screen.pricing
        assert tab.analysis is not None
        assert "8" in tab.quantity_label.cget("text")
        assert "$18.50" in tab.price_label.cget("text")
        assert tab.current_profit.cget("text") == "Profit per part: $11.90"
        assert tab.proposed_profit.cget("text") == "Profit per part: Unavailable"
        assert tab.current_margin.cget("text") == "Margin: 64.32%"
        assert tab.current_margin.cget("bg") == pricing.MARGIN_FILLS["Green"]
        assert tab.proposed_entry.instate(["!disabled", "!readonly"])
        steps = [tab.cost_tree.item(row, "values") for row in tab.cost_tree.get_children()]
        assert [values[:3] for values in steps] == [
            ("1", "Purchase Component", "Buy <blank> & finish"), ("2", "Hand Work", "Deburr"),
            ("", "Expense", "Inspection"), ("", "", "Total build cost"),
        ]
        assert [tab.cost_tree.heading(column, "text") for column in tab.cost_tree["columns"]] == list(
            pricing.STEP_COLUMNS)
        assert steps[1][3:] == ("0.5", "$1.00")
        assert steps[-1][4] == "$6.60"
        assert [tab.order_tree.heading(column, "text") for column in tab.order_tree["columns"]] == [
            "PO", "Qty", "Unit price", "Extended price"]
        orders = [tuple(str(value) for value in tab.order_tree.item(row, "values"))
                  for row in tab.order_tree.get_children()]
        assert orders == [("TEST-100", "2", "$23.00", "$46.00"), ("TEST-100", "6", "$17.00", "$102.00")]
        # 2022-2026 on the chart: the selected year's 8 units with one price point.
        assert len(tab.chart.find_withtag("year")) == 5
        assert len(tab.chart.find_withtag("po")) == 1 and len(tab.chart.find_withtag("price_point")) == 1
        chart_texts = lambda tag: [tab.chart.itemcget(item, "text") for item in tab.chart.find_withtag(tag)]
        assert chart_texts("profit_label") == ["$11.90"]  # $18.50 - $6.60
        assert chart_texts("legend") == ["Weighted price", "Price - build cost"]
        assert not tab.chart.find_withtag("zero_line")
        for price, band, profit in (("13", "Yellow", "$6.40"), ("7", "Red", "$0.40"),
                                    ("20", "Green", "$13.40"), ("5", "Red", "-$1.60"),
                                    ("6.6", "Red", "$0.00")):
            tab.proposed_var.set(price)
            assert tab.proposed_profit.cget("text") == f"Profit per part: {profit}"
            assert tab.proposed_margin.cget("bg") == pricing.MARGIN_FILLS[band]
            assert band not in tab.proposed_margin.cget("text")
        tab.proposed_var.set("NaN")
        assert tab.proposed_profit.cget("text") == "Profit per part: Unavailable"
        assert tab.save_button.instate(["disabled"])
        assert "finite" in tab.notice.cget("text")
        tab.proposed_var.set("")
        assert tab.proposed_profit.cget("text") == "Profit per part: Unavailable"
        tab.proposed_var.set("13")
        assert tab.save_button.instate(["!disabled"])
        # Save while pricing is displayed; it must export the same calculation, not change prices.
        tab.save_button.invoke()
        assert len(messages) == 1
        pdf = messages[0][0][2]
        data = json.loads(pdf.with_suffix(".json").read_text())
        assert data["proposed"] == "13"
        assert data["weighted_price"] == "18.5"
        assert Decimal(data["current_profit_per_part"]) == Decimal("11.9")
        assert Decimal(data["proposed_profit_per_part"]) == Decimal("6.4")
        assert data["saved_at"] and data["captured_at"]
        assert analysis_for(build).orders == tab.analysis.orders
        assert analysis_for(build).build_cost == tab.analysis.build_cost
        screen.refresh()
        root.update()
        assert tab.proposed_var.get() == "13"  # refresh same scope keeps the what-if price
        screen.year_var.set("2027")
        root.update()
        assert tab.proposed_var.get() == ""  # never carry a proposal into another year
        assert tab.current_profit.cget("text") == "Profit per part: $93.40"
        assert tab.proposed_profit.cget("text") == "Profit per part: Unavailable"
        assert "$100.00" in tab.price_label.cget("text")
        # 2026 and 2027 both priced: two bars joined by the price line.
        assert len(tab.chart.find_withtag("po")) == 2 and len(tab.chart.find_withtag("price_line")) == 1
        assert len(tab.chart.find_withtag("profit_line")) == 1
        assert chart_texts("profit_label") == ["$11.90", "$93.40"]
        tab.analysis = replace(tab.analysis, build_cost=Decimal(50))
        tab._draw_chart()
        assert chart_texts("profit_label") == ["-$31.50", "$50.00"]
        assert len(tab.chart.find_withtag("zero_line")) == 1 and chart_texts("zero_label") == ["$0"]
        assert tab.save_button.winfo_y() + tab.save_button.winfo_height() <= tab.save_button.master.winfo_height()
        # All summary blocks and Save remain inside the actual tab at a smaller desktop size.
        root.geometry("1000x700")
        root.update()
        actions = tab.save_button.master
        assert actions.winfo_y() + actions.winfo_height() <= tab.winfo_height()
        for profit, margin_label in ((tab.current_profit, tab.current_margin),
                                     (tab.proposed_profit, tab.proposed_margin)):
            assert profit.winfo_ismapped()
            assert profit.winfo_y() + profit.winfo_height() <= margin_label.winfo_y()
            assert profit.winfo_x() + profit.winfo_reqwidth() <= profit.master.winfo_width()
        assert tab.cost_tree.winfo_height() > 25
        assert tab.order_tree.winfo_height() > 25
        assert tab.chart.winfo_height() > 60 and tab.chart.winfo_width() > 200
    finally:
        root.destroy()


def test_part_without_build_still_shows_po_quantities_but_cannot_price_or_save(shop):
    import tkinter as tk
    from crystal_ball.pricing_gui import PricingFrame
    from crystal_ball.projection_model import PartRecord

    _, build, _ = shop
    po = PurchaseOrder(po_number="TEST-200", customer=build.customer, date_received="2026-02-01")
    po.add_line_item("TEST-NOBUILD", "B", 4, "2026-03-05")
    po.line_items[0].unit_price = 10
    PurchaseOrderStore.save(po)
    root = tk.Tk()
    try:
        frame = PricingFrame(root)
        frame.load(PartRecord(build.customer, build.part_number, "B"), 2026)
        frame.proposed_var.set("13")
        frame.load(PartRecord(build.customer, "TEST-NOBUILD", "B"), 2026)
        assert frame.analysis.build_cost is None and frame.proposed_var.get() == ""
        assert "Total: 4" in frame.quantity_label.cget("text")
        assert "$10.00" in frame.price_label.cget("text")
        assert "unavailable" in frame.cost_label.cget("text")
        assert "Unavailable" in frame.current_margin.cget("text")
        assert frame.current_profit.cget("text") == "Profit per part: Unavailable"
        assert frame.proposed_profit.cget("text") == "Profit per part: Unavailable"
        assert frame.save_button.instate(["disabled"])
        assert frame.proposed_entry.instate(["disabled"])
        assert "Found 0" in frame.notice.cget("text")
        assert frame.cost_tree.get_children() == ()
        assert len(frame.order_tree.get_children()) == 1
        with pytest.raises(ValueError, match="priced, saved Part Builder record"):
            save_analysis(frame.analysis)
        frame.load(None, 2026)
        assert frame.current_profit.cget("text") == "Profit per part: Unavailable"
        assert frame.proposed_profit.cget("text") == "Profit per part: Unavailable"
    finally:
        root.destroy()


def test_pricing_cpi_toggle_restates_past_prices_and_saves_the_dollar_basis(shop, tmp_path, monkeypatch):
    import tkinter as tk
    from crystal_ball import pricing_gui, ranking_trend
    from crystal_ball.inflation import CPI_ANNUAL
    from crystal_ball.persistence import CrystalBallStore
    from crystal_ball.projection_model import PartRecord

    class LaterDate(date):
        @classmethod
        def today(cls):
            return cls(2031, 1, 15)

    _, build, _ = shop
    document_store.setup_document_root(tmp_path / "Documents")
    monkeypatch.setattr(pricing_gui, "date", FixedDate)
    saved = []
    monkeypatch.setattr(pricing_gui, "show_generated_files", lambda *args, **kwargs: saved.append(args[2]))
    CrystalBallStore.set_history(build.customer, build.part_number, "B", 2025, 4, 64.0)
    old = PurchaseOrder(po_number="TEST-300", customer=build.customer, date_received="2024-01-10")
    old.add_line_item(build.part_number, "B", 4, "2024-06-01")
    old.line_items[0].unit_price = 20
    PurchaseOrderStore.save(old)
    adjusted = 20 * Decimal(str(CPI_ANNUAL[2025] / CPI_ANNUAL[2024]))
    part = PartRecord(build.customer, build.part_number, "B")
    root = tk.Tk()
    root.geometry("1100x700")
    try:
        frame = pricing_gui.PricingFrame(root)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.load(part, 2024)
        root.update()
        assert frame.price_label.cget("text") == "Weighted price: $20.00"
        assert frame.current_profit.cget("text") == "Profit per part: $13.40"
        assert frame.current_margin.cget("text") == "Margin: 67.00%"
        assert frame.proposed_cost.cget("text") == "Total build cost: $6.60"
        assert frame.current_frame.cget("text") == "Current pricing"
        assert frame.proposed_frame.cget("text") == "Proposed pricing"
        assert frame.chart_frame.cget("text") == f"{pricing.CHART_TITLE} | Nominal dollars"
        switch = frame.dollars_switch
        assert frame.dollars_var.get() == ranking_trend.NOMINAL and switch.enabled
        switch.event_generate("<Button-1>", x=switch.winfo_width() * 3 // 4, y=switch.winfo_height() // 2)
        root.update()
        assert frame.dollars_var.get() == ranking_trend.CPI_ADJUSTED
        # Adjustments are named only in the box titles; the cells show plain figures.
        assert frame.current_frame.cget("text") == "Current pricing (2025 dollars)"
        assert frame.price_label.cget("text") == f"Weighted price: {pricing.money(adjusted)}"
        assert frame.current_profit.cget("text") == f"Profit per part: {pricing.money(adjusted - Decimal('6.6'))}"
        assert frame.current_margin.cget("text") == f"Margin: {pricing.margin_text(margin(adjusted, Decimal('6.6')))}"
        # Proposed pricing alone plans for a year of inflation; the build steps keep today's cost.
        assert frame.proposed_frame.cget("text") == "Proposed pricing (+3% inflation)"
        assert frame.proposed_cost.cget("text") == "Total build cost: $6.80"
        assert frame.cost_label.cget("text") == "Total build cost: $6.60"
        frame.proposed_var.set("13")
        assert frame.proposed_profit.cget("text") == "Profit per part: $6.20"
        assert frame.proposed_margin.cget("text") == f"Margin: {pricing.margin_text(margin(Decimal(13), Decimal('6.798')))}"
        assert frame.chart_frame.cget("text") == f"{pricing.CHART_TITLE} | 2025 dollars (CPI-U)"
        labels = [frame.chart.itemcget(item, "text") for item in frame.chart.find_withtag("price_label")]
        assert labels == [pricing.money(adjusted)]  # 2020-2024; only 2024 has quantity
        # Price minus build cost uses the same restated price as the current margin.
        profit = [frame.chart.itemcget(item, "text") for item in frame.chart.find_withtag("profit_label")]
        assert profit == [pricing.money(adjusted - Decimal("6.6"))]
        assert "Prices in 2025 dollars (CPI-U)" in frame.chart_note.cget("text")
        assert frame.chart_note.winfo_ismapped()
        assert "not this shop's manufacturing costs" in frame.scope.cget("text")
        orders = [frame.order_tree.item(row, "values") for row in frame.order_tree.get_children()]
        assert [tuple(map(str, values)) for values in orders] == [("TEST-300", "4", "$20.00", "$80.00")]
        frame.save_button.invoke()
        data = json.loads(saved[0].with_suffix(".json").read_text())
        assert data["inflation_adjusted"] and data["dollar_basis"] == "2025 dollars (CPI-U)"
        assert Decimal(data["weighted_price"]) == 20 and Decimal(data["adjusted_weighted_price"]) == adjusted
        assert Decimal(data["years"][-1]["price_less_build_cost"]) == adjusted - Decimal("6.6")
        assert Decimal(data["build_cost"]) == Decimal("6.6") and Decimal(data["proposed_build_cost"]) == Decimal("6.798")
        assert data["proposed_cost_inflation"] == "0.03"
        assert Decimal(data["proposed_margin"]) == margin(Decimal(13), Decimal("6.798"))
        assert Decimal(data["current_profit_per_part"]) == adjusted - Decimal("6.6")
        assert Decimal(data["proposed_profit_per_part"]) == Decimal("6.202")
        with pymupdf.open(saved[0]) as document:
            text = "\n".join(page.get_text() for page in document)
        assert f"{pricing.CHART_TITLE} | 2025 dollars (CPI-U)" in text and pricing.money(adjusted) in text
        flat = text.replace("\n", " ")
        assert "CUUR0000SA0" in text and "as charged)" not in flat and "+ 3% inflation" not in flat
        assert "Current pricing (2025 dollars)" in flat and "Proposed pricing (+3% inflation)" in flat
        assert "Build cost: $6.80" in flat
        assert f"Profit per part: {pricing.money(adjusted - Decimal('6.6'))}" in flat
        assert "Profit per part: $6.20" in flat
        frame.dollars_var.set(ranking_trend.NOMINAL)
        assert frame.current_profit.cget("text") == "Profit per part: $13.40"
        assert frame.proposed_profit.cget("text") == "Profit per part: $6.40"
        frame.dollars_var.set(ranking_trend.CPI_ADJUSTED)

        frame.load(part, 2026)  # the toggle stays on for another year, like Rankings
        root.update()
        # 2026 has no annual CPI, so Current pricing is unadjusted and says nothing about it.
        assert frame.current_frame.cget("text") == "Current pricing"
        assert frame.proposed_frame.cget("text") == "Proposed pricing (+3% inflation)"
        assert frame.price_label.cget("text") == "Weighted price: $18.50"
        assert frame.current_margin.cget("text") == "Margin: 64.32%"
        frame.dollars_var.set(ranking_trend.NOMINAL)
        root.update()
        assert frame.price_label.cget("text") == "Weighted price: $18.50"
        assert frame.proposed_frame.cget("text") == "Proposed pricing"
        assert frame.proposed_cost.cget("text") == "Total build cost: $6.60"
        assert "Prices in" not in frame.chart_note.cget("text")
        assert "consumer purchasing power" not in frame.scope.cget("text")

        frame.dollars_var.set(ranking_trend.CPI_ADJUSTED)
        monkeypatch.setattr(pricing_gui, "date", LaterDate)
        root.event_generate("<<CPIDataUpdated>>", when="tail")
        root.update()
        assert "Inflation adjustment unavailable; showing nominal dollars" in frame.notice.cget("text")
        assert frame.chart_frame.cget("text") == f"{pricing.CHART_TITLE} | Nominal dollars"
        assert frame.price_label.cget("text") == "Weighted price: $18.50"
        assert frame.proposed_frame.cget("text") == "Proposed pricing"  # no CPI, so no allowance either
        assert frame.proposed_cost.cget("text") == "Total build cost: $6.60"
    finally:
        root.destroy()
