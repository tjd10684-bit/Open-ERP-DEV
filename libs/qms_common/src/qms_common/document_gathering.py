"""Domain-independent PDF collection, with workbook attachments supplied by callers."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Callable
from typing import Protocol
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from .document_store import DOCUMENT_PACKETS_FOLDER, is_system_file, read_folder_tag
from .pdf_combine import PdfDocument, unique_pdfs
from .record_folders import JOB, PURCHASE_ORDER


DOCUMENT_CATEGORIES = (
    "Manufacturing Drawings", "PO Attachments", "Travelers", "Inspection Drawings",
    "Inspection Reports", "Calibration Records", "Material Certificates", "Quotes",
    "Other Documents", "Packing Slips", "Invoice", "Other PO Documents",
)
SUMMARY_REPORT_MARKER = " INSPECTION SUMMARY REPORT PO "
OTHER_PO_CATEGORY = "Other PO Documents"
_TRAVELER_JOB = re.compile(r"\s+JOB ([0-9a-f-]{36})$", re.IGNORECASE)


def is_working_file(path: Path) -> bool:
    return any(
        is_system_file(part) or part.casefold() in {"temp", "tmp", "temporary"}
        for part in path.parts
    ) or path.name.casefold().startswith(("~", "."))


def document_category(path: Path, default: str) -> str:
    name = path.stem.upper()
    folders = {part.upper() for part in path.parent.parts}
    if name.startswith("PACKING LABELS "):
        return "Packing Slips"
    if " ASSET LIST PO " in name:
        return "Calibration Records"
    if "200 MATERIAL CERTS" in folders:
        return "Material Certificates"
    if "INSPECTION REPORT" in name or SUMMARY_REPORT_MARKER in name:
        return "Inspection Reports"
    if "BALLOONED" in name:
        return "Inspection Drawings"
    if name.startswith("TRAVELER "):
        return "Travelers"
    if "DRAWINGS" in folders:
        return "Manufacturing Drawings"
    return default


@dataclass(frozen=True)
class DocumentPart:
    part_number: str
    revision: str
    line_id: str = ""
    part_build_id: str = ""


@dataclass
class GatheredDocuments:
    paths: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    categories: dict[Path, str] = field(default_factory=dict)
    initially_excluded_paths: set[Path] = field(default_factory=set)

    def unique_documents(self) -> list[PdfDocument]:
        paths = sorted(self.paths, key=lambda path: (
            _category_order(self.categories.get(path.resolve(), "Other Documents")),
            path.name.casefold(), str(path).casefold(),
        ))
        return unique_pdfs(paths)


def _category_order(category: str) -> int:
    base = OTHER_PO_CATEGORY if category.startswith(OTHER_PO_CATEGORY) else category
    return DOCUMENT_CATEGORIES.index(base)


def _job_order_reference(relative: Path) -> tuple[bool, str]:
    parts = relative.parts
    jobs_index = next((index for index, part in enumerate(parts) if part.casefold() == "jobs"), None)
    if jobs_index is None:
        return False, ""
    if jobs_index + 1 >= len(parts):
        return True, ""
    folder = parts[jobs_index + 1]
    match = re.search(r"\bPO\s+(.+?)(?:\s+-\s+JOB\b|\s+\(\d+\))?$", folder, re.IGNORECASE)
    return True, match.group(1).strip() if match else ""


def _filename_order_reference(name: str) -> str:
    stem = Path(name).stem
    if stem.upper().startswith("TRAVELER "):
        # Generated traveler names end in the stable job ID, not part of the PO number.
        stem = _TRAVELER_JOB.sub("", stem)
    match = re.search(
        r"\bPO\s+(.+?)(?:\s+-\s+QTY\b|$)", stem, re.IGNORECASE,
    )
    return match.group(1).strip() if match else ""


def walk_error(error: OSError) -> None:
    raise error


class AddDocument(Protocol):
    def __call__(self, path: Path, category: str = ...) -> None: ...


class DocumentCollector:
    def __init__(
        self, root: Path,
        workbook_documents: Callable[[Path, AddDocument, list[str]], None],
        *, order_reference: str = "", selected_order_folders: Iterable[Path] = (),
        excluded_job_ids: Iterable[str] = (),
    ) -> None:
        self.root = root.resolve()
        self.order_reference = order_reference.strip()
        self.selected_order_folders = {Path(folder).resolve() for folder in selected_order_folders}
        self.excluded_job_ids = {job_id.casefold() for job_id in excluded_job_ids}
        self.workbook_documents = workbook_documents
        self.gathered = GatheredDocuments()
        self.scanned: set[Path] = set()

    def add(self, path: Path, category: str) -> None:
        resolved = path.resolve()
        if not resolved.is_relative_to(self.root):
            warning = f"Document outside the ERP document folder was not included:\n{path}"
            if warning not in self.gathered.warnings:
                self.gathered.warnings.append(warning)
            return
        relative = resolved.relative_to(self.root)
        if not is_working_file(relative) and DOCUMENT_PACKETS_FOLDER.casefold() not in {
            part.casefold() for part in relative.parent.parts
        }:
            category = document_category(path, category)
            if self.excluded_job_ids and category == "Travelers":
                job = _TRAVELER_JOB.search(path.stem)
                if job and job.group(1).casefold() in self.excluded_job_ids:
                    return
            if self.order_reference:
                in_jobs, job_reference = _job_order_reference(relative)
                selected_job = any(resolved.is_relative_to(folder) for folder in self.selected_order_folders)
                references = [reference for reference in (
                    job_reference, _filename_order_reference(path.name),
                ) if reference]
                other_reference = next((
                    reference for reference in references
                    if reference.casefold() != self.order_reference.casefold()
                ), "")
                report_or_traveler = category in {"Inspection Reports", "Travelers"}
                if (other_reference or (in_jobs and not references and not selected_job)
                        or (report_or_traveler and not references and not selected_job)):
                    label = other_reference or (references[0] if references else "Unmatched PO")
                    category = f"{OTHER_PO_CATEGORY} - {label}"
                    self.gathered.initially_excluded_paths.add(resolved)
                elif in_jobs and category == "Other Documents":
                    category = "Travelers"
            self.gathered.paths.append(path)
            self.gathered.categories[resolved] = category

    def scan(self, folder: Path, *, order_id: str = "", category: str = "Other Documents") -> None:
        folder = folder.resolve()
        if not folder.is_relative_to(self.root):
            self.gathered.warnings.append(f"Document folder outside the ERP document folder was not scanned:\n{folder}")
            return
        if folder in self.scanned:
            return
        self.scanned.add(folder)
        if not folder.is_dir():
            self.gathered.warnings.append(f"Document folder not found:\n{folder}")
            return
        for directory, subfolders, files in os.walk(folder, onerror=walk_error, followlinks=False):
            self.scanned.add(Path(directory).resolve())
            if self.excluded_job_ids:
                tag = read_folder_tag(directory)
                if tag is not None and tag.record_type == JOB and tag.record_id.casefold() in self.excluded_job_ids:
                    subfolders.clear()
                    continue
            subfolders[:] = sorted(
                name for name in subfolders
                if not is_working_file(Path(name)) and name.casefold() != DOCUMENT_PACKETS_FOLDER.casefold()
            )
            if order_id:
                included = []
                for name in subfolders:
                    tag = read_folder_tag(Path(directory) / name)
                    if tag is not None and tag.record_type == PURCHASE_ORDER and tag.record_id != order_id:
                        continue
                    if name.upper().startswith("RELEASE "):
                        continue
                    included.append(name)
                subfolders[:] = included
            for name in sorted(files, key=str.casefold):
                if is_working_file(Path(name)):
                    continue
                path = Path(directory) / name
                if path.suffix.lower() == ".pdf":
                    # Asset lists are included only through their matching batch workbook.
                    if " ASSET LIST PO " not in path.stem.upper():
                        self.add(path, category)
                elif path.suffix.lower() in {".xlsx", ".xlsm"}:
                    try:
                        self.workbook_documents(
                            path, lambda linked, kind=category: self.add(linked, kind),
                            self.gathered.warnings,
                        )
                    except (OSError, RuntimeError, ValueError, BadZipFile, ParseError) as error:
                        self.gathered.warnings.append(f"Could not read attachments in {path}:\n{error}")
