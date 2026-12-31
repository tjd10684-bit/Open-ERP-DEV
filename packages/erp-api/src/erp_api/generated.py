"""Documents the API makes, such as quote PDFs and cut sheets, filed where Open ERP keeps them.

A client sends what the document shows, such as a quote or material plan that may not be saved yet,
or names a saved record, such as the invoice for an invoice PDF or its packing labels, or the job
for its traveler. The API draws
it with the workspace's own records (company profile, salesperson, customer address, settings,
certificates, tools and orders) and files it in the shop's document folder, such as
``100 CUSTOMERS/<customer>/QUOTES/<year>/`` or ``400 PRODUCTION/MATERIAL PLANS/``. It answers with
each filed path and version; the client downloads its own copy from ``/v1/files/content``. A
document already filed there is replaced only when the request says ``replace=true``, and the old
copy goes to the recycle area. Some documents are a folder of files, such as packing labels as
images (``PACKING LABELS <invoice>/Label 001.png``...); such a folder is replaced as a whole.

With ``file=false`` nothing is filed and the answer is the PDF itself, or a ZIP holding the files as
they would be filed when there are several. A client uses this to save outside the ERP when the
document folder cannot be used.

A document packet combines saved PDFs into one, such as a job's traveler packet or an invoice's
packet. The client first asks which documents it can hold (``.../sources``), lets the person choose,
then sends back the chosen paths with the sha256 it was given. The API gathers again and combines
only documents it gathered, each unchanged since. An invoice packet is filed as a new version each
time; ``/v1/generated/invoice-packets`` lists them.

On a server, making a document needs the screen that makes it, plus write access to the area it is
filed in. Each filed document is audited as the signed-in person (``file.generate``), and if the
audit cannot be written, nothing is filed. The desktop's local API answers the same routes for its
one person.
"""

import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from crystal_ball.pricing import (
    PRICING_FOLDER, analysis_json, analysis_stem, in_dollars, proposed_price, stamped_analysis,
)
from crystal_ball.pricing import load_analysis as load_pricing_analysis
from crystal_ball.pricing import write_pdf as write_pricing_pdf
from crystal_ball.stock_label import stock_label_pdf, stock_label_png, stock_label_stem
from customer_registry.folders import (
    customer_by_name, customer_folder_relative, ensure_invoices_folder, ensure_quotes_folder,
)
from customer_registry.persistence import CustomerStore
from inspection_front_end import job_service
from inspection_front_end.modules import asset_report, report_generator as inspection_reports
from invoicing import packing_labels
from invoicing import report_generator as invoice_reports
from invoicing.invoice_model import Invoice
from invoicing.packet_files import ensure_packet_folder, packet_filename, saved_packets
from invoicing.persistence import InvoiceStore
from job_traveler import po_review
from job_traveler import report_generator as traveler_reports
from job_traveler.document_gathering import collect_documents
from job_traveler.folders import ensure_job_folder_by_id
from job_traveler.job_model import Job, JobTraveler
from job_traveler.persistence import JobStore, JobTravelerStore
from master_schedule.board_model import BoardDocumentKey
from master_schedule.persistence import ScheduleStore
from material_certificates.labels import write_label_png
from material_certificates.persistence import LABELS_FOLDER, CertificateStore
from material_planner.model import plan_from_dict
from material_planner.report import write_plan_pdf
from part_builder.folders import ensure_part_build_folder
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common.company_profile import load_company_profile
from qms_common.database import DatabaseError, database_backend
from qms_common.document_gathering import DocumentPart, GatheredDocuments
from qms_common.document_store import (
    DOCUMENT_PACKETS_FOLDER, PATH_LIMIT, PRODUCTION_FOLDER, RECYCLE_FOLDER_NAME, DocumentRootUnavailable,
    DocumentStoreError, ensure_folder, file_sha256, free_version_name, invoices_folder, move_to_recycle,
    rename_no_overwrite, sanitize_component, to_absolute,
)
from qms_common.pdf_combine import PdfDocument, write_combined_pdf
from qms_common.record_folders import relative_folder
from quote_builder.persistence import QuoteSettingsStore
from quote_builder.report_generator import default_report_filename, generate_report
from tooling_library.model import assembly_from_dict
from tooling_library.persistence import ToolingStore
from tooling_library.report import write_build_sheets

from . import accounts, auth, files, inspection_jobs, server_routes

logger = logging.getLogger(__name__)


class GeneratedFileOut(BaseModel):
    path: str
    sha256: str
    size: int
    # The recycle entry holding what this replaced; for a file in a folder replaced as a whole, the
    # entry holding the old folder.
    recycled: str | None = None


class GeneratedOut(BaseModel):
    files: list[GeneratedFileOut]


class InspectionReportIn(inspection_jobs.JobPathIn):
    expected_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    asset_list_only: bool = False


class InspectionReportsOut(GeneratedOut):
    warnings: list[str]


class MaterialLabelIn(BaseModel):
    certificate_id: str = Field(min_length=1, max_length=200)
    # The certificate version the person saw (its updated_at); refused if it changed since.
    updated_at: str = Field(default="", max_length=64)


class ToolBuildSheetIn(BaseModel):
    assemblies: list[dict[str, object]]
    include_cost: bool = False


class PricingAnalysisIn(BaseModel):
    customer: str = Field(max_length=128)
    part_number: str = Field(min_length=1, max_length=128)
    revision: str = Field(max_length=64)
    year: int = Field(ge=1900, le=2999)
    # The proposed selling price as typed, such as "12.50"; blank for none.
    proposed: str = Field(default="", max_length=40)
    # Completed years' prices in last year's dollars (CPI-U), as the screen's switch shows them.
    adjusted: bool = False


class StockLabelIn(BaseModel):
    customer: str = Field(default="", max_length=128)
    part_number: str = Field(min_length=1, max_length=128)
    revision: str = Field(default="", max_length=64)
    year: int = Field(ge=1900, le=2999)
    average: float = Field(ge=0, allow_inf_nan=False)


