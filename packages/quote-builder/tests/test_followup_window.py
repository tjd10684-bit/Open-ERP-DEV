import tkinter as tk
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from qms_common import database, document_store
from qms_common.theme import LIGHT, apply_theme
from quote_builder import followup_notes, followup_window, gui
from quote_builder.followup import FollowUpStore
from quote_builder.persistence import QuoteStore
from quote_builder.quote_model import Quote, QuoteLineItem

ASKED = "qms_common.unsaved_changes.messagebox.askyesnocancel"


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


@pytest.fixture
def root(selected_database, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    folder = document_store.setup_document_root(tmp_path / "ERP", database_path=selected_database)
    CustomerStore.save(Customer(name="Acme Co", customer_code="ACM"), as_new=True)
    return folder


@pytest.fixture
def tk_root():
    window = tk.Tk()
    window.withdraw()
    apply_theme(window, LIGHT)
    followup_window.QuoteFollowUpWindow._open.clear()
    yield window
    window.destroy()


def saved_quote(number="Q-1", **kwargs):
    quote = Quote(quote_number=number, customer="Acme Co", line_items=[
        QuoteLineItem(part_number="P-1", quantity=1, price_each=5, extended_price=5)], **kwargs)
    QuoteStore.save(quote)
    return quote


def sent_quote(sent="2026-11-02", due="2026-11-16", status="Open"):
    quote = saved_quote()
    FollowUpStore.save(quote.entity_id, sent_date=sent, follow_up_date=due, status=status)
    return quote


def pick_date(monkeypatch, value):
    monkeypatch.setattr(followup_window, "DatePicker",
                        lambda parent, initial, on_select, title="": on_select(value))


def test_window_shows_status_reminder_sent_date_and_existing_notes(root, tk_root):
    quote = sent_quote()
    path, _ = followup_notes.write_notes(quote, "2026-11-02", "Called Dana.", "")
    shown = followup_window.open_follow_up(tk_root, quote.entity_id)
    assert shown.status_var.get() == "Open" and shown.reminder_var.get() == "2026-11-16"
    assert shown.sent_var.get() == "Sent 2026-11-02"
    assert shown._notes_text() == "Called Dana." and path.name in shown.notes_hint.cget("text")
    assert not shown.dirty()
    assert "Q-1" in shown.window.title() and "Acme Co" in shown.window.title()
    assert followup_window.open_follow_up(tk_root, quote.entity_id) is shown


def test_saving_writes_the_status_reminder_and_notes_file(root, tk_root, monkeypatch):
    quote = sent_quote()
    changes = []
    shown = followup_window.open_follow_up(tk_root, quote.entity_id, lambda: changes.append(1))
    pick_date(monkeypatch, "2026-12-01")
    shown._choose_reminder()
    shown.text.insert("1.0", "Left voicemail.\nWaiting on the drawing.")
    assert shown.dirty()
    assert shown.save() and not shown.dirty() and changes == [1]
    assert FollowUpStore.get(quote.entity_id).follow_up_date == "2026-12-01"
    notes = followup_notes.notes_path(quote, "2026-11-02")
    assert notes.read_bytes() == b"Left voicemail.\r\nWaiting on the drawing."
    shown.close()
    again = followup_window.open_follow_up(tk_root, quote.entity_id)
    assert again is not shown and again._notes_text() == "Left voicemail.\nWaiting on the drawing."


def test_closing_the_quote_sets_the_outcome_and_clears_the_reminder(root, tk_root, monkeypatch):
    quote = sent_quote()
    shown = followup_window.open_follow_up(tk_root, quote.entity_id)

    class Choice:
        def __init__(self, parent, label):
            self.result = "Lost"
            assert "Q-1" in label

    monkeypatch.setattr(followup_window, "_CloseQuoteDialog", Choice)
    shown._close_quote()
    saved = FollowUpStore.get(quote.entity_id)
    assert (saved.status, saved.follow_up_date) == ("Lost", "")
    assert shown.reminder_var.get() == "" and str(shown.close_button.cget("state")) == "disabled"
    assert str(shown.reminder_button.cget("state")) == "disabled"
    monkeypatch.setattr(followup_window, "_CloseQuoteDialog", lambda parent, label: type("C", (), {"result": None})())
    shown.status_var.set("Open")
    assert shown.reminder_var.get() == (date.today() + timedelta(days=14)).isoformat()


def test_status_pulldown_clears_and_restores_the_reminder(root, tk_root):
    shown = followup_window.open_follow_up(tk_root, sent_quote().entity_id)
    shown.status_var.set("Won")
    assert shown.reminder_var.get() == ""
    shown.status_var.set("Open")
    assert shown.reminder_var.get() == (date.today() + timedelta(days=14)).isoformat()


def test_a_quote_that_was_not_sent_starts_the_clock_when_a_sent_date_is_chosen(root, tk_root, monkeypatch):
    quote = saved_quote()
    shown = followup_window.open_follow_up(tk_root, quote.entity_id)
    assert "Not sent yet" in shown.sent_var.get() and str(shown.status_combo.cget("state")) == "disabled"
    assert str(shown.not_sent_button.cget("state")) == "disabled"
    pick_date(monkeypatch, "2026-11-03")
    shown._choose_sent()
    assert shown.reminder_var.get() == "2026-11-17" and shown.sent_var.get() == "Sent 2026-11-03"
    assert shown.save()
    assert FollowUpStore.get(quote.entity_id).follow_up_date == "2026-11-17"


def test_not_sent_removes_the_reminder_but_keeps_the_notes(root, tk_root, monkeypatch):
    # Without a sent date the notes use the current year's folder.
    monkeypatch.setattr(followup_notes, "date", SimpleNamespace(today=lambda: date(2026, 11, 3)))
    quote = sent_quote()
    shown = followup_window.open_follow_up(tk_root, quote.entity_id)
    shown.text.insert("1.0", "Keep me")
    monkeypatch.setattr(followup_window.messagebox, "askyesno", lambda *a, **k: True)
    shown._mark_not_sent()
    assert shown.save()
    assert FollowUpStore.get(quote.entity_id) is None
    assert followup_notes.read_notes(followup_notes.notes_path(quote, "2026-11-02"))[0] == "Keep me"


def test_closing_with_unsaved_changes_asks_yes_no_cancel(root, tk_root, monkeypatch):
    quote = sent_quote()
    shown = followup_window.open_follow_up(tk_root, quote.entity_id)
    shown.text.insert("1.0", "Unsaved thought")
    monkeypatch.setattr(ASKED, lambda *a, **k: None)
    shown.close()
    assert shown.window.winfo_exists() and shown.dirty()
    monkeypatch.setattr(ASKED, lambda *a, **k: True)
    shown.close()
    assert not shown.window.winfo_exists()
    assert followup_notes.read_notes(followup_notes.notes_path(quote, "2026-11-02"))[0] == "Unsaved thought"
    second = followup_window.open_follow_up(tk_root, quote.entity_id)
    second.text.insert("1.0", "Discard this ")
    monkeypatch.setattr(ASKED, lambda *a, **k: False)
    second.close()
    assert not second.window.winfo_exists()
    assert followup_notes.read_notes(followup_notes.notes_path(quote, "2026-11-02"))[0] == "Unsaved thought"


@pytest.mark.parametrize("answer, expected_file, expected_editor", [
    (None, b"theirs", "mine"), (True, b"mine", "mine"), (False, b"theirs", "theirs"),
])
def test_a_change_made_on_another_pc_is_never_overwritten_silently(
        root, tk_root, monkeypatch, answer, expected_file, expected_editor):
    quote = sent_quote()
    followup_notes.write_notes(quote, "2026-11-02", "original", "")
    shown = followup_window.open_follow_up(tk_root, quote.entity_id)
    path = followup_notes.notes_path(quote, "2026-11-02")
    path.write_bytes(b"theirs")
    shown.text.delete("1.0", tk.END)
    shown.text.insert("1.0", "mine")
    asked = []
    monkeypatch.setattr(followup_window.messagebox, "askyesnocancel",
                        lambda *a, **k: asked.append(a) or answer)
    assert shown.save() is (answer is True)
    assert len(asked) == 1 and "Someone else changed" in asked[0][1]
    assert path.read_bytes() == expected_file and shown._notes_text() == expected_editor


def test_without_a_document_folder_the_status_and_date_still_work(selected_database, tk_root, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "nothing"))
    quote = sent_quote()
    shown = followup_window.open_follow_up(tk_root, quote.entity_id)
    assert str(shown.text.cget("state")) == "disabled" and "unavailable" in shown.notes_hint.cget("text")
    shown.status_var.set("No response")
    assert shown.save()
    assert FollowUpStore.get(quote.entity_id).status == "No response"


