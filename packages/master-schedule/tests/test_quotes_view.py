import tkinter as tk
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from employee_registry.persistence import Employee, EmployeeStore
from master_schedule import quotes_view
from master_schedule.calendar_view import QUOTES, quote_reminders
from master_schedule.gui import MasterScheduleFrame
from master_schedule.quotes_view import (
    ALL, ALL_OPEN, NEEDS_FOLLOW_UP, NO_SALESPERSON, QuotesView, filter_quotes, visible_to, when_text,
)
from qms_common import database
from qms_common.administrator import set_administrator, set_signed_in_employee
from qms_common.theme import palette
from quote_builder.followup import FollowUpStore
from quote_builder.persistence import QuoteStore
from quote_builder.quote_model import Quote, QuoteLineItem

TODAY = date(2026, 11, 10)


def record(number="Q-1", status="Open", due="2026-11-12", customer="Acme Co", person="p1", name="Dana",
           parts="P-1", sent="2026-10-29"):
    return dict(quote_id=f"id-{number}", quote_number=number, customer=customer, salesperson_id=person,
                salesperson=name, sent_date=sent, follow_up_date=due, status=status, parts=parts)


RECORDS = [
    record("Q-1", due="2026-11-09"),                                   # late
    record("Q-2", due="2026-11-10"),                                   # today
    record("Q-3", due="2026-11-20", person="p2", name="Sam", customer="Beta Inc", parts="BRKT-9"),
    record("Q-4", status="Won", due=""),
    record("Q-5", status="Lost", due="", person="", name=""),
    record("Q-6", status="No response", due=""),
]


def numbers(records):
    return [r["quote_number"] for r in records]


def test_default_filter_shows_open_quotes_whose_reminder_has_arrived():
    assert numbers(filter_quotes(RECORDS, status=NEEDS_FOLLOW_UP, today=TODAY)) == ["Q-1", "Q-2"]
    assert numbers(filter_quotes(RECORDS, status=ALL_OPEN, today=TODAY)) == ["Q-1", "Q-2", "Q-3"]
    assert numbers(filter_quotes(RECORDS, status="Won", today=TODAY)) == ["Q-4"]
    assert numbers(filter_quotes(RECORDS, status="Lost", today=TODAY)) == ["Q-5"]
    assert numbers(filter_quotes(RECORDS, status="No response", today=TODAY)) == ["Q-6"]
    assert len(filter_quotes(RECORDS, status=ALL, today=TODAY)) == 6


def test_salesperson_customer_and_search_filters_combine():
    assert numbers(filter_quotes(RECORDS, salesperson_id="p2")) == ["Q-3"]
    assert numbers(filter_quotes(RECORDS, salesperson_id=NO_SALESPERSON)) == ["Q-5"]
    assert numbers(filter_quotes(RECORDS, customer="beta inc")) == ["Q-3"]
    assert numbers(filter_quotes(RECORDS, search="brkt")) == ["Q-3"]
    assert numbers(filter_quotes(RECORDS, search="acme lost")) == ["Q-5"]
    assert numbers(filter_quotes(RECORDS, status=ALL_OPEN, salesperson_id="p1", search="q-2", today=TODAY)) == ["Q-2"]
    assert filter_quotes(RECORDS, search="nothing like this") == []


def test_when_text_describes_how_late_or_soon_the_reminder_is():
    assert when_text(record(due="2026-11-09"), TODAY) == "1 day late"
    assert when_text(record(due="2026-11-05"), TODAY) == "5 days late"
    assert when_text(record(due="2026-11-10"), TODAY) == "Today"
    assert when_text(record(due="2026-11-11"), TODAY) == "in 1 day"
    assert when_text(record(due="2026-11-20"), TODAY) == "in 10 days"
    assert when_text(record(status="Won", due=""), TODAY) == "" and when_text(record(due=""), TODAY) == ""


def test_signed_in_employees_see_only_their_own_quotes_unless_administrator():
    assert numbers(visible_to(RECORDS, only_salesperson="p2")) == ["Q-3"]
    assert numbers(visible_to(RECORDS, only_salesperson="nobody")) == []
    assert len(visible_to(RECORDS, only_salesperson=None)) == 6


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


