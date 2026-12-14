import tkinter as tk
from tkinter import ttk
from types import SimpleNamespace

import pytest

from qms_common import window_geometry
from qms_common.search_field import RecordSearch, SearchField, SearchResult, matching_records, searchable_combobox


@pytest.fixture
def root():
    window = tk.Tk()
    window.geometry("800x400")
    yield window
    window.destroy()


def make_field(root, *, on_pick=None, on_edit=None, search=None):
    variable = tk.StringVar(root)
    picked = []
    records = [
        dict(id="one", part="P-1", revision="A", description="Stra\u00dfe Bracket"),
        dict(id="two", part="P-1", revision="B", description="Northwind Plate"),
    ]
    field = SearchField(
        root, textvariable=variable, on_pick=on_pick or picked.append, on_edit=on_edit,
        search=search or (lambda query: matching_records(
            query, records, value_key="part", label_keys=("part", "revision", "description"),
        )),
    )
    field.pack(fill="x")
    root.update()
    field.focus_force()
    root.update()
    return field, variable, picked


def test_matching_across_columns_unicode_and_multiple_words():
    result = matching_records(
        "strasse B", [dict(id="one", part="P-1", revision="B", description="Stra\u00dfe")],
        value_key="part", label_keys=("part", "revision", "description"),
    )
    assert result == [SearchResult("one", "P-1 | B | Stra\u00dfe", "P-1")]


def test_typing_does_not_take_focus_and_enter_returns_exact_record(root):
    field, variable, picked = make_field(root)
    variable.set("P-1")
    field.suggestions.show()
    root.update()
    assert root.focus_get() == field
    assert len(field.suggestions.results) == 2
    field.event_generate("<Down>")
    field.event_generate("<Return>")
    root.update()
    assert picked[0].id == "two"
    assert variable.get() == "P-1"
    assert field.suggestions.selected.id == "two"
    assert field.suggestions.popup is None


def test_edit_paste_and_clear_invalidate_identity(root):
    edited = []
    field, variable, _ = make_field(root, on_edit=lambda: edited.append(variable.get()))
    variable.set("Bracket")
    field.suggestions.show()
    field.suggestions.accept()
    assert field.suggestions.selected.id == "one"
    variable.set("manual")
    assert field.suggestions.selected is None
    assert edited[-1] == "manual"
    variable.set("")
    assert field.suggestions.pending is None
    assert field.suggestions.popup is None


def test_escape_focus_loss_and_destroy_close_popup_and_cancel_timer(root):
    field, variable, _ = make_field(root)
    variable.set("P")
    field.suggestions.show()
    field.event_generate("<Escape>")
    assert field.suggestions.popup is None
    variable.set("P-")
    assert field.suggestions.pending is not None
    field.event_generate("<FocusOut>")
    assert field.suggestions.pending is None
    variable.set("P-1")
    field.suggestions.show()
    popup = field.suggestions.popup
    field.destroy()
    assert not popup.winfo_exists()
    variable.set("safe after destruction")


def test_mouse_choice_and_failed_selection(root):
    field, variable, picked = make_field(root)
    variable.set("P-1")
    field.suggestions.show()
    root.update()
    field.suggestions._click(SimpleNamespace(y=field.suggestions.listbox.bbox(1)[1] + 2))
    assert picked[0].id == "two"
    field.suggestions.on_pick = lambda result: False
    variable.set("Bracket")
    field.suggestions.show()
    field.suggestions.accept()
    assert variable.get() == "Bracket"
    assert field.suggestions.selected is None


def test_empty_matches_limit_and_failure_are_explicit(root, monkeypatch):
    errors = []
    monkeypatch.setattr("qms_common.search_field.messagebox.showerror", lambda *a, **k: errors.append(a))
    field, variable, _ = make_field(root, search=lambda query: [])
    variable.set("none")
    field.suggestions.show()
    assert field.suggestions.popup is None
    field.suggestions.search = lambda query: [SearchResult(str(i), str(i), str(i)) for i in range(75)]
    field.suggestions.show()
    assert len(field.suggestions.results) == 50
    assert "50 of 75" in field.suggestions.status.cget("text")
    def fail(query):
        raise RuntimeError("offline")
    field.suggestions.search = fail
    field.suggestions.show()
    assert errors and "offline" in errors[0][1]
    assert field.suggestions.popup is None


