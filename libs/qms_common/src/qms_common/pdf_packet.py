"""Select/combine unique PDFs and explicitly confirm deletion of unwanted source files."""

from __future__ import annotations

import hashlib
import os
import tempfile
import tkinter as tk
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from tkinter import messagebox, ttk

import fitz

from .document_store import DocumentStoreError, ensure_folder, file_sha256, publish_new_version
from .documents import open_file
from .generated_files import complete_generated_files, confirm_generated_replacement, generated_destination
from .gui_helpers import center_window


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
        # Publish beside the destination only after every source has been read.
        descriptor, name = tempfile.mkstemp(prefix=".open-erp-packet-", suffix=".pdf", dir=target.parent)
        os.close(descriptor)
        temporary = Path(name)
        try:
            packet.save(temporary, garbage=4, deflate=True)
            if keep_versions:
                return publish_new_version(temporary, target)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    return target


class PdfPacketDialog:
    def __init__(
        self, parent: tk.Misc, documents: list[PdfDocument], *, initialdir: Path,
        filename: str, warnings: Iterable[str] = (), before_output: Callable[[], None] | None = None,
        non_deletable_paths: Iterable[Path] = (),
        categories: Mapping[Path, str] | None = None,
        initially_excluded_paths: Iterable[Path] = (),
    ) -> None:
        self.documents = documents
        self.initialdir = initialdir
        self.filename = filename
        self.before_output = before_output
        self.categories = categories
        excluded = {Path(path).resolve() for path in initially_excluded_paths}
        self.non_deletable_paths = {Path(path).resolve() for path in non_deletable_paths}
        self._deleting = False
        self.selected = {index for index, document in enumerate(documents) if document.path.resolve() not in excluded}
        self._show_other_po_documents = tk.BooleanVar(value=False)
        self.window = tk.Toplevel(parent)
        self.window.title("Gather Documents")
        self.window.transient(parent)
        self.window.geometry("1000x560")
        self.window.minsize(680, 400)
        frame = ttk.Frame(self.window, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(
            frame, text="Choose PDFs for the combined document. Click a checkbox to include or exclude a file.\n"
            "Identical copies appear once. Combining leaves originals unchanged.\n"
            "Delete Selected Documents removes highlighted rows' displayed files, not checked packet items.",
        ).pack(anchor=tk.W, pady=(0, 10))
        issues = list(warnings)
        if issues:
            messagebox.showwarning(
                "Gather Documents - Review Warnings",
                "Review these document or calibration warnings before completing the packet:\n\n"
                + "\n\n".join(issues),
                parent=self.window,
            )
        self._has_other_po_documents = bool(categories and any(
            category.startswith("Other PO Documents") for category in categories.values()
        ))
        if self._has_other_po_documents:
            ttk.Checkbutton(
                frame, text="Show documents from other POs", variable=self._show_other_po_documents,
                command=self._populate_documents,
            ).pack(anchor=tk.W, pady=(0, 6))
        table = ttk.Frame(frame)
        table.pack(fill=tk.BOTH, expand=True)
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(
            table, columns=("include", "name", "location", "copies"),
            show="tree headings" if categories is not None else "headings", selectmode="extended",
        )
        self.tree.heading("#0", text="Category")
        self.tree.column("#0", width=190, stretch=False)
        for column, title, width in (
            ("include", "Include", 65), ("name", "Document", 280),
            ("location", "Location", 480), ("copies", "Copies", 65),
        ):
            self.tree.heading(column, text=title)
            self.tree.column(column, width=width, stretch=column == "location")
        self.tree.grid(row=0, column=0, sticky="nsew")
        vertical = ttk.Scrollbar(table, orient=tk.VERTICAL, command=self.tree.yview)
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(table, orient=tk.HORIZONTAL, command=self.tree.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        self.tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self._populate_documents()
        self.tree.bind("<Button-1>", self._click)
        self.tree.bind("<space>", self._toggle_focused)
        self.tree.bind("<Double-1>", lambda _event: self.preview())
        actions = ttk.Frame(frame)
        actions.pack(fill=tk.X, pady=(12, 0))
        ttk.Button(actions, text="Select Visible", command=lambda: self._select_all(True)).pack(side=tk.LEFT)
        ttk.Button(actions, text="Select None", command=lambda: self._select_all(False)).pack(side=tk.LEFT, padx=8)
        ttk.Button(actions, text="Open Selected PDF", command=self.preview).pack(side=tk.LEFT)
        self.delete_button = ttk.Button(actions, text="Delete Selected Documents", command=self.delete_selected)
        self.delete_button.pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(actions, text="Close", command=self.window.destroy).pack(side=tk.RIGHT)
        ttk.Button(actions, text="Combine and Open...", command=self.save).pack(side=tk.RIGHT, padx=8)
        self.count_var = tk.StringVar(self.window)
        ttk.Label(frame, textvariable=self.count_var).pack(anchor=tk.W, pady=(8, 0))
        self._update_count()
        self.window.bind("<Escape>", lambda _event: self.window.destroy())
        center_window(self.window, parent)

    def show(self) -> None:
        self.window.grab_set()
        self.window.wait_window()

    def _update_count(self) -> None:
        hidden = sum(not self._document_visible(document) for document in self.documents)
        suffix = f"; {hidden} other-PO PDFs hidden" if hidden else ""
        self.count_var.set(f"{len(self.selected)} of {len(self.documents)} unique PDFs selected{suffix}.")

    def _document_visible(self, document: PdfDocument) -> bool:
        category = (
            self.categories.get(document.path.resolve(), self.categories.get(document.path, ""))
            if self.categories else ""
        )
        return self._show_other_po_documents.get() or not category.startswith("Other PO Documents")

    def _visible_indexes(self) -> list[int]:
        return [index for index, document in enumerate(self.documents) if self._document_visible(document)]

    def _populate_documents(self) -> None:
        self.tree.delete(*self.tree.get_children())
        groups: dict[str, str] = {}
        for index in self._visible_indexes():
            document = self.documents[index]
            parent = ""
            if self.categories is not None:
                category = self.categories.get(document.path, "Other Documents")
                if category not in groups:
                    groups[category] = self.tree.insert(
                        "", tk.END, iid=f"group-{len(groups)}", text=category, open=True,
                    )
                parent = groups[category]
            self.tree.insert(parent, tk.END, iid=str(index), values=(
                "[x]" if index in self.selected else "[ ]", document.path.name,
                str(document.path.parent), len(document.copies),
            ))

    def _toggle(self, index: int) -> None:
        if index in self.selected:
            self.selected.remove(index)
        else:
            self.selected.add(index)
        self.tree.set(str(index), "include", "[x]" if index in self.selected else "[ ]")
        self._update_count()

    def _click(self, event: tk.Event) -> None:
        row = self.tree.identify_row(event.y)
        if row.isdecimal() and self.tree.identify_column(event.x) == "#1":
            self._toggle(int(row))

    def _toggle_focused(self, _event: tk.Event) -> str:
        row = self.tree.focus()
        if row.isdecimal():
            self._toggle(int(row))
        return "break"

    def _select_all(self, include: bool) -> None:
        if include:
            self.selected.update(self._visible_indexes())
        else:
            self.selected.clear()
        for index in self._visible_indexes():
            self.tree.set(str(index), "include", "[x]" if index in self.selected else "[ ]")
        self._update_count()

    def preview(self) -> None:
        rows = [row for row in self.tree.selection() if row.isdecimal()]
        if not rows:
            messagebox.showinfo("Open PDF", "Select a document row first.", parent=self.window)
            return
        try:
            if self.before_output is not None:
                self.before_output()
            open_file(self.documents[int(rows[0])].path)
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Open PDF", str(error), parent=self.window)

    def delete_selected(self) -> None:
        if self._deleting:
            return
        rows = [row for row in self.tree.selection() if row.isdecimal()]
        if not rows:
            messagebox.showinfo("Delete Documents", "Highlight the document rows to delete first.", parent=self.window)
            return
        indexes = sorted(int(row) for row in rows)
        documents = [self.documents[index] for index in indexes]
        if any(document.path in self.non_deletable_paths for document in documents):
            messagebox.showerror(
                "Delete Documents", "The selection contains a freshly generated report, not a saved attachment."
                "\nExclude it from the packet using its checkbox instead.", parent=self.window,
            )
            return
        self._deleting = True
        self.delete_button.configure(state="disabled")
        try:
            if not messagebox.askyesno(
                "Delete Selected Documents",
                "Permanently delete these files from disk?\n\n"
                + "\n".join(str(document.path) for document in documents)
                + "\n\nOnly the displayed copies will be deleted. Other identical copies remain."
                "\nThis cannot be undone. Inspection plans or records linked to these files may need repair."
                "\nDatabase records are not deleted. Continue?",
                icon="warning", default="no", parent=self.window,
            ):
                return
            # Validate the whole selection after confirmation before removing any files.
            for document in documents:
                if file_sha256(document.path) != document.sha256:
                    raise DocumentStoreError(f"The file changed after gathering:\n{document.path}\nGather again before deleting.")
            deleted = set()
            errors = []
            for document in documents:
                try:
                    document.path.unlink()
                    deleted.add(document.path)
                except OSError as error:
                    errors.append(f"{document.path}\n{error}")
            remaining = []
            included = set()
            for index, document in enumerate(self.documents):
                copies = tuple(path for path in document.copies if path not in deleted)
                if not copies:
                    continue
                if index in self.selected:
                    included.add(len(remaining))
                remaining.append(replace(document, path=copies[0], copies=copies))
            self.documents = remaining
            self.selected = included
            self._populate_documents()
            self._update_count()
            if errors:
                messagebox.showerror(
                    "Delete Documents", f"Deleted {len(deleted)} file(s). Could not delete:\n\n"
                    + "\n\n".join(errors), parent=self.window,
                )
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Delete Documents", str(error), parent=self.window)
        finally:
            self._deleting = False
            self.delete_button.configure(state="normal")

    def save(self) -> None:
        if not self.selected:
            messagebox.showinfo("Gather Documents", "Select at least one PDF.", parent=self.window)
            return
        try:
            if self.before_output is not None:
                self.before_output()
            result = generated_destination(
                self.window, "Save Combined Documents",
                lambda root: ensure_folder(root, self.initialdir.resolve().relative_to(root).as_posix()),
                self.filename, extension=".pdf", filetypes=[("PDF Document", "*.pdf")],
            )
            if result is None:
                return
            destination, managed = result
            if not confirm_generated_replacement(self.window, "Replace Document Packet", [destination]):
                return
            if self.before_output is not None:
                self.before_output()
            target = combine_pdfs(
                (self.documents[index] for index in sorted(self.selected)), destination,
                protected_paths=(path for document in self.documents for path in document.copies),
            )
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Combine Documents", str(error), parent=self.window)
            return
        complete_generated_files(
            self.window, "Combined Documents", [target], downloads_subfolder="Open ERP - Document Packets",
            erp_message=("ERP copy saved in the record's Document Packets folder." if managed else
                         f"Saved at the chosen location (not an ERP copy):\n{target}"),
            details="Only the combined packet is copied. Its source documents remain unchanged.",
            open_output=True,
        )
