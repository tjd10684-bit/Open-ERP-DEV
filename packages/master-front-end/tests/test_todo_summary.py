import tkinter as tk
from datetime import date, timedelta

import pytest

from master_front_end import todo_window
from master_front_end.access import Access
from master_front_end.shell import MasterShell
from master_front_end.todo_summary import (
    INVOICE, PO, QUOTE, TodoSettings, build_summary, invoice_items, load_settings, load_summary, pick_message, po_items,
    quote_items, save_settings, set_skipped_today, skipped_today, write_pdf,
)
from master_schedule.schedule_model import InvoiceRef, ScheduleRow
from qms_common import database
from qms_common.administrator import set_administrator, set_signed_in_employee
from quote_builder.followup import FollowUpStore
from quote_builder.persistence import QuoteStore
from quote_builder.quote_model import Quote, QuoteLineItem

TODAY = date(2026, 11, 18)


def line(po="100", due="2026-11-20", part="P-1", **kwargs):
    values = dict(line_id=f"line-{po}-{part}-{due}", purchase_order_id=f"po-{po}", po_number=po, customer="Acme Co",
                  part_number=part, revision="B", quantity=10, due_date=due)
    values.update(kwargs)
    return ScheduleRow(**values)


def unpaid(number="INV-1", date_text="2026-10-19", paid="", invoice_id=None):
    return InvoiceRef(invoice_id or f"id-{number}", number, date_text, "Net 30", paid, 1, 5.0)


def quote(number="Q-1", due="2026-11-20", status="Open", person="p1"):
    return dict(quote_id=f"id-{number}", quote_number=number, customer="Acme Co", salesperson_id=person,
                salesperson="Dana", sent_date="2026-11-01", follow_up_date=due, status=status, parts="P-1")


def numbers(items):
    return [item.reference for item in items]


def test_api_reminders_ignore_components_and_skip_quote_reads_for_shop_floor(tk_root, monkeypatch):
    from erp_api.client import ApiClient

    client = ApiClient("http://localhost", "test-token")
    monkeypatch.setattr(client, "master_schedule_rows", lambda: [
        line("1"), line("2", is_component_job=True), line("3", closed=True),
    ])
    monkeypatch.setattr(client, "sent_quote_follow_ups", lambda: pytest.fail("Shop floor should not fetch quotes"))
    monkeypatch.setattr("master_front_end.todo_summary.ScheduleStore.load_rows",
                        lambda: pytest.fail("API reminders should not use the local schedule store"))
    summary = load_summary(tk_root, include_billing=False, today=TODAY, settings=TodoSettings(), api_client=client)
    assert [section.key for section in summary.sections] == [PO]
    assert numbers(summary.sections[0].items) == ["1"]


def test_po_section_looks_two_weeks_ahead_and_lists_overdue_lines_first():
    rows = [
        line("1", "2026-11-02"),             # overdue
        line("2", "2026-11-18"),             # due today
        line("3", "2026-12-02"),             # exactly 14 days
        line("4", "2026-12-03"),             # 15 days: not yet
        line("5", "2026-11-25", closed=True),
        line("6", "2026-11-25", board_location="Delivered"),
        line("7", "2026-11-25", order_type="Blanket"),
        line("8", ""),
    ]
    assert numbers(po_items(rows, TODAY, 14)) == ["1", "2", "3"]
    first = po_items(rows, TODAY, 14)[0]
    assert (first.customer, first.detail, first.extra) == ("Acme Co", "P-1 Rev B", "10")
    assert first.when(TODAY) == "16 days late"


def test_invoice_section_looks_five_days_ahead_and_counts_each_invoice_once():
    shared = unpaid("INV-3", "2026-10-10", invoice_id="shared")
    rows = [
        line("1", invoices=[unpaid("INV-1", "2026-10-19")]),                    # due today
        line("2", invoices=[unpaid("INV-2", "2026-10-24")]),                    # due in 5 days
        line("3", invoices=[unpaid("INV-4", "2026-10-25")]),                    # 6 days: not yet
        line("4", invoices=[unpaid("INV-5", "2026-10-01", paid="2026-10-30")]),  # paid
        line("5", invoices=[shared]),
        line("6", invoices=[shared]),                                           # same invoice, second PO
        line("7", closed=True, invoices=[unpaid("INV-6", "2026-10-01")]),
    ]
    items = invoice_items(rows, TODAY, 5)
    assert numbers(items) == ["INV-3", "INV-1", "INV-2"]
    assert items[0].detail == "5, 6" and items[0].when(TODAY) == "9 days late"


