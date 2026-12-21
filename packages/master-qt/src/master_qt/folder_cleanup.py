"""Database > Folder Cleanup: review retained deleted-part folders and older orphan candidates.

The rules are `part_builder.folder_cleanup`'s (only recorded part deletions may be deleted; orphans may
only be renamed), called inside `api_context` so the workspace's records decide what is eligible.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QInputDialog, QLineEdit, QMessageBox, QPushButton, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient
from part_builder import folder_cleanup as cleanup
from qms_common.document_cleanup import acknowledge_reminder

from .opening import open_local_or_alert
from .requests import RequestOwner, api_context
from .widgets import hint, tree

TITLE = "Folder Cleanup"
COLUMNS = (("status", "Status", 170), ("path", "Folder", 460), ("deleted_at", "Part deleted (UTC)", 170),
           ("reason", "Reason / safeguards", 350))


def scan(client: ApiClient, root: Path, *, acknowledge: bool = False) -> list[cleanup.CleanupCandidate]:
    """List candidates; opening the review also counts as this month's reminder acknowledgement."""
    with api_context(client):
        candidates = cleanup.scan(root)
        if acknowledge:
            acknowledge_reminder(cleanup.root_identity(root))
        return candidates


def apply(client: ApiClient, root: Path, candidates: list[cleanup.CleanupCandidate], *, rename: bool):
    errors: list[str] = []
    completed = 0
    with api_context(client):
        for candidate in candidates:
            try:
                if rename:
                    cleanup.rename_orphan(root, candidate)
                else:
                    cleanup.delete_folder(root, candidate)
                completed += 1
            except (OSError, RuntimeError, ValueError) as error:
                errors.append(f"{candidate.path}\n{error}")
        return completed, errors, cleanup.scan(root)


class FolderCleanupDialog(RequestOwner, QDialog):
    def __init__(
        self, parent: QWidget, client: ApiClient, root: Path, candidates: list[cleanup.CleanupCandidate],
    ) -> None:
        super().__init__(parent)
        self.client = client
        self.root = root.resolve()
        self.candidates = candidates
        self.setWindowTitle(TITLE)
        self.resize(1100, 650)
        self.setMinimumSize(850, 450)
        layout = QVBoxLayout(self)
        layout.addWidget(hint(
            "Review retained folders before deleting. Only recorded Open ERP part deletions "
            "are eligible. Older orphan candidates are rename-only; untagged folders may "
            "be manual archives. No folders are changed by scanning."
        ))
        self.table = tree(COLUMNS)
        self.table.setAccessibleName("Cleanup candidates")
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        layout.addWidget(self.table, 1)
        actions = QHBoxLayout()
        for text, action in (
            ("Refresh", self.refresh), ("Open Folder", self.open_selected),
            ("Rename Orphans...", self.rename_selected), ("Delete Selected...", self.delete_selected),
            ("Delete All Eligible...", self.delete_all), ("Close", self.reject),
        ):
            control = QPushButton(text)
            control.setAutoDefault(False)
            control.clicked.connect(lambda _checked=False, run=action: run())
            actions.addWidget(control)
        actions.addStretch(1)
        layout.addLayout(actions)
        self.show_candidates(candidates)

    def show_candidates(self, candidates: list[cleanup.CleanupCandidate]) -> None:
        self.candidates = candidates
        self.table.setSortingEnabled(False)
        self.table.clear()
        for candidate in candidates:
            item = QTreeWidgetItem([
                candidate.status, str(candidate.path.relative_to(self.root)), candidate.deleted_at, candidate.reason,
            ])
            item.setData(0, Qt.ItemDataRole.UserRole, str(candidate.path))
            self.table.addTopLevelItem(item)
        self.table.setSortingEnabled(True)

    def selected(self) -> list[cleanup.CleanupCandidate]:
        chosen = {item.data(0, Qt.ItemDataRole.UserRole) for item in self.table.selectedItems()}
        return [candidate for candidate in self.candidates if str(candidate.path) in chosen]

    def refresh(self) -> None:
        client, root = self.client, self.root
        self.launch(lambda: scan(client, root), self.show_candidates,
                    lambda error: QMessageBox.critical(self, TITLE, str(error)), freeze=True, queue=True)

    def open_selected(self) -> None:
        selected = self.selected()
        if len(selected) != 1:
            QMessageBox.information(self, TITLE, "Select one folder to open.")
            return
        open_local_or_alert(self, TITLE, selected[0].path, "the folder")

    def delete_selected(self) -> None:
        selected = self.selected()
        if any(not candidate.eligible for candidate in selected):
            QMessageBox.critical(self, TITLE, "Orphan/review-only folders cannot be deleted here. "
                                              "Select only rows marked Deleted part.")
            return
        self._delete(selected)

    def delete_all(self) -> None:
        self._delete([candidate for candidate in self.candidates if candidate.eligible])

    def _delete(self, candidates: list[cleanup.CleanupCandidate]) -> None:
        if not candidates:
            QMessageBox.information(self, TITLE, "No eligible folders selected.")
            return
        answer, accepted = QInputDialog.getText(
            self, "Permanently Delete Folders",
            f"Permanently delete these {len(candidates)} folders and ALL their contents?\n\n"
            + "\n".join(str(candidate.path) for candidate in candidates)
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
        if not candidates or any(candidate.eligible for candidate in candidates):
            QMessageBox.information(self, TITLE, "Select only orphan/review-only folders to rename.")
            return
        if QMessageBox.question(
            self, "Flag Orphan Folders",
            "Add the searchable ORPHANED - prefix to these folder names?\n\n"
            + "\n".join(str(candidate.path) for candidate in candidates)
            + "\n\nContents are retained. Untagged folders may be manual archives. "
              "Renaming can break external links; review the folders before proceeding.",
        ) == QMessageBox.StandardButton.Yes:
            self._apply(candidates, rename=True)

    def _apply(self, candidates: list[cleanup.CleanupCandidate], *, rename: bool) -> None:
        client, root = self.client, self.root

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

        self.launch(lambda: apply(client, root, candidates, rename=rename), done,
                    lambda error: QMessageBox.critical(self, TITLE, str(error)), freeze=True, queue=True)

    def reject(self) -> None:
        if not self.busy:
            super().reject()
