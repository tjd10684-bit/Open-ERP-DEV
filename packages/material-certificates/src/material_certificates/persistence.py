"""Certificate metadata in the ERP database; immutable PDFs in the shared document folder."""

from __future__ import annotations

import sqlite3
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Literal, Protocol
from uuid import uuid4

from qms_common.database import (
    Connection,
    DatabaseError,
    begin_write,
    initialize_database,
    open_connection,
    record_schema_version,
    run_script,
    schema_setup,
    stamp_after,
    table_columns,
    table_exists,
)
from qms_common.database_adapter import PostgreSQLConnection
from qms_common.document_store import (
    DocumentStoreError, copy_into_folder, current_document_root, ensure_folder,
    file_sha256, material_certs_folder, to_absolute, to_relative,
)

_FIELDS = ("cert_number", "supplier", "material", "material_tag", "heat_number", "notes",
           "material_class", "material_subclass")
ClassAction = Literal["add", "rename", "remove"]
CERTS_FOLDER = "200 MATERIAL CERTS"
# Material tags are kept in a folder of this name beside their certificate PDF.
LABELS_FOLDER = "Labels"
MAX_UPLOAD_BYTES = 50 * 1024 * 1024


class StaleCertificateError(ValueError):
    def __init__(self, cert_number: str) -> None:
        super().__init__(
            f"Certificate {cert_number!r} was changed by someone else after you opened it. "
            "Refresh the registry, check the latest details, then enter your changes again."
        )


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
    # Stored version for stale-save checks; blank on drafts, so it never affects equality.
    updated_at: str = field(default="", compare=False)
    material_class: str = ""
    material_subclass: str = ""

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
    for name in ("material_class", "material_subclass"):
        if name not in columns:
            connection.execute(f"ALTER TABLE material_certificates ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
    if not table_exists(connection, "material_classes"):
        # An empty subclass is the parent entry. Seed only once, even if all choices are later removed.
        connection.execute("""
            CREATE TABLE material_classes (
                material_class TEXT NOT NULL,
                material_subclass TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (material_class, material_subclass)
            )
        """)
        connection.executemany(
            "INSERT INTO material_classes (material_class, material_subclass) VALUES (?, ?)",
            [("STEEL", ""), ("STAINLESS STEEL", ""), ("STAINLESS STEEL", "316L"),
             ("BRASS", ""), ("COPPER", ""), ("ALUMINUM", ""), ("PLASTIC", "")],
        )
    postgres = isinstance(connection, PostgreSQLConnection)
    if postgres:
        _drop_postgresql_pdf_uniqueness(connection)
    elif any(row["unique"] and row["origin"] != "pk" for row in connection.execute(
        "PRAGMA index_list(material_certificates)"
    )):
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
                material_tag TEXT NOT NULL DEFAULT '',
                material_class TEXT NOT NULL DEFAULT '', material_subclass TEXT NOT NULL DEFAULT ''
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
    number_sort, _ = _sort_keys(connection)
    connection.execute("CREATE INDEX IF NOT EXISTS material_certificates_number_idx "
                       f"ON material_certificates({number_sort})")
    connection.execute("CREATE INDEX IF NOT EXISTS material_certificates_hash_idx ON material_certificates(sha256)")
    # v6: the audited job-to-certificate link made at the saw. No REFERENCES to jobs, so this
    # module stays independent of the job module; a certificate with a link cannot be deleted.
    run_script(
        connection,
        """
        CREATE TABLE IF NOT EXISTS job_material_certificates (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL UNIQUE,
            record_id TEXT NOT NULL,
            traveler_id TEXT NOT NULL,
            certificate_id TEXT NOT NULL REFERENCES material_certificates(id) ON DELETE RESTRICT,
            attached_at TEXT NOT NULL,
            attached_by_account_id TEXT NOT NULL,
            attached_by_name TEXT NOT NULL,
            attached_by_role TEXT NOT NULL,
            checks_passed TEXT NOT NULL,
            verified_pdf_sha256 TEXT NOT NULL,
            certificate_version TEXT NOT NULL,
            cert_number TEXT NOT NULL,
            supplier TEXT NOT NULL DEFAULT '',
            material TEXT NOT NULL DEFAULT '',
            material_tag TEXT NOT NULL DEFAULT '',
            heat_number TEXT NOT NULL DEFAULT '',
            material_class TEXT NOT NULL DEFAULT '',
            material_subclass TEXT NOT NULL DEFAULT '',
            file_path TEXT NOT NULL
        );
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS job_material_certificates_record_idx ON job_material_certificates(record_id)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS job_material_certificates_certificate_idx "
        "ON job_material_certificates(certificate_id)"
    )
    # v7: the certificate each inspection workbook names, for Material Recall (see inspection_links).
    # Derived from the workbooks, so deleting a certificate drops its rows instead of being blocked.
    run_script(
        connection,
        """
        CREATE TABLE IF NOT EXISTS inspection_certificate_links (
            workbook_path TEXT NOT NULL,
            certificate_id TEXT NOT NULL REFERENCES material_certificates(id) ON DELETE CASCADE,
            record_id TEXT NOT NULL DEFAULT '',
            po_number TEXT NOT NULL DEFAULT '',
            customer TEXT NOT NULL DEFAULT '',
            part_number TEXT NOT NULL DEFAULT '',
            revision TEXT NOT NULL DEFAULT '',
            quantity INTEGER NOT NULL DEFAULT 0,
            inspection_date TEXT NOT NULL DEFAULT '',
            possible INTEGER NOT NULL DEFAULT 0 CHECK (possible IN (0, 1)),
            from_rebuild INTEGER NOT NULL DEFAULT 0 CHECK (from_rebuild IN (0, 1)),
            recorded_at TEXT NOT NULL,
            PRIMARY KEY (workbook_path, certificate_id)
        );
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS inspection_certificate_links_certificate_idx "
        "ON inspection_certificate_links(certificate_id)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS inspection_certificate_links_record_idx ON inspection_certificate_links(record_id)"
    )
    record_schema_version(connection, "material_certificates", 7)


def _drop_postgresql_pdf_uniqueness(connection: PostgreSQLConnection) -> None:
    """v4: separate material lines share one PDF, so drop v3's UNIQUE file_path/sha256 rules."""
    constraints = [row[0] for row in connection.execute(
        "SELECT conname FROM pg_constraint "
        "WHERE conrelid = 'material_certificates'::regclass AND contype = 'u'"
    ).fetchall()]
    for name in constraints:
        quoted = name.replace('"', '""')
        connection.execute(f'ALTER TABLE material_certificates DROP CONSTRAINT "{quoted}"')
    indexes = [row[0] for row in connection.execute(
        "SELECT index_class.relname FROM pg_index entry "
        "JOIN pg_class index_class ON index_class.oid = entry.indexrelid "
        "WHERE entry.indrelid = 'material_certificates'::regclass "
        "AND entry.indisunique AND NOT entry.indisprimary"
    ).fetchall()]
    for name in indexes:
        quoted = name.replace('"', '""')
        connection.execute(f'DROP INDEX "{quoted}"')


def _sort_keys(connection: sqlite3.Connection | PostgreSQLConnection) -> tuple[str, str]:
    if isinstance(connection, PostgreSQLConnection):
        return "LOWER(cert_number)", "LOWER(supplier)"
    return "cert_number COLLATE NOCASE", "supplier COLLATE NOCASE"


def _record(row: sqlite3.Row) -> Certificate:
    return Certificate(entity_id=row["id"], is_finished=bool(row["is_finished"]), updated_at=row["updated_at"], **{
        name: row[name] for name in (*_FIELDS, "file_path", "sha256")
    })


def _class_choices(connection: Connection) -> dict[str, list[str]]:
    choices: dict[str, list[str]] = {}
    for row in connection.execute(
        "SELECT material_class, material_subclass FROM material_classes "
        "ORDER BY LOWER(material_class), LOWER(material_subclass)"
    ):
        children = choices.setdefault(row["material_class"], [])
        if row["material_subclass"]:
            children.append(row["material_subclass"])
    return choices


def _validate_class(connection: Connection, record: Certificate) -> None:
    pair = record.material_class.strip(), record.material_subclass.strip()
    if any(pair) and connection.execute(
        "SELECT 1 FROM material_classes WHERE material_class=? AND material_subclass=?", pair,
    ).fetchone() is None:
        raise ValueError("Unknown material class or subclass. Refresh and choose a valid combination.")


class CertificateStoreLike(Protocol):
    """What certificate screens need; ``CertificateStore`` or the API-backed store."""

    def list_records(self, *, available_only: bool = False) -> list[Certificate]: ...
    def load(self, entity_id: str) -> Certificate: ...
    def require_available(self, record: Certificate) -> None: ...
    def pdf(self, record: Certificate) -> Path: ...
    def register(
        self, record: Certificate, source: Path, *, separate_material: bool = False,
    ) -> tuple[Certificate, bool]: ...
    def save_metadata(self, record: Certificate) -> None: ...


class CertificateStore:
    @staticmethod
    def class_choices() -> dict[str, list[str]]:
        with open_connection() as connection:
            ensure_schema(connection)
            return _class_choices(connection)

    @staticmethod
    def change_class(
        action: ClassAction, name: str, *, parent: str = "", new_name: str = "",
    ) -> dict[str, list[str]]:
        """Edit one workspace choice. A parent identifies a subclass within that class."""
        name, parent, new_name = (value.strip() for value in (name, parent, new_name))
        if action not in ("add", "rename", "remove"):
            raise ValueError("Choose add, rename or remove.")
        if not name or (action == "rename" and not new_name):
            raise ValueError("Enter a material class or subclass name.")
        if max(len(name), len(parent), len(new_name)) > 100:
            raise ValueError("Material class and subclass names are limited to 100 characters.")
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            choices = _class_choices(connection)
            if parent and parent not in choices:
                raise ValueError("The parent class no longer exists. Refresh the list.")
            siblings = choices[parent] if parent else list(choices)
            if action != "add" and name not in siblings:
                raise ValueError("This choice no longer exists. Refresh the list.")
            target = new_name if action == "rename" else name
            if action != "remove" and any(
                other.casefold() == target.casefold() and (action == "add" or other != name)
                for other in siblings
            ):
                raise ValueError("A choice with that name already exists.")
            where = "material_class=? AND material_subclass=?" if parent else "material_class=?"
            args = (parent, name) if parent else (name,)
            if action == "add":
                connection.execute(
                    "INSERT INTO material_classes (material_class, material_subclass) VALUES (?, ?)",
                    (parent, name) if parent else (name, ""),
                )
            elif action == "remove":
                if not parent and choices[name]:
                    raise ValueError("Remove this class's subclasses first.")
                if connection.execute(f"SELECT 1 FROM material_certificates WHERE {where} LIMIT 1", args).fetchone():
                    raise ValueError("This choice is in use. Reassign its certificates before removing it.")
                connection.execute(f"DELETE FROM material_classes WHERE {where}", args)
            elif new_name != name:
                column = "material_subclass" if parent else "material_class"
                connection.execute(f"UPDATE material_classes SET {column}=? WHERE {where}", (new_name, *args))
                previous = connection.execute(
                    f"SELECT MAX(updated_at) FROM material_certificates WHERE {where}", args,
                ).fetchone()[0]
                if previous is not None:
                    stamp = stamp_after(previous, datetime.now(timezone.utc))
                    connection.execute(
                        f"UPDATE material_certificates SET {column}=?, updated_at=? WHERE {where}",
                        (new_name, stamp, *args),
                    )
            return _class_choices(connection)

    @staticmethod
    def list_records(*, available_only: bool = False) -> list[Certificate]:
        with open_connection() as connection:
            ensure_schema(connection)
            number_sort, supplier_sort = _sort_keys(connection)
            return [_record(row) for row in connection.execute(
                "SELECT * FROM material_certificates"
                + (" WHERE is_finished=0" if available_only else "")
                + f" ORDER BY {number_sort}, {supplier_sort}, id"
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
                connection.commit()
                begin_write(connection)
                _validate_class(connection, record)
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
                    if relative is not None and relative.split("/")[0] == CERTS_FOLDER:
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
    def register_upload(
        record: Certificate, filename: str, *, data: bytes | None = None, existing_path: str = "",
        sha256: str = "", separate_material: bool = False,
    ) -> tuple[Certificate, bool]:
        """Register a PDF sent by an API client: uploaded bytes, or a file already in the certificate folder.

        ``existing_path`` is relative to the shared document folder; ``sha256`` must match it, which
        catches a client and server whose document folders differ."""
        if (data is None) == (not existing_path):
            raise ValueError("Send either the PDF contents or its path in the certificate folder.")
        if existing_path:
            root = current_document_root()
            source = to_absolute(root, existing_path)
            relative = to_relative(root, source)
            if relative is None or relative.split("/")[0] != CERTS_FOLDER or not source.is_file():
                raise ValueError(f"The certificate PDF is not in the shared {CERTS_FOLDER} folder:\n{existing_path}")
            if source.suffix.lower() != ".pdf":
                raise ValueError("Select an existing PDF certificate.")
            if file_sha256(source) != sha256:
                raise DocumentStoreError(
                    "The PDF in the shared certificate folder does not match the selected file. "
                    "Check that this PC and the ERP server use the same document folder."
                )
            return CertificateStore.register(record, source, separate_material=separate_material)
        name = Path(filename.replace("\\", "/")).name
        if Path(name).suffix.lower() != ".pdf" or name in ("", ".pdf"):
            raise ValueError("Select an existing PDF certificate.")
        if len(data) > MAX_UPLOAD_BYTES:
            raise ValueError("Certificate PDFs must be 50 MB or smaller.")
        with tempfile.TemporaryDirectory(prefix="open-erp-certificate-") as temporary:
            source = Path(temporary) / name
            source.write_bytes(data)
            if sha256 and file_sha256(source) != sha256:
                raise ValueError("The PDF was damaged in transfer. Register it again.")
            return CertificateStore.register(record, source, separate_material=separate_material)

    @staticmethod
    def save_metadata(record: Certificate, *, preserve_classification: bool = False) -> None:
        """Save editable fields; when ``record.updated_at`` is set, refuse to overwrite a newer save."""
        if not record.cert_number.strip():
            raise ValueError("Enter the supplier-issued certificate number.")
        try:
            with open_connection() as connection:
                ensure_schema(connection)
                connection.commit()
                begin_write(connection)
                stored = connection.execute(
                    "SELECT updated_at, material_class, material_subclass FROM material_certificates WHERE id=?",
                    (record.entity_id,),
                ).fetchone()
                if stored is None:
                    raise ValueError("The selected certificate is no longer in the registry.")
                if record.updated_at and stored["updated_at"] != record.updated_at:
                    raise StaleCertificateError(record.cert_number.strip())
                if preserve_classification:
                    record.material_class = stored["material_class"]
                    record.material_subclass = stored["material_subclass"]
                _validate_class(connection, record)
                # updated_at is the stale-save version, so every save must change it.
                now = stamp_after(stored["updated_at"], datetime.now(timezone.utc))
                connection.execute(
                    "UPDATE material_certificates SET "
                    + ", ".join(f"{name}=?" for name in _FIELDS)
                    + ", is_finished=?, updated_at=? WHERE id=?",
                    (*(getattr(record, name).strip() for name in _FIELDS),
                     int(record.is_finished), now, record.entity_id),
                )
        except sqlite3.Error as error:
            raise DatabaseError(f"Could not save certificate: {error}") from error
        record.updated_at = now
