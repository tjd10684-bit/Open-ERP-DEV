import tkinter as tk
from types import SimpleNamespace
from tkinter import ttk

import pytest

from qms_common.record_picker import RecordList, RecordPicker, sort_value


COLUMNS = (("name", "Name", 180), ("quantity", "Qty", 80), ("date", "Date", 120))
RECORDS = [
    dict(id="a", name="Stra\u00dfe Bracket", quantity=100, date="2026-10-12", notes="blue"),
    dict(id="b", name="Acme Plate", quantity=2, date="2026-09-01", notes="red"),
    dict(id="c", name="Northwind Bracket", quantity=10, date="2026-10-01"),
]


def test_numeric_and_currency_values_sort_by_value():
    assert sort_value(2) < sort_value(10) < sort_value(100)
    assert sort_value("$2.00") < sort_value("$10.00") < sort_value("$1,000.00")
    assert sort_value("2026-09-01") < sort_value("2026-10-12")
    assert sort_value(None) == sort_value("")
    assert sort_value("NaN")[0] == 1


@pytest.fixture
def root():
    window = tk.Tk()
    yield window
    window.destroy()


def test_search_matches_all_columns_words_and_extra_fields(root):
    listing = RecordList(root, RECORDS, COLUMNS, search_keys=("notes",))
    listing.search_var.set("STRASSE blue")
    assert listing.tree.get_children() == ("a",)
    listing.search_var.set("10 2026-10")
    assert set(listing.tree.get_children()) == {"a", "c"}
    listing.search_var.set("missing")
    assert listing.tree.get_children() == ()
    listing.search_var.set("")
    assert len(listing.tree.get_children()) == 3


def test_sort_every_column_and_keep_selection(root):
    listing = RecordList(root, RECORDS, COLUMNS)
    listing.tree.selection_set("a")
    listing.sort_by("quantity")
    assert listing.tree.get_children() == ("b", "c", "a")
    listing.sort_by("quantity")
    assert listing.tree.get_children() == ("a", "c", "b")
    assert listing.tree.selection() == ("a",)
    listing.sort_by("date")
    assert listing.tree.get_children() == ("b", "c", "a")
    listing.sort_by("name")
    assert listing.tree.get_children() == ("b", "c", "a")
    assert listing.tree.heading("name", "text") == "Name [^]"
    listing.search_var.set("Acme")
    assert listing.tree.selection() == ()


def test_down_moves_from_search_to_first_result(root):
    listing = RecordList(root, RECORDS, COLUMNS)
    listing.pack()
    root.update()
    listing.search_entry.focus_force()
    root.update()
    listing.search_entry.event_generate("<Down>")
    root.update()
    assert listing.tree.selection() == ("b",)
    assert listing.tree.focus() == "b"


def test_typeahead_uses_same_search_fields_and_selects_exact_identity(root):
    listing = RecordList(root, RECORDS, COLUMNS, search_keys=("notes",))
    listing.pack()
    controller = listing.enable_typeahead("name")
    root.update()
    listing.search_entry.focus_force()
    root.update()
    listing.search_var.set("blue strasse")
    assert [row.id for row in controller.search(listing.search_var.get())] == ["a"]
    controller.show()
    controller.accept()
    assert listing.tree.selection() == ("a",)
    assert listing.tree.focus() == "a"
    assert listing.search_var.get() == "Stra\u00dfe Bracket"


def test_select_requires_a_record_and_returns_uuid(root, monkeypatch):
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
    errors = []
    monkeypatch.setattr("qms_common.record_picker.messagebox.showinfo", lambda *a, **k: errors.append(a))
    picker = RecordPicker(root, "Choose", RECORDS, COLUMNS)
    picker._select()
    assert errors and picker.result is None
    picker.tree.selection_set("c")
    picker._select()
    assert picker.result == "c"
    assert picker.selected_ids == ["c"]


@pytest.mark.parametrize("filter_when_checked", [False, True])
@pytest.mark.parametrize("checked_by_default", [False, True])
def test_filter_toggle_supports_show_and_hide_modes(root, monkeypatch, filter_when_checked, checked_by_default):
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
    picker = RecordPicker(
        root, "Choose", RECORDS, COLUMNS,
        filter_toggle=("Filter", lambda record: record["id"] != "b"),
        filter_when_checked=filter_when_checked,
        filter_checked_by_default=checked_by_default,
    )
    frame = next(child for child in picker._dialog.winfo_children() if isinstance(child, ttk.Frame))
    toggle = next(child for child in frame.winfo_children() if isinstance(child, ttk.Checkbutton))
    initially_visible = checked_by_default != filter_when_checked
    assert picker.tree.exists("b") is initially_visible
    toggle.invoke()
    assert picker.tree.exists("b") is not initially_visible
    toggle.invoke()
    assert picker.tree.exists("b") is initially_visible
    picker._dialog.destroy()