def make_quote(number, person="", customer="Acme Co", part="P-1"):
    quote = Quote(quote_number=number, customer=customer, salesperson_id=person, line_items=[
        QuoteLineItem(part_number=part, quantity=1, price_each=5, extended_price=5)])
    QuoteStore.save(quote)
    return quote


@pytest.fixture
def data(selected_database):
    today = date.today()
    dana, sam = Employee(name="Dana Reyes"), Employee(name="Sam Cole")
    EmployeeStore.save(dana)
    EmployeeStore.save(sam)
    quotes = {
        "late": make_quote("Q-1", dana.entity_id),
        "soon": make_quote("Q-2", dana.entity_id, part="P-2"),
        "later": make_quote("Q-3", sam.entity_id, "Beta Inc", "BRKT-9"),
        "won": make_quote("Q-4", sam.entity_id),
        "nobody": make_quote("Q-5"),
    }
    plan = {"late": (-3, "Open"), "soon": (2, "Open"), "later": (20, "Open"), "won": (None, "Won"),
            "nobody": (-1, "Open")}
    for key, (offset, status) in plan.items():
        due = "" if offset is None else (today + timedelta(days=offset)).isoformat()
        FollowUpStore.save(quotes[key].entity_id, sent_date=(today - timedelta(days=11)).isoformat(),
                           follow_up_date=due, status=status)
    make_quote("Q-6")  # never sent: not listed
    return quotes, dana, sam


@pytest.fixture
def tk_root():
    window = tk.Tk()
    window.withdraw()
    yield window
    window.destroy()


def rows(view):
    return [view.tree.set(item, "quote") for item in view.tree.get_children()]


def test_the_list_shows_due_quotes_by_default_with_their_details_and_colors(data, tk_root):
    quotes, dana, _ = data
    counts = []
    view = QuotesView(tk_root, on_count=counts.append)
    view.refresh()
    assert rows(view) == ["Q-1", "Q-5"] and counts[-1] == 2
    late = quotes["late"].entity_id
    assert view.tree.set(late, "customer") == "Acme Co" and view.tree.set(late, "salesperson") == "Dana Reyes"
    assert view.tree.set(late, "parts") == "P-1" and view.tree.set(late, "when") == "3 days late"
    assert view.tree.item(late, "tags") == ("late",)
    view.status_var.set(ALL_OPEN)
    assert rows(view) == ["Q-1", "Q-5", "Q-2", "Q-3"]
    assert view.tree.item(quotes["soon"].entity_id, "tags") == ("soon",)
    assert not view.tree.item(quotes["later"].entity_id, "tags")
    view.status_var.set(ALL)
    assert view.tree.item(quotes["won"].entity_id, "tags") == ("closed",) and "Q-6" not in rows(view)
    assert view.summary_var.get() == "5 of 5 quotes"


def test_filters_sorting_and_the_choice_lists(data, tk_root):
    _, dana, sam = data
    view = QuotesView(tk_root)
    view.refresh()
    view.status_var.set(ALL)
    assert list(view.salesperson_combo.cget("values")) == [
        "(All salespeople)", "Dana Reyes", "Sam Cole", "(No salesperson)"]
    assert list(view.customer_combo.cget("values")) == ["(All customers)", "Acme Co", "Beta Inc"]
    view.salesperson_var.set("Sam Cole")
    assert rows(view) == ["Q-3", "Q-4"] or rows(view) == ["Q-4", "Q-3"]
    view.salesperson_var.set("(No salesperson)")
    assert rows(view) == ["Q-5"]
    view.salesperson_var.set("(All salespeople)")
    view.customer_var.set("Beta Inc")
    assert rows(view) == ["Q-3"]
    view.customer_var.set("(All customers)")
    view.search_var.set("p-2")
    assert rows(view) == ["Q-2"]
    view.search_var.set("")
    view._sort_by("quote")
    assert rows(view) == ["Q-1", "Q-2", "Q-3", "Q-4", "Q-5"]
    view._sort_by("quote")
    assert rows(view) == ["Q-5", "Q-4", "Q-3", "Q-2", "Q-1"]
    assert view.tree.heading("quote", "text") == "Quote # [v]"


