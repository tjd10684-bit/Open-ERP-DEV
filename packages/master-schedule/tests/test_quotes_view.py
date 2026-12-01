import tkinter as tk
from datetime import date, timedelta

import pytest

from employee_registry.persistence import Employee, EmployeeStore
from master_schedule import quotes_view
from master_schedule.gui import MasterScheduleFrame
from master_schedule.quotes_view import (
    ALL, ALL_OPEN, NEEDS_FOLLOW_UP, NO_SALESPERSON, QuotesView, filter_quotes, visible_to, when_text,
)
from qms_common import database
from qms_common.administrator import set_administrator, set_signed_in_employee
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
                        lambda parent, quote_id, on_change=None: opened.append((quote_id, on_change)))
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


def test_the_shop_floor_limited_view_has_no_quotes_tab(data, tk_root):
    frame = MasterScheduleFrame(tk_root, limited=True)
    visible = [frame.notebook.tab(tab, "text") for tab in frame.notebook.tabs() if frame.notebook.tab(tab, "state") != "hidden"]
    assert visible == ["Calendar", "Board"]
