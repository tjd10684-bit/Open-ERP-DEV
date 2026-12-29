"""Material Recall's index: the registered certificate each inspection workbook names.

The workbooks stay the record. Quality Builder records a job's certificate here when it saves the
job, and Rebuild reads every inspection workbook in the document folder for jobs saved before that,
so "which jobs used this material?" is one query instead of opening every workbook.
"""

from __future__ import annotations

import os
import zipfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from xml.etree.ElementTree import ParseError, fromstring

from qms_common.database import Connection, begin_write, open_connection, table_exists
from qms_common.document_store import CUSTOMERS_FOLDER, file_sha256, is_root_relative, to_relative
from qms_common.inspection_documents import (
    SHEET_BATCH, SHEET_DOCUMENTS, SHEET_PLAN, ExcelStorageError, read_batch, read_documents, read_plan_metadata,
)
from qms_common.workbook_reader import open_workbook, text

from .persistence import Certificate, CertificateStore, ensure_schema

CERTIFICATE_DOCUMENT = "Material Certificate"
ERP_LINK_SHEET = "ERP Link"
_JOB_SHEETS = frozenset({SHEET_PLAN, SHEET_BATCH, SHEET_DOCUMENTS})
_COLUMNS = (
    "workbook_path", "certificate_id", "record_id", "po_number", "customer", "part_number", "revision",
    "quantity", "inspection_date", "possible", "from_rebuild", "recorded_at",
)
_FLAGS = ("possible", "from_rebuild")


@dataclass(frozen=True)
class InspectionCertificateLink:
    """One inspection workbook naming one certificate. ``possible``: its PDF fits several material lines."""

    workbook_path: str
    certificate_id: str
    record_id: str = ""
    po_number: str = ""
    customer: str = ""
    part_number: str = ""
    revision: str = ""
    quantity: int = 0
    inspection_date: str = ""
    possible: bool = False
    # Read by Rebuild rather than recorded by a Save Job.
    from_rebuild: bool = False
    recorded_at: str = ""


@dataclass
class ScanResult:
    links: list[InspectionCertificateLink] = field(default_factory=list)
    # Every job workbook read: its path and when the file last changed (UTC).
    read: dict[str, datetime] = field(default_factory=dict)
    linked: int = 0
    possible: int = 0
    # Workbooks naming a certificate PDF that matches nothing in the Material Library.
    unmatched: int = 0
    unreadable: list[str] = field(default_factory=list)

    @property
    def workbooks(self) -> int:
        return len(self.read)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def workbook_key(path: str) -> str:
    """A workbook's index key: its .xlsx path inside the document folder, with forward slashes."""
    value = str(path or "").strip().replace("\\", "/")
    pure = PurePosixPath(value)
    if not is_root_relative(value) or ":" in value or ".." in pure.parts or pure.suffix.casefold() != ".xlsx":
        raise ValueError(f"Not an inspection workbook inside the document folder: {path}")
    return pure.as_posix()


def _link(row) -> InspectionCertificateLink:
    values = {name: row[name] for name in _COLUMNS}
    for name in _FLAGS:
        values[name] = bool(values[name])
    return InspectionCertificateLink(**values)


def _insert(connection: Connection, link: InspectionCertificateLink) -> None:
    connection.execute(
        f"INSERT INTO inspection_certificate_links ({', '.join(_COLUMNS)}) "
        f"VALUES ({', '.join('?' * len(_COLUMNS))})",
        [int(getattr(link, name)) if name in _FLAGS else getattr(link, name) for name in _COLUMNS],
    )