@pytest.mark.parametrize("checked_by_default", [False, True])
def test_hide_filter_populates_initial_list_only_once(root, monkeypatch, checked_by_default):
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
    calls = []
    original = RecordList.refresh

    def count_refresh(listing):
        calls.append(1)
        original(listing)

    monkeypatch.setattr(RecordList, "refresh", count_refresh)
    picker = RecordPicker(root, "Choose", RECORDS, COLUMNS,
                          filter_toggle=("Hide", lambda row: row["id"] != "b"),
                          filter_when_checked=True, filter_checked_by_default=checked_by_default)
    assert len(calls) == 1
    picker._dialog.destroy()


def test_multi_selection_survives_sort_but_not_filter(root, monkeypatch):
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
    picker = RecordPicker(
        root, "Choose", RECORDS, COLUMNS, multiple=True, preselect=("a", "c"),
    )
    picker.listing.sort_by("quantity")
    assert set(picker.tree.selection()) == {"a", "c"}
    picker.search_var.set("Northwind")
    picker._select()
    assert picker.selected_ids == ["c"]


CUSTOMER_COLUMNS = (("customer", "Customer", 160), ("part", "Part", 120), ("status", "Status", 80))
CUSTOMER_RECORDS = [
    dict(id="1", customer="Acme Co", part="P-1", status="Active"),
    dict(id="2", customer="acme co ", part="P-2", status="Obsolete"),
    dict(id="3", customer="Northwind", part="P-3", status="Active"),
    dict(id="4", customer="", part="P-4", status="Active"),
]


def test_customer_filter_appears_for_customer_columns_and_combines_with_search(root, monkeypatch):
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
    picker = RecordPicker(root, "Choose", CUSTOMER_RECORDS, CUSTOMER_COLUMNS)
    combo = picker.listing.customer_combo
    assert combo is not None
    # Spelling variants of one customer are one choice; blank customers are not a choice.
    assert list(combo.cget("values")) == ["(All customers)", "Acme Co", "Northwind"]
    assert set(picker.tree.get_children()) == {"1", "2", "3", "4"}
    picker.customer_var.set("Acme Co")
    combo.event_generate("<<ComboboxSelected>>")
    assert set(picker.tree.get_children()) == {"1", "2"}
    picker.search_var.set("P-2")
    assert picker.tree.get_children() == ("2",)
    picker.search_var.set("Northwind")
    assert picker.tree.get_children() == ()
    picker.search_var.set("")
    picker.customer_var.set("(All customers)")
    combo.event_generate("<<ComboboxSelected>>")
    assert len(picker.tree.get_children()) == 4
    picker._dialog.destroy()


def test_customer_filter_resets_when_the_other_filter_removes_that_customer(root, monkeypatch):
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
    picker = RecordPicker(
        root, "Choose", CUSTOMER_RECORDS, CUSTOMER_COLUMNS,
        filter_toggle=("Show obsolete", lambda record: record["status"] == "Active"),
    )
    assert list(picker.listing.customer_combo.cget("values")) == ["(All customers)", "Acme Co", "Northwind"]
    picker.customer_var.set("Northwind")
    picker.listing.refresh()
    assert picker.tree.get_children() == ("3",)
    picker.listing.records = [record for record in CUSTOMER_RECORDS if record["id"] in ("1", "2")]
    picker.listing.refresh()
    assert picker.customer_var.get() == "(All customers)"
    assert set(picker.tree.get_children()) == {"1", "2"}
    picker._dialog.destroy()


def test_no_customer_filter_without_a_customer_column(root, monkeypatch):
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
    assert RecordPicker(root, "Choose", RECORDS, COLUMNS).listing.customer_combo is None
    assert RecordList(root, CUSTOMER_RECORDS, CUSTOMER_COLUMNS).customer_combo is None


def test_double_click_heading_does_not_accept(root, monkeypatch):
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
    picker = RecordPicker(root, "Choose", RECORDS, COLUMNS)
    root.update()
    picker.tree.selection_set("a")
    picker._double_click(SimpleNamespace(x=10, y=5))
    assert picker.result is None
    bbox = picker.tree.bbox("a")
    assert bbox
    picker._double_click(SimpleNamespace(x=bbox[0] + 10, y=bbox[1] + 5))
    assert picker.result == "a"


def test_enter_accepts_and_escape_cancels(root, monkeypatch):
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self: None)
    picker = RecordPicker(root, "Choose", RECORDS, COLUMNS)
    root.update()
    picker.tree.selection_set("b")
    picker.tree.focus_force()
    root.update()
    picker._dialog.event_generate("<Return>")
    root.update()
    assert picker.result == "b"
    cancelled = RecordPicker(root, "Choose", [], COLUMNS)
    root.update()
    cancelled.listing.search_entry.focus_force()
    root.update()
    cancelled._dialog.event_generate("<Escape>")
    root.update()
    assert cancelled.result is None and cancelled.selected_ids == []
    assert not cancelled._dialog.winfo_exists()
