"""Where inspection plans and PO inspections go in the app-managed document folder."""

from __future__ import annotations

import os
import re
from datetime import date
from pathlib import Path
from shutil import copy2
from xml.etree.ElementTree import ParseError, fromstring
from zipfile import BadZipFile, ZipFile

from part_builder.folders import ensure_part_build_folder, ensure_revision_folder, part_build_target
from part_builder.part_model import PartBuild
from qms_common.database import DatabaseError
from qms_common.document_store import (
    DRAWINGS_FOLDER,
    INSPECTION_PLAN_FOLDER,
    JOBS_FOLDER,
    DocumentStoreError,
    DocumentRootNotConfigured,
    copy_into_folder,
    current_document_root,
    ensure_folder,
    material_certs_folder,
    sanitize_component,
    to_relative,
)
from qms_common.record_folders import PART_BUILD, locate_record_folder, relative_folder

from .stores import QualityStores, active


def _revision_subfolder(
    customer: str, part_number: str, revision: str, name: str = "", *, stores: QualityStores | None = None,
) -> Path | None:
    if not part_number.strip():
        return None
    try:
        root = current_document_root()
    except DocumentRootNotConfigured:
        return None
    store = (stores or active()).part_builds
    build_id = store.find_id(customer, part_number, revision)
    build = store.load(build_id) if build_id else None
    if build is not None and build.customer.strip().casefold() == customer.strip().casefold():
        folder = ensure_part_build_folder(root, build)
    else:
        folder = ensure_revision_folder(root, customer, part_number, revision)
    return ensure_folder(root, relative_folder(root, folder) / name) if name else folder


def inspection_plan_folder(
    customer: str, part_number: str, revision: str, *, stores: QualityStores | None = None,
) -> Path | None:
    """The part revision folder, or None when it cannot be worked out
    (no configured document folder or no part number). Other storage errors are reported."""
    return _revision_subfolder(customer, part_number, revision, stores=stores)


def drawings_folder(customer: str, part_number: str, revision: str) -> Path | None:
    """The part revision's DRAWINGS folder (clean customer drawings), or None."""
    return _revision_subfolder(customer, part_number, revision, DRAWINGS_FOLDER)


def is_clean_drawing(path: Path) -> bool:
    """True for a file in an app-managed DRAWINGS folder, which must stay unmarked."""
    if path.parent.name.casefold() != DRAWINGS_FOLDER.casefold():
        return False
    try:
        return to_relative(current_document_root(), path) is not None
    except (DocumentStoreError, DatabaseError, OSError):
        return False


def ballooned_copy_target(drawing: Path, part_number: str, revision: str) -> Path:
    """A ballooned working copy in the revision folder, leaving DRAWINGS untouched."""
    part, rev = part_number.strip(), revision.strip()
    stem = f"{part} REV {rev}" if part and rev else (part or drawing.stem)
    name = sanitize_component(f"{stem} BALLOONED") + drawing.suffix.lower()
    return drawing.parent.parent / name