class InspectionLinkStore:
    @staticmethod
    def move_folder(connection: Connection, old: str, new: str) -> None:
        """Keep Material Recall's Open Job links current in the folder move transaction."""
        if table_exists(connection, "inspection_certificate_links"):
            prefix = old + "/"
            connection.execute(
                "UPDATE inspection_certificate_links SET workbook_path = ? || substr(workbook_path, ?) "
                "WHERE substr(workbook_path, 1, ?) = ?",
                (new, len(prefix), len(prefix), prefix),
            )

    @staticmethod
    def record(link: InspectionCertificateLink) -> None:
        """Make the index hold ``link`` for its workbook and job record, replacing what it held.

        A blank ``certificate_id`` records a job without material, which only clears old rows."""
        key = workbook_key(link.workbook_path)
        link = replace(
            link, workbook_path=key, customer=link.customer.strip() or _customer_from_path(key), possible=False,
            from_rebuild=False, recorded_at=_now(),
        )
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            if link.certificate_id and connection.execute(
                "SELECT 1 FROM material_certificates WHERE id=?", (link.certificate_id,),
            ).fetchone() is None:
                raise ValueError("That material certificate is not in the Material Library.")
            connection.execute(
                "DELETE FROM inspection_certificate_links WHERE lower(workbook_path)=lower(?)",
                (link.workbook_path,),
            )
            if link.record_id:
                # The job's workbook may have moved; one Save Job is the whole answer for that job.
                connection.execute("DELETE FROM inspection_certificate_links WHERE record_id=?", (link.record_id,))
            if link.certificate_id:
                _insert(connection, link)

    @staticmethod
    def apply_scan(result: ScanResult) -> int:
        """Refresh the rows of every workbook a Rebuild read; returns how many rows it stored.

        A Save Job recorded after the file last changed knows better than the file, so that workbook
        keeps its rows. Workbooks the scan did not find keep theirs too: until ADR 0029 phase 4 a
        server workspace's workbooks live in each PC's folder, not the folder the server reads."""
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            known = {row["id"] for row in connection.execute("SELECT id FROM material_certificates")}
            saved: dict[str, datetime] = {}
            for row in connection.execute(
                "SELECT workbook_path, recorded_at FROM inspection_certificate_links WHERE from_rebuild=0"
            ):
                when = datetime.fromisoformat(row["recorded_at"])
                key = row["workbook_path"].casefold()
                saved[key] = max(when, saved.get(key, when))
            refreshed: set[str] = set()
            for path, changed in result.read.items():
                if saved.get(path.casefold(), changed) > changed:
                    continue
                connection.execute(
                    "DELETE FROM inspection_certificate_links WHERE lower(workbook_path)=lower(?)", (path,),
                )
                refreshed.add(path.casefold())
            now = _now()
            stored = {
                (link.workbook_path.casefold(), link.certificate_id): replace(link, from_rebuild=True, recorded_at=now)
                for link in result.links
                if link.workbook_path.casefold() in refreshed and link.certificate_id in known
            }
            for link in stored.values():
                _insert(connection, link)
        return len(stored)

    @staticmethod
    def for_certificate(certificate_id: str) -> list[InspectionCertificateLink]:
        """Newest first, so a job's most recently recorded workbook leads."""
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                f"SELECT {', '.join(_COLUMNS)} FROM inspection_certificate_links WHERE certificate_id=? "
                "ORDER BY recorded_at DESC, workbook_path",
                (certificate_id,),
            ).fetchall()
        return [_link(row) for row in rows]


# -- Rebuild: read the inspection workbooks --------------------------------------------------------


def _workbook_files(root: Path) -> Iterator[Path]:
    for folder, names, files in os.walk(root):
        names[:] = sorted(name for name in names if not name.startswith("."))  # e.g. the recycle folder
        for name in sorted(files):
            if name.casefold().endswith(".xlsx") and not name.startswith(("~$", ".")):
                yield Path(folder) / name


def _sheet_names(path: Path) -> set[str]:
    """Sheet names from the workbook's index alone, so unrelated spreadsheets cost one small read."""
    with zipfile.ZipFile(path) as archive:
        sheets = fromstring(archive.read("xl/workbook.xml")).find("{*}sheets")
    return set() if sheets is None else {sheet.get("name", "") for sheet in sheets}


def _sized(sheet):
    # Read-only sheets size themselves from the file's dimension tag; a few writers leave it out.
    if getattr(sheet, "max_row", 1) is None or getattr(sheet, "max_column", 1) is None:
        sheet.calculate_dimension(force=True)
    return sheet


def _customer_from_path(relative: str) -> str:
    parts = PurePosixPath(relative).parts
    if len(parts) > 2 and parts[0].casefold() == CUSTOMERS_FOLDER.casefold():
        code, _, name = parts[1].partition(" - ")
        return name or code
    return ""