def test_opening_a_missing_quote_reports_it(selected_database, tk_root, monkeypatch):
    errors = []
    monkeypatch.setattr(followup_window.messagebox, "showerror", lambda *a, **k: errors.append(a))
    assert followup_window.open_follow_up(tk_root, "missing") is None
    assert errors and "no longer in the database" in errors[0][1]


@pytest.fixture
def builder(root):
    window = tk.Tk()
    window.withdraw()
    apply_theme(window, LIGHT)
    followup_window.QuoteFollowUpWindow._open.clear()
    screen = gui.QuoteBuilderFrame(window)
    screen.pack(fill="both", expand=True)
    window.update()
    yield screen
    window.destroy()


def generate(screen, monkeypatch, tmp_path, name="quote.pdf"):
    monkeypatch.setattr(gui, "generated_destination", lambda *a, **k: (tmp_path / name, True))
    monkeypatch.setattr(gui, "downloads_folder", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(gui, "show_generated_files", lambda *a, **k: None)
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: True)
    screen._generate_report()


def fill(screen):
    screen.quote_number_var.set("Q-500")
    screen.customer_var.set("Acme Co")
    screen.quote.line_items = [QuoteLineItem(part_number="P-1", quantity=2, price_each=5, extended_price=10)]
    screen._refresh_line_items()


