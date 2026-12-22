from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from threading import Barrier

import pytest

from material_certificates.persistence import Certificate, CertificateStore
from qms_common import database, document_store


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    path = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    root = document_store.setup_document_root(tmp_path / "ERP", database_path=path)
    return root, path


def pdf(path: Path, contents: bytes = b"%PDF certificate") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)
    return path


def test_register_once_reuses_id_and_file_across_names(store, tmp_path):
    root, _ = store
    original = pdf(tmp_path / "cert.pdf")
    record, reused = CertificateStore.register(
        Certificate(cert_number="123", supplier="Supplier A", material="304", heat_number="H-1"), original,
    )
    assert not reused
    assert record.file_path == f"200 MATERIAL CERTS/{date.today().year}/cert.pdf"
    assert CertificateStore.pdf(record).read_bytes() == original.read_bytes()
    second = pdf(tmp_path / "other-name.pdf")
    duplicate, reused = CertificateStore.register(Certificate(cert_number="Other"), second)
    assert reused and duplicate.entity_id == record.entity_id
    assert duplicate.cert_number == "123" and duplicate.supplier == "Supplier A"
    assert len(list((root / "200 MATERIAL CERTS").rglob("*.pdf"))) == 1
    assert original.exists() and second.exists()


def test_existing_cert_registers_in_place_and_same_numbers_are_distinct(store):
    root, _ = store
    source = pdf(root / "200 MATERIAL CERTS" / "2024" / "old.pdf")
    record, _ = CertificateStore.register(Certificate(cert_number="123", supplier="A"), source)
    other = pdf(root / "200 MATERIAL CERTS" / "2025" / "other.pdf", b"%PDF another heat")
    another, _ = CertificateStore.register(Certificate(cert_number="123", supplier="B"), other)
    assert record.entity_id != another.entity_id
    assert CertificateStore.pdf(record) == source
    assert len(list((root / "200 MATERIAL CERTS").rglob("*.pdf"))) == 2
    assert [item.supplier for item in CertificateStore.list_records()] == ["A", "B"]


def test_registry_sorts_certificate_number_and_supplier_case_insensitively(store, tmp_path):
    pairs = [("a-1", "Zulu"), ("A-1", "alpha"), ("B-1", "alpha")]
    for number, (cert_number, supplier) in enumerate(pairs):
        source = pdf(tmp_path / f"cert-{number}.pdf", f"%PDF {number}".encode())
        CertificateStore.register(Certificate(cert_number=cert_number, supplier=supplier), source)
    assert [(record.cert_number, record.supplier) for record in CertificateStore.list_records()] == [
        pairs[1], pairs[0], pairs[2],
    ]


def test_versioned_metadata_saves_refuse_to_overwrite_a_newer_save(store, tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from material_certificates import persistence
    from material_certificates.persistence import StaleCertificateError

    class SameClockTick(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)

    # Every save lands in one clock tick, so the version stamp must still change.
    monkeypatch.setattr(persistence, "datetime", SameClockTick)
    record, _ = CertificateStore.register(Certificate(cert_number="123"), pdf(tmp_path / "cert.pdf"))
    mine, theirs = CertificateStore.load(record.entity_id), CertificateStore.load(record.entity_id)
    theirs.notes = "Theirs"
    CertificateStore.save_metadata(theirs)
    mine.notes = "Mine"
    with pytest.raises(StaleCertificateError, match="changed by someone else"):
        CertificateStore.save_metadata(mine)
    assert CertificateStore.load(record.entity_id).notes == "Theirs"
    CertificateStore.save_metadata(theirs)
    unversioned = Certificate(cert_number="123", notes="Legacy caller", entity_id=record.entity_id)
    CertificateStore.save_metadata(unversioned)
    assert CertificateStore.load(record.entity_id).notes == "Legacy caller"


def test_concurrent_registration_reuses_one_certificate(store, tmp_path):
    CertificateStore.list_records()
    sources = [pdf(tmp_path / "first.pdf"), pdf(tmp_path / "second.pdf")]
    ready = Barrier(2, timeout=10)

    def register(source):
        ready.wait()
        return CertificateStore.register(Certificate(cert_number="123"), source)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(register, sources))

    assert sorted(reused for _, reused in results) == [False, True]
    saved, = CertificateStore.list_records()
    assert all(record.entity_id == saved.entity_id for record, _ in results)
    assert len(list((store[0] / "200 MATERIAL CERTS").rglob("*.pdf"))) == 1


def test_pdf_links_survive_root_relocation_and_metadata_edits(store, tmp_path):
    root, db = store
    source = pdf(root / "200 MATERIAL CERTS" / "2024" / "old.pdf")
    record, _ = CertificateStore.register(Certificate(cert_number="123"), source)
    record.supplier, record.heat_number = "Supply Co", "H-9"
    CertificateStore.save_metadata(record)
    saved = CertificateStore.load(record.entity_id)
    assert saved.supplier == "Supply Co" and saved.heat_number == "H-9"
    moved = tmp_path / "moved"
    root.rename(moved)
    document_store.locate_root_manually(moved, database_path=db)
    assert CertificateStore.pdf(saved) == moved / "200 MATERIAL CERTS" / "2024" / "old.pdf"