def test_loader_updated_display_is_not_overwritten_with_stale_label(root):
    field, variable, _ = make_field(root, on_pick=lambda result: variable.set("RENAMED"))
    variable.set("Bracket")
    field.suggestions.show()
    field.suggestions.accept()
    assert variable.get() == "RENAMED"
    assert field.suggestions.selected.value == "RENAMED"


def test_combobox_keeps_dropdown_values_and_existing_selection_event(root):
    variable = tk.StringVar(root)
    seen = []
    combo = ttk.Combobox(root, textvariable=variable, values=("First Company", "Northwind Robotics"))
    combo.pack()
    combo.bind("<<ComboboxSelected>>", lambda event: seen.append(variable.get()))
    controller = searchable_combobox(combo, variable)
    root.update()
    combo.focus_force()
    root.update()
    variable.set("robot")
    controller.show()
    assert controller.results[0].value == "Northwind Robotics"
    controller.accept()
    assert seen == ["Northwind Robotics"]
    assert combo.current() == 1
    assert len(combo.cget("values")) == 2


@pytest.mark.parametrize("target", ["combobox", "entry"])
def test_native_dropdown_focus_does_not_break_search_updates(root, target):
    errors = []
    root.report_callback_exception = lambda *error: errors.append(error)
    combo_variable = tk.StringVar(root)
    combo = ttk.Combobox(root, textvariable=combo_variable, values=("First", "Second"))
    combo.pack()
    combo_controller = searchable_combobox(combo, combo_variable)
    field, field_variable, _ = make_field(root)
    variable, controller = (
        (combo_variable, combo_controller) if target == "combobox"
        else (field_variable, field.suggestions)
    )
    root.tk.call("ttk::combobox::Post", combo)
    popdown = root.tk.call("ttk::combobox::PopdownWindow", combo)
    listbox = f"{popdown}.f.l"
    try:
        root.tk.call("focus", "-force", listbox)
        root.update()
        assert str(root.tk.call("focus")) == listbox
        controller.selected = SearchResult("old", "Old", "Old")
        variable.set("Second")
        controller.show()
        assert errors == []
        assert controller.selected is None
        assert controller.pending is None
        assert controller.popup is None
    finally:
        root.tk.call("ttk::combobox::Unpost", combo)


def test_dynamic_combobox_refresh_retains_query_and_loads_current_value(root):
    variable = tk.StringVar(root)
    combo = ttk.Combobox(root, textvariable=variable, values=("Old Profile",))
    combo.pack()

    def refresh(value):
        combo.configure(values=(value, "Second Profile"))
        variable.set("")

    combo.configure(postcommand=(combo.register(refresh), "New Profile"))
    controller = searchable_combobox(combo, variable)
    root.update()
    combo.focus_force()
    root.update()
    variable.set("new")
    controller.show()
    assert variable.get() == "new"
    assert [row.value for row in controller.results] == ["New Profile"]
    controller.accept()
    assert variable.get() == "New Profile"


def test_changed_dropdown_rejects_stale_selection(root, monkeypatch):
    errors = []
    monkeypatch.setattr("qms_common.search_field.messagebox.showerror", lambda *a, **k: errors.append(a))
    variable = tk.StringVar(root, value="old")
    combo = ttk.Combobox(root, textvariable=variable, values=("Old Profile",))
    combo.pack()
    controller = searchable_combobox(combo, variable)
    root.update()
    combo.focus_force()
    root.update()
    controller.show()
    combo.configure(values=("Replacement",))
    controller.accept()
    assert errors and "changed" in errors[0][1]
    assert variable.get() == "old"
    assert controller.selected is None


def test_selection_failure_is_reported_without_committing_query(root, monkeypatch):
    errors = []
    monkeypatch.setattr("qms_common.search_field.messagebox.showerror", lambda *a, **k: errors.append(a))

    def fail(result):
        raise RuntimeError("Record was removed")

    field, variable, _ = make_field(root, on_pick=fail)
    variable.set("Bracket")
    pending = field.suggestions.pending
    field.suggestions.show()
    assert pending not in root.tk.call("after", "info")
    field.suggestions.accept()
    assert errors and "Record was removed" in errors[0][1]
    assert variable.get() == "Bracket"
    assert field.suggestions.selected is None


