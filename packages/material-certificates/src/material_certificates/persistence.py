"""Certificate metadata in SQLite; immutable PDFs in the shared document folder."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import uuid4

from qms_common.database import (
    DatabaseError,
    initialize_database,
    open_connection,
    record_schema_version,
    run_script,
    schema_setup,
    table_columns,
    table_exists,
)
from qms_common.document_store import (
    DocumentStoreError, copy_into_folder, current_document_root, ensure_folder,
    file_sha256, material_certs_folder, to_absolute, to_relative,
)

_FIELDS = ("cert_number", "supplier", "material", "material_tag", "heat_number", "notes")


@dataclass
class Certificate:
    cert_number: str = ""
    supplier: str = ""
    material: str = ""
    material_tag: str = ""
    heat_number: str = ""
    notes: str = ""
    file_path: str = ""
    sha256: str = ""
    entity_id: str = field(default_factory=lambda: str(uuid4()))
    is_finished: bool = False

    @property
    def status(self) -> str:
        return "Used / Finished" if self.is_finished else "Available"

    def label(self) -> str:
        return " | ".join((
            self.cert_number, self.supplier or "Supplier not recorded",
            self.material or "Material not recorded",
            self.heat_number or "Heat not recorded", self.entity_id,
        ))


@schema_setup
def ensure_schema(connection: sqlite3.Connection) -> None:
    initialize_database(connection)
    run_script(
        connection,
        """
        CREATE TABLE IF NOT EXISTS material_certificates (
            id TEXT PRIMARY KEY,
            cert_number TEXT NOT NULL,
            supplier TEXT NOT NULL DEFAULT '',
            material TEXT NOT NULL DEFAULT '',
            heat_number TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            file_path TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS material_certificates_number_idx
            ON material_certificates(cert_number COLLATE NOCASE);
        """
    )
    columns = table_columns(connection, "material_certificates")
    if "is_finished" not in columns:
        connection.execute(
            "ALTER TABLE material_certificates ADD COLUMN is_finished INTEGER NOT NULL DEFAULT 0 "
            "CHECK (is_finished IN (0, 1))"
        )
    if "material_tag" not in columns:
        # Short printed material line for physical tags; Material / Spec stays unchanged.
        connection.execute(
            "ALTER TABLE material_certificates ADD COLUMN material_tag TEXT NOT NULL DEFAULT ''"
        )
    unique_indexes = [row for row in connection.execute("PRAGMA index_list(material_certificates)")
                      if row["unique"] and row["origin"] != "pk"]
    if unique_indexes:
        # Release nullable planner links while rebuilding the parent, within the schema transaction.
        planner_exists = table_exists(connection, "material_plan_lines")
        links = list(connection.execute(
            "SELECT id,certificate_id FROM material_plan_lines WHERE certificate_id IS NOT NULL"
        )) if planner_exists else []
        if links:
            connection.execute("UPDATE material_plan_lines SET certificate_id=NULL WHERE certificate_id IS NOT NULL")
        connection.execute("""
            CREATE TABLE material_certificates_shared (
                id TEXT PRIMARY KEY, cert_number TEXT NOT NULL,
                supplier TEXT NOT NULL DEFAULT '', material TEXT NOT NULL DEFAULT '',
                heat_number TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
                file_path TEXT NOT NULL, sha256 TEXT NOT NULL,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                is_finished INTEGER NOT NULL DEFAULT 0 CHECK (is_finished IN (0, 1)),
                material_tag TEXT NOT NULL DEFAULT ''
            )
        """)
        names = ("id", *_FIELDS, "file_path", "sha256", "created_at", "updated_at", "is_finished")
        fields = ", ".join(names)
        connection.execute(f"INSERT INTO material_certificates_shared ({fields}) "
                           f"SELECT {fields} FROM material_certificates")
        connection.execute("DROP TABLE material_certificates")
        connection.execute("ALTER TABLE material_certificates_shared RENAME TO material_certificates")
        if links:
            connection.executemany("UPDATE material_plan_lines SET certificate_id=? WHERE id=?",
                                   [(row["certificate_id"], row["id"]) for row in links])
    connection.execute("CREATE INDEX IF NOT EXISTS material_certificates_number_idx "
                       "ON material_certificates(cert_number COLLATE NOCASE)")
    connection.execute("CREATE INDEX IF NOT EXISTS material_certificates_hash_idx ON material_certificates(sha256)")
    record_schema_version(connection, "material_certificates", 4)


def _record(row: sqlite3.Row) -> Certificate:
    return Certificate(entity_id=row["id"], is_finished=bool(row["is_finished"]), **{
        name: row[name] for name in (*_FIELDS, "file_path", "sha256")
    })


class CertificateStore:
    @staticmethod
    def list_records(*, available_only: bool = False) -> list[Certificate]:
        with open_connection() as connection:
            ensure_schema(connection)
            return [_record(row) for row in connection.execute(
                "SELECT * FROM material_certificates"
                + (" WHERE is_finished=0" if available_only else "")
                + " ORDER BY cert_number COLLATE NOCASE, supplier COLLATE NOCASE, id"
            )]

    @staticmethod
    def require_available(record: Certificate) -> None:
        if record.is_finished:
            raise ValueError(
                f"Certificate {record.cert_number!r} is marked Used / Finished. "
                "Its material is no longer available for a new inspection attachment."
            )

    @staticmethod
    def load(entity_id: str) -> Certificate:
        with open_connection() as connection:
            ensure_schema(connection)
            row = connection.execute("SELECT * FROM material_certificates WHERE id=?", (entity_id,)).fetchone()
        if row is None:
            raise ValueError("The selected certificate is no longer in the registry.")
        return _record(row)

    @staticmethod
    def pdf(record: Certificate) -> Path:
        path = to_absolute(current_document_root(), record.file_path)
        if not path.is_file():
            raise DocumentStoreError(f"Certificate PDF is missing:\n{path}")
        if file_sha256(path) != record.sha256:
            raise DocumentStoreError(f"Certificate PDF has changed since registration:\n{path}")
        return path

    @staticmethod
    def register(record: Certificate, source: Path, *, separate_material: bool = False) -> tuple[Certificate, bool]:
        """Return (record, reused); only explicit material-line creation may share a PDF."""
        if not record.cert_number.strip():
            raise ValueError("Enter the supplier-issued certificate number before registering the PDF.")
        source = Path(source)
        if source.suffix.lower() != ".pdf" or not source.is_file():
            raise ValueError("Select an existing PDF certificate.")
        root = current_document_root()
        digest = file_sha256(source)
        try:
            with open_connection() as connection:
                ensure_schema(connection)
                matches = [_record(row) for row in connection.execute(
                    "SELECT * FROM material_certificates WHERE sha256=? ORDER BY id", (digest,)
                )]
                if matches:
                    if not separate_material:
                        if len(matches) > 1:
                            raise ValueError(
                                "This PDF covers multiple material records. Choose the correct material/spec "
                                "and heat from the registry or scan its QR tag; the PDF alone is ambiguous."
                            )
                        CertificateStore.pdf(matches[0])
                        return matches[0], True
                    if not record.material.strip():
                        raise ValueError("Enter the Material / Spec for the separate material line.")
                    identity = ("cert_number", "supplier", "material", "heat_number")
                    same = [existing for existing in matches if all(
                        getattr(existing, name).strip().casefold() == getattr(record, name).strip().casefold()
                        for name in identity
                    )]
                    if same:
                        CertificateStore.pdf(same[0])
                        return same[0], True
                    stored = CertificateStore.pdf(matches[0])
                else:
                    relative = to_relative(root, source)
                    if relative is not None and relative.split("/")[0] == "200 MATERIAL CERTS":
                        stored = source
                    else:
                        folder = ensure_folder(root, material_certs_folder(date.today()))
                        copied = copy_into_folder(source, folder)
                        if copied.sha256 != digest:
                            raise DocumentStoreError("The source PDF changed during registration. Register it again.")
                        stored = copied.path
                relative = to_relative(root, stored)
                if relative is None:
                    raise DocumentStoreError("The certificate must be stored inside the shared document folder.")
                now = datetime.now(timezone.utc).isoformat()
                connection.execute(
                    f"""
                    INSERT INTO material_certificates
                        (id, {", ".join(_FIELDS)}, file_path, sha256,
                         created_at, updated_at, is_finished)
                    VALUES ({", ".join("?" * (len(_FIELDS) + 6))})
                    """,
                    (record.entity_id, *(getattr(record, name).strip() for name in _FIELDS),
                     relative, digest, now, now, int(record.is_finished)),
                )
        except sqlite3.Error as error:
            raise DatabaseError(f"Could not register certificate: {error}") from error
        return CertificateStore.load(record.entity_id), False

    @staticmethod
    def save_metadata(record: Certificate) -> None:
        if not record.cert_number.strip():
            raise ValueError("Enter the supplier-issued certificate number.")
        try:
            with open_connection() as connection:
                ensure_schema(connection)
                cursor = connection.execute(
                    "UPDATE material_certificates SET "
                    + ", ".join(f"{name}=?" for name in _FIELDS)
                    + ", is_finished=?, updated_at=? WHERE id=?",
                    (*(getattr(record, name).strip() for name in _FIELDS),
                     int(record.is_finished), datetime.now(timezone.utc).isoformat(), record.entity_id),
                )
                if cursor.rowcount != 1:
                    raise ValueError("The selected certificate is no longer in the registry.")
        except sqlite3.Error as error:
            raise DatabaseError(f"Could not save certificate: {error}") from error
