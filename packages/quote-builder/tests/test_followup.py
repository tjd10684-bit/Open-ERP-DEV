from datetime import date

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from employee_registry.persistence import Employee, EmployeeStore
from qms_common import database, document_store
from quote_builder import followup_notes
from quote_builder.followup import (
    CLOSED_STATUSES, DEFAULT_FOLLOW_UP_DAYS, FollowUp, FollowUpStore, default_follow_up_date,
)
from quote_builder.persistence import QuoteStore
from quote_builder.quote_model import Quote, QuoteLineItem


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


def saved_quote(number="Q-1", customer="Acme Co", **kwargs):
    quote = Quote(quote_number=number, customer=customer, line_items=[
        QuoteLineItem(part_number="P-1", quantity=1, price_each=5, extended_price=5),
        QuoteLineItem(part_number="P-1", quantity=5, price_each=4, extended_price=20),
        QuoteLineItem(part_number="P-2", quantity=1, price_each=9, extended_price=9),
    ], **kwargs)
    QuoteStore.save(quote)
    return quote


def test_default_reminder_is_fourteen_days_after_the_send_date():
    assert DEFAULT_FOLLOW_UP_DAYS == 14
    assert default_follow_up_date(date(2026, 11, 8)) == "2026-11-22"
    assert default_follow_up_date("2026-12-25") == "2027-01-08"


def test_generate_starts_the_clock_once(selected_database):
    quote = saved_quote()
    first = FollowUpStore.mark_sent(quote.entity_id, date(2026, 11, 2))
    assert first == FollowUp(quote.entity_id, "2026-11-02", "2026-11-16", "Open")
    # Regenerating the PDF later does not restart the reminder.
    again = FollowUpStore.mark_sent(quote.entity_id, date(2026, 11, 20))
    assert again == first
    FollowUpStore.save(quote.entity_id, sent_date="2026-11-02", follow_up_date="2026-12-01", status="Open")
    assert FollowUpStore.mark_sent(quote.entity_id, date(2026, 12, 9)).follow_up_date == "2026-12-01"


def test_save_validates_and_normalizes(selected_database):
    quote = saved_quote()
    with pytest.raises(ValueError, match="Status"):
        FollowUpStore.save(quote.entity_id, sent_date="2026-11-02", follow_up_date="2026-11-16", status="Maybe")
    with pytest.raises(ValueError, match="Sent date must use"):
        FollowUpStore.save(quote.entity_id, sent_date="11/02/2026", follow_up_date="", status="Open")
    with pytest.raises(ValueError, match="Next reminder must use"):
        FollowUpStore.save(quote.entity_id, sent_date="2026-11-02", follow_up_date="soon", status="Open")
    with pytest.raises(ValueError, match="sent date first"):
        FollowUpStore.save(quote.entity_id, sent_date="", follow_up_date="2026-11-16", status="Open")
    with pytest.raises(ValueError, match="Save the quote"):
        FollowUpStore.save("missing", sent_date="2026-11-02", follow_up_date="", status="Open")
    assert FollowUpStore.get(quote.entity_id) is None


@pytest.mark.parametrize("status", CLOSED_STATUSES)
def test_a_closed_quote_has_no_reminder_and_reopening_gets_a_default(selected_database, status):
    quote = saved_quote()
    closed = FollowUpStore.save(quote.entity_id, sent_date="2026-11-02", follow_up_date="2026-11-16", status=status)
    assert closed.follow_up_date == "" and not closed.is_open and not closed.needs_follow_up()
    reopened = FollowUpStore.save(quote.entity_id, sent_date="2026-11-02", follow_up_date="", status="Open")
    assert reopened.follow_up_date == default_follow_up_date(date.today())


def test_needs_follow_up_when_open_and_the_date_has_arrived():
    due = FollowUp("q", "2026-11-02", "2026-11-16", "Open")
    assert not due.needs_follow_up(date(2026, 11, 15))
    assert due.needs_follow_up(date(2026, 11, 16)) and due.needs_follow_up(date(2026, 12, 1))
    assert not FollowUp("q", "", "2026-11-16", "Open").needs_follow_up(date(2026, 12, 1))


def test_clear_marks_a_quote_not_sent_and_removes_it_from_the_list(selected_database):
    quote = saved_quote()
    FollowUpStore.mark_sent(quote.entity_id, date(2026, 11, 2))
    assert len(FollowUpStore.list_sent()) == 1
    FollowUpStore.clear(quote.entity_id)
    assert FollowUpStore.get(quote.entity_id) is None and FollowUpStore.list_sent() == []