def test_missing_changed_and_invalid_files_report_errors(store, tmp_path):
    source = pdf(tmp_path / "cert.pdf")
    record, _ = CertificateStore.register(Certificate(cert_number="123"), source)
    stored = CertificateStore.pdf(record)
    stored.write_bytes(b"changed")
    with pytest.raises(document_store.DocumentStoreError, match="changed"):
        CertificateStore.pdf(record)
    stored.unlink()
    with pytest.raises(document_store.DocumentStoreError, match="missing"):
        CertificateStore.pdf(record)
    with pytest.raises(document_store.DocumentStoreError, match="missing"):
        CertificateStore.register(Certificate(cert_number="123"), source)
    with pytest.raises(ValueError, match="number"):
        CertificateStore.register(Certificate(), source)
    with pytest.raises(ValueError, match="PDF"):
        CertificateStore.register(Certificate(cert_number="1"), tmp_path / "missing.pdf")
    assert len(CertificateStore.list_records()) == 1


def test_finished_status_is_persistent_reversible_and_dedup_does_not_reactivate(store, tmp_path):
    source = pdf(tmp_path / "cert.pdf")
    record, _ = CertificateStore.register(Certificate(cert_number="123"), source)
    assert record.status == "Available"
    record.is_finished = True
    CertificateStore.save_metadata(record)
    finished = CertificateStore.load(record.entity_id)
    assert finished.is_finished and finished.status == "Used / Finished"
    assert CertificateStore.list_records() == [finished]
    assert CertificateStore.list_records(available_only=True) == []
    with pytest.raises(ValueError, match="Used / Finished"):
        CertificateStore.require_available(finished)
    duplicate, reused = CertificateStore.register(Certificate(cert_number="123"), source)
    assert reused and duplicate == finished
    assert CertificateStore.pdf(finished).read_bytes() == source.read_bytes()
    finished.is_finished = False
    CertificateStore.save_metadata(finished)
    assert CertificateStore.list_records(available_only=True) == [finished]


def test_old_certificate_schema_upgrades_without_changing_records(store, tmp_path):
    from material_certificates.persistence import ensure_schema

    source = pdf(tmp_path / "cert.pdf")
    record, _ = CertificateStore.register(Certificate(cert_number="123", heat_number="H1"), source)
    with database.open_connection() as connection:
        connection.execute("ALTER TABLE material_certificates DROP COLUMN is_finished")
        connection.execute("ALTER TABLE material_certificates DROP COLUMN material_tag")
        connection.execute("ALTER TABLE material_certificates DROP COLUMN material_class")
        connection.execute("ALTER TABLE material_certificates DROP COLUMN material_subclass")
        connection.execute("DROP TABLE material_classes")
        connection.execute("UPDATE schema_migrations SET version=1 WHERE module='material_certificates'")
    assert CertificateStore.load(record.entity_id) == record
    with database.open_connection() as connection:
        ensure_schema(connection)
        ensure_schema(connection)
        assert connection.execute(
            "SELECT version FROM schema_migrations WHERE module='material_certificates'"
        ).fetchone()["version"] == 5
    assert CertificateStore.class_choices()["STAINLESS STEEL"] == ["316L"]
    assert CertificateStore.pdf(record).is_file()


def test_material_tag_line_saves_separately_from_material_spec(store, tmp_path):
    source = pdf(tmp_path / "cert.pdf")
    record, _ = CertificateStore.register(
        Certificate(cert_number="123", material="Long supplier spec", material_tag="1144 3/4 Sq"), source,
    )
    assert CertificateStore.load(record.entity_id).material_tag == "1144 3/4 Sq"
    record.material_tag = "  Corrected tag  "
    CertificateStore.save_metadata(record)
    loaded = CertificateStore.load(record.entity_id)
    assert loaded.material_tag == "Corrected tag"
    assert loaded.material == "Long supplier spec"


def test_explicit_material_lines_share_one_pdf_but_have_independent_metadata_and_availability(store, tmp_path):
    root, _ = store
    source = pdf(tmp_path / "packet.pdf")
    first, _ = CertificateStore.register(
        Certificate(cert_number="ORDER-001", material="316 3/4 SQ", heat_number="H1"), source,
    )
    second, reused = CertificateStore.register(
        Certificate(cert_number="ORDER-002", material="316 1-1/16 RD", heat_number="H2"),
        source, separate_material=True,
    )
    assert not reused and second.entity_id != first.entity_id
    third, reused = CertificateStore.register(
        Certificate(cert_number="ORDER-003", material="316 15/16 RD", heat_number="H3"),
        source, separate_material=True,
    )
    assert not reused
    assert first.file_path == second.file_path == third.file_path
    assert first.sha256 == second.sha256 == third.sha256
    assert len(list((root / "200 MATERIAL CERTS").rglob("*.pdf"))) == 1
    second.is_finished = True
    CertificateStore.save_metadata(second)
    assert CertificateStore.load(first.entity_id) == first
    assert {r.entity_id for r in CertificateStore.list_records(available_only=True)} == {
        first.entity_id, third.entity_id,
    }
    duplicate, reused = CertificateStore.register(second, source, separate_material=True)
    assert reused and duplicate == second
    with pytest.raises(ValueError, match="multiple material records"):
        CertificateStore.register(Certificate(cert_number="ORDER-001"), source)
    assert len(CertificateStore.list_records()) == 3
    from material_certificates.labels import save_material_label, scan_payload
    labels = []
    payloads = set()
    for record in (first, second, third):
        record.material_tag = record.material
        CertificateStore.save_metadata(record)
        labels.append(save_material_label(record))
        payloads.add(scan_payload(record))
    assert len(set(labels)) == len(payloads) == 3
    assert all(path.is_file() for path in labels)
    assert len({path.read_bytes() for path in labels}) == 3
    assert CertificateStore.pdf(first).read_bytes() == source.read_bytes()


