"""Historical quotes and read-only price graphs."""

from datetime import date, datetime, timezone
from functools import partial
import tkinter as tk
from types import SimpleNamespace
from uuid import uuid4

import pytest

from qms_common import database
from qms_common.inflation import CPI_ANNUAL
from quote_builder.history import list_history, price_series
from quote_builder.history_dialog import QuoteHistoryDialog
from quote_builder.persistence import QuoteStore, ensure_schema
from quote_builder.quote_model import Quote, QuoteLineItem


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = database.create_database_file(tmp_path / "history.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


def history_line(**changes):
    data = dict(
        customer="Customer A", part_number="P-1", revision="", quoted_on="2020-01-02",
        quote_number="OLD-1", quantity=4, price_each=20.0, extended_price=80.0,
        notes="Old notes", source_file="test.xlsx", source_sha256="abc",
        source_sheet="History", source_row=11, source_tier=1, source_total=80.0,
    )
    data.update(changes)
    return data


def import_history(lines, _path=None):
    """Store history rows as an importer would, without needing the importer."""
    with database.open_connection() as connection:
        ensure_schema(connection)
        for line in lines:
            data = {**line, "id": str(uuid4()), "imported_at": datetime.now(timezone.utc).isoformat()}
            connection.execute(
                f"INSERT INTO historical_quote_lines ({', '.join(data)}) VALUES ({', '.join('?' for _ in data)})",
                tuple(data.values()),
            )


def test_history_uses_frozen_lines_not_staged_part_and_all_customers_revisions(selected_database):
    import_history([history_line()], selected_database)
    quote = Quote(customer="Other Customer", quote_number="NEW", part_number="STAGED",
                  line_items=[QuoteLineItem(part_number="p-1", revision="B", quantity=8,
                                           price_each=10, extended_price=80)])
    QuoteStore.save(quote)
    rows = list_history(" P-1 ")
    assert len(rows) == 2
    assert {row["customer"] for row in rows} == {"Other Customer", "Customer A"}
    assert {row["revision"] for row in rows} == {"", "B"}
    assert {row["source"] for row in rows} == {"Open ERP", "Imported Excel"}
    assert list_history("STAGED") == []
    assert list_history("P1") == []
    assert list_history("P -1") == []
    with pytest.raises(ValueError, match="part number"):
        list_history(" ")


def test_price_series_keeps_quantities_customers_revisions_separate_and_cpi_explicit(selected_database):
    import_history([
        history_line(),
        history_line(source_row=12, quantity=8, quoted_on="2021-01-02"),
        history_line(source_row=13, customer="Other Customer"),
        history_line(source_row=14, revision="B"),
        history_line(source_row=15, quoted_on="2026-01-02"),
    ], selected_database)
    rows = list_history("P-1")
    nominal, excluded, base = price_series(rows)
    assert len(nominal) == 4 and sum(map(len, nominal.values())) == 5
    assert not excluded and base is None
    adjusted, excluded, base = price_series(rows, adjusted=True, today=date(2026, 10, 17))
    assert base == 2025
    assert sum(map(len, adjusted.values())) == 5
    assert not excluded
    current = adjusted[("Customer A", "", 4)][-1]
    assert current.unadjusted and current.value == current.nominal == 20
    point = adjusted[("Customer A", "", 4)][0]
    assert point.value == pytest.approx(20 * CPI_ANNUAL[2025] / CPI_ANNUAL[2020])
    assert point.nominal == 20
    assert not point.unadjusted
    rows[0]["quoted_on"] = ""
    _, excluded, _ = price_series(rows)
    assert len(excluded) == 1
    with pytest.raises(ValueError, match="unavailable"):
        price_series(rows, adjusted=True, today=date(2030, 1, 1))


def test_history_dialog_filters_chart_and_hover_without_editing(selected_database, monkeypatch):
    monkeypatch.setattr("quote_builder.history_dialog.price_series", partial(price_series, today=date(2026, 10, 17)))
    import_history([
        history_line(),
        history_line(source_row=12, quantity=8, price_each=10),
        history_line(source_row=13, quoted_on="2026-01-02", revision="B", customer="Customer B"),
        history_line(source_row=14, quoted_on="2026-02-02", price_each=25),
        history_line(source_row=15, quoted_on="2026-03-02", price_each=30),
    ], selected_database)
    before = list_history("P-1")
    root = tk.Tk()
    root.withdraw()
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
    try:
        view = QuoteHistoryDialog(root, "P-1")
        root.deiconify()
        view.dialog.update()
        view.draw()
        assert len(view.listing.records) == 5
        assert len(view.hover_points) == 5
        assert not view.canvas.find_withtag("unadjusted_connection")
        assert view.close_button.winfo_rooty() + view.close_button.winfo_height() <= (
            view.dialog.winfo_rooty() + view.dialog.winfo_height()
        )
        assert view.customer_var.get() == view.revision_var.get() == view.quantity_var.get() == "All"
        view.quantity_var.set("4")
        view.refresh()
        assert len(view.listing.records) == 4
        view.adjusted_var.set(True)
        view.draw()
        view.dialog.update()
        view.draw()
        assert len(view.hover_points) == 4
        assert "3 current-year point(s) unadjusted" in view.status.cget("text")
        connections = view.canvas.find_withtag("unadjusted_connection")
        assert len(connections) == 2
        assert all(view.canvas.itemcget(item, "dash") == "2 4" for item in connections)
        x, y, _ = view.hover_points[0]
        view.hover(SimpleNamespace(x=x, y=y))
        assert view.canvas.find_withtag("tooltip")
        view.listing.search_var.set("Customer B")
        assert len(view.hover_points) == 1
        x, y, _ = view.hover_points[0]
        view.hover(SimpleNamespace(x=x, y=y))
        tooltip = " ".join(view.canvas.itemcget(item, "text")
                           for item in view.canvas.find_withtag("tooltip")
                           if view.canvas.type(item) == "text")
        assert "Unadjusted:" in tooltip and "CPI-adjusted (" not in tooltip
        view.listing.search_var.set("")
        view.quantity_var.set("All")
        view.adjusted_var.set(False)
        view.customer_var.set("Customer A (customer)")
        view.refresh()
        assert len(view.hover_points) == 4
        assert not view.canvas.find_withtag("unadjusted_connection")
        view.revision_var.set("(unknown) (rev)")
        view.refresh()
        assert len(view.hover_points) == 4
        assert list_history("P-1") == before
        view.dialog.geometry("800x640")
        view.dialog.update()
        assert view.close_button.winfo_rooty() + view.close_button.winfo_height() <= (
            view.dialog.winfo_rooty() + view.dialog.winfo_height()
        )
        assert view.status.winfo_rooty() + view.status.winfo_height() < view.close_button.winfo_rooty()
    finally:
        root.destroy()


def test_cpi_current_year_exception_does_not_apply_to_other_missing_years(selected_database):
    import_history([
        history_line(quoted_on="1999-01-02"),
        history_line(source_row=12, quoted_on="2026-01-02"),
        history_line(source_row=13, quoted_on="2027-01-02"),
    ], selected_database)
    series, excluded, base = price_series(
        list_history("P-1"), adjusted=True, today=date(2026, 10, 17),
    )
    assert base == 2025
    assert len(excluded) == 2
    assert any("1999" in reason for reason in excluded)
    assert any("2027" in reason for reason in excluded)
    assert len(series[("Customer A", "", 4)]) == 1
    assert series[("Customer A", "", 4)][0].unadjusted


def test_history_button_uses_selected_line_not_staged_part(selected_database, monkeypatch):
    from quote_builder.gui import QuoteBuilderFrame

    root = tk.Tk()
    root.withdraw()
    try:
        frame = QuoteBuilderFrame(root)
        frame.part_number_var.set("STAGED")
        frame.quote.line_items = [QuoteLineItem(part_number="FROZEN")]
        frame._refresh_line_items()
        frame.line_items_tree.selection_set("0")
        opened = []
        monkeypatch.setattr("quote_builder.gui.QuoteHistoryDialog", lambda parent, part: opened.append(part))
        frame._open_history()
        assert opened == ["FROZEN"]
        assert not hasattr(frame, "line_items_total_label")
    finally:
        root.destroy()
