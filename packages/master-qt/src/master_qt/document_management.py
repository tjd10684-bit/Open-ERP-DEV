"""One workspace for the document folder, inbox and monthly cleanup review."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QLabel, QTabWidget, QVBoxLayout, QWidget

from erp_api.access import (
    ADMIN_PERMISSION, CHANGES_PERMISSION, INBOX_NEEDS_SCREENS, INBOX_SCREENS, PRICES_PERMISSION, Access,
)
from erp_api.client import ApiClient

from . import document_inbox, folder_cleanup
from .document_folder import DocumentFolderBar
from .widgets import hint


class DocumentManagementPage(QWidget):
    def __init__(
        self, client: ApiClient, access: Access, database: str, database_path: Path | None, *, server: bool,
    ) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        layout.addWidget(QLabel("Document Management", objectName="pageTitle"))
        self.folder = DocumentFolderBar(client, database, database_path, server=server)
        layout.addWidget(self.folder)
        self.folder.checked.connect(self._folder_checked)

        writable = not server or access.allows(CHANGES_PERMISSION)
        can_file = not server or (
            access.allows(PRICES_PERMISSION) and all(access.module_allowed(screen) for screen in INBOX_SCREENS)
        )
        can_review = not server or access.allows(ADMIN_PERMISSION)
        self.inbox = document_inbox.DocumentInbox(client, local=not server, writable=writable) if can_file else None
        self.cleanup = folder_cleanup.FolderCleanup(client, writable=writable) if can_review else None
        self.tabs = QTabWidget()
        self.tabs.tabBar().setObjectName("documentTabs")
        self.tabs.addTab(self.inbox or QWidget(), document_inbox.TITLE)
        self.tabs.addTab(self.cleanup or QWidget(), folder_cleanup.TITLE)
        if self.inbox is not None:
            self.inbox.title_changed.connect(lambda title: self.tabs.setTabText(0, title))
        else:
            self.tabs.setTabEnabled(0, False)
            self.tabs.setTabToolTip(0, f"{INBOX_NEEDS_SCREENS} Prices and contact details are required.")
        if self.cleanup is None:
            self.tabs.setTabEnabled(1, False)
            self.tabs.setTabToolTip(1, "Folder Cleanup needs a role with Users & Permissions.")
        layout.addWidget(self.tabs, 1)
        if not can_file and not can_review:
            self.tabs.hide()
            layout.addWidget(hint("Document Inbox and Folder Cleanup are not available with your role."))
            layout.addStretch()
        self._review_requested = False
        self.tabs.currentChanged.connect(self._tab_selected)
        self.refresh()

    @property
    def busy(self) -> bool:
        return any(panel.busy for panel in (self.folder, self.inbox, self.cleanup) if panel is not None)

    def refresh(self) -> None:
        if not self.busy:
            self.tabs.setEnabled(False)
            self.folder.refresh()

    def _folder_checked(self, available: bool) -> None:
        self.tabs.setEnabled(available)
        if available:
            self._refresh_current()
        else:
            self._review_requested = False

    def _tab_selected(self) -> None:
        self._review_requested = self.tabs.currentWidget() is self.cleanup
        if self.tabs.isEnabled():
            self._refresh_current()

    def _refresh_current(self) -> None:
        if self.inbox is not None and self.tabs.currentWidget() is self.inbox:
            self.inbox.refresh()
        # Without Inbox access, Qt selects Cleanup automatically. Wait for Refresh or the reminder.
        elif self.cleanup is not None and (self._review_requested or self.inbox is not None):
            self.cleanup.refresh(acknowledge=self._review_requested)
        self._review_requested = False

    def review_cleanup(self) -> None:
        """A reminder can open the review while the initial folder check is still running."""
        if self.cleanup is not None:
            if self.tabs.currentWidget() is self.cleanup:
                self._tab_selected()
            else:
                self.tabs.setCurrentWidget(self.cleanup)