def test_separate_material_requires_spec_and_never_replaces_pdf(store, tmp_path):
    source = pdf(tmp_path / "packet.pdf")
    first, _ = CertificateStore.register(Certificate(cert_number="ONE"), source)
    with pytest.raises(ValueError, match="Material / Spec"):
        CertificateStore.register(Certificate(cert_number="TWO"), source, separate_material=True)
    CertificateStore.pdf(first).write_bytes(b"changed")
    with pytest.raises(document_store.DocumentStoreError, match="changed"):
        CertificateStore.register(Certificate(cert_number="TWO", material="316 RD"),
                                  source, separate_material=True)
    assert len(CertificateStore.list_records()) == 1


@pytest.mark.parametrize("check_rollback", [False, True])
def test_v3_unique_pdf_migration_preserves_planner_links_and_all_metadata(
    store, tmp_path, monkeypatch, check_rollback,
):
    import sqlite3
    from material_planner.model import MaterialPlan, PlanLine
    from material_planner.persistence import MaterialPlanStore
    from material_certificates.persistence import ensure_schema

    _, path = store
    source = pdf(tmp_path / "packet.pdf")
    first, _ = CertificateStore.register(Certificate(
        cert_number="ONE", supplier="Supplier", material="316 SQ", material_tag="316 3/4 SQ",
        heat_number="HEAT", notes="Keep me", is_finished=True,
    ), source)
    plan = MaterialPlan(name="Linked", lines=[PlanLine(
        part_number="PART", quantity=3, max_cut_in=1, bar_length_in=144, certificate_id=first.entity_id,
    )])
    MaterialPlanStore.save(plan)
    with sqlite3.connect(path) as connection:
        connection.row_factory = sqlite3.Row
        original = dict(connection.execute("SELECT * FROM material_certificates").fetchone())
        sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name='material_certificates'"
        ).fetchone()[0]
        connection.execute(sql.replace("material_certificates", "legacy_certificates", 1)
                           .replace("file_path TEXT NOT NULL", "file_path TEXT NOT NULL UNIQUE")
                           .replace("sha256 TEXT NOT NULL", "sha256 TEXT NOT NULL UNIQUE"))
        connection.execute("INSERT INTO legacy_certificates SELECT * FROM material_certificates")
        connection.execute("DROP TABLE material_certificates")
        connection.execute("ALTER TABLE legacy_certificates RENAME TO material_certificates")
        connection.execute("UPDATE schema_migrations SET version=3 WHERE module='material_certificates'")
    if check_rollback:
        from material_certificates import persistence
        real_version = persistence.record_schema_version
        def fail_version(connection, module, version):
            if module == "material_certificates":
                raise RuntimeError("Simulated migration failure")
            real_version(connection, module, version)
        monkeypatch.setattr(persistence, "record_schema_version", fail_version)
        with pytest.raises(RuntimeError, match="Simulated"):
            CertificateStore.load(first.entity_id)
        with database.open_connection() as connection:
            assert dict(connection.execute("SELECT * FROM material_certificates").fetchone()) == original
            assert connection.execute("SELECT certificate_id FROM material_plan_lines").fetchone()[0] == first.entity_id
            assert connection.execute("SELECT version FROM schema_migrations "
                                      "WHERE module='material_certificates'").fetchone()[0] == 3
            assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        monkeypatch.setattr(persistence, "record_schema_version", real_version)
    assert CertificateStore.load(first.entity_id) == first
    assert MaterialPlanStore.load(plan.entity_id) == plan
    with database.open_connection() as connection:
        ensure_schema(connection)
        ensure_schema(connection)
        assert dict(connection.execute("SELECT * FROM material_certificates").fetchone()) == original
        connection.row_factory = None
        names = [r[1] for r in connection.execute("PRAGMA table_info(material_certificates)")]
        assert sorted(names) == sorted([
            "id", "cert_number", "supplier", "material", "heat_number", "notes", "file_path",
            "sha256", "created_at", "updated_at", "is_finished", "material_tag",
            "material_class", "material_subclass",
        ])
        assert len(connection.execute("SELECT * FROM material_certificates").fetchall()) == 1
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    second, reused = CertificateStore.register(Certificate(cert_number="TWO", material="316 RD"),
                                               source, separate_material=True)
    assert not reused and second.file_path == first.file_path