class InvoiceDocumentIn(BaseModel):
    invoice_id: str = Field(min_length=1, max_length=128)


class TravelerDocumentIn(BaseModel):
    job_id: str = Field(min_length=1, max_length=128)
    # The review stamp of the PO line the person printed from; the traveler is made only while it still matches.
    reviewed_version: str = Field(default="", max_length=1024)


class PacketDocumentIn(BaseModel):
    """A document chosen for a packet, as the sources route listed it."""

    path: str = Field(min_length=1, max_length=4096)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class TravelerPacketIn(TravelerDocumentIn):
    documents: list[PacketDocumentIn] = Field(min_length=1, max_length=1000)


class InvoicePacketIn(InvoiceDocumentIn):
    documents: list[PacketDocumentIn] = Field(min_length=1, max_length=1000)


class PacketSourceOut(BaseModel):
    path: str
    sha256: str
    category: str
    # False for a document gathered but not usually wanted in the packet, such as another order's.
    include: bool
    # Every identical copy found, ``path`` first.
    copies: list[str]


class PacketSourcesOut(BaseModel):
    documents: list[PacketSourceOut]
    warnings: list[str]


class SavedPacketOut(BaseModel):
    path: str
    size: int
    modified: str


class SavedPacketsOut(BaseModel):
    packets: list[SavedPacketOut]


def _pdf_name(text: str) -> str:
    """``text`` as a PDF name that works on Windows, macOS and Linux, cleaned as the PCs cleaned it."""
    return f"{sanitize_component(text, limit=len(text))}.pdf"


def _free_pair(folder: Path, stem: str, suffixes: Sequence[str]) -> str:
    """The first of ``stem``, ``stem-02``... that no file in ``folder`` uses with any of ``suffixes``,
    so files saved together keep one name."""
    taken = {files._key(item.name) for item in folder.iterdir()}
    for index in range(1, 10000):
        name = stem if index == 1 else f"{stem}-{index:02d}"
        if not any(files._key(name + suffix) in taken for suffix in suffixes):
            return name
    raise DocumentStoreError(f"Too many documents named {stem} in this folder; nothing was saved.")


@dataclass(frozen=True)
class Document:
    """One document to make: the folder it is filed in (made on first use), its name, and how to draw it.

    With ``members``, ``draw`` makes a folder of files instead, named as ``members`` matches, and the
    folder is replaced as a whole. A folder already there holding anything else is not replaced.
    With ``new_version``, it is filed under the first free name of ``name``, ``<name>-02``,
    ``<name>-03``..., so it never replaces an earlier one.
    """

    folder: Callable[[Path], Path]
    name: str
    draw: Callable[[Path], object]
    members: re.Pattern[str] | None = None
    new_version: bool = False


@dataclass(frozen=True)
class _Staged:
    path: str
    target: Path
    staged: Path
    # Each file filed: its path, sha256 and size.
    files: tuple[tuple[str, str, int], ...]
    folder: bool = False


def _check_screen(role: accounts.AccessRole | None, screen: str) -> None:
    if role is not None and not server_routes.can_open_screen(role, screen):
        message = (server_routes.NEEDS_PRICES if role.allows(screen)
                   else "Your business role cannot make these documents on this server.")
        raise HTTPException(403, files._detail("forbidden", message))


@contextmanager
def _drawing() -> Iterator[None]:
    """A document that cannot be drawn says why (400), unless its records could not be read."""
    try:
        yield
    except (HTTPException, DocumentStoreError):
        raise
    except (DatabaseError, sqlite3.Error) as error:
        logger.exception("Could not read the records for a generated document")
        raise HTTPException(503, files._detail(
            "records", "The server could not read the records this document needs. Try again.",
        )) from error
    except (RuntimeError, ValueError) as error:
        raise files._invalid(str(error)) from error


def _draw(document: Document, path: Path, filed_as: str) -> tuple[tuple[str, str, int], ...]:
    """Draw ``document`` at ``path``; each file made, with its path once filed as ``filed_as``, sha256 and size."""
    with _drawing():
        document.draw(path)
    if document.members is None:
        if not path.is_file():
            raise RuntimeError(f"Drawing {document.name} made no file.")
        return ((filed_as, file_sha256(path), path.stat().st_size),)
    made = sorted(path.iterdir()) if path.is_dir() else []
    if not made or not all(item.is_file() and document.members.fullmatch(item.name) for item in made):
        raise RuntimeError(f"Drawing {document.name} made no folder of its files.")
    return tuple((f"{filed_as}/{item.name}", file_sha256(item), item.stat().st_size) for item in made)


def _check_length(target: Path, path: str) -> None:
    # Checked on every host, so the files still open on the shop's Windows PCs.
    if len(str(target)) > PATH_LIMIT:
        raise DocumentStoreError(
            f"The document's path would be longer than the Windows limit of {PATH_LIMIT} characters: {path}"
        )


def _replaceable(item: Path, members: re.Pattern[str]) -> bool:
    """A file a folder of generated files may hold; Windows keeps a folder's settings in desktop.ini."""
    return item.is_file() and not item.is_symlink() and (
        members.fullmatch(item.name) is not None or item.name.casefold() == "desktop.ini"
    )


def _place(role: accounts.AccessRole | None, root: Path, document: Document) -> tuple[str, Path]:
    """Where a document is filed, checked like a file added through /v1/files."""
    folder = document.folder(root).resolve()
    if folder == root or not files._within(folder, root):
        raise DocumentStoreError("The generated document's folder is outside the ERP document folder.")
    name = free_version_name(folder, document.name) if document.new_version else document.name
    parts, target = files._locate_new(root, f"{files._relative(root, folder)}/{name}")
    files._require(role, root, target, parts, files.WRITE)
    files._check_new_names(root, parts)
    path = "/".join(parts)
    _check_length(target, path)
    if document.members is None:
        if target.exists() and not target.is_file():
            raise DocumentStoreError(f"A folder already has this document's name: {path}")
    elif target.exists() and (target.is_symlink() or not target.is_dir()):
        raise DocumentStoreError(f"A file already has the name of this document's folder: {path}")
    elif target.exists() and not all(_replaceable(item, document.members) for item in target.iterdir()):
        raise DocumentStoreError(f"This document's folder holds other files, so it was not replaced: {path}")
    return path, target


