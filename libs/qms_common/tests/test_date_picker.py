import tkinter as tk

from qms_common.date_picker import DatePicker


def test_shared_picker_selects_iso_date_and_keeps_invoice_alias():
    from invoicing.gui import _DatePicker

    assert _DatePicker is DatePicker
    root = tk.Tk()
    root.withdraw()
    selected = []

    def select_day():
        def visit(widget):
            if widget.winfo_class() == "TButton" and widget.cget("text") == "14":
                widget.invoke()
                return True
            return any(visit(child) for child in widget.winfo_children())
        assert visit(root)

    root.after(25, select_day)
    try:
        DatePicker(root, "2026-09-21", selected.append)
        assert selected == ["2026-09-14"]
    finally:
        root.destroy()


def test_shared_picker_month_navigation_handles_year_boundary():
    picker = DatePicker.__new__(DatePicker)
    picker._refresh = lambda: None
    picker._year, picker._month = 2026, 1
    picker._change_month(-1)
    assert (picker._year, picker._month) == (2025, 12)
    picker._change_month(1)
    assert (picker._year, picker._month) == (2026, 1)
    picker._year, picker._month = 1, 1
    picker._change_month(-1)
    assert (picker._year, picker._month) == (1, 1)

def _day_buttons(widget):
    found = []
    if widget.winfo_class() == "TButton" and widget.cget("text").isdigit():
        found.append(widget)
    for child in widget.winfo_children():
        found.extend(_day_buttons(child))
    return found


def test_parse_date_accepts_common_separators():
    from datetime import date
    from qms_common.date_picker import parse_date

    assert parse_date("2026/10/13") == date(2026, 10, 13)
    assert parse_date(" 2026-10-13 ") == date(2026, 10, 13)
    assert parse_date("2026.10.13") == date(2026, 10, 13)
    assert parse_date("") is None and parse_date("soon") is None


def test_shared_picker_highlights_today_and_enter_picks_it():
    from datetime import date

    today = date.today()
    root = tk.Tk()
    root.geometry("80x40+-3000+-3000")
    selected, seen = [], {}

    def inspect():
        buttons = _day_buttons(root)
        today_buttons = [b for b in buttons if str(b.cget("style")) == "Today.TButton"]
        seen["today"] = [b.cget("text") for b in today_buttons]
        dialog = today_buttons[0].winfo_toplevel()
        root.after(2000, lambda: dialog.winfo_exists() and dialog.destroy())
        seen["focused"] = str(dialog.tk.call("focus", "-lastfor", dialog)) == str(today_buttons[0])
        today_buttons[0].event_generate("<Return>")

    root.after(300, inspect)
    try:
        DatePicker(root, "", selected.append)
        assert seen["today"] == [str(today.day)]
        assert seen["focused"]
        assert selected == [today.isoformat()]
    finally:
        root.destroy()


def test_shared_picker_marks_field_date_and_today_button():
    from datetime import date

    root = tk.Tk()
    root.withdraw()
    selected, seen = [], {}

    def inspect():
        buttons = _day_buttons(root)
        seen["chosen"] = [b.cget("text") for b in buttons if str(b.cget("style")) == "Chosen.TButton"]
        seen["today"] = [b for b in buttons if str(b.cget("style")) == "Today.TButton"]
        dialog = buttons[0].winfo_toplevel()
        root.after(2000, lambda: dialog.winfo_exists() and dialog.destroy())

        def visit(widget):
            if widget.winfo_class() == "TButton" and widget.cget("text").startswith("Today"):
                widget.invoke()
                return True
            return any(visit(child) for child in widget.winfo_children())
        assert visit(root)

    root.after(50, inspect)
    try:
        DatePicker(root, "2001/02/03", selected.append)
        assert seen["chosen"] == ["3"] and seen["today"] == []
        assert selected == [date.today().isoformat()]
    finally:
        root.destroy()


def test_every_picker_is_the_shared_sunday_first_calendar():
    from po_builder.gui import _DatePicker as po_picker
    from quote_builder.gui import _DatePicker as quote_picker

    assert po_picker is DatePicker and quote_picker is DatePicker
    root = tk.Tk()
    root.withdraw()
    seen = {}

    def inspect():
        buttons = _day_buttons(root)
        grid = buttons[0].master
        seen["header"] = [w.cget("text") for w in grid.grid_slaves(row=0)][::-1]
        first = next(b for b in buttons if b.cget("text") == "1")
        seen["first"] = (first.grid_info()["row"], first.grid_info()["column"])
        seen["sunday_6"] = next(b for b in buttons if b.cget("text") == "6").grid_info()["column"]
        first.winfo_toplevel().destroy()

    root.after(50, inspect)
    try:
        DatePicker(root, "2026-12-14", lambda _value: None)
        assert seen["header"] == ["Su", "Mo", "Tu", "We", "Th", "Fr", "Sa"]
        assert seen["first"] == (1, 2)  # Tuesday, December 1, 2026
        assert seen["sunday_6"] == 0
    finally:
        root.destroy()
