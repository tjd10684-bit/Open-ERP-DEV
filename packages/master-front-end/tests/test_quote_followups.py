import tkinter as tk
from datetime import date, timedelta

from master_front_end.shell import MasterShell
from qms_common import database
from quote_builder.followup import FollowUpStore
from quote_builder.persistence import QuoteStore
from quote_builder.quote_model import Quote, QuoteLineItem


def test_quotes_tab_opens_the_follow_up_and_the_quote_in_quote_builder(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "erp.sqlite3"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    quote = Quote(quote_number="Q-900", customer="Acme Co", line_items=[
        QuoteLineItem(part_number="P-1", quantity=1, price_each=5, extended_price=5)])
    QuoteStore.save(quote)
    due = (date.today() - timedelta(days=1)).isoformat()
    FollowUpStore.save(quote.entity_id, sent_date="2026-10-01", follow_up_date=due, status="Open")
    root = tk.Tk()
    root.withdraw()
    try:
        shell = MasterShell(root)
        shell.open_module("master_schedule")
        root.update()
        schedule = shell._containers["master_schedule"].winfo_children()[0]
        assert schedule.notebook.tab(schedule.quotes_view, "text") == "Quotes (1 due)"
        schedule.quotes_view.refresh()
        schedule.quotes_view.tree.selection_set(quote.entity_id)
        root.update()
        schedule.quotes_view.open_selected_quote()
        root.update()
        assert shell._active_module_id == "quote_builder"
        builder = shell._containers["quote_builder"].winfo_children()[0]
        assert builder.current_quote_id == quote.entity_id and builder.quote_number_var.get() == "Q-900"
        shell.open_module("master_schedule")
        root.update()
        window = schedule.quotes_view.open_selected_follow_up()
        assert window is not None and window.status_var.get() == "Open"
        window.window.destroy()
    finally:
        root.destroy()
