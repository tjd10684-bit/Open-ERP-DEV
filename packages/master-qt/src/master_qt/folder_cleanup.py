"""Document Management > Folder Cleanup: review retained deleted-part folders and older orphan candidates.

The API host scans its own document folder and applies `part_builder.folder_cleanup`'s rules (only
recorded part deletions may be deleted; orphans may only be renamed, or rebuilt as a blank part that
uses the folder again), checking each folder again before changing it. This screen only names folders
by their path in the document folder, so it works the same on a server workspace, where only the
Admin role may use it.
"""

from __future__ import annotations

from pathlib import PurePosixPath

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QDialogButtonBox, QFormLayout, QGroupBox, QInputDialog, QLabel, QLineEdit,
    QMessageBox, QPlainTextEdit, QPushButton, QSplitter, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, ApiError, CleanupFolder
from qms_common.documents import size_text

from .flow_layout import flow_row
from .requests import RequestOwner
from .widgets import hint, set_notice, tree

TITLE = "Folder Cleanup"
ORPHAN_PREFIX = "ORPHANED - "
COLUMNS = (("status", "Status", 158), ("path", "Folder", 230), ("deleted_at", "Part deleted (UTC)", 160),
           ("reason", "Reason / safeguards", 200))


def scan(client: ApiClient, *, acknowledge: bool = False) -> list[CleanupFolder]:
    """List candidates; opening the review also counts as this month's reminder acknowledgement."""
    candidates = client.cleanup_folders()
    if acknowledge:
        client.acknowledge_cleanup_reminder()
    return candidates


def apply(client: ApiClient, candidates: list[CleanupFolder], *, rename: bool):
    errors: list[str] = []
    completed = 0
    for candidate in candidates:
        try:
            if rename:
                client.flag_orphan_folder(candidate)
            else:
                client.delete_cleanup_folder(candidate)
            completed += 1
        except ApiError as error:
            errors.append(f"{candidate.path}\n{error}")
    return completed, errors, client.cleanup_folders()


def contents_text(candidate: CleanupFolder) -> str:
    """What a folder holds, as the host listed it."""
    lines = [candidate.path]
    if candidate.version:
        count = f"{candidate.file_count} file{'' if candidate.file_count == 1 else 's'}"
        lines.append(f"{count}, {size_text(candidate.size)}")
    else:
        lines.append("Contents unavailable.")
    if candidate.deleted_at:
        lines.append(f"Part deleted (UTC): {candidate.deleted_at}")
    if candidate.reason:
        lines.append(candidate.reason)
    if candidate.contents:
        lines += ["", *candidate.contents]
    if candidate.file_count > len(candidate.contents):
        lines.append(f"...and {candidate.file_count - len(candidate.contents)} more")
    return "\n".join(lines)


def rebuild_suggestion(path: str) -> tuple[str, str, str]:
    """The customer folder, Part # and revision a ``100 CUSTOMERS/<customer>/PARTS/<part #>/REV x``
    folder was named from; blank for any other layout."""
    parts = PurePosixPath(path).parts
    if len(parts) != 5 or parts[2] != "PARTS":
        return "", "", ""
    revision = parts[4].removeprefix(ORPHAN_PREFIX)
    return parts[1], parts[3], "" if revision == "NO REV" else revision.removeprefix("REV ")


class RebuildPartDialog(QDialog):
    """The Part # and revision of a blank part that takes an orphan folder back."""

    def __init__(self, parent: QWidget | None, candidate: CleanupFolder) -> None:
        super().__init__(parent)
        self.setWindowTitle("Rebuild Part")
        self.setMinimumWidth(520)
        customer, part_number, revision = rebuild_suggestion(candidate.path)
        form = QFormLayout(self)
        form.addRow(hint(
            "Saves a blank part build (no description, operations or costs) that uses this folder and "
            "its files again. A folder named ORPHANED - gets its old name back. Fill in the rest of the "
            "part in Part Builder afterwards."
        ))
        folder = QLabel(candidate.path)
        folder.setWordWrap(True)
        form.addRow("Folder", folder)
        form.addRow("Customer folder", QLabel(customer))
        self.part_number = QLineEdit(part_number)
        self.revision = QLineEdit(revision)
        form.addRow("Part # *", self.part_number)
        form.addRow("Revision", self.revision)
        form.addRow(hint(
            "The Part # and revision must give this folder's name. Characters a folder name cannot hold, "
            "such as /, show as - in the folder; type the real Part # here."
        ))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Rebuild Part")
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _accept(self) -> None:
        if not self.part_number.text().strip():
            QMessageBox.warning(self, "Rebuild Part", "Enter the Part #.")
            return
        self.accept()

    def values(self) -> tuple[str, str]:
        return self.part_number.text().strip(), self.revision.text().strip()


