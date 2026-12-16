"""Store verified bank import originals in the selected database's document folder."""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath

from qms_common.database import DatabaseError
from qms_common.document_store import (
    FINANCE_FOLDER, DocumentStoreError, copy_into_folder, current_document_root, ensure_folder,
    file_sha256, make_link, resolve_link,
)

from .reconciliation import ImportPreview, ReconciliationStore, connection, digest


def _verified_sources(sources: list[tuple[Path, str]]) -> None:
    for path, expected in sources:
        if not path.is_file():
            raise ValueError(f"Bank source file was not found: {path}")
        if file_sha256(path) != expected:
            raise ValueError(f"{path.name} does not match the saved or previewed SHA256. No files were attached.")


def _copy_sources(account_id: str, sources: list[tuple[Path, str]], *, first_name: str | None = None) -> tuple[str, ...]:
    root = current_document_root()
    folder = ensure_folder(root, PurePosixPath(FINANCE_FOLDER, "BANK STATEMENTS", account_id))
    links = []
    try:
        for index, (path, expected) in enumerate(sources):
            name = first_name if index == 0 else None
            copied = copy_into_folder(path, folder, name) if name else copy_into_folder(path, folder)
            if copied.sha256 != expected:
                raise ValueError(f"{path.name} changed while copying; its hash no longer matches.")
            links.append(make_link(copied.path, root))
    except (ValueError, DocumentStoreError, OSError) as error:
        raise ValueError(f"{error}\nVerified copies may remain in {folder}; no files are deleted automatically.") from error
    return tuple(links)


def import_with_files(
    account_id: str, preview: ImportPreview, csv_path: Path, *, pdf_path: Path | None = None,
    period_id: str | None = None, complete_interim: bool = False, expected_period: str | None = None,
    create_period: tuple[str, str, object, object] | None = None, saved_name: str | None = None,
    filename: str | None = None,
) -> int:
    """Copy the originals, then import. ``saved_name`` renames only the stored CSV copy."""
    sources = [(Path(csv_path), preview.sha256)]
    if preview.evidence is not None:
        if pdf_path is None:
            raise ValueError("Select the statement PDF used in the import preview.")
        sources.append((Path(pdf_path), preview.evidence.sha256))
    elif pdf_path is not None:
        raise ValueError("A statement PDF cannot be attached without verified PDF evidence.")
    _verified_sources(sources)
    links = _copy_sources(account_id, sources, first_name=saved_name)
    stored_name = PurePosixPath(links[0].replace("\\", "/")).name if saved_name else (filename or csv_path)
    try:
        return ReconciliationStore.import_csv(
            account_id, preview, stored_name, period_id=period_id, csv_link=links[0],
            pdf_link=links[1] if len(links) > 1 else "", complete_interim=complete_interim,
            expected_period=expected_period, create_period=create_period,
        )
    except (ValueError, DatabaseError, OSError) as error:
        raise ValueError(
            f"{error}\nNo bank transactions were imported. Verified copies may remain in the ERP bank statements folder."
        ) from error


def attach_import_files(identity: str, *, csv_path: Path | None = None, pdf_path: Path | None = None) -> None:
    if csv_path is None and pdf_path is None:
        raise ValueError("Choose at least one original bank file.")
    with connection() as c:
        row = c.execute("SELECT * FROM finance_bank_imports WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise ValueError("The selected bank import no longer exists.")
        saved = dict(row)
    evidence = json.loads(saved["evidence_json"] or "{}")
    sources = []
    selected = []
    if csv_path is not None:
        selected.append((Path(csv_path), saved["sha256"]))
        if not saved["csv_link"]:
            sources.append((Path(csv_path), saved["sha256"]))
    if pdf_path is not None:
        if not evidence.get("sha256"):
            raise ValueError("This import has no recorded PDF hash; its original statement cannot be verified automatically.")
        selected.append((Path(pdf_path), evidence["sha256"]))
        if not saved["pdf_link"]:
            sources.append((Path(pdf_path), evidence["sha256"]))
    _verified_sources(selected)
    root = current_document_root().resolve()
    for label, chosen, link, expected in (
        ("CSV", csv_path, saved["csv_link"], saved["sha256"]),
        ("statement PDF", pdf_path, saved["pdf_link"], evidence.get("sha256", "")),
    ):
        if chosen is not None and link:
            try:
                _verify_link(root, link, expected)
            except (DocumentStoreError, OSError) as error:
                raise ValueError(f"The existing {label} link cannot be reused: {error} "
                                 "The link was not replaced.") from error
    if not sources:
        return
    links = iter(_copy_sources(saved["account_id"], sources))
    csv_link = next(links) if csv_path is not None and not saved["csv_link"] else None
    pdf_link = next(links) if pdf_path is not None and not saved["pdf_link"] else None
    try:
        ReconciliationStore.attach_import_files(identity, digest(saved), csv_link=csv_link, pdf_link=pdf_link)
    except (ValueError, DatabaseError, OSError) as error:
        raise ValueError(
            f"{error}\nNo attachment links were saved. Verified copies may remain in the ERP bank statements folder."
        ) from error


def _verify_link(root: Path, link: str, expected: str) -> None:
    path = resolve_link(link, root).resolve()
    if not path.is_relative_to(root):
        raise DocumentStoreError("File is outside the ERP document folder.")
    if not path.is_file():
        raise DocumentStoreError("File is missing.")
    if file_sha256(path) != expected:
        raise DocumentStoreError("File has changed since import.")


def verify_import_files(imports: list[dict], *, require_pdf: bool = True) -> list[str]:
    root = current_document_root().resolve()
    warnings = []
    for item in imports:
        evidence = json.loads(item["evidence_json"] or "{}")
        checks = [("CSV", item["csv_link"], item["sha256"])]
        if evidence.get("sha256"):
            checks.append(("statement PDF", item["pdf_link"], evidence["sha256"]))
        elif require_pdf:
            warnings.append(f'{item["filename"]}: no statement PDF hash was recorded for this import.')
        for label, link, expected in checks:
            if not link:
                warnings.append(f'{item["filename"]}: original {label} is not attached.')
                continue
            try:
                _verify_link(root, link, expected)
            except (DocumentStoreError, OSError) as error:
                warnings.append(f'{item["filename"]}: {label}: {error}')
    return warnings