def test_list_shows_parts_salesperson_and_orders_open_quotes_by_reminder(selected_database):
    dana = Employee(name="Dana Reyes")
    EmployeeStore.save(dana)
    late = saved_quote("Q-1", salesperson_id=dana.entity_id)
    soon = saved_quote("Q-2")
    done = saved_quote("Q-3")
    saved_quote("Q-4")  # never sent: not listed
    FollowUpStore.save(late.entity_id, sent_date="2026-10-01", follow_up_date="2026-10-15", status="Open")
    FollowUpStore.save(soon.entity_id, sent_date="2026-11-01", follow_up_date="2026-11-10", status="Open")
    FollowUpStore.save(done.entity_id, sent_date="2026-09-01", follow_up_date="", status="Won")
    rows = FollowUpStore.list_sent()
    assert [row["quote_number"] for row in rows] == ["Q-1", "Q-2", "Q-3"]
    first = rows[0]
    assert first["salesperson"] == "Dana Reyes" and first["salesperson_id"] == dana.entity_id
    assert first["parts"] == "P-1, P-2" and first["customer"] == "Acme Co"
    assert rows[1]["salesperson"] == "" and rows[2]["status"] == "Won"


def test_follow_ups_survive_a_recovery_round_trip(selected_database, tmp_path, monkeypatch):
    from master_front_end.recovery import restore_database_from_exports
    from qms_common.database import create_recovery_snapshot

    quote = saved_quote()
    FollowUpStore.save(quote.entity_id, sent_date="2026-11-02", follow_up_date="2026-11-30", status="Open")
    snapshot = create_recovery_snapshot(selected_database)
    restored = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    monkeypatch.setattr(database, "_database_path", restored)
    assert FollowUpStore.get(quote.entity_id) == FollowUp(quote.entity_id, "2026-11-02", "2026-11-30", "Open")


@pytest.fixture
def root(selected_database, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    folder = document_store.setup_document_root(tmp_path / "ERP", database_path=selected_database)
    CustomerStore.save(Customer(name="Acme Co", customer_code="ACM"), as_new=True)
    return folder


def test_notes_live_beside_the_quote_pdf_and_nothing_is_created_until_saved(root):
    quote = saved_quote("Q-1234")
    path = followup_notes.notes_path(quote, "2026-11-02")
    assert path.name == "QUOTE Q-1234 - notes.txt"
    assert path.parent == root / "100 CUSTOMERS" / "ACM - Acme Co" / "QUOTES" / "2026"
    assert not (root / "100 CUSTOMERS").exists() or not path.parent.exists()
    assert followup_notes.read_notes(path) == ("", "")
    written, digest = followup_notes.write_notes(quote, "2026-11-02", "Called Dana.\nWaiting on drawing.", "")
    assert written == path and path.is_file() and digest == followup_notes.fingerprint(path)
    # Notepad-friendly on disk, plain newlines in the editor.
    assert path.read_bytes() == b"Called Dana.\r\nWaiting on drawing."
    assert followup_notes.read_notes(path) == ("Called Dana.\nWaiting on drawing.", digest)


def test_blank_notes_do_not_create_a_file(root):
    quote = saved_quote("Q-1")
    path, digest = followup_notes.write_notes(quote, "2026-11-02", "  \n ", "")
    assert not path.exists() and digest == ""


def test_a_change_made_elsewhere_is_detected_and_not_overwritten(root):
    quote = saved_quote("Q-1")
    path, opened = followup_notes.write_notes(quote, "2026-11-02", "first", "")
    path.write_bytes(b"edited on another PC")
    with pytest.raises(followup_notes.NotesChanged):
        followup_notes.write_notes(quote, "2026-11-02", "mine", opened)
    assert path.read_bytes() == b"edited on another PC"
    _, current = followup_notes.read_notes(path)
    followup_notes.write_notes(quote, "2026-11-02", "mine", current)
    assert path.read_bytes() == b"mine"


def test_notes_with_other_encodings_and_blank_numbers_still_read(root):
    quote = saved_quote("")
    path = followup_notes.notes_path(quote, "")
    assert path.name == f"QUOTE {quote.entity_id[:8]} - notes.txt"
    path.parent.mkdir(parents=True)
    path.write_bytes("caf\xe9 \u2013 ok".encode("cp1252", errors="replace"))
    text, _ = followup_notes.read_notes(path)
    assert text.startswith("caf")
    path.write_bytes("\ufeffBOM note\r\nline".encode("utf-8"))
    assert followup_notes.read_notes(path)[0] == "BOM note\nline"


def test_notes_report_a_missing_document_folder_or_customer(selected_database, tmp_path, monkeypatch):
    from qms_common.document_store import DocumentStoreError

    monkeypatch.setenv("APPDATA", str(tmp_path / "nothing-configured"))
    with pytest.raises(DocumentStoreError):
        followup_notes.notes_path(saved_quote(), "2026-11-02")
