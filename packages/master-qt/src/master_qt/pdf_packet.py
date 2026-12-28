"""Choose which saved PDFs the API combines into a document packet, from those it gathered."""

from dataclasses import replace
from pathlib import PurePosixPath

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QDialogButtonBox, QHBoxLayout, QMessageBox, QPushButton,
    QTextBrowser, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, ApiError, PacketSource, PacketSources

from .editing import button
from .flow_layout import flow_row
from .widgets import hint, tree


def choose_documents(
    parent: QWidget, title: str, client: ApiClient, sources: PacketSources,
) -> list[PacketSource]:
    """The documents the person checks, in packet order; empty if they cancel. Highlighted rows can
    be deleted from the document folder (to its recycle area) without leaving the dialog."""
    documents = list(sources.documents)
    if not documents:
        QMessageBox.warning(parent, title, "No PDFs found.\n" + "\n".join(sources.warnings))
        return []
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    dialog.resize(820, 520)
    layout = QVBoxLayout(dialog)
    if sources.warnings:
        warnings = QTextBrowser()
        warnings.setPlainText("\n".join(sources.warnings))
        warnings.setAccessibleName("Document warnings")
        warnings.setMaximumHeight(110)
        layout.addWidget(warnings)
    listing = tree((("name", "Documents", 600),), flat=False)
    listing.setHeaderHidden(True)
    listing.setAccessibleName("Documents by category")
    listing.header().setStretchLastSection(True)
    listing.setSortingEnabled(False)
    listing.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
    groups: dict[str, QTreeWidgetItem] = {}
    rows: list[tuple[PacketSource, QTreeWidgetItem]] = []
    count = hint()
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
    combine = buttons.addButton("Combine and Open", QDialogButtonBox.ButtonRole.AcceptRole)
    combine.setDefault(True)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)

    def checked() -> list[PacketSource]:
        return [doc for doc, row in rows if row.checkState(0) == Qt.CheckState.Checked]

    def highlighted() -> list[PacketSource]:
        return [doc for doc, row in rows if row.isSelected() and row.parent().isExpanded()]

    def update_delete() -> None:
        delete_selected.setEnabled(bool(highlighted()))

    def update_count() -> None:
        total = len(checked())
        count.setText(f"{total} of {len(rows)} PDFs checked")
        combine.setEnabled(total > 0)

    def populate(included: set[str] | None = None) -> None:
        expanded = {name for name, group in groups.items() if group.isExpanded()}
        by_category: dict[str, list[PacketSource]] = {}
        for document in documents:
            by_category.setdefault(document.category, []).append(document)
        with QSignalBlocker(listing):
            listing.clear()
            groups.clear()
            rows.clear()
            for name, files in by_category.items():
                group = QTreeWidgetItem(listing, [f"{name}  ({len(files)})"])
                group.setFlags(
                    Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsAutoTristate
                )
                font = group.font(0)
                font.setBold(True)
                group.setFont(0, font)
                groups[name] = group
                for document in files:
                    item = QTreeWidgetItem(group, [PurePosixPath(document.path).name])
                    item.setToolTip(0, document.path)
                    include = document.include if included is None else document.sha256 in included
                    item.setCheckState(0, Qt.CheckState.Checked if include else Qt.CheckState.Unchecked)
                    rows.append((document, item))
                group.setExpanded(name in expanded or len(by_category) == 1)
        update_count()
        update_delete()

    def set_checked(state: Qt.CheckState) -> None:
        with QSignalBlocker(listing):
            for group in groups.values():
                group.setCheckState(0, state)
        update_count()

    select_all = QPushButton("Select All")
    select_all.setObjectName("selectAll")
    select_all.clicked.connect(lambda: set_checked(Qt.CheckState.Checked))
    select_none = QPushButton("Select None")
    select_none.setObjectName("selectNone")
    select_none.clicked.connect(lambda: set_checked(Qt.CheckState.Unchecked))
    layout.addWidget(flow_row(
        select_all, select_none, button("Expand All", listing.expandAll), button("Collapse All", listing.collapseAll),
    ))
    layout.addWidget(listing, 1)
    listing.itemChanged.connect(update_count)
    listing.itemSelectionChanged.connect(update_delete)
    listing.itemCollapsed.connect(update_delete)
    listing.itemExpanded.connect(update_delete)
    actions = QHBoxLayout()
    delete_selected = QPushButton("Delete Selected Documents")
    delete_selected.setObjectName("deleteSelectedDocuments")
    delete_selected.setAutoDefault(False)
    delete_selected.setToolTip("Delete the highlighted files (kept 90 days in the recycle area), not the checked packet contents.")
    actions.addWidget(delete_selected)
    actions.addWidget(count, 1)
    actions.addWidget(buttons)
    layout.addLayout(actions)

    def remove_selected() -> None:
        targets = highlighted()
        if not targets:
            QMessageBox.information(dialog, title, "Highlight the document rows to delete first.")
            return
        if QMessageBox.question(
            dialog, "Delete Selected Documents",
            "Delete these files from the ERP document folder?\n\n"
            + "\n".join(document.path for document in targets)
            + "\n\nOnly the displayed copies will be deleted. Other identical copies remain."
            "\nThey are kept in the recycle area for 90 days. Inspection plans or records linked to these "
            "files may need repair.\nDatabase records are not deleted. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        try:
            for document in targets:
                if client.file_info(document.path).sha256 != document.sha256:
                    raise ApiError(
                        f"The file changed after gathering:\n{document.path}\nGather again before deleting."
                    )
        except (ApiError, OSError) as error:
            QMessageBox.critical(dialog, "Delete Documents", str(error))
            return

        included = {document.sha256 for document in checked()}
        deleted: set[str] = set()
        errors: list[str] = []
        for document in targets:
            try:
                client.delete_file(document.path)
                deleted.add(document.path)
            except (ApiError, OSError) as error:
                errors.append(f"{document.path}\n{error}")
        remaining: list[PacketSource] = []
        for document in documents:
            copies = tuple(path for path in document.copies if path not in deleted)
            if copies:
                remaining.append(replace(document, path=copies[0], copies=copies))
        documents[:] = remaining
        populate(included)
        if errors:
            QMessageBox.critical(
                dialog, "Delete Documents",
                f"Deleted {len(deleted)} file(s). Could not delete:\n\n" + "\n\n".join(errors),
            )

    delete_selected.clicked.connect(remove_selected)
    populate()
    try:
        return checked() if dialog.exec() else []
    finally:
        dialog.deleteLater()