def test_a_signed_in_salesperson_sees_only_their_own_quotes(data, tk_root):
    _, dana, sam = data
    set_signed_in_employee(tk_root, dana.entity_id, dana.name)
    set_administrator(tk_root, False)
    counts = []
    view = QuotesView(tk_root, on_count=counts.append)
    view.pack()
    view.refresh()
    view.status_var.set(ALL)
    assert rows(view) == ["Q-1", "Q-2"] and counts[-1] == 1
    assert not view.salesperson_combo.winfo_ismapped() and view.salesperson_combo.winfo_manager() == ""
    set_administrator(tk_root, True)
    view.refresh()
    assert len(rows(view)) == 5


def test_double_click_and_buttons_open_the_follow_up_and_the_quote(data, tk_root, monkeypatch):
    quotes, _, _ = data
    opened, launched = [], []
    monkeypatch.setattr(quotes_view, "open_follow_up",
                        lambda parent, quote_id, on_change=None, **_stores: opened.append((quote_id, on_change)))
    view = QuotesView(tk_root, on_open_quote=launched.append)
    view.refresh()
    assert str(view.follow_up_button.cget("state")) == "disabled"
    view.open_selected_follow_up()
    assert opened == []
    late = quotes["late"].entity_id
    view.tree.selection_set(late)
    tk_root.update()
    assert str(view.follow_up_button.cget("state")) == "normal"
    view.open_selected_follow_up()
    view.open_selected_quote()
    assert opened == [(late, view.refresh)] and launched == [late]


def test_changes_made_in_the_follow_up_window_refresh_the_list(data, tk_root):
    quotes, _, _ = data
    view = QuotesView(tk_root)
    view.refresh()
    late = quotes["late"].entity_id
    assert late in view.tree.get_children()
    FollowUpStore.save(late, sent_date="2026-10-01", follow_up_date="", status="Won")
    view.refresh()
    assert late not in view.tree.get_children()


def test_master_schedule_has_a_quotes_tab_with_the_due_count(data, tk_root):
    frame = MasterScheduleFrame(tk_root)
    tabs = [frame.notebook.tab(tab, "text") for tab in frame.notebook.tabs()]
    assert tabs == ["Schedule", "Blankets", "Quotes (2 due)", "Calendar", "Board"]
    FollowUpStore.save(data[0]["late"].entity_id, sent_date="2026-10-01", follow_up_date="", status="Lost")
    frame.refresh()
    assert frame.notebook.tab(frame.quotes_view, "text") == "Quotes (1 due)"


def test_the_shop_floor_limited_view_has_no_quotes_tab_or_calendar_data(data, tk_root, monkeypatch):
    monkeypatch.setattr(FollowUpStore, "list_sent", lambda: pytest.fail("Shop Floor must not load quotes"))
    frame = MasterScheduleFrame(tk_root, limited=True)
    visible = [frame.notebook.tab(tab, "text") for tab in frame.notebook.tabs() if frame.notebook.tab(tab, "state") != "hidden"]
    assert visible == ["Calendar", "Board"]
    switch = frame.calendar_view.mode_switch
    labels = [switch.itemcget(item, "text") for item in switch.find_all() if switch.type(item) == "text"]
    assert labels == ["PO Due", "Invoice Due"]
    assert frame.calendar_view.quote_records == []


