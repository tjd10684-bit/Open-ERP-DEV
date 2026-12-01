from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from pathlib import Path
import sqlite3
from uuid import uuid4

import fitz
import pytest

from inspection_tools import certificates, db
from inspection_tools.models import CalibrationEvent
from qms_common import document_store
from qms_common.document_store import DocumentStoreError


@pytest.fixture
def inventory(tmp_path, monkeypatch):
    database = db.create_database_file(tmp_path / "metrology.sqlite")
    monkeypatch.setattr(db, "_database_path", database)
    monkeypatch.setattr(document_store, "get_config_dir", lambda: tmp_path / "config")
    with db.open_connection() as connection:
        connection.execute("CREATE TABLE suite_metadata (key TEXT PRIMARY KEY, value TEXT)")
        tool = db.add_tool(connection, {
            "name": "Caliper", "category": "Caliper", "manufacturer": None,
            "model": None, "serial_number": None, "asset_tag": "TAG-0001",
            "description": None, "calibration_interval_days": 365,
            "last_calibrated_on": None, "next_calibration_due_on": None,
            "status": "serviceable",
        })
    return database, tool


@pytest.fixture
def document_root(inventory, tmp_path):
    return document_store.setup_document_root(
        tmp_path / "ERP Documents", database_path=inventory[0]
    )


@pytest.fixture
def pdf(tmp_path):
    path = tmp_path / "vendor certificate.pdf"
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((40, 40), "Calibration certificate")
        document.save(path)
    return path


def values():
    return {
        "performed_on": date(2026, 10, 15), "next_due_on": date(2027, 10, 15),
        "performed_by": "Vendor", "certificate_number": "CERT-123",
        "offset_notes": "No deviation", "notes": "Original calibration",
    }


@pytest.mark.parametrize("initializer", [db.has_inventory_schema, db.initialize_schema])
def test_old_calibration_events_migrate_and_keep_history(inventory, initializer):
    _, tool = inventory
    with db.open_connection() as connection:
        event = db.add_calibration_event(connection, tool.id, values())
        connection.execute("ALTER TABLE calibration_events DROP COLUMN certificate_path")
        initializer(connection)
        initializer(connection)
        assert db.get_calibration_event(connection, event.id) == event
        assert db.list_calibration_events(connection, tool.id) == [event]
        assert connection.execute(
            "SELECT certificate_path FROM calibration_events"
        ).fetchone()[0] == ""
        columns = {row[1]: row for row in connection.execute("PRAGMA table_info(calibration_events)")}
        assert columns["certificate_path"][3] == 1


def test_model_legacy_records_default_empty(inventory):
    event = certificates.record_calibration_event(inventory[1].id, values())
    legacy = event.to_dict()
    del legacy["certificate_path"]
    assert CalibrationEvent.from_record(legacy) == event


def test_no_attachment_needs_no_document_root(inventory, monkeypatch):
    def unavailable(**kwargs):
        pytest.fail("Document root must not be consulted without an attachment")

    monkeypatch.setattr(certificates, "current_document_root", unavailable)
    event = certificates.record_calibration_event(inventory[1].id, values())
    assert event.certificate_path == ""


def test_record_with_pdf_is_portable_and_round_trips(inventory, document_root, pdf):
    _, tool = inventory
    event = certificates.record_calibration_event(tool.id, values(), pdf)
    relative = event.certificate_path
    assert relative.startswith(f"400 QUALITY/CALIBRATION CERTIFICATES/{tool.id}/{event.id}-")
    assert relative.endswith(".pdf")
    assert "\\" not in relative
    assert not Path(relative).is_absolute()
    stored = document_store.to_absolute(document_root, relative)
    assert stored.read_bytes() == pdf.read_bytes()
    assert pdf.exists()
    assert certificates.resolve_calibration_certificate(event) == stored
    with db.open_connection() as connection:
        assert db.get_calibration_event(connection, event.id) == event
        assert db.list_calibration_events(connection, tool.id) == [event]
        assert db.get_tool(connection, tool.id).last_calibrated_on == event.performed_on
        assert db.get_tool(connection, tool.id).next_calibration_due_on == event.next_due_on


def test_db_add_event_saves_relative_link(inventory):
    with db.open_connection() as connection:
        event = db.add_calibration_event(
            connection, inventory[1].id, {**values(), "certificate_path": "400 QUALITY\\sample.pdf"}
        )
        assert db.get_calibration_event(connection, event.id).certificate_path == "400 QUALITY/sample.pdf"


def test_attach_existing_keeps_history_and_cached_tool_unchanged(inventory, document_root, pdf):
    tool_id = inventory[1].id
    old = certificates.record_calibration_event(tool_id, values())
    certificates.record_calibration_event(tool_id, {**values(), "performed_on": date(2026, 10, 16)})
    with db.open_connection() as connection:
        tool_before = db.get_tool(connection, tool_id)
    attached = certificates.attach_calibration_certificate(old.id, pdf)
    assert replace(attached, certificate_path="") == old
    with db.open_connection() as connection:
        assert db.get_tool(connection, tool_id) == tool_before
        assert len(db.list_calibration_events(connection, tool_id)) == 2
    with pytest.raises(db.DatabaseError, match="already has"):
        certificates.attach_calibration_certificate(old.id, pdf)
    assert len(list(document_root.rglob("*.pdf"))) == 1