def _already_filed(paths: Sequence[str]) -> HTTPException:
    names = ", ".join(path.rsplit("/", 1)[-1] for path in paths)
    return HTTPException(409, files._detail(
        "exists", f"Already in the document folder: {names}. Ask again with replace to replace "
        "it; the old copy goes to the recycle area.", paths=list(paths),
    ))


def _put_back(root: Path, recycled: str, target: Path) -> None:
    entry = root.joinpath(RECYCLE_FOLDER_NAME, *recycled.split("/"))
    try:
        os.rename(entry / target.name, target)
        shutil.rmtree(entry, ignore_errors=True)
    except OSError:
        logger.exception("Could not put %s back from the recycle area", target.name)


def _move_into_place(item: _Staged) -> None:
    """Move a staged document to where it is filed, never over anything put there meanwhile."""
    if not item.folder:
        rename_no_overwrite(item.staged, item.target)
        return
    item.target.mkdir()
    try:
        for member in sorted(item.staged.iterdir()):
            rename_no_overwrite(member, item.target / member.name)
    except BaseException:
        shutil.rmtree(item.target, ignore_errors=True)
        raise


def _take_out(item: _Staged) -> None:
    if item.folder:
        shutil.rmtree(item.target, ignore_errors=True)
    else:
        item.target.unlink(missing_ok=True)


def _publish(
    record: Callable[[list[str]], None], root: Path, staged: Sequence[_Staged], *, replace: bool, by: str | None,
) -> GeneratedOut:
    record([item.path for item in staged])
    taken = [item.path for item in staged if item.target.exists()]
    if taken and not replace:
        raise _already_filed(taken)
    published: list[tuple[_Staged, str | None]] = []
    try:
        for item in staged:
            recycled = (
                move_to_recycle(root, item.path, reason="replaced", by=by) if item.target.exists() else None
            )
            try:
                _move_into_place(item)
            except BaseException:
                if recycled is not None:
                    _put_back(root, recycled, item.target)
                raise
            published.append((item, recycled))
    except BaseException:
        # All or nothing: an earlier document of this request goes back to how it was.
        for item, recycled in reversed(published):
            _take_out(item)
            if recycled is not None:
                _put_back(root, recycled, item.target)
        raise
    return GeneratedOut(files=[
        GeneratedFileOut(path=path, sha256=sha256, size=size, recycled=recycled)
        for item, recycled in published for path, sha256, size in item.files
    ])


def _file(
    request: Request, role: accounts.AccessRole | None, documents: Sequence[Document], *, replace: bool,
    publish_guard: AbstractContextManager[None] | None = None,
) -> GeneratedOut:
    with files._file_errors():
        root = files._root()
        # The folder makers link folders in their own database connection, which would wait forever
        # on the change's open transaction, so folders are made before it starts.
        places = [_place(role, root, document) for document in documents]
        if len({path.casefold() for path, _target in places}) != len(places):
            raise files._invalid("Two of these documents would have the same name.")
        taken = [path for path, target in places if target.exists()]
        if taken and not replace:
            raise _already_filed(taken)
        by = server_routes.signed_in_name(request)
        with tempfile.TemporaryDirectory(prefix=files._STAGED_PREFIX, dir=root, ignore_cleanup_errors=True) as folder:
            staged = []
            for index, (document, (path, target)) in enumerate(zip(documents, places)):
                drawn = Path(folder, str(index), target.name)
                drawn.parent.mkdir()
                drawn_files = _draw(document, drawn, path)
                if document.members is not None:
                    for filed_as, _sha256, _size in drawn_files:
                        _check_length(target / filed_as.rsplit("/", 1)[1], filed_as)
                staged.append(_Staged(path, target, drawn, drawn_files, folder=document.members is not None))

            def publish(record: Callable[[list[str]], None]) -> GeneratedOut:
                with publish_guard if publish_guard is not None else nullcontext():
                    return _publish(record, root, staged, replace=replace, by=by)

            made = files._apply(request, role, "file.generate", publish)
    files._tidy(root)
    return made


def _unfiled(
    documents: Sequence[Document], *, warnings: list[str] | None = None, verify: Callable[[], None] | None = None,
) -> FileResponse:
    """The document itself, filed nowhere, for a client to save outside the ERP: the PDF, or a ZIP
    holding the files as they would be filed when there are several."""
    folder = Path(tempfile.mkdtemp(prefix="open-erp-generated-"))
    try:
        drawn = []
        for index, document in enumerate(documents):
            path = folder / str(index) / document.name
            path.parent.mkdir()
            drawn.append((path.parent, _draw(document, path, document.name)))
        if len(documents) == 1 and documents[0].members is None:
            name, media_type = documents[0].name, "application/pdf"
            path = folder / "0" / name
        else:
            name, media_type = f"{documents[0].name.removesuffix('.pdf')}.zip", "application/zip"
            path = folder / name
            with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:
                for parent, made in drawn:
                    for filed_as, _sha256, _size in made:
                        archive.write(parent / filed_as, filed_as)
                if warnings:
                    archive.writestr("warnings.json", json.dumps(warnings))
        sha256 = file_sha256(path)
        if verify is not None:
            verify()
    except BaseException as error:
        shutil.rmtree(folder, ignore_errors=True)
        if isinstance(error, DocumentStoreError):
            raise HTTPException(409, files._detail("document", str(error))) from error
        if isinstance(error, OSError):
            logger.exception("Could not write an unfiled generated document")
            raise HTTPException(503, files._detail(
                "unavailable", "The server could not write the document. Try again.",
            )) from error
        raise
    return FileResponse(
        path, media_type=media_type,
        headers={
            "Content-Disposition": files._download_name(name), "X-Content-SHA256": sha256,
            "Cache-Control": "no-store",
        },
        background=BackgroundTask(shutil.rmtree, folder, ignore_errors=True),
    )