class _Matcher:
    """Which registered certificates a workbook's certificate document points at."""

    def __init__(self, root: Path, certificates: Sequence[Certificate]) -> None:
        self.root = root
        self.ids = {record.entity_id for record in certificates}
        self.by_path: dict[str, list[str]] = {}
        self.by_hash: dict[str, list[str]] = {}
        for record in certificates:
            self.by_path.setdefault(record.file_path.casefold(), []).append(record.entity_id)
            self.by_hash.setdefault(record.sha256, []).append(record.entity_id)
        self.digests: dict[Path, str] = {}

    def __call__(self, workbook: Path, document) -> list[str]:
        if document.document_id in self.ids:
            return [document.document_id]
        link = (document.relative_path or document.file_name).replace("\\", "/")
        if not link:
            return []
        pdf = (workbook.parent / link).resolve()
        relative = to_relative(self.root, pdf)
        found = self.by_path.get(relative.casefold(), []) if relative else []
        if not found and pdf.is_file():
            # Older jobs copied the PDF beside the workbook, so only its contents still match.
            if pdf not in self.digests:
                self.digests[pdf] = file_sha256(pdf)
            found = self.by_hash.get(self.digests[pdf], [])
        return found


def _read_job(path: Path, relative: str, match: _Matcher) -> tuple[list[InspectionCertificateLink], bool] | None:
    """The workbook's links and whether it names a certificate; None when it is not a job workbook."""
    with open_workbook(path, data_only=True, error_type=ExcelStorageError) as workbook:
        batch_sheet = _sized(workbook[SHEET_BATCH])
        if not text(batch_sheet.cell(2, 1).value).strip():
            return None  # A plan or template, not a job.
        batch = read_batch(batch_sheet)
        plan = read_plan_metadata(workbook[SHEET_PLAN], [])
        documents = read_documents(_sized(workbook[SHEET_DOCUMENTS]))
        record_id = (
            text(workbook[ERP_LINK_SHEET]["B1"].value).strip() if ERP_LINK_SHEET in workbook.sheetnames else ""
        )
    named = [document for document in documents if document.document_type == CERTIFICATE_DOCUMENT]
    found: dict[str, bool] = {}
    for document in named:
        candidates = match(path, document)
        for certificate_id in candidates:
            found[certificate_id] = found.get(certificate_id, True) and len(candidates) > 1
    base = InspectionCertificateLink(
        workbook_path=relative, certificate_id="", record_id=record_id, po_number=batch.po_number,
        customer=plan.customer or _customer_from_path(relative),
        part_number=batch.part_number or plan.part_number, revision=batch.revision or plan.revision,
        quantity=batch.expected_quantity, inspection_date=batch.inspection_date,
    )
    return [replace(base, certificate_id=key, possible=possible) for key, possible in found.items()], bool(named)


def scan_workbooks(root: Path, certificates: Sequence[Certificate]) -> ScanResult:
    """Read every inspection job workbook under ``root``, matching each one's certificate document to
    ``certificates``: by certificate ID, else by the PDF's place in the folder, else by its contents.
    A PDF shared by several material lines gives a "possible" link to each of them."""
    result = ScanResult()
    match = _Matcher(root, certificates)
    for path in _workbook_files(root):
        relative = to_relative(root, path)
        if relative is None:
            continue
        try:
            if not _JOB_SHEETS <= _sheet_names(path):
                continue
            changed = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
            read = _read_job(path, relative, match)
        except (ExcelStorageError, OSError, KeyError, ParseError, TypeError, ValueError, zipfile.BadZipFile):
            result.unreadable.append(relative)
            continue
        if read is None:
            continue
        links, named = read
        result.read[relative] = changed
        result.links.extend(links)
        if any(not link.possible for link in links):
            result.linked += 1
        elif links:
            result.possible += 1
        elif named:
            result.unmatched += 1
    return result


def rebuild(root: Path) -> ScanResult:
    """Read every inspection workbook under ``root`` and refresh the index rows of the ones it read."""
    result = scan_workbooks(root, CertificateStore.list_records())
    InspectionLinkStore.apply_scan(result)
    return result