def test_generate_quote_starts_the_reminder_clock_for_a_saved_quote(builder, tmp_path, monkeypatch):
    fill(builder)
    builder._save_quote()
    generate(builder, monkeypatch, tmp_path)
    started = FollowUpStore.get(builder.current_quote_id)
    assert started.sent_date == date.today().isoformat()
    assert started.follow_up_date == (date.today() + timedelta(days=14)).isoformat()
    FollowUpStore.save(builder.current_quote_id, sent_date="2026-01-05", follow_up_date="2026-02-01", status="Open")
    generate(builder, monkeypatch, tmp_path, "again.pdf")
    assert FollowUpStore.get(builder.current_quote_id).sent_date == "2026-01-05"


def test_generating_before_saving_starts_the_clock_when_the_quote_is_saved(builder, tmp_path, monkeypatch):
    fill(builder)
    generate(builder, monkeypatch, tmp_path)
    assert FollowUpStore.list_sent() == []
    builder._save_quote()
    assert FollowUpStore.get(builder.current_quote_id).sent_date == date.today().isoformat()
    assert builder._pending_sent_date is None


def test_a_new_quote_forgets_a_pending_send(builder, tmp_path, monkeypatch):
    fill(builder)
    generate(builder, monkeypatch, tmp_path)
    monkeypatch.setattr(ASKED, lambda *a, **k: False)
    builder._new_quote()
    fill(builder)
    builder._save_quote()
    assert FollowUpStore.list_sent() == []


def test_a_failed_pdf_does_not_start_the_clock(builder, tmp_path, monkeypatch):
    fill(builder)
    builder._save_quote()
    monkeypatch.setattr(gui, "generate_report", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no pdf")))
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: None)
    generate(builder, monkeypatch, tmp_path)
    assert FollowUpStore.get(builder.current_quote_id) is None


def test_follow_up_button_needs_a_saved_quote_then_opens_the_window(builder, monkeypatch):
    notices = []
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda *a, **k: notices.append(a))
    builder._open_follow_up()
    assert notices and "Save the quote first" in notices[0][1]
    fill(builder)
    builder._save_quote()
    builder._open_follow_up()
    shown = followup_window.QuoteFollowUpWindow._open[builder.current_quote_id]
    assert "Not sent yet" in shown.sent_var.get()
    shown.close()