def test_record_search_reads_once_per_visit_to_the_field(root):
    records = [dict(id="one", part="P-1", revision="A", description="Bracket")]
    loads = []
    search = RecordSearch(lambda: loads.append(1) or list(records), value_key="part", label_keys=("part",))
    field, variable, _picked = make_field(root, search=search)
    for text in ("P", "P-", "P-1"):
        variable.set(text)
        field.suggestions.show()
    assert len(loads) == 1 and [r.id for r in field.suggestions.results] == ["one"]

    records.append(dict(id="two", part="P-12"))
    root.focus_force()
    root.update()
    field.focus_force()
    root.update()
    field.suggestions.show()
    assert len(loads) == 2 and [r.id for r in field.suggestions.results] == ["one", "two"]


@pytest.mark.parametrize("area,origin,expected", [
    ((1920, 0, 3840, 1040), (2200, 300), (2200, 324)),
    ((-1920, 0, 0, 1040), (-1700, 300), (-1700, 324)),
    ((0, -1080, 1920, -40), (200, -100), (200, -174)),
    ((0, 1080, 1920, 2120), (200, 1300), (200, 1324)),
    ((-1880, -1080, 0, -40), (-100, -100), (-580, -174)),
])
def test_popup_stays_on_owning_monitor_and_within_its_work_area(root, monkeypatch, area, origin, expected):
    field, variable, _ = make_field(root)
    monkeypatch.setattr(window_geometry, "_work_area", lambda parent: area)
    monkeypatch.setattr(field, "winfo_rootx", lambda: origin[0])
    monkeypatch.setattr(field, "winfo_rooty", lambda: origin[1])
    monkeypatch.setattr(field, "winfo_width", lambda: 200)
    monkeypatch.setattr(field, "winfo_height", lambda: 24)
    variable.set("P-1")
    field.suggestions.show()
    root.update()

    popup = field.suggestions.popup
    assert (popup.winfo_rootx(), popup.winfo_rooty()) == expected
    assert (popup.winfo_width(), popup.winfo_height()) == (580, 74)


def test_open_popup_follows_window_and_field_layout_without_restarting_search(root, monkeypatch):
    monkeypatch.setattr(window_geometry, "_work_area", lambda parent: (0, 0, 1600, 1000))
    root.geometry("800x400+100+100")
    searches = []
    results = [SearchResult("one", "P-1 A", "P-1"), SearchResult("two", "P-1 B", "P-1")]
    field, variable, picked = make_field(root, search=lambda query: searches.append(query) or results)
    variable.set("P-1")
    field.suggestions.show()
    field.suggestions.move(1)
    root.update()
    popup = field.suggestions.popup

    for change in (
        lambda: root.geometry("800x400+300+200"),
        lambda: root.geometry("900x400+400+250"),
        lambda: field.pack_configure(padx=40, pady=60),
    ):
        change()
        root.update()
        assert field.suggestions.popup is popup
        assert (popup.winfo_rootx(), popup.winfo_rooty()) == (
            field.winfo_rootx(), field.winfo_rooty() + field.winfo_height(),
        )
        assert popup.winfo_width() == field.winfo_width()
        assert field.suggestions.listbox.curselection() == (1,)

    assert searches == ["P-1"]
    assert root.focus_get() == field
    field.suggestions.accept()
    assert picked == [results[1]]


@pytest.mark.parametrize("hide_target", ["field", "window"])
def test_popup_hides_with_owner_and_leaves_existing_window_bindings_intact(root, hide_target):
    calls, errors = [], []
    root.report_callback_exception = lambda *error: errors.append(error)
    root.bind("<Configure>", lambda event: calls.append(event.widget))
    original_binding = root.bind("<Configure>")
    field, variable, _ = make_field(root)
    variable.set("P-1")
    field.suggestions.show()
    root.update()
    popup = field.suggestions.popup

    if hide_target == "field":
        field.pack_forget()
    else:
        root.withdraw()
    root.update()
    assert field.suggestions.popup is None
    assert not popup.winfo_exists()
    assert root.bind("<Configure>").strip() == original_binding.strip()

    field.destroy()
    root.deiconify()
    calls.clear()
    root.geometry("900x500+100+100")
    root.update()
    assert root in calls
    assert not errors