def test_quote_section_looks_five_days_ahead_and_skips_closed_quotes():
    records = [
        quote("Q-1", "2026-11-10"), quote("Q-2", "2026-11-23"), quote("Q-3", "2026-11-24"),
        quote("Q-4", "2026-11-19", status="Won"), quote("Q-5", ""),
    ]
    assert numbers(quote_items(records, TODAY, 5)) == ["Q-1", "Q-2"]


def test_a_signed_in_salesperson_sees_only_their_own_quotes():
    records = [quote("Q-1", person="p1"), quote("Q-2", person="p2"), quote("Q-3", person="")]
    assert numbers(quote_items(records, TODAY, 5, only_salesperson="p1")) == ["Q-1"]
    assert numbers(quote_items(records, TODAY, 5)) == ["Q-1", "Q-2", "Q-3"]


def test_shop_floor_view_gets_only_the_purchase_order_section():
    rows = [line("1", invoices=[unpaid()])]
    full = build_summary(rows, [quote()], TodoSettings(), TODAY)
    assert [section.key for section in full.sections] == [PO, INVOICE, QUOTE]
    limited = build_summary(rows, [quote()], TodoSettings(), TODAY, include_billing=False)
    assert [section.key for section in limited.sections] == [PO]
    assert not full.is_empty
    assert build_summary([], [], TodoSettings(), TODAY).is_empty


