from datetime import date
import tkinter as tk

import pytest

from crystal_ball import gui
from crystal_ball.projection_model import HistoryEntry, OrderRecord, PartRecord


@pytest.fixture
def screen(monkeypatch):
    parts = [
        PartRecord(
            "Acme", "A-100", "", stock=2,
            history={
                2022: HistoryEntry(2022, 7),
                2023: HistoryEntry(2023, 5),
                2024: HistoryEntry(2024, 2),
                2025: HistoryEntry(2025, 3, 12.50),
            },
        ),
        PartRecord(
            "Beta", "B-200", "",
            history={2024: HistoryEntry(2024, 8), 2025: HistoryEntry(2025, 6, 20)},
        ),
        PartRecord("Acme", "Inactive", "", stock=4),
    ]
    monkeypatch.setattr(gui.CrystalBallStore, "load_parts", lambda: parts)
    root = tk.Tk()
    root.geometry("900x650")
    frame = gui.CrystalBallFrame(root)
    frame.pack(fill=tk.BOTH, expand=True)
    frame.year_var.set("2025")
    root.update()
    yield frame
    root.destroy()


def totals(screen):
    return dict(zip(screen.tree["columns"], screen.totals_tree.item("totals", "values")))


def test_totals_cover_numeric_columns_and_round_like_displayed_rows(screen):
    values = totals(screen)
    assert [values[f"y{i}"] for i in range(5)] == ["0", "7", "5", "10", "9"]
    assert values["avg"] == "8"
    assert values["pace"] == "9"
    assert values["delta"] == "+1"
    assert values["stock"] == "2"
    assert values["short"] == "0"
    assert values["revenue"] == "32.50"
    assert values["last"] == ""


def test_totals_follow_all_filters_year_refresh_and_empty_results(screen):
    screen.customer_var.set("Acme")
    assert totals(screen)["y4"] == "3"
    screen.show_inactive_var.set(True)
    screen._populate()
    assert totals(screen)["stock"] == "6"
    screen.search_var.set("Inactive")
    screen._populate()  # what the typing delay does
    assert totals(screen)["y4"] == "0"
    assert totals(screen)["stock"] == "4"
    screen.search_var.set("no matching part")
    screen._populate()  # what the typing delay does
    assert totals(screen)["revenue"] == "0.00"
    assert totals(screen)["avg"] == "0"
    screen.search_var.set("")
    screen._populate()  # what the typing delay does
    screen.only_short_var.set(True)
    screen._populate()
    assert totals(screen)["stock"] == "0"
    screen.only_short_var.set(False)
    screen.year_var.set("2024")
    assert totals(screen)["y4"] == "2"
    screen.refresh()
    assert totals(screen)["y4"] == "2"


def test_schedule_scope_includes_inactive_and_reports_missing_without_creating_parts(screen):
    screen.show_schedule_parts([(" Acme ", "INACTIVE", ""), ("Acme", "Absent", "B")], "PO EX-1")
    assert len(screen.tree.get_children()) == 1
    assert screen.tree.set(screen.tree.selection()[0], "part") == "Inactive"
    assert totals(screen)["stock"] == "4"
    notice = screen.schedule_notice.cget("text")
    assert "1 of 2" in notice and "Absent Rev B" in notice
    screen.show_schedule_parts([("Acme", "Absent", "B")], "PO EX-2")
    assert not screen.tree.get_children() and totals(screen)["stock"] == "0"
    assert "0 of 1" in screen.schedule_notice.cget("text")
    screen.clear_schedule_filter()
    assert not screen.show_inactive_var.get() and totals(screen)["stock"] == "2"

    assert screen.show_schedule_parts([("Acme", "Inactive", "")], "ordered together", origin="Edgar") == 1
    assert screen.schedule_notice.cget("text").startswith("From Edgar (ordered together): 1 of 1")
    assert screen.schedule_filter_button.cget("text") == "Clear Filter"
    screen.clear_schedule_filter()


def test_footer_stays_visible_aligned_and_does_not_select_a_part(screen):
    root = screen.winfo_toplevel()
    screen.tree.column("part", width=240)
    screen.tree.column("y4", width=110)
    screen._sync_totals_columns()
    screen.tree.xview_moveto(1)
    root.update()
    assert screen.totals_tree.winfo_ismapped()
    assert screen.totals_tree.winfo_y() > screen.tree.winfo_y() + screen.tree.winfo_height()
    for column in screen.tree["columns"]:
        assert screen.totals_tree.column(column, "width") == screen.tree.column(column, "width")
    assert screen.totals_tree.xview()[0] == pytest.approx(screen.tree.xview()[0], abs=0.002)
    screen._parts.extend(
        PartRecord("More", f"Extra-{index}", "", history={2025: HistoryEntry(2025, 1)})
        for index in range(40)
    )
    screen._populate()
    screen.tree.yview_moveto(1)
    screen._sort_by("y4")
    root.update()
    assert totals(screen)["y4"] == "49"
    assert screen.totals_tree.winfo_ismapped()
    root.geometry("1100x650")
    root.update()
    for column in screen.tree["columns"]:
        assert screen.totals_tree.column(column, "width") == screen.tree.column(column, "width")
    assert screen.totals_tree.get_children() == ("totals",)
    assert str(screen.totals_tree["selectmode"]) == "none"


def test_current_year_totals_equal_sums_of_formatted_visible_cells(screen):
    screen.year_var.set(str(date.today().year))
    screen._populate()
    rows = [screen.tree.item(iid, "values") for iid in screen.tree.get_children()]
    values = totals(screen)
    for column in ("avg", "pace", "delta"):
        index = list(screen.tree["columns"]).index(column)
        assert int(values[column].replace(",", "")) == sum(
            int(row[index].replace(",", "")) for row in rows
        )


def test_due_date_totals_detail_and_missing_date_warning(screen):
    screen._parts[:] = [
        PartRecord("Acme", "Carryover", "A", orders=[
            OrderRecord("dated", "PO1", "2024-12-17", 12, 5, due_date="2025-02-12"),
            OrderRecord("undated", "PO2", "2024-12-18", 7),
        ])
    ]
    screen.year_var.set("2025")
    screen._populate()
    assert totals(screen)["y4"] == "12"
    assert totals(screen)["revenue"] == "60.00"
    assert "2025 due qty 12" in screen.summary_label.cget("text")
    assert "1 order lines missing due dates" in screen.summary_label.cget("text")
    screen.tree.selection_set(screen.tree.get_children()[0])
    screen._show_detail()
    rows = [screen.order_tree.item(iid, "values") for iid in screen.order_tree.get_children()]
    assert any(row[:2] == ("2024-12-17", "2025-02-12") for row in rows)
    assert any(row[1] == "Missing (excluded)" for row in rows)
    screen.year_var.set("2024")
    screen.show_inactive_var.set(True)
    screen._populate()
    assert totals(screen)["y4"] == "0"


def test_invalid_due_date_is_reported_on_refresh(screen, monkeypatch):
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda title, message, **kwargs: errors.append(message))
    monkeypatch.setattr(gui.CrystalBallStore, "load_parts", lambda: [
        PartRecord("Acme", "Bad date", "", orders=[
            OrderRecord("invalid", "BAD", "2024-12-17", 12, due_date="2025-02-30"),
        ])
    ])
    screen.refresh()
    assert len(errors) == 1
    assert "PO BAD has an invalid due date" in errors[0]
    assert screen.tree.get_children() == ()