class FolderCleanup(RequestOwner, QWidget):
    reviewed = Signal()

    def __init__(self, client: ApiClient, *, writable: bool = True) -> None:
        super().__init__()
        self.client = client
        self.writable = writable
        self.candidates: list[CleanupFolder] = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 10, 0, 0)
        self.status = hint("Choose Refresh to review folders. Scanning does not change any files.")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        split = QSplitter(Qt.Orientation.Horizontal)
        split.setChildrenCollapsible(False)
        folders = QGroupBox("Folders to review")
        left = QVBoxLayout(folders)
        left.setContentsMargins(12, 20, 12, 12)
        self.table = tree(COLUMNS)
        self.table.setAccessibleName("Cleanup candidates")
        self.table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.table.header().setStretchLastSection(True)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.itemSelectionChanged.connect(self.show_contents)
        left.addWidget(self.table)
        split.addWidget(folders)
        details = QGroupBox("Folder Contents")
        right = QVBoxLayout(details)
        right.setContentsMargins(12, 20, 12, 12)
        self.contents = QPlainTextEdit()
        self.contents.setAccessibleName("Folder contents")
        self.contents.setReadOnly(True)
        self.contents.setPlaceholderText("Select one folder to see its contents.")
        right.addWidget(self.contents)
        split.addWidget(details)
        split.setSizes([620, 360])
        layout.addWidget(split, 1)
        actions = [QPushButton("Refresh", clicked=self.refresh)]
        for text, action in (
            ("Rename Orphans...", self.rename_selected), ("Rebuild Part...", self.rebuild_selected),
            ("Delete Selected...", self.delete_selected), ("Delete All Eligible...", self.delete_all),
        ):
            control = QPushButton(text, clicked=action)
            control.setEnabled(writable)
            actions.append(control)
        layout.addWidget(flow_row(*actions))

    def show_candidates(self, candidates: list[CleanupFolder]) -> None:
        self.candidates = candidates
        self.table.setSortingEnabled(False)
        self.table.clear()
        self.contents.clear()
        self.table.setColumnHidden(2, not any(candidate.deleted_at for candidate in candidates))
        for candidate in candidates:
            folder = candidate.path.removeprefix("100 CUSTOMERS/")
            item = QTreeWidgetItem([candidate.status, folder, candidate.deleted_at, candidate.reason])
            item.setData(0, Qt.ItemDataRole.UserRole, candidate.path)
            item.setToolTip(1, candidate.path)
            self.table.addTopLevelItem(item)
        self.table.setSortingEnabled(True)
        set_notice(self.status, (
            "Only folders marked Deleted part can be deleted. Check orphans before renaming or rebuilding; "
            "they may be manual archives." if candidates else "No folders to review."
        ))

    def selected(self) -> list[CleanupFolder]:
        chosen = {item.data(0, Qt.ItemDataRole.UserRole) for item in self.table.selectedItems()}
        return [candidate for candidate in self.candidates if candidate.path in chosen]

    def refresh(self, *, acknowledge: bool = True) -> None:
        if self.busy:
            return
        client = self.client
        acknowledge = acknowledge and self.writable
        set_notice(self.status, "Checking folders...")

        def loaded(candidates: list[CleanupFolder]) -> None:
            self.show_candidates(candidates)
            if acknowledge:
                self.reviewed.emit()

        def failed(error: Exception) -> None:
            self.show_candidates([])
            set_notice(self.status, f"Could not review folders: {error} Use Refresh to try again.", warning=True)

        self.launch(lambda: scan(client, acknowledge=acknowledge), loaded, failed, freeze=True)

    def show_contents(self) -> None:
        selected = self.selected()
        if len(selected) == 1:
            self.contents.setPlainText(contents_text(selected[0]))
        elif selected:
            self.contents.setPlainText(f"{len(selected)} folders selected. Select one to see its contents.")
        else:
            self.contents.clear()

    def delete_selected(self) -> None:
        selected = self.selected()
        if any(not candidate.eligible for candidate in selected):
            QMessageBox.critical(self, TITLE, "Orphan/review-only folders cannot be deleted here. "
                                              "Select only rows marked Deleted part.")
            return
        self._delete(selected)

    def delete_all(self) -> None:
        self._delete([candidate for candidate in self.candidates if candidate.eligible])

    def _delete(self, candidates: list[CleanupFolder]) -> None:
        if not candidates:
            QMessageBox.information(self, TITLE, "No eligible folders selected.")
            return
        answer, accepted = QInputDialog.getText(
            self, "Permanently Delete Folders",
            f"Permanently delete these {len(candidates)} folders and ALL their contents?\n\n"
            + "\n".join(candidate.path for candidate in candidates)
            + "\n\nThis affects the shared document folder on every computer. Files are NOT "
              "sent to the Recycle Bin, and database backups do NOT contain these files. "
              "Back up documents first and stop other users editing these folders during "
              "cleanup.\n\nType DELETE to confirm.",
            QLineEdit.EchoMode.Normal,
        )
        if accepted and answer == "DELETE":
            self._apply(candidates, rename=False)

    def rename_selected(self) -> None:
        candidates = self.selected()
        if not candidates or any(candidate.eligible or candidate.deleted_at for candidate in candidates):
            QMessageBox.information(self, TITLE, "Select only rows marked ORPHANED / review only to rename.")
            return
        if QMessageBox.question(
            self, "Flag Orphan Folders",
            "Add the searchable ORPHANED - prefix to these folder names?\n\n"
            + "\n".join(candidate.path for candidate in candidates)
            + "\n\nContents are retained. Untagged folders may be manual archives. "
              "Renaming can break external links; review the folders before proceeding.",
        ) == QMessageBox.StandardButton.Yes:
            self._apply(candidates, rename=True)

    def rebuild_selected(self) -> None:
        selected = self.selected()
        if len(selected) != 1 or selected[0].eligible or selected[0].deleted_at:
            QMessageBox.information(self, TITLE, "Select one row marked ORPHANED / review only to rebuild as a part.")
            return
        candidate = selected[0]
        dialog = RebuildPartDialog(self, candidate)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        part_number, revision = dialog.values()
        client = self.client

        def run() -> list[CleanupFolder]:
            client.rebuild_orphan_part(candidate, part_number, revision)
            return client.cleanup_folders()

        def done(refreshed: list[CleanupFolder]) -> None:
            self.show_candidates(refreshed)
            QMessageBox.information(
                self, TITLE, f"Rebuilt part {part_number} {f'rev {revision}' if revision else '(no revision)'}. "
                "Open it in Part Builder to fill in its details.",
            )

        self.launch(run, done, lambda error: QMessageBox.critical(self, TITLE, str(error)), freeze=True, queue=True)

    def _apply(self, candidates: list[CleanupFolder], *, rename: bool) -> None:
        client = self.client

        def done(outcome) -> None:
            completed, errors, refreshed = outcome
            self.show_candidates(refreshed)
            report = f"{'Renamed/flagged' if rename else 'Deleted'} {completed} of {len(candidates)} folders."
            if errors:
                QMessageBox.critical(
                    self, TITLE, report + "\n\nFolders not completed (a deletion may be partial "
                    "if a filesystem error occurred):\n\n" + "\n\n".join(errors),
                )
            else:
                QMessageBox.information(self, TITLE, report)

        self.launch(lambda: apply(client, candidates, rename=rename), done,
                    lambda error: QMessageBox.critical(self, TITLE, str(error)), freeze=True, queue=True)
