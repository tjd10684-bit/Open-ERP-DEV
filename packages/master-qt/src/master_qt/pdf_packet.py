"""Choose saved PDFs and a packet destination for Qt document workflows."""

from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QListWidget, QListWidgetItem,
    QMessageBox, QPushButton, QTextBrowser, QWidget,
)

from qms_common.document_gathering import GatheredDocuments
from qms_common.document_store import DocumentStoreError, file_sha256
from qms_common.pdf_packet import PdfDocument

from .editing import add_buttons


def choose_packet(
    parent: QWidget, title: str, found: GatheredDocuments, documents: list[PdfDocument], destination: Path,
) -> tuple[list[PdfDocument], Path] | None:
    if not documents:
        QMessageBox.warning(parent, title, "No PDFs found.\n" + "\n".join(found.warnings))
        return None
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    dialog.resize(720, 450)
    form = QFormLayout(dialog)
    if found.warnings:
        warnings = QTextBrowser()
        warnings.setPlainText("\n".join(found.warnings))
        form.addRow(warnings)
    listing = QListWidget()
    listing.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)

    def populate() -> None:
        listing.clear()
        for document in documents:
            path = document.path.resolve()
            item = QListWidgetItem(f"{found.categories.get(path, 'Other')}  |  {path.name}", listing)
            item.setToolTip(str(path))
            item.setCheckState(
                Qt.CheckState.Unchecked if path in found.initially_excluded_paths else Qt.CheckState.Checked
            )

    populate()
    form.addRow(listing)
    actions = QHBoxLayout()
    select_all = QPushButton("Select All")
    select_all.setObjectName("selectAll")
    select_none = QPushButton("Select None")
    select_none.setObjectName("selectNone")
    delete_selected = QPushButton("Delete Selected Documents")
    delete_selected.setObjectName("deleteSelectedDocuments")
    actions.addWidget(select_all)
    actions.addWidget(select_none)
    actions.addWidget(delete_selected)
    actions.addStretch()
    form.addRow(actions)

    def set_checked(include: bool) -> None:
        state = Qt.CheckState.Checked if include else Qt.CheckState.Unchecked
        for index in range(listing.count()):
            listing.item(index).setCheckState(state)

    select_all.clicked.connect(lambda: set_checked(True))
    select_none.clicked.connect(lambda: set_checked(False))

    def remove_selected() -> None:
        indexes = sorted({listing.row(item) for item in listing.selectedItems()})
        if not indexes:
            QMessageBox.information(dialog, title, "Highlight the document rows to delete first.")
            return
        targets = [documents[index] for index in indexes]
        paths = [document.path for document in targets]
        if QMessageBox.question(
            dialog, "Delete Selected Documents",
            "Permanently delete these files from disk?\n\n"
            + "\n".join(str(path) for path in paths)
            + "\n\nOnly the displayed copies will be deleted. Other identical copies remain."
            "\nThis cannot be undone. Inspection plans or records linked to these files may need repair."
            "\nDatabase records are not deleted. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        try:
            for document in targets:
                if file_sha256(document.path) != document.sha256:
                    raise DocumentStoreError(
                        f"The file changed after gathering:\n{document.path}\nGather again before deleting."
                    )
        except (OSError, RuntimeError, ValueError) as error:
            QMessageBox.critical(dialog, "Delete Documents", str(error))
            return

        included = {
            documents[index].sha256
            for index in range(listing.count())
            if listing.item(index).checkState() == Qt.CheckState.Checked
        }
        deleted: set[Path] = set()
        errors: list[str] = []
        for document in targets:
            try:
                document.path.unlink()
                deleted.add(document.path)
            except OSError as error:
                errors.append(f"{document.path}\n{error}")
        remaining: list[PdfDocument] = []
        for document in documents:
            copies = tuple(path for path in document.copies if path not in deleted)
            if copies:
                remaining.append(replace(document, path=copies[0], copies=copies))
        documents[:] = remaining
        populate()
        for index, document in enumerate(documents):
            if document.sha256 in included:
                listing.item(index).setCheckState(Qt.CheckState.Checked)
            else:
                listing.item(index).setCheckState(Qt.CheckState.Unchecked)
        if errors:
            QMessageBox.critical(
                dialog, "Delete Documents",
                f"Deleted {len(deleted)} file(s). Could not delete:\n\n" + "\n\n".join(errors),
            )

    delete_selected.clicked.connect(remove_selected)
    add_buttons(dialog, form)
    try:
        if not dialog.exec():
            return None
        selected = [doc for i, doc in enumerate(documents) if listing.item(i).checkState() == Qt.CheckState.Checked]
    finally:
        dialog.deleteLater()
    if not selected:
        QMessageBox.warning(parent, title, "Select at least one PDF.")
        return None
    target, _ = QFileDialog.getSaveFileName(parent, "Save Packet", str(destination), "PDF (*.pdf)")
    return (selected, Path(target)) if target else None
