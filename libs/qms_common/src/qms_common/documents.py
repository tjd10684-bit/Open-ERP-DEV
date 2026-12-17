"""Adding and listing the documents inside a record folder."""

from __future__ import annotations

import os
import subprocess
import sys
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

from .document_store import (
    DRAWINGS_FOLDER,
    INSPECTION_PLAN_FOLDER,
    PROGRAMS_FOLDER,
    CopyResult,
    DocumentStoreError,
    copy_into_folder,
    is_system_file,
    read_folder_tag,
)

DRAWING_EXTENSIONS = frozenset({
    ".pdf", ".dwg", ".dxf", ".step", ".stp", ".igs", ".iges", ".x_t", ".sldprt", ".sldasm",
    ".slddrw", ".ipt", ".iam", ".idw", ".stl", ".tif", ".tiff",
})
PROGRAM_EXTENSIONS = frozenset({
    ".nc", ".tap", ".gcode", ".ngc", ".mpf", ".spf", ".eia", ".cnc", ".min", ".ptp", ".h", ".prg",
    ".mcam", ".mcx", ".camproj", ".f3d", ".hsm",
})
PLAN_EXTENSIONS = frozenset({".xlsx", ".xlsm", ".xls"})
# What the assistant may open with the default program: documents, drawings, programs,
# spreadsheets, pictures and saved emails. Web pages, scripts, archives, shortcuts and
# executables are left out because opening them can run code.
ASSISTANT_OPENABLE_EXTENSIONS = DRAWING_EXTENSIONS | PROGRAM_EXTENSIONS | PLAN_EXTENSIONS | frozenset({
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".csv", ".txt", ".rtf", ".odt", ".ods", ".ppt", ".pptx",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".heic", ".webp", ".msg", ".eml",
})
MAX_RECORD_DOCUMENTS = 200
MAX_LINKED_FOLDERS = 50
_SUGGESTIONS = (
    (DRAWINGS_FOLDER, DRAWING_EXTENSIONS),
    (PROGRAMS_FOLDER, PROGRAM_EXTENSIONS),
    (INSPECTION_PLAN_FOLDER, PLAN_EXTENSIONS),
)


@dataclass(frozen=True)
class AddedDocument:
    source: Path
    result: CopyResult | None = None
    error: str = ""


@dataclass(frozen=True)
class FolderEntry:
    path: Path
    is_folder: bool
    modified: datetime | None
    size: int | None


@dataclass(frozen=True)
class RecordDocument:
    path: PurePosixPath  # Relative to the record folder.
    modified: datetime | None
    size: int | None

    @property
    def openable(self) -> bool:
        return self.path.suffix.lower() in ASSISTANT_OPENABLE_EXTENSIONS


@dataclass(frozen=True)
class LinkedFolder:
    path: PurePosixPath  # Relative to the record folder.
    record_type: str


@dataclass(frozen=True)
class RecordDocuments:
    documents: list[RecordDocument]
    # Subfolders that belong to other records, such as a part revision's job folders.
    linked_folders: list[LinkedFolder]
    truncated: bool


def suggested_folder(record_folder: Path, file: Path) -> Path:
    """Where a file usually belongs in a record folder: drawings in DRAWINGS, programs in
    PROGRAMS and spreadsheets in INSPECTION PLAN when those subfolders exist; else the folder."""
    suffix = Path(file).suffix.lower()
    for name, extensions in _SUGGESTIONS:
        if suffix in extensions and (record_folder / name).is_dir():
            return record_folder / name
    return record_folder


def add_documents(
    record_folder: Path, files: Iterable[str | Path], destination: Path | None = None
) -> list[AddedDocument]:
    """Copy files into ``destination`` (or each file's suggested folder) inside a record folder.

    Sources are never changed. Folders are skipped, as are files that cannot be copied; each
    outcome is reported in the returned list.
    """
    results: list[AddedDocument] = []
    for item in files:
        source = Path(item)
        if source.is_dir():
            results.append(AddedDocument(source, error=f"{source.name} is a folder; add the files inside it."))
            continue
        target = destination if destination is not None else suggested_folder(record_folder, source)
        try:
            results.append(AddedDocument(source, copy_into_folder(source, target)))
        except DocumentStoreError as error:
            results.append(AddedDocument(source, error=str(error)))
    return results


def describe_added(results: Iterable[AddedDocument], record_folder: Path) -> str:
    """A short summary of an add for a status line or message box."""
    lines: list[str] = []
    for item in results:
        if item.result is None:
            lines.append(f"Not added: {item.error}")
            continue
        try:
            where = item.result.path.relative_to(record_folder).as_posix()
        except ValueError:
            where = str(item.result.path)
        if item.result.reused:
            lines.append(f"Already there: {where}")
        else:
            lines.append(f"Added: {where}")
    return "\n".join(lines)


def folder_entries(folder: Path) -> list[FolderEntry]:
    """Subfolders, then files, directly inside ``folder``, skipping system and sync files."""
    try:
        children = list(Path(folder).iterdir())
    except OSError:
        return []
    folders: list[FolderEntry] = []
    files: list[FolderEntry] = []
    for child in children:
        if is_system_file(child.name):
            continue
        try:
            if child.is_dir():
                folders.append(FolderEntry(child, True, None, None))
            elif child.is_file():
                stat = child.stat()
                files.append(FolderEntry(child, False, datetime.fromtimestamp(stat.st_mtime), stat.st_size))
        except OSError:
            continue
    folders.sort(key=lambda entry: entry.path.name.casefold())
    files.sort(key=lambda entry: entry.path.name.casefold())
    return folders + files