@pytest.mark.parametrize("kind", ["text.pdf", "empty.pdf", "image.pdf", "real.txt", "missing.pdf", "encrypted.pdf"])
def test_invalid_source_rolls_back_event_and_tool(inventory, document_root, tmp_path, pdf, kind):
    source = tmp_path / kind
    if kind == "text.pdf":
        source.write_text("not a PDF", encoding="utf-8")
    elif kind == "empty.pdf":
        source.write_bytes(b"")
    elif kind == "image.pdf":
        with fitz.open(pdf) as document:
            document[0].get_pixmap().save(source.with_suffix(".png"))
        source.write_bytes(source.with_suffix(".png").read_bytes())
    elif kind == "real.txt":
        source.write_bytes(pdf.read_bytes())
    elif kind == "encrypted.pdf":
        with fitz.open(pdf) as document:
            document.save(
                source, encryption=fitz.PDF_ENCRYPT_AES_256,
                owner_pw="owner", user_pw="password",
            )
    with pytest.raises(DocumentStoreError):
        certificates.record_calibration_event(inventory[1].id, values(), source)
    with db.open_connection() as connection:
        assert db.list_calibration_events(connection, inventory[1].id) == []
        assert db.get_tool(connection, inventory[1].id) == inventory[1]
    assert list(document_root.rglob("*.pdf")) == []


def test_missing_root_is_explicit_and_never_saves(inventory, pdf):
    with pytest.raises(document_store.DocumentRootNotConfigured):
        certificates.record_calibration_event(inventory[1].id, values(), pdf)
    with db.open_connection() as connection:
        assert db.list_calibration_events(connection, inventory[1].id) == []


def test_unavailable_shared_root_blocks_attachment_not_new_event(inventory, pdf, monkeypatch):
    event = certificates.record_calibration_event(inventory[1].id, values())

    def unavailable(**kwargs):
        raise document_store.DocumentRootUnavailable("The shared document folder is offline.")

    monkeypatch.setattr(certificates, "current_document_root", unavailable)
    with pytest.raises(document_store.DocumentRootUnavailable, match="offline"):
        certificates.attach_calibration_certificate(event.id, pdf)
    with db.open_connection() as connection:
        assert db.get_calibration_event(connection, event.id) == event
    assert certificates.record_calibration_event(inventory[1].id, values()).certificate_path == ""


def test_invalid_existing_attachment_keeps_original_event(inventory, document_root, tmp_path):
    event = certificates.record_calibration_event(inventory[1].id, values())
    invalid = tmp_path / "invalid.pdf"
    invalid.write_bytes(b"Not PDF")
    with pytest.raises(DocumentStoreError):
        certificates.attach_calibration_certificate(event.id, invalid)
    with db.open_connection() as connection:
        assert db.get_calibration_event(connection, event.id) == event
    assert list(document_root.rglob("*.pdf")) == []


def test_shared_vendor_filename_gets_distinct_event_copies(inventory, document_root, pdf):
    first = certificates.record_calibration_event(inventory[1].id, values(), pdf)
    second = certificates.record_calibration_event(inventory[1].id, values(), pdf)
    assert first.certificate_path != second.certificate_path
    assert len(list(document_root.rglob("*.pdf"))) == 2


def test_commit_failure_removes_copy_and_rolls_back(inventory, document_root, pdf, monkeypatch):
    original = db.open_connection

    @contextmanager
    def reject_commit():
        with original() as connection:
            yield connection
            raise db.DatabaseError("Simulated commit failure")

    monkeypatch.setattr(db, "open_connection", reject_commit)
    with pytest.raises(db.DatabaseError, match="commit failure"):
        certificates.record_calibration_event(inventory[1].id, values(), pdf)
    assert list(document_root.rglob("*.pdf")) == []
    with original() as connection:
        assert db.list_calibration_events(connection, inventory[1].id) == []
        assert db.get_tool(connection, inventory[1].id) == inventory[1]


def test_attach_sql_failure_removes_copy(inventory, document_root, pdf, monkeypatch):
    event = certificates.record_calibration_event(inventory[1].id, values())

    def fail(*args):
        raise sqlite3.OperationalError("Simulated write failure")

    monkeypatch.setattr(db, "set_calibration_certificate", fail)
    with pytest.raises(db.DatabaseError, match="write failure"):
        certificates.attach_calibration_certificate(event.id, pdf)
    assert list(document_root.rglob("*.pdf")) == []
    with db.open_connection() as connection:
        assert db.get_calibration_event(connection, event.id) == event


def test_missing_and_unsafe_certificate_links(inventory, document_root):
    event = certificates.record_calibration_event(inventory[1].id, values())
    with pytest.raises(DocumentStoreError, match="no attached"):
        certificates.resolve_calibration_certificate(event)
    with pytest.raises(DocumentStoreError, match="does not exist"):
        certificates.resolve_calibration_certificate(replace(event, certificate_path="lost.pdf"))
    for unsafe in ("../outside.pdf", "G:\\outside.pdf"):
        with pytest.raises(DocumentStoreError):
            certificates.resolve_calibration_certificate(replace(event, certificate_path=unsafe))
        with db.open_connection() as connection:
            with pytest.raises(DocumentStoreError):
                db.set_calibration_certificate(connection, event.id, unsafe)


def test_open_uses_resolved_pdf_and_relocates_with_root(inventory, document_root, pdf, tmp_path, monkeypatch):
    event = certificates.record_calibration_event(inventory[1].id, values(), pdf)
    moved = tmp_path / "Relocated ERP"
    document_root.rename(moved)
    document_store.locate_root_manually(moved, database_path=inventory[0])
    opened = []
    monkeypatch.setattr(certificates, "open_file", opened.append)
    certificates.open_calibration_certificate(event)
    assert opened == [document_store.to_absolute(moved, event.certificate_path)]


def test_attach_missing_event_does_not_copy(inventory, document_root, pdf):
    with pytest.raises(db.DatabaseError, match="no longer exists"):
        certificates.attach_calibration_certificate(uuid4(), pdf)
    assert list(document_root.rglob("*.pdf")) == []
