"""A quote's follow-up notepad: a plain text file beside the quote PDF in the customer's folder."""

from __future__ import annotations

import hashlib
import os
import tempfile
from datetime import date
from pathlib import Path

from customer_registry.folders import customer_by_name, customer_folder_relative, ensure_quotes_folder
from qms_common.document_store import current_document_root, quotes_folder, sanitize_component

from .quote_model import Quote


class NotesChanged(RuntimeError):
    """The file was changed by someone else after it was read."""


def notes_filename(quote: Quote) -> str:
    label = quote.quote_number.strip() or quote.entity_id[:8]
    return f"QUOTE {sanitize_component(label, limit=100)} - notes.txt"


def _year(sent_date: str) -> str:
    return (sent_date or "").strip()[:4] or ""


def notes_path(quote: Quote, sent_date: str) -> Path:
    """Where the notes file is, or will be. Creates nothing; raises ``DocumentStoreError`` when
    the document folder or the customer's registry entry is unavailable."""
    root = current_document_root()
    customer = customer_by_name(quote.customer)
    relative = quotes_folder(customer_folder_relative(root, customer), _year(sent_date) or date.today().year)
    return root.joinpath(*relative.parts) / notes_filename(quote)


def fingerprint(path: Path) -> str:
    """Identifies the file's current content; empty when it does not exist."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return ""


def read_notes(path: Path) -> tuple[str, str]:
    """The notes text (with ``\\n`` line endings) and its fingerprint."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return "", ""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n"), hashlib.sha256(raw).hexdigest()


def write_notes(quote: Quote, sent_date: str, text: str, expected: str) -> tuple[Path, str]:
    """Save the notes beside the quote PDF and return the file and its new fingerprint.

    ``expected`` is the fingerprint read when the notes were opened; if the file differs now,
    :class:`NotesChanged` is raised and nothing is written. Blank notes never create a file.
    """
    path = notes_path(quote, sent_date)
    if fingerprint(path) != expected:
        raise NotesChanged(str(path))
    if not text.strip() and not path.exists():
        return path, ""
    folder = ensure_quotes_folder(current_document_root(), quote.customer, _year(sent_date) or date.today().year)
    target = folder / path.name
    data = text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8")
    handle, temporary = tempfile.mkstemp(dir=folder, prefix=".notes-", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return target, hashlib.sha256(data).hexdigest()