def test_the_day_counts_come_from_the_settings():
    rows = [line("1", "2026-11-25")]
    assert numbers(build_summary(rows, [], TodoSettings(po_days=3), TODAY).section(PO).items) == []
    assert numbers(build_summary(rows, [], TodoSettings(po_days=7), TODAY).section(PO).items) == ["1"]


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = database.create_database_file(tmp_path / "open_erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


def test_settings_default_save_and_reject_bad_values(selected_database):
    assert load_settings() == TodoSettings()
    save_settings(TodoSettings(po_days=21, invoice_days=7, quote_days=2, messages=("Done!", "Great work.")))
    assert load_settings() == TodoSettings(21, 7, 2, ("Done!", "Great work."))
    with pytest.raises(ValueError):
        save_settings(TodoSettings(po_days=-1))
    with pytest.raises(ValueError):
        save_settings(TodoSettings(quote_days=500))
    assert load_settings().po_days == 21


def test_clearing_the_messages_turns_them_off_instead_of_restoring_the_defaults(selected_database):
    save_settings(TodoSettings(messages=()))
    assert load_settings().messages == ()
    assert pick_message(load_settings())  # still says something sensible


def test_skip_today_applies_to_that_date_only(tmp_path):
    path = tmp_path / "todo.json"
    assert not skipped_today(TODAY, path)
    set_skipped_today(True, TODAY, path)
    assert skipped_today(TODAY, path)
    assert not skipped_today(TODAY + timedelta(days=1), path)
    set_skipped_today(False, TODAY, path)
    assert not skipped_today(TODAY, path)
    path.write_text("{not json", encoding="utf-8")
    assert not skipped_today(TODAY, path)


def test_printout_is_a_pdf_with_every_section_and_escapes_text(tmp_path):
    rows = [line("1", "2026-11-02", part="A<B&C")]
    summary = build_summary(rows, [quote()], TodoSettings(), TODAY)
    path = write_pdf(summary, tmp_path / "todo.pdf", "Acme & Sons")
    import fitz

    with fitz.open(path) as document:
        text = "".join(page.get_text() for page in document)
    for expected in ("To Do - Wednesday, November 18, 2026", "Purchase Orders (1)", "Invoices (0)", "Quotes (1)",
                     "A<B&C", "16 days late", "Acme & Sons"):
        assert expected in text
    empty = write_pdf(build_summary([], [], TodoSettings(), TODAY), tmp_path / "empty.pdf", "", "All clear!")
    with fitz.open(empty) as document:
        assert "All clear!" in "".join(page.get_text() for page in document)


# -- the window ------------------------------------------------------------------------------

@pytest.fixture
def tk_root():
    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture(autouse=True)
def _no_open_window():
    todo_window.TodoWindow._current = None
    yield
    todo_window.TodoWindow._current = None


def _seed_quote(due):
    item = Quote(quote_number="Q-900", customer="Acme Co", line_items=[
        QuoteLineItem(part_number="P-1", quantity=1, price_each=5, extended_price=5)])
    QuoteStore.save(item)
    FollowUpStore.save(item.entity_id, sent_date="2026-10-01", follow_up_date=due, status="Open")
    return item


def test_window_lists_the_sections_stays_open_and_is_not_modal(selected_database, tk_root):
    quote_record = _seed_quote((date.today() - timedelta(days=2)).isoformat())
    opened = []
    window = todo_window.show_todo(tk_root, include_billing=True, open_record=lambda *args: opened.append(args))
    tk_root.update()
    assert set(window.trees) == {PO, INVOICE, QUOTE}
    assert window.trees[QUOTE].get_children() == (f"quote:{quote_record.entity_id}",)
    assert window.trees[QUOTE].item(f"quote:{quote_record.entity_id}", "values")[-1] == "2 days late"
    assert window.trees[PO].winfo_ismapped() == 0  # empty sections show a note instead of an empty table
    assert window.trees[QUOTE].winfo_ismapped() == 1
    assert window.window.grab_current() is None and window.window.wm_transient() == ""
    again = todo_window.show_todo(tk_root, include_billing=True, open_record=None)
    assert again is window  # the button brings the open window forward, never a second one
    window.trees[QUOTE].selection_set(f"quote:{quote_record.entity_id}")
    window.open_selected()
    assert opened == [("quote", quote_record.entity_id)]
    window.close()
    assert todo_window.TodoWindow._current is None


def test_empty_window_shows_an_all_clear_message(selected_database, tk_root):
    save_settings(TodoSettings(messages=("Nothing at all. Great job!",)))
    window = todo_window.show_todo(tk_root, include_billing=True)
    tk_root.update()
    assert window.message_var.get() == "Nothing at all. Great job!"
    window.close()


def test_multiple_po_lines_do_not_block_startup_or_refresh_and_open_the_parent_po(selected_database, tk_root, monkeypatch):
    from master_front_end import todo_summary

    due = date.today().isoformat()
    quote_record = _seed_quote(due)
    invoice = unpaid(date_text=(date.today() - timedelta(days=30)).isoformat())
    rows = [line("100", due, invoices=[invoice]),
            line("100", due, line_id="second-line", invoices=[invoice])]
    monkeypatch.setattr(todo_summary.ScheduleStore, "load_rows", lambda: rows)
    opened = []
    window = todo_window.show_todo(
        tk_root, include_billing=True, automatic=True, open_record=lambda *args: opened.append(args),
    )
    po_tree = window.trees[PO]
    assert len(po_tree.get_children()) == 2
    assert len(window.trees[INVOICE].get_children()) == 1
    assert window.trees[QUOTE].get_children() == (f"quote:{quote_record.entity_id}",)

    for identity in po_tree.get_children():
        po_tree.selection_set(identity)
        window.open_selected()
    assert opened == [(PO, "po-100"), (PO, "po-100")]

    window.refresh()
    assert len(po_tree.get_children()) == 2
    assert len(window.trees[INVOICE].get_children()) == 1
    assert window.trees[QUOTE].get_children() == (f"quote:{quote_record.entity_id}",)
    window.trees[QUOTE].selection_set(f"quote:{quote_record.entity_id}")
    window.open_selected()
    assert opened[-1] == (QUOTE, quote_record.entity_id)
    window.close()


def test_shop_floor_window_has_no_invoice_or_quote_section(selected_database, tk_root):
    window = todo_window.show_todo(tk_root, include_billing=False)
    assert set(window.trees) == {PO}
    window.close()


def test_the_skip_box_silences_only_the_startup_window(selected_database, tk_root, monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    window = todo_window.show_todo(tk_root, include_billing=True)
    window.skip_var.set(True)
    window._skip_changed()
    window.close()
    assert todo_window.show_todo(tk_root, include_billing=True, automatic=True) is None
    manual = todo_window.show_todo(tk_root, include_billing=True)
    assert manual is not None  # the To Do button still works
    assert manual.skip_var.get() is True
    manual.skip_var.set(False)
    manual._skip_changed()
    manual.close()
    again = todo_window.show_todo(tk_root, include_billing=True, automatic=True)
    assert again is not None
    again.close()


def test_print_makes_a_pdf_and_opens_it(selected_database, tk_root, monkeypatch, tmp_path):
    opened = []
    monkeypatch.setattr(todo_window, "open_file", opened.append)
    monkeypatch.setattr(todo_window.tempfile, "gettempdir", lambda: str(tmp_path))
    window = todo_window.show_todo(tk_root, include_billing=True)
    window.print_summary()
    assert len(opened) == 1 and opened[0].suffix == ".pdf" and opened[0].exists()
    window.close()


def test_the_to_do_button_and_menu_follow_the_signed_in_role(selected_database, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    root = tk.Tk()
    root.withdraw()
    try:
        shell = MasterShell(root)
        assert shell.todo_button is not None
        shell.todo_button.invoke()
        root.update()
        assert set(todo_window.TodoWindow._current.trees) == {PO, INVOICE, QUOTE}
        todo_window.TodoWindow._current.close()
        shell.open_module("master_schedule")  # the ribbon is rebuilt on navigation; the button must survive
        root.update()
        assert shell.todo_button.winfo_exists()
    finally:
        root.destroy()
    root = tk.Tk()
    root.withdraw()
    try:
        floor = Access(employee_name="Sam", permissions=frozenset({"master_schedule", "time_tracker"}))
        shell = MasterShell(root, access=floor)
        shell.show_todo()
        root.update()
        assert set(todo_window.TodoWindow._current.trees) == {PO}
        todo_window.TodoWindow._current.close()
        nobody = MasterShell(root, access=Access(permissions=frozenset({"time_tracker"})))
        assert nobody.todo_button is None
    finally:
        root.destroy()


def test_a_signed_in_salesperson_sees_only_their_own_quotes_in_the_window(selected_database, tk_root):
    from employee_registry.persistence import Employee, EmployeeStore

    dana, sam = Employee(name="Dana Reyes"), Employee(name="Sam Cole")
    EmployeeStore.save(dana)
    EmployeeStore.save(sam)
    due = (date.today() - timedelta(days=1)).isoformat()
    for number, person in (("Q-1", dana), ("Q-2", sam), ("Q-3", None)):
        item = Quote(quote_number=number, customer="Acme Co", salesperson_id=person.entity_id if person else "",
                     line_items=[QuoteLineItem(part_number="P-1", quantity=1, price_each=5, extended_price=5)])
        QuoteStore.save(item)
        FollowUpStore.save(item.entity_id, sent_date="2026-10-01", follow_up_date=due, status="Open")

    def shown(window):
        return sorted(window.trees[QUOTE].item(child, "values")[0] for child in window.trees[QUOTE].get_children())

    window = todo_window.show_todo(tk_root, include_billing=True)
    assert shown(window) == ["Q-1", "Q-2", "Q-3"]  # sign-in off: everyone sees everything
    window.close()
    set_signed_in_employee(tk_root, dana.entity_id, dana.name)
    set_administrator(tk_root, False)
    window = todo_window.show_todo(tk_root, include_billing=True)
    assert shown(window) == ["Q-1"]
    window.close()


def test_settings_dialog_saves_the_day_counts_and_messages(selected_database, tk_root, monkeypatch):
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self, *args: None)
    monkeypatch.setattr(tk.Toplevel, "grab_set", lambda self: None)
    monkeypatch.setattr(todo_window, "center_window", lambda *args, **kwargs: None)
    errors = []
    monkeypatch.setattr(todo_window.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    dialog = todo_window.TodoSettingsDialog(tk_root)
    assert [dialog.vars[key].get() for key in (PO, INVOICE, QUOTE)] == ["14", "5", "5"]
    dialog.vars[PO].set("21")
    dialog.vars[QUOTE].set("lots")
    dialog._save()
    assert errors and not dialog.saved and load_settings().po_days == 14  # a bad number saves nothing
    dialog.vars[QUOTE].set("2")
    dialog.messages.delete("1.0", tk.END)
    dialog.messages.insert("1.0", "  Hooray!  \n\n All done.\n")
    dialog._save()
    assert dialog.saved
    assert load_settings() == TodoSettings(21, 5, 2, ("Hooray!", "All done."))