def test_quote_calendar_keeps_duplicate_numbers_separate_and_invalid_dates_visible():
    duplicate = dict(record("Q-1", due="2026-11-09"), quote_id="another-quote", customer="Other Co")
    reminders = quote_reminders(RECORDS + [
        duplicate, record("undated", due=""), record("invalid", due="bad"),
        record("unsent", sent=""),
    ])
    assert len(reminders) == 6
    repeated = [item for item in reminders if item.label == "Q-1"]
    assert {item.record["quote_id"] for item in repeated} == {"id-Q-1", "another-quote"}
    assert all(item.due == date(2026, 11, 9) for item in repeated)
    assert {item.label for item in reminders if item.due is None} == {"undated", "invalid"}
    assert all("Missing or invalid reminder date" in item.details for item in reminders if item.due is None)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_quotes_pill_displays_future_reminders_with_shared_filters_details_and_colors(data, tk_root, theme):
    from qms_common.theme import LIGHT, apply_theme

    frame = MasterScheduleFrame(tk_root)
    frame.pack(fill=tk.BOTH, expand=True)
    tk_root.attributes("-alpha", 0)
    tk_root.geometry("1100x850")
    tk_root.deiconify()
    view = frame.calendar_view
    frame.notebook.select(view)
    try:
        apply_theme(tk_root, theme)
        tk_root.update()
        switch = view.mode_switch
        switch.event_generate("<Button-1>", x=switch.winfo_width() * 5 // 6, y=switch.winfo_height() // 2)
        tk_root.update()
        assert view.mode_var.get() == QUOTES
        assert {item.label for item in view.groups} == {"Q-1", "Q-2", "Q-3", "Q-5"}
        assert rows(frame.quotes_view) == ["Q-1", "Q-5"]
        assert frame.summary_label.cget("text") == "4 open quote follow-ups   |   2 reminders due"
        assert "Production, Billing and Show closed do not" in view.hint_var.get()
        colors = palette()
        assert {item.label: item.color(colors) for item in view.groups} == {
            "Q-1": colors["warning"], "Q-2": colors["purchase_stock"],
            "Q-3": colors["fg"], "Q-5": colors["warning"],
        }

        frame.status_var.set("CLOSED")
        frame.billing_var.set("PAID")
        frame.show_closed_var.set(True)
        frame.refresh()
        assert len(view.groups) == 4
        frame.customer_var.set("Beta Inc")
        frame.search_var.set("brkt-9")
        frame.refresh()
        assert frame.customer_var.get() == "Beta Inc"
        assert [item.label for item in view.groups] == ["Q-3"]
        suggestions = frame._search_records("q-3")
        assert [item.id for item in suggestions] == [data[0]["later"].entity_id]
        frame._pick_record(suggestions[0])
        tk_root.update()
        due = date.today() + timedelta(days=20)
        assert frame.notebook.select() == str(view)
        assert view.month == due.replace(day=1)
        listing = view.day_lists[due]
        assert listing.get(0, tk.END) == ("Q-3",)
        assert listing.itemcget(0, "foreground") == colors["fg"]
        _, y, _, height = listing.bbox(0)
        listing.event_generate("<Motion>", x=5, y=y + height // 2)
        tk_root.update()
        details = next(tip.text for tip in view.tooltips if "Q-3" in tip.text)
        for expected in ("Customer: Beta Inc", "Part(s): BRKT-9", "Salesperson: Sam Cole",
                         f"Next reminder: {due}", "in 20 days"):
            assert expected in details
        assert frame.summary_label.cget("text") == "1 open quote follow-ups   |   0 reminders due"
    finally:
        apply_theme(tk_root, LIGHT)


def test_calendar_context_targets_a_future_quote_and_follow_up_changes_refresh_both_views(data, tk_root, monkeypatch):
    opened, launched, menus = [], [], []
    monkeypatch.setattr(quotes_view, "open_follow_up",
                        lambda parent, quote_id, on_change=None, **_stores: opened.append((quote_id, on_change)))
    frame = MasterScheduleFrame(tk_root, on_open_quote=launched.append)
    frame.pack(fill=tk.BOTH, expand=True)
    tk_root.attributes("-alpha", 0)
    tk_root.geometry("1100x850")
    tk_root.deiconify()
    view = frame.calendar_view
    view.mode_var.set(QUOTES)
    frame.notebook.select(view)
    future = next(item for item in view.groups if item.label == "Q-3")
    view.month = future.due.replace(day=1)
    view.render()
    tk_root.update()
    monkeypatch.setattr(frame, "_popup_menu", lambda menu, event: menus.append(menu))
    listing = view.day_lists[future.due]
    _, y, _, height = listing.bbox(0)
    listing.event_generate("<Button-3>", x=5, y=y + height // 2)
    tk_root.update()
    menu = menus[-1]
    assert [menu.entrycget(index, "label") for index in range(menu.index(tk.END) + 1)] == [
        "Follow-up...", "Open in Quote Builder...",
    ]
    identity = data[0]["later"].entity_id
    assert identity not in frame.quotes_view.tree.get_children()
    menu.invoke(0)
    menu.invoke(1)
    assert opened == [(identity, frame.quotes_view.refresh)] and launched == [identity]
    due = date.today()
    FollowUpStore.save(identity, sent_date=future.record["sent_date"], follow_up_date=due.isoformat(), status="Open")
    opened[-1][1]()
    assert next(item for item in view.groups if item.record["quote_id"] == identity).due == due
    assert identity in frame.quotes_view.tree.get_children()
    assert frame.notebook.tab(frame.quotes_view, "text") == "Quotes (3 due)"
    assert view.day_lists[future.due].size() == 0
    FollowUpStore.save(identity, sent_date=future.record["sent_date"], follow_up_date="", status="Won")
    opened[-1][1]()
    assert identity not in frame.quotes_view.tree.get_children()
    assert all(item.record["quote_id"] != identity for item in view.groups)
    assert frame.notebook.tab(frame.quotes_view, "text") == "Quotes (2 due)"


def test_calendar_actions_without_a_host_do_not_offer_quote_builder(data, tk_root, monkeypatch):
    frame = MasterScheduleFrame(tk_root)
    frame.calendar_view.mode_var.set(QUOTES)
    menus = []
    monkeypatch.setattr(frame, "_popup_menu", lambda menu, event: menus.append(menu))
    frame._show_calendar_context(frame.calendar_view.groups[0], SimpleNamespace(x_root=0, y_root=0))
    menu = menus[-1]
    assert [menu.entrycget(index, "label") for index in range(menu.index(tk.END) + 1)] == ["Follow-up..."]


def test_calendar_customer_choices_search_and_actions_respect_salesperson_access(data, tk_root, monkeypatch):
    quotes, dana, _ = data
    launched, opened, errors = [], [], []
    set_signed_in_employee(tk_root, dana.entity_id, dana.name)
    set_administrator(tk_root, False)
    monkeypatch.setattr(quotes_view, "open_follow_up", lambda *args, **kw: opened.append(args))
    monkeypatch.setattr(quotes_view.messagebox, "showerror", lambda *args, **kw: errors.append(args))
    frame = MasterScheduleFrame(tk_root, on_open_quote=launched.append)
    view = frame.calendar_view
    view.mode_var.set(QUOTES)
    frame.notebook.select(view)
    assert {item.label for item in view.groups} == {"Q-1", "Q-2"}
    assert "Beta Inc" not in frame.customer_combo.cget("values")
    assert frame._search_records("Q-3") == [] and frame._search_records("BRKT") == []
    frame.quotes_view.open_follow_up(quotes["later"].entity_id)
    frame.quotes_view.open_quote(quotes["later"].entity_id)
    assert launched == opened == [] and len(errors) == 2
    set_administrator(tk_root, True)
    frame.refresh()
    assert len(view.groups) == 4 and "Beta Inc" in frame.customer_combo.cget("values")
    set_administrator(tk_root, False)
    frame.quotes_view.open_follow_up(quotes["later"].entity_id)
    assert opened == [] and len(errors) == 3
    frame.refresh()
    assert {item.label for item in view.groups} == {"Q-1", "Q-2"}
    assert "Beta Inc" not in frame.customer_combo.cget("values")


def test_quote_load_failure_clears_the_calendar_and_reports_the_error(data, tk_root, monkeypatch):
    from qms_common.database import DatabaseError

    frame = MasterScheduleFrame(tk_root)
    view = frame.calendar_view
    view.mode_var.set(QUOTES)
    assert len(view.groups) == 4
    errors = []

    def fail():
        raise DatabaseError("example read failure")

    monkeypatch.setattr(FollowUpStore, "list_sent", fail)
    monkeypatch.setattr(quotes_view.messagebox, "showerror", lambda *args, **kw: errors.append(args))
    frame.quotes_view.refresh()
    assert view.groups == []
    assert len(errors) == 1 and "example read failure" in errors[0][1]