@dataclass(frozen=True)
class _Sources:
    """Gathered PDFs the person may read: what the sources routes answer, and each copy's real path."""

    out: PacketSourcesOut
    paths: dict[str, Path]

    def chosen(self, requested: Sequence[PacketDocumentIn]) -> list[PdfDocument]:
        """The requested documents, each one gathered just now; drawing checks each is still the
        version the person chose (its sha256)."""
        chosen = []
        for item in requested:
            path = self.paths.get(item.path)
            if path is None:
                raise files._invalid(f"{item.path} is not one of this packet's documents. Gather the documents again.")
            chosen.append(PdfDocument(path, item.sha256, (path,)))
        return chosen


def _erp_text(root: Path, text: str) -> str:
    """``text`` with paths in the document folder written from the folder, not from the server's disk."""
    return text.replace(f"{root}{os.sep}", "")


def _inspection_certificate(role: accounts.AccessRole | None, root: Path, key: str) -> Path:
    """A workbook's recorded link may only attach a readable Metrology certificate."""
    problem = "The link does not point to an accessible calibration certificate PDF."
    try:
        parts, path = files._locate(root, key)
        area = files._require(role, root, path, parts, files.READ)
    except (HTTPException, OSError) as error:
        raise DocumentStoreError(problem) from error
    if area is not files.CALIBRATION_CERTS or path.suffix.lower() != ".pdf":
        raise DocumentStoreError(problem)
    return path


def _readable(role: accounts.AccessRole | None, root: Path, path: Path, database: Path | None) -> str | None:
    """``path``'s place in the document folder if the person may read it there; None if not."""
    if not files._within(path, root):
        return None
    parts = path.relative_to(root).parts
    try:
        files._require(role, root, path, parts, files.READ, database)
    except HTTPException:
        return None
    return "/".join(parts)


@contextmanager
def _gathering() -> Iterator[None]:
    """Gathering that fails for a reason in the records, such as a deleted purchase order, says why (400)."""
    try:
        with _drawing():
            yield
    except DocumentRootUnavailable:
        raise
    except DocumentStoreError as error:
        raise files._invalid(str(error)) from error


def _sources(role: accounts.AccessRole | None, root: Path, found: GatheredDocuments) -> _Sources:
    """Each gathered PDF once, in packet order; those the person cannot read are left out."""
    database = files._database_file()
    documents: list[PacketSourceOut] = []
    paths: dict[str, Path] = {}
    hidden = 0
    for document in found.unique_documents():
        copies = {}
        for path in document.copies:
            relative = _readable(role, root, path, database)
            if relative is not None:
                copies[relative] = path
        if not copies:
            hidden += 1
            continue
        paths.update(copies)
        documents.append(PacketSourceOut(
            path=next(iter(copies)), sha256=document.sha256,
            category=found.categories.get(document.path, "Other Documents"),
            include=document.path not in found.initially_excluded_paths, copies=list(copies),
        ))
    warnings = [_erp_text(root, warning) for warning in found.warnings]
    if hidden:
        warnings.append(
            f"{hidden} document(s) were left out because your business role cannot read them on this server."
        )
    return _Sources(PacketSourcesOut(documents=documents, warnings=warnings), paths)


def _board_sources(role: accounts.AccessRole | None, root: Path, found: GatheredDocuments) -> PacketSourcesOut:
    """List each readable file, not each distinct PDF: a drawing and a traveler can have identical bytes."""
    database = files._database_file()
    documents = []
    warnings = []
    hidden = False
    for path in dict.fromkeys(item.resolve() for item in found.paths):
        key = _readable(role, root, path, database)
        if key is None or path.suffix.lower() != ".pdf":
            hidden = True
            continue
        documents.append(PacketSourceOut(
            path=key, sha256=file_sha256(path), category=found.categories.get(path, "Other Documents"),
            include=path not in found.initially_excluded_paths, copies=[key],
        ))
    if hidden:
        warnings.append("Only documents you can open are shown.")
    if found.warnings:
        # Workbook and folder diagnostics can name restricted files or paths outside the workspace.
        warnings.append("Some related folders, linked files or inspection records are missing, unreadable or out of date.")
    return PacketSourcesOut(documents=documents, warnings=warnings)


def _combine(root: Path, documents: list[PdfDocument]) -> Callable[[Path], object]:
    def draw(path: Path) -> None:
        try:
            write_combined_pdf(documents, path)
        except DocumentStoreError as error:
            # Such as a document that changed after it was gathered: the person gathers again.
            raise ValueError(_erp_text(root, str(error))) from error

    return draw


