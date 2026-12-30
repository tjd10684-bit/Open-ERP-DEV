"""The administrators' sign-in message about desktops newer than the server (HANDOFF item 11).

The server refuses a desktop newer than it, and after a right password notes which version tried and who.
Setup administrators see those versions when they sign in, beside the backup check: Plan Update closes
the message until their next sign-in, and Skip This Version stops it for that version and older ones,
for every administrator. Updating the server so it accepts them clears the message by itself.
"""

from __future__ import annotations

import logging

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QTreeWidgetItem, QVBoxLayout, QWidget

from erp_api.client import ApiClient, NewerClientAttempt

from .requests import RequestOwner
from .server_accounts import message, when
from .widgets import bold, hint, set_notice, tree

TITLE = "Newer Open ERP Desktops"
logger = logging.getLogger(__name__)


class NewerDesktopsNotice(RequestOwner, QDialog):
    """Shown only when the server refused desktops newer than it that no administrator skipped."""

    def __init__(self, parent: QWidget, client: ApiClient) -> None:
        super().__init__(parent)
        self.client = client
        self.attempts: list[NewerClientAttempt] = []
        self.setWindowTitle(TITLE)
        self.resize(560, 340)
        layout = QVBoxLayout(self)
        self.summary = bold(hint(), 12)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.summary)
        layout.addWidget(hint(
            "These people signed in with a version of Open ERP that is newer than this server, so the server "
            "turned them away. Open ERP offered each of them the version that matches this server, so they can "
            "keep working. Update the server to let the newer version in."
        ))
        self.attempt_list = tree((
            ("version", "Version", 90), ("who", "Who", 150), ("tries", "Tries", 60), ("last", "Last try", 140),
        ))
        self.attempt_list.setAccessibleName("Newer desktop versions that tried to sign in")
        self.attempt_list.setSortingEnabled(False)
        layout.addWidget(self.attempt_list, 1)
        self.choice_help = hint()
        layout.addWidget(self.choice_help)
        buttons = QDialogButtonBox()
        self.skip_button = buttons.addButton("Skip This Version", QDialogButtonBox.ButtonRole.ActionRole)
        self.skip_button.setAutoDefault(False)
        self.skip_button.clicked.connect(self.skip)
        self.plan_button = buttons.addButton("Plan Update", QDialogButtonBox.ButtonRole.RejectRole)
        self.plan_button.setToolTip("Close this message. It shows again at your next sign-in until the server "
                                    "is updated.")
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @property
    def newest(self) -> str | None:
        return self.attempts[0].release if self.attempts else None

    def check(self) -> None:
        """Ask the server quietly; the message opens only when there is something to show."""
        self.launch(self.client.newer_clients, self._loaded, self._failed)

    def _loaded(self, attempts: list[NewerClientAttempt]) -> None:
        self.attempts = attempts
        if not attempts:
            return
        set_notice(self.summary, f"Open ERP {self.newest} needs a newer server", warning=True)
        self.attempt_list.clear()
        for attempt in attempts:
            self.attempt_list.addTopLevelItem(QTreeWidgetItem([
                attempt.release, attempt.username, str(attempt.attempts), when(attempt.last_seen),
            ]))
        self.skip_button.setToolTip(f"Stop showing Open ERP {self.newest} and older versions to every "
                                    "administrator.")
        self.choice_help.setText(
            "Plan Update closes this message until your next sign-in. Skip This Version stops it for "
            f"Open ERP {self.newest} and older versions; a later version shows a new message."
        )
        self.skip_button.setEnabled(True)
        self.show()

    def _failed(self, error: Exception) -> None:
        # Not worth interrupting sign-in: the next sign-in asks again.
        if not self.isVisible():
            logger.warning("Could not check for newer desktop versions: %s", error)
            return
        set_notice(self.summary, message(error), warning=True)
        self.skip_button.setEnabled(True)

    def skip(self) -> None:
        release = self.newest
        if release is not None:
            self.skip_button.setEnabled(False)
            self.launch(lambda: self.client.skip_newer_release(release), lambda _result: self.accept(), self._failed)