def make_ballooned_copy(drawing: Path, target: Path) -> Path:
    """Copy a clean drawing to ``target`` for ballooning; never overwrites (``-02`` etc.)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    return copy_into_folder(drawing, target.parent, target.name).path


def file_inspection_pdf(source: Path, plan_folder: Path, part: str, revision: str) -> Path:
    """Keep managed PDFs linked, and copy outside PDFs into the inspection folder."""
    if not source.is_file():
        raise DocumentStoreError(f"Inspection PDF does not exist:\n{source}")
    if is_clean_drawing(source):
        source = make_ballooned_copy(source, ballooned_copy_target(source, part, revision))
    try:
        root = current_document_root()
    except DocumentRootNotConfigured:
        root = None
    if (
        root is not None
        and to_relative(root, source) is not None
        and to_relative(root, plan_folder) is not None
    ):
        return source
    if (
        root is not None
        and to_relative(root, plan_folder) is not None
        and plan_folder.parent.name.casefold() == JOBS_FOLDER.casefold()
    ):
        plan_folder = plan_folder.parent.parent / INSPECTION_PLAN_FOLDER
    plan_folder.mkdir(parents=True, exist_ok=True)
    return copy_into_folder(source, plan_folder).path


def inspection_filename(part_number: str, po_number: str) -> str:
    return sanitize_component(f"{part_number.strip()} INSPECTION PO {po_number.strip()}") + ".xlsx"


def existing_part_folder(build: PartBuild) -> Path | None:
    """Locate the part revision folder for a job lookup without creating anything."""
    root = current_document_root()
    folder = locate_record_folder(root, PART_BUILD, build.entity_id)
    if folder is not None:
        return folder
    target = root / part_build_target(root, build)
    return target if target.is_dir() else None


def _inline_inspection_link(path: Path) -> str | None:
    """The duplicate check visits every spreadsheet. Read only the sheet list and our inline B1.

    None requests the normal Excel reader for other layouts, including shared strings.
    """
    from openpyxl.packaging.relationship import get_dependents
    from openpyxl.xml.constants import ARC_WORKBOOK, ARC_WORKBOOK_RELS, REL_NS

    with ZipFile(path) as archive:
        if ARC_WORKBOOK not in archive.namelist():
            return None
        sheets = fromstring(archive.read(ARC_WORKBOOK)).find("{*}sheets")
        if sheets is None:
            return None
        link = sheets.find("{*}sheet[@name='ERP Link']")
        if link is None:
            return ""
        relationships = get_dependents(archive, ARC_WORKBOOK_RELS)
        target = relationships.get(link.attrib[f"{{{REL_NS}}}id"]).Target
        sheet = fromstring(archive.read(target))
        return sheet.findtext("{*}sheetData/{*}row/{*}c[@r='B1'][@t='inlineStr']/{*}is/{*}t")


def inspection_line_id(path: Path) -> str:
    from qms_common.workbook_reader import open_workbook

    try:
        inline = _inline_inspection_link(path)
        if inline is not None:
            return inline
        with open_workbook(path) as workbook:
            return (str(workbook["ERP Link"]["B1"].value or "")
                    if "ERP Link" in workbook.sheetnames else "")
    except (BadZipFile, KeyError, ParseError, ValueError) as error:
        raise DocumentStoreError(f"Cannot read inspection workbook {path}:\n{error}") from error


def find_inspection_job(
    folder: Path, part: str, revision: str, po: str, line_id: str = "", *, allow_legacy: bool = True,
) -> Path | None:
    """Find by workbook contents, never quantity; refuse ambiguous legacy matches."""
    from qms_common.inspection_documents import load_batch_if_present

    matches, linked = [], []
    candidates = sorted(folder.glob("*.xlsx"))
    candidates += sorted(folder.glob("PO */*.xlsx"))
    candidates += sorted(folder.glob("JOBS/*/*.xlsx"))
    for path in candidates:
        if path.name.startswith("~$"):
            continue
        try:
            inspection = load_batch_if_present(path)
        except (BadZipFile, ParseError, ValueError) as error:
            raise DocumentStoreError(f"Cannot read inspection workbook {path}:\n{error}") from error
        if inspection is None:
            continue
        stored = inspection_line_id(path)
        if line_id and stored == line_id:
            linked.append(path)
        elif stored and line_id:
            continue
        elif (inspection.batch.part_number.strip().casefold(), inspection.batch.revision.strip().casefold(),
              inspection.batch.po_number.strip().casefold()) == (
                  part.strip().casefold(), revision.strip().casefold(), po.strip().casefold()):
            matches.append(path)
    if not linked and matches and not allow_legacy:
        raise DocumentStoreError(
            "An unlinked legacy inspection matches this component. Associate it with the correct component job "
            "before reusing it; no inspection was changed:\n" + "\n".join(map(str, matches))
        )
    found = linked or matches
    if len(found) > 1:
        raise DocumentStoreError("Multiple inspection jobs match this PO line. Review these files:\n"
                                 + "\n".join(map(str, found)))
    return found[0] if found else None


def job_inspection_folder(plan_folder: str | Path, po_number: str, quantity: int) -> tuple[Path, bool]:
    """Use a managed revision directly; standalone plans share a stable PO folder."""
    plan = Path(plan_folder)
    try:
        root = current_document_root()
    except DocumentRootNotConfigured:
        root = None
    if root is not None and to_relative(root, plan) is not None:
        if plan.name.casefold() == INSPECTION_PLAN_FOLDER.casefold():
            plan = plan.parent
        return plan, True
    safe_po = re.sub(r'[<>:"/\\|?*]', "_", po_number)
    return plan / f"PO {safe_po}", True


def file_material_certificate(source: Path, job_folder: Path, cert_number: str = "") -> Path:
    """Copy a material certificate for a new PO inspection and return where it went.

    Job folders inside the document folder send certificates to ``200 MATERIAL CERTS/<year>``
    (an identical certificate already there is reused, so one cert can serve many jobs).
    Other job folders keep the certificate beside the PO inspection, as before.
    """
    try:
        root = current_document_root()
    except DocumentRootNotConfigured:
        root = None
    if root is not None and to_relative(root, job_folder) is not None:
        number = cert_number.strip()
        name = f"{number} - {source.name}" if number and number.casefold() not in source.stem.casefold() else source.name
        folder = ensure_folder(root, material_certs_folder(date.today()))
        return copy_into_folder(source, folder, name).path
    destination = job_folder / source.name
    if destination.exists() and destination.resolve() != source.resolve():
        raise FileExistsError(f"Material certificate already exists:\n{destination}")
    if destination.resolve() != source.resolve():
        copy2(source, destination)
    return destination


def link_from_job(job_folder: Path, document: Path) -> str:
    """A PO inspection's link to a document, relative to the job folder (``../..`` allowed),
    so it keeps working whatever drive letter the shared folder has."""
    return Path(os.path.relpath(document, job_folder)).as_posix()