def register(app: FastAPI, *, server: bool) -> None:
    """Add the generated-document routes. On a server they are registered with the file routes,
    before the shared routes, as they check screens, areas and audit themselves (see server_routes)."""
    from .app import MaterialPlanSaveIn, QuoteModel

    def role_of(request: Request) -> accounts.AccessRole | None:
        return auth.require_role(request) if server else None

    def make(
        request: Request, response: Response, role: accounts.AccessRole | None, documents: Sequence[Document],
        *, file: bool, replace: bool,
    ) -> GeneratedOut | FileResponse:
        if not file:
            return _unfiled(documents)
        made = _file(request, role, documents, replace=replace)
        response.status_code = 201
        return made

    @app.post("/v1/generated/quote", response_model=None)
    def generated_quote(
        body: QuoteModel, request: Request, response: Response, replace: bool = False, file: bool = True,
    ) -> GeneratedOut | FileResponse:
        """The customer's quote PDF, filed in ``<customer>/QUOTES/<year>/``. The quote need not be saved."""
        role = role_of(request)
        _check_screen(role, server_routes.QUOTES)
        try:
            quote = body.to_quote()
        except (KeyError, TypeError, ValueError) as error:
            raise files._invalid(f"The quote could not be read: {error}") from error
        if not quote.line_items:
            raise files._invalid("Add at least one Quote Line before generating a report.")
        document = Document(
            folder=lambda root: ensure_quotes_folder(root, quote.customer, date.today()),
            name=default_report_filename(quote),
            draw=lambda path: generate_report(
                quote, path, load_company_profile(),
                closing_messages=tuple(QuoteSettingsStore.get_closing_messages()),
            ),
        )
        return make(request, response, role, [document], file=file, replace=replace)

    @app.post("/v1/generated/material-plan", response_model=None)
    def generated_material_plan(
        body: MaterialPlanSaveIn, request: Request, response: Response, replace: bool = False, file: bool = True,
    ) -> GeneratedOut | FileResponse:
        """A material plan's cut sheet, filed in ``400 PRODUCTION/MATERIAL PLANS/``. The plan need not
        be saved; its certificate numbers come from Material Certificates."""
        role = role_of(request)
        _check_screen(role, server_routes.PLANNER)
        try:
            plan = plan_from_dict(body.plan)
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise files._invalid(f"The material plan could not be read: {error}") from error
        if not plan.lines:
            raise files._invalid("Add at least one line before making a cut sheet.")

        def draw(path: Path) -> None:
            numbers = {}
            if any(line.certificate_id for line in plan.lines):
                numbers = {record.entity_id: record.cert_number for record in CertificateStore.list_records()}
            write_plan_pdf(plan, path, lambda key: numbers.get(key, key))

        document = Document(
            folder=lambda root: ensure_folder(root, f"{PRODUCTION_FOLDER}/MATERIAL PLANS"),
            name=_pdf_name(f"Material Plan {plan.name.strip() or 'Untitled'}"),
            draw=draw,
        )
        return make(request, response, role, [document], file=file, replace=replace)

    @app.post("/v1/generated/material-label", status_code=201)
    def generated_material_label(body: MaterialLabelIn, request: Request) -> GeneratedOut:
        """A material certificate's tag as a 300-DPI PNG for the label printer, filed in a ``Labels``
        folder beside the certificate PDF. The same tag again reuses the label already filed; a changed
        tag is filed as a new version (``-02``...), never replacing one."""
        role = role_of(request)
        _check_screen(role, server_routes.CERTS)
        with _drawing():
            try:
                record = CertificateStore.load(body.certificate_id)
            except ValueError as error:
                raise HTTPException(404, files._detail("not_found", str(error))) from error
        if body.updated_at and body.updated_at != record.updated_at:
            raise files._invalid(
                "This certificate changed on another computer. Refresh the registry before printing its label."
            )

        def folder(root: Path) -> Path:
            certificate = to_absolute(root, record.file_path)
            if not certificate.is_file():
                raise DocumentStoreError(f"The certificate PDF is missing: {record.file_path}")
            if file_sha256(certificate) != record.sha256:
                raise DocumentStoreError(f"The certificate PDF has changed since it was registered: {record.file_path}")
            labels = certificate.parent / LABELS_FOLDER
            labels.mkdir(exist_ok=True)
            return labels

        name = f"Material Tag {record.entity_id}.png"
        versions = re.compile(re.escape(name.removesuffix(".png")) + r"(-\d{2,})?\.png", re.IGNORECASE)
        with tempfile.TemporaryDirectory(prefix="open-erp-material-label-") as temporary:
            drawn = Path(temporary, name)
            with _drawing():
                write_label_png(record, drawn)
            with files._file_errors():
                root, sha256 = files._root(), file_sha256(drawn)
                for existing in sorted(folder(root).iterdir()):
                    if (
                        versions.fullmatch(existing.name) and existing.is_file() and not existing.is_symlink()
                        and file_sha256(existing) == sha256
                    ):
                        return GeneratedOut(files=[GeneratedFileOut(
                            path=files._relative(root, existing), sha256=sha256, size=existing.stat().st_size,
                        )])
            document = Document(
                folder=folder, name=name, draw=lambda path: shutil.copyfile(drawn, path), new_version=True,
            )
            return _file(request, role, [document], replace=False)

    @app.post("/v1/generated/inspection-reports", response_model=None)
    def generated_inspection_reports(
        body: InspectionReportIn, request: Request, response: Response, replace: bool = False, file: bool = True,
    ) -> InspectionReportsOut | FileResponse:
        """Full and summary PDFs together, or the batch asset list, from the version shown in Results."""
        role = role_of(request)
        _check_screen(role, server_routes.QUALITY)
        try:
            with inspection_jobs._errors():
                root = files._root()
                _, source = inspection_jobs._named(role, root, body.path, files.READ)
                job = job_service.read_versioned(source)
        except HTTPException as error:
            # Save As can bypass a filing problem, never an unreadable source workbook.
            if isinstance(error.detail, dict) and error.detail.get("error") in {"no_folder", "unavailable", "document"}:
                raise HTTPException(error.status_code, files._detail("source", error.detail["message"])) from error
            raise
        changed = "The inspection job changed. Refresh Results and review the measurements before generating reports."
        if job.sha256 != body.expected_sha256:
            raise HTTPException(409, files._detail("changed", changed))

        def check_version() -> None:
            if not source.is_file() or file_sha256(source) != job.sha256:
                raise HTTPException(409, files._detail("changed", changed))

        @contextmanager
        def unchanged() -> Iterator[None]:
            # Take the workbook lock after the audit transaction starts, just like job saves.
            with job_service.WRITE_LOCK:
                check_version()
                yield

        def folder(_root: Path) -> Path:
            return source.parent

        warnings: list[str] = []
        workbook = job.workbook
        with _drawing():
            company = load_company_profile(strict=True)
            if body.asset_list_only:
                documents = [Document(
                    folder=folder, name=_pdf_name(asset_report.default_asset_report_path(source, workbook).stem),
                    draw=lambda path: asset_report.write_asset_report(workbook, source, path, company),
                )]
            else:
                documents = [
                    Document(
                        folder=folder, name=_pdf_name(inspection_reports.default_report_path(source, workbook).stem),
                        draw=lambda path: inspection_reports.write_report(
                            workbook, source, path, company, full=True, warnings=warnings,
                            certificate_path=lambda key: _inspection_certificate(role, root, key),
                        ),
                    ),
                    Document(
                        folder=folder,
                        name=_pdf_name(inspection_reports.default_summary_report_path(source, workbook).stem),
                        draw=lambda path: inspection_reports.write_report(workbook, source, path, company, full=False),
                    ),
                ]
        if not file:
            return _unfiled(documents, warnings=warnings, verify=check_version)
        made = _file(request, role, documents, replace=replace, publish_guard=unchanged())
        response.status_code = 201
        return InspectionReportsOut(files=made.files, warnings=warnings)

    @app.post("/v1/generated/tool-build-sheet", response_model=None)
    def generated_tool_build_sheet(
        body: ToolBuildSheetIn, request: Request, response: Response, replace: bool = False, file: bool = True,
    ) -> GeneratedOut | FileResponse:
        """Build sheets for tool assemblies, in one PDF filed in ``400 PRODUCTION/TOOL BUILD SHEETS/``.
        The assemblies need not be saved; their components come from the Tooling Library."""
        role = role_of(request)
        _check_screen(role, server_routes.TOOLING)
        try:
            assemblies = [assembly_from_dict(values) for values in body.assemblies]
        except (KeyError, TypeError, ValueError) as error:
            raise files._invalid(f"The tool assemblies could not be read: {error}") from error
        if not assemblies:
            raise files._invalid("Choose at least one tool assembly.")
        label = assemblies[0].label() if len(assemblies) == 1 else f"{len(assemblies)} assemblies"
        document = Document(
            folder=lambda root: ensure_folder(root, f"{PRODUCTION_FOLDER}/TOOL BUILD SHEETS"),
            name=_pdf_name(f"Tool Build Sheet {label}"),
            draw=lambda path: write_build_sheets(
                assemblies, ToolingStore.items(), path, include_cost=body.include_cost,
            ),
        )
        return make(request, response, role, [document], file=file, replace=replace)

    @app.post("/v1/generated/pricing-analysis", status_code=201)
    def generated_pricing_analysis(body: PricingAnalysisIn, request: Request) -> GeneratedOut:
        """A part's pricing analysis for ``year`` as a dated PDF and its JSON data, filed together in
        the part revision's ``PRICING ANALYSIS`` folder. The API works the analysis out from its own
        records, with the proposed price the person typed. Each save is a new pair (``-02``...), never
        replacing an earlier one."""
        role = role_of(request)
        _check_screen(role, server_routes.CRYSTAL_BALL)
        with _drawing():
            analysis = load_pricing_analysis(body.customer, body.part_number, body.revision, body.year)
            analysis = in_dollars(analysis, adjusted=body.adjusted, today=date.today())
            analysis = stamped_analysis(replace(analysis, proposed=proposed_price(body.proposed)))
            build = PartBuildStore.load(str(analysis.build_id))
            if build is None:
                raise HTTPException(404, files._detail(
                    "not_found", "The Part Builder record for this pricing analysis no longer exists.",
                ))
        with files._file_errors():
            root = files._root()
            folder = ensure_folder(root, relative_folder(root, ensure_part_build_folder(root, build)) / PRICING_FOLDER)
            stem = _free_pair(folder, analysis_stem(analysis), (".pdf", ".json"))
        documents = [
            Document(folder=lambda _root: folder, name=f"{stem}.pdf", draw=lambda path: write_pricing_pdf(analysis, path)),
            Document(
                folder=lambda _root: folder, name=f"{stem}.json",
                draw=lambda path: path.write_bytes(analysis_json(analysis)),
            ),
        ]
        return _file(request, role, documents, replace=False)

    @app.post("/v1/generated/stock-label", response_model=None)
    def generated_stock_label(body: StockLabelIn, request: Request) -> FileResponse:
        """A part's 62 x 25 mm shelf label as a ZIP holding its PDF and a 300-DPI PNG for the label
        printer. A stock label is temporary, so nothing is filed. The client sends what the label
        shows, including the average it worked out."""
        role = role_of(request)
        _check_screen(role, server_routes.CRYSTAL_BALL)
        with _drawing():
            pdf = stock_label_pdf(body.part_number, body.revision, body.year, body.average, load_company_profile())
        stem = stock_label_stem(body.customer, body.part_number, body.revision, body.year)
        stem = sanitize_component(stem, limit=len(stem))
        return _unfiled([
            Document(folder=lambda root: root, name=f"{stem}.pdf", draw=lambda path: path.write_bytes(pdf)),
            Document(folder=lambda root: root, name=f"{stem}.png", draw=lambda path: stock_label_png(pdf, path)),
        ])

    def saved_invoice(role: accounts.AccessRole | None, invoice_id: str) -> tuple[Invoice, PurchaseOrder]:
        _check_screen(role, server_routes.INVOICES)
        with _drawing():
            invoice = InvoiceStore.load(invoice_id)
            if invoice is None:
                raise HTTPException(404, files._detail("not_found", "This invoice is not saved."))
            order = PurchaseOrderStore.load(invoice.purchase_order_id) if invoice.purchase_order_id else None
            if order is None:
                raise ValueError("The purchase order no longer exists.")
        return invoice, order

    def invoice_folder(invoice: Invoice) -> Callable[[Path], Path]:
        return lambda root: ensure_invoices_folder(root, invoice.customer, invoice.date)

    @app.post("/v1/generated/invoice", response_model=None)
    def generated_invoice(
        body: InvoiceDocumentIn, request: Request, response: Response, replace: bool = False, file: bool = True,
    ) -> GeneratedOut | FileResponse:
        """A saved invoice's PDF, filed in ``<customer>/INVOICES/<year>/``. Its packing slip shows the
        quantities ordered on the purchase order; a blanket closeout lists what it closes out."""
        role = role_of(request)
        invoice, order = saved_invoice(role, body.invoice_id)
        document = Document(
            folder=invoice_folder(invoice),
            name=invoice_reports.default_report_filename(invoice),
            draw=lambda path: invoice_reports.generate_report(
                invoice, CustomerStore.for_record("invoices", invoice.entity_id, invoice.customer), path,
                load_company_profile(), release_number=order.release_number,
                ordered_quantities={line.entity_id: line.quantity for line in order.line_items},
                closeout=InvoiceStore.closeout_rows(invoice.entity_id) or None,
            ),
        )
        return make(request, response, role, [document], file=file, replace=replace)

    @app.post("/v1/generated/packing-labels", response_model=None)
    def generated_packing_labels(
        body: InvoiceDocumentIn, request: Request, response: Response, replace: bool = False, file: bool = True,
    ) -> GeneratedOut | FileResponse:
        """A saved invoice's packing labels, filed in ``<customer>/INVOICES/<year>/`` as one PDF for
        Gather Documents plus a folder of the same labels as 300-DPI images for the label printer
        (``PACKING LABELS <invoice>/Label 001.png``...), replaced as a whole."""
        role = role_of(request)
        invoice, order = saved_invoice(role, body.invoice_id)
        if not invoice.line_items:
            raise files._invalid("Add at least one invoice line before generating packing labels.")
        name = packing_labels.default_labels_filename(invoice)
        drawn: list[Path] = []

        def draw_pdf(path: Path) -> None:
            packing_labels.generate_packing_labels(invoice, order, path, load_company_profile())
            drawn.append(path)

        def draw_images(folder: Path) -> None:
            folder.mkdir()
            packing_labels.write_label_images(drawn[-1], folder)

        # Documents are drawn in order, so the images are made from the PDF just drawn.
        documents = [
            Document(folder=invoice_folder(invoice), name=name, draw=draw_pdf),
            Document(
                folder=invoice_folder(invoice), name=name.removesuffix(".pdf"), draw=draw_images,
                members=packing_labels.LABEL_IMAGE,
            ),
        ]
        return make(request, response, role, documents, file=file, replace=replace)

    def saved_traveler(
        role: accounts.AccessRole | None, job_id: str, reviewed_version: str,
    ) -> tuple[Job, JobTraveler, str]:
        """The job's one saved traveler, refused while it is out of sync with its PO line, and the PO number."""
        _check_screen(role, server_routes.JOBS)
        with _drawing():
            if JobStore.load(job_id) is None:
                raise HTTPException(404, files._detail("not_found", "This job is not saved."))
            travelers = JobTravelerStore.list_for_job(job_id)
            if len(travelers) != 1:
                raise ValueError("This job needs exactly one saved traveler.")
            job, traveler = po_review.require_current(travelers[0].entity_id)
            if reviewed_version:
                root = JobStore.top_level(job.entity_id)
                if root is None or po_review.review_stamp(po_review.source_version(
                    root.purchase_order_id, root.purchase_order_line_item_id,
                )) != reviewed_version:
                    raise ValueError("The PO, part build or traveler changed since review. Refresh before printing.")
            order = PurchaseOrderStore.load(job.purchase_order_id) if job.purchase_order_id else None
            if order is None:
                raise ValueError("The purchase order no longer exists.")
        return job, traveler, order.display_number

    @app.post("/v1/generated/traveler", response_model=None)
    def generated_traveler(
        body: TravelerDocumentIn, request: Request, response: Response, replace: bool = False, file: bool = True,
    ) -> GeneratedOut | FileResponse:
        """A saved job's traveler PDF, filed in the job's folder; a component's traveler names its
        assembly. With ``reviewed_version``, it is made only while the PO line, part build and
        traveler still match what the person reviewed."""
        role = role_of(request)
        job, traveler, reference = saved_traveler(role, body.job_id, body.reviewed_version)

        def draw(path: Path) -> None:
            parent, rows = traveler_reports.report_component_context(job)
            traveler_reports.generate_report(
                traveler, path, load_company_profile(), order_reference=reference,
                assembly_reference=parent, component_requirements=rows,
            )

        document = Document(
            folder=lambda root: ensure_job_folder_by_id(root, job.entity_id),
            name=traveler_reports.default_report_filename(traveler, reference),
            draw=draw,
        )
        return make(request, response, role, [document], file=file, replace=replace)

    @app.post("/v1/generated/shop-board/sources")
    def shop_board_sources(body: BoardDocumentKey, request: Request, response: Response) -> PacketSourcesOut:
        """A card's existing PDFs, even before a traveler has been saved. No document is generated."""
        role = role_of(request)
        _check_screen(role, server_routes.SCHEDULE)
        response.headers["Cache-Control"] = "no-store"
        with files._file_errors(), _gathering():
            rows = ScheduleStore.load_rows(
                purchase_order_ids=[body.purchase_order_id], include_components=body.is_component_job,
                include_financials=False, include_comments=False, include_traveler_sync=False,
                prepare=database_backend() != "postgresql",
            )
            row = next((item for item in rows if item.line_id == body.line_id), None)
            if (row is None or row.cancellation_state or row.is_blanket_balance
                    or BoardDocumentKey.from_row(row) != body):
                raise HTTPException(409, files._detail(
                    "changed", "This card has changed or is no longer on the Shop Board. Refresh the board.",
                ))
            root = files._root()
            line = row.job_id if row.is_component_job else row.line_id
            found = collect_documents(
                root, row.customer, [DocumentPart(row.part_number, row.revision, line, row.part_build_id)],
                row.purchase_order_id, separate_jobs=True,
            )
            return _board_sources(role, root, found)

    def traveler_sources(role: accounts.AccessRole | None, body: TravelerDocumentIn) -> tuple[Job, Path, _Sources]:
        job, traveler, reference = saved_traveler(role, body.job_id, body.reviewed_version)
        # A component job is gathered by its own ID, a top-level job by its PO line.
        line = job.entity_id if job.parent_job_id else job.purchase_order_line_item_id
        with files._file_errors(), _gathering():
            root = files._root()
            found = collect_documents(
                root, job.customer, [DocumentPart(job.part_number, job.revision, line, job.part_build_id)],
                job.purchase_order_id,
            )
            name = traveler_reports.default_report_filename(traveler, reference).casefold()
            if not any(path.name.casefold() == name for path in found.paths):
                found.warnings.append(
                    "No saved PDF for this traveler was found. Use Generate PDF to save it in the ERP job "
                    "folder, then gather documents again."
                )
            return job, root, _sources(role, root, found)

    @app.post("/v1/generated/traveler-packet/sources")
    def generated_traveler_packet_sources(body: TravelerDocumentIn, request: Request) -> PacketSourcesOut:
        """The saved PDFs a saved job's traveler packet can hold (its part's documents, its quote, its
        PO's attachments and its job folder's travelers), each once, in packet order, with what was
        noticed while gathering them. Documents the person cannot read on this server are left out."""
        return traveler_sources(role_of(request), body)[2].out

    @app.post("/v1/generated/traveler-packet", response_model=None)
    def generated_traveler_packet(
        body: TravelerPacketIn, request: Request, response: Response, replace: bool = False, file: bool = True,
    ) -> GeneratedOut | FileResponse:
        """The chosen documents, in order, combined into one PDF filed in the job folder's DOCUMENT
        PACKETS folder. Each must be one the sources route lists and unchanged since (its sha256)."""
        role = role_of(request)
        job, root, sources = traveler_sources(role, body)

        def folder(base: Path) -> Path:
            job_folder = ensure_job_folder_by_id(base, job.entity_id).resolve()
            packets = job_folder.relative_to(base) / DOCUMENT_PACKETS_FOLDER
            if role is not None and not role.sees_prices:
                packets /= files.SHOP_FLOOR_PACKETS
            return ensure_folder(base, packets.as_posix())

        document = Document(
            folder=folder, name=f"{sanitize_component(job.part_number)} TRAVELER PACKET.pdf",
            draw=_combine(root, sources.chosen(body.documents)),
        )
        return make(request, response, role, [document], file=file, replace=replace)

    def invoice_sources(role: accounts.AccessRole | None, invoice_id: str) -> tuple[Invoice, Path, _Sources]:
        invoice, order = saved_invoice(role, invoice_id)
        builds = {line.entity_id: line.part_build_id for line in order.line_items}
        parts = [
            DocumentPart(line.part_number, line.revision, line.purchase_order_line_item_id,
                         builds.get(line.purchase_order_line_item_id, ""))
            for line in invoice.line_items
        ]
        with files._file_errors(), _gathering():
            root = files._root()
            found = collect_documents(root, invoice.customer, parts, invoice.purchase_order_id)
            customer = customer_folder_relative(root, customer_by_name(invoice.customer))
            folder = to_absolute(root, invoices_folder(customer, invoice.date))
            for name, category in (
                (packing_labels.default_labels_filename(invoice), "Packing Slips"),
                (invoice_reports.default_report_filename(invoice), "Invoice"),
            ):
                path = folder / name
                if path.is_file() and path.resolve().is_relative_to(root):
                    found.paths.append(path)
                    found.categories[path.resolve()] = category
            return invoice, root, _sources(role, root, found)

    @app.post("/v1/generated/invoice-packet/sources")
    def generated_invoice_packet_sources(body: InvoiceDocumentIn, request: Request) -> PacketSourcesOut:
        """The saved PDFs a saved invoice's packet can hold: those of its lines' parts, quotes, PO and
        jobs, plus its packing labels and invoice PDF, each once, in packet order, with what was noticed
        while gathering them. Documents the person cannot read on this server are left out."""
        return invoice_sources(role_of(request), body.invoice_id)[2].out

    @app.post("/v1/generated/invoice-packet", response_model=None)
    def generated_invoice_packet(
        body: InvoicePacketIn, request: Request, response: Response, file: bool = True,
    ) -> GeneratedOut | FileResponse:
        """The chosen documents, in order, combined into one PDF filed as a new version in
        ``<customer>/INVOICES/<year>/DOCUMENT PACKETS/<invoice> - <id>/`` (``<invoice> DOCUMENTS.pdf``,
        then ``-02``, ``-03``...), so an earlier packet is never replaced. Each document must be one the
        sources route lists and unchanged since (its sha256)."""
        role = role_of(request)
        invoice, root, sources = invoice_sources(role, body.invoice_id)
        document = Document(
            folder=lambda base: ensure_packet_folder(base, invoice), name=packet_filename(invoice),
            draw=_combine(root, sources.chosen(body.documents)), new_version=True,
        )
        return make(request, response, role, [document], file=file, replace=False)

    @app.get("/v1/generated/invoice-packets")
    def generated_invoice_packets(
        request: Request, invoice_id: str = Query(min_length=1, max_length=128),
    ) -> SavedPacketsOut:
        """A saved invoice's packets, newest first, including any filed under an earlier invoice date."""
        role = role_of(request)
        invoice, _order = saved_invoice(role, invoice_id)
        with files._file_errors(), _gathering():
            root = files._root()
            database = files._database_file()
            packets = []
            for path, stat in saved_packets(root, invoice):
                relative = _readable(role, root, path.resolve(), database)
                if relative is not None:
                    packets.append(SavedPacketOut(path=relative, size=stat.st_size, modified=files._modified(stat)))
        return SavedPacketsOut(packets=packets)