def _record_path(folder: Path, relative: str, record_type: str, record_id: str) -> Path:
    """``relative`` inside this record's own folder; refuses anything that could leave it."""
    from .document_gathering import is_working_file  # That module imports this one.

    text = relative.replace("\\", "/")
    parts = tuple(part for part in text.split("/") if part not in ("", "."))
    base = Path(folder)
    if (
        not parts or text.startswith("/") or ":" in text or ".." in parts
        or is_working_file(PurePosixPath(*parts))
        or not base.joinpath(*parts).resolve().is_relative_to(base.resolve())
    ):
        raise DocumentStoreError(f"{relative} is not a path inside this record's folder.")
    for depth in range(1, len(parts) + 1):
        tag = read_folder_tag(base.joinpath(*parts[:depth]))
        if tag is not None and (tag.record_type, tag.record_id) != (record_type, record_id):
            raise DocumentStoreError(
                f"{PurePosixPath(*parts[:depth])} is another record's folder; ask for that record's documents."
            )
    return base.joinpath(*parts)


def record_documents(
    folder: Path, record_type: str, record_id: str, subfolder: str = "", *, limit: int = MAX_RECORD_DOCUMENTS,
) -> RecordDocuments:
    """Files in a record folder and its own subfolders, shallowest first; creates nothing.

    Subfolders tagged for another record (a part revision's jobs, a blanket's releases) are
    reported instead of listed, so every file belongs to exactly one record.
    """
    from .document_gathering import is_working_file  # That module imports this one.

    base = Path(folder)
    start = _record_path(base, subfolder, record_type, record_id) if subfolder.strip() else base
    if not start.is_dir():
        raise DocumentStoreError(f"{subfolder} is not a folder in this record's folder.")
    base_resolved = base.resolve()
    seen = {start.resolve()}
    pending = deque([start])
    documents: list[RecordDocument] = []
    linked: list[LinkedFolder] = []
    while pending:
        for entry in folder_entries(pending.popleft()):
            relative = PurePosixPath(entry.path.relative_to(base).as_posix())
            if is_working_file(relative):
                continue
            if not entry.is_folder:
                if len(documents) >= limit:
                    return RecordDocuments(documents, linked, True)
                documents.append(RecordDocument(relative, entry.modified, entry.size))
                continue
            tag = read_folder_tag(entry.path)
            if tag is not None and (tag.record_type, tag.record_id) != (record_type, record_id):
                if len(linked) >= MAX_LINKED_FOLDERS:
                    return RecordDocuments(documents, linked, True)
                linked.append(LinkedFolder(relative, tag.record_type))
                continue
            # Links and junctions may point outside the folder or back up into it.
            resolved = entry.path.resolve()
            if resolved.is_relative_to(base_resolved) and resolved not in seen:
                seen.add(resolved)
                pending.append(entry.path)
    return RecordDocuments(documents, linked, False)


def record_document_file(folder: Path, record_type: str, record_id: str, relative: str) -> Path:
    """A file the assistant may open, given by its path inside this record's own folder."""
    path = _record_path(Path(folder), relative, record_type, record_id)
    if not path.is_file():
        raise DocumentStoreError(f"{relative} is not a file in this record's folder.")
    if path.suffix.lower() not in ASSISTANT_OPENABLE_EXTENSIONS:
        raise DocumentStoreError(
            f"{path.name} is not a document type the assistant may open; open it from the record's "
            "Documents window instead."
        )
    return path


def size_text(size: int | None) -> str:
    if size is None:
        return ""
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def open_file(path: Path) -> None:
    if os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def downloads_folder() -> Path:
    """Locate the user's Downloads folder, including Windows folder redirection."""
    if os.name != "nt":
        return Path.home() / "Downloads"
    import ctypes
    from ctypes import wintypes
    from uuid import UUID

    identifier = ctypes.create_string_buffer(UUID("374DE290-123F-4565-9164-39C4925E467B").bytes_le)
    result = ctypes.c_void_p()
    shell = ctypes.WinDLL("shell32")
    shell.SHGetKnownFolderPath.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE,
                                          ctypes.POINTER(ctypes.c_void_p)]
    shell.SHGetKnownFolderPath.restype = ctypes.c_long
    status = shell.SHGetKnownFolderPath(identifier, 0, None, ctypes.byref(result))
    if status != 0:
        raise OSError(f"Windows could not locate the Downloads folder (HRESULT {status:#x}).")
    allocator = ctypes.WinDLL("ole32")
    allocator.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    try:
        return Path(ctypes.wstring_at(result))
    finally:
        allocator.CoTaskMemFree(result)


def show_in_file_manager(path: Path) -> None:
    """Open the file manager with ``path`` selected (its folder on other systems)."""
    if os.name == "nt":
        # Explorer needs /select,"path" verbatim; a list argument would quote the whole switch
        # ("/select,C:\a b\c") and Explorer then opens Documents instead of the file's folder.
        subprocess.Popen(f'explorer /select,"{Path(path).resolve()}"')
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path.parent)])
