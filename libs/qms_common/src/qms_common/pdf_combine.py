"""Find unique PDFs and combine them into one packet. Needs no desktop toolkit, so the API uses it too."""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path

import fitz

from .document_store import DocumentStoreError, file_sha256, publish_new_version


@dataclass(frozen=True)
class PdfDocument:
    path: Path
    sha256: str
    copies: tuple[Path, ...]


def unique_pdfs(paths: Iterable[Path]) -> list[PdfDocument]:
    """Keep first-seen order; identical content, not filenames, identifies duplicates."""
    documents: dict[str, PdfDocument] = {}
    seen: set[Path] = set()
    for item in paths:
        path = Path(item).resolve()
        if path in seen:
            continue
        seen.add(path)
        digest = file_sha256(path)
        existing = documents.get(digest)
        if existing is None:
            documents[digest] = PdfDocument(path, digest, (path,))
        else:
            documents[digest] = replace(existing, copies=(*existing.copies, path))
    return list(documents.values())


def write_combined_pdf(documents: Iterable[PdfDocument], path: Path) -> Path:
    """Combine ``documents`` in order into a new PDF at ``path``, after checking each is still what was gathered."""
    selected = list(documents)
    if not selected:
        raise DocumentStoreError("Select at least one PDF.")
    with fitz.open() as packet:
        for document in selected:
            try:
                data = document.path.read_bytes()
                if hashlib.sha256(data).hexdigest() != document.sha256:
                    raise DocumentStoreError("The PDF changed after gathering. Gather the documents again.")
                with fitz.open(stream=data, filetype="pdf") as source:
                    if source.needs_pass:
                        raise DocumentStoreError("This PDF is password protected.")
                    if not source.page_count:
                        raise DocumentStoreError("This PDF contains no pages.")
                    packet.insert_pdf(source)
            except (OSError, RuntimeError, ValueError) as error:
                raise DocumentStoreError(f"Could not combine {document.path}:\n{error}") from error
        packet.save(path, garbage=4, deflate=True)
    return path


def combine_pdfs(
    documents: Iterable[PdfDocument], destination: Path, *, protected_paths: Iterable[Path] = (),
    keep_versions: bool = False,
) -> Path:
    """Combine verified sources and return the published path, numbering rather than replacing if requested."""
    selected = list(documents)
    if not selected:
        raise DocumentStoreError("Select at least one PDF.")
    target = Path(destination)
    target = target.parent.resolve() / target.name if keep_versions else target.resolve()
    sources = {Path(path).resolve() for path in protected_paths}
    sources.update(path for document in selected for path in document.copies)
    if target in sources or (
        target.exists() and any(path.exists() and target.samefile(path) for path in sources)
    ):
        raise DocumentStoreError("Choose a new filename. A packet cannot replace a source document.")
    if target.suffix.lower() != ".pdf":
        raise DocumentStoreError("Save the combined document with a .pdf extension.")
    # Published beside the destination only after every source has been read.
    descriptor, name = tempfile.mkstemp(prefix=".open-erp-packet-", suffix=".pdf", dir=target.parent)
    os.close(descriptor)
    temporary = Path(name)
    try:
        write_combined_pdf(selected, temporary)
        if keep_versions:
            return publish_new_version(temporary, target)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target
