"""Help > User Guide and Help > Guided Tour, reading the same bundled files as the Tk client."""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtGui import QColor, QTextCharFormat, QTextCursor, QTextDocument
from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton,
    QTextEdit, QVBoxLayout, QWidget,
)

from master_front_end.user_guide import TOUR_PATH
from qms_common.user_guide import GUIDE_PATH

from .opening import open_local_or_alert
from .widgets import hint

logger = logging.getLogger(__name__)

# The Tk viewer's highlight colors: every match, then the current one.
MATCH_COLORS = ("#8a6d1a", "#ffffff")
CURRENT_COLORS = ("#c25d1e", "#ffffff")
SEARCH_DELAY_MS = 200


def _highlight(colors: tuple[str, str]) -> QTextCharFormat:
    style = QTextCharFormat()
    style.setBackground(QColor(colors[0]))
    style.setForeground(QColor(colors[1]))
    return style


class UserGuideDialog(QDialog):
    """Read-only, searchable and copyable guide text."""

    def __init__(self, content: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Open ERP User Guide")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(780, 580)
        self.setMinimumSize(400, 300)
        self.content = content
        self.matches: list[QTextCursor] = []
        self.current = -1
        layout = QVBoxLayout(self)

        search_row = QHBoxLayout()
        search_row.addWidget(QLabel("Search:"))
        self.search = QLineEdit()
        self.search.setAccessibleName("Search the user guide")
        self.search.setClearButtonEnabled(True)
        self.search.installEventFilter(self)
        search_row.addWidget(self.search, 1)
        self.match_label = hint()
        self.match_label.setWordWrap(False)
        search_row.addWidget(self.match_label)
        self.previous_button = QPushButton("Previous")
        self.next_button = QPushButton("Next")
        search_row.addWidget(self.previous_button)
        search_row.addWidget(self.next_button)
        layout.addLayout(search_row)

        self.text = QPlainTextEdit()
        self.text.setAccessibleName("User guide")
        self.text.setReadOnly(True)
        self.text.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.text.setPlainText(content)
        layout.addWidget(self.text, 1)

        actions = QHBoxLayout()
        actions.addWidget(QLabel("Select text and press Ctrl+C to copy."))
        actions.addStretch(1)
        self.copy_button = QPushButton("Copy All")
        self.close_button = QPushButton("Close")
        actions.addWidget(self.copy_button)
        actions.addWidget(self.close_button)
        layout.addLayout(actions)

        # Enter in the search box steps through matches instead of pressing a dialog button.
        for button in (self.previous_button, self.next_button, self.copy_button, self.close_button):
            button.setAutoDefault(False)
        self.previous_button.clicked.connect(lambda: self.step(-1))
        self.next_button.clicked.connect(lambda: self.step(1))
        self.copy_button.clicked.connect(self.copy_all)
        self.close_button.clicked.connect(self.close)
        # A one-letter search highlights thousands of matches, so wait for a pause in typing.
        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.setInterval(SEARCH_DELAY_MS)
        self.search_timer.timeout.connect(self.refresh_matches)
        self.search.textChanged.connect(self.search_timer.start)
        self.search.setFocus()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self.search and event.type() == QEvent.Type.KeyPress and event.key() in (
            Qt.Key.Key_Return, Qt.Key.Key_Enter,
        ):
            self.step(-1 if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else 1)
            return True
        return super().eventFilter(watched, event)

    def refresh_matches(self) -> None:
        self.search_timer.stop()
        self.matches.clear()
        self.current = -1
        needle = self.search.text().strip()
        if needle:
            document = self.text.document()
            cursor = document.find(needle, 0)
            while not cursor.isNull():
                self.matches.append(cursor)
                cursor = document.find(needle, cursor)
        if not needle:
            self.match_label.setText("")
        elif not self.matches:
            self.match_label.setText("No matches")
        self._paint()
        if self.matches:
            self.show_match(0)

    def show_match(self, index: int) -> None:
        self.current = index
        caret = self._caret(self.matches[index].selectionStart())
        # Like Tk's see(): leave a visible match where it is, otherwise bring it to the middle.
        visible = self.text.viewport().rect().contains(self.text.cursorRect(caret))
        self.text.setTextCursor(caret)
        if not visible:
            self.text.centerCursor()
        self.match_label.setText(f"{index + 1} of {len(self.matches)}")
        self._paint()

    def step(self, delta: int) -> None:
        if self.search_timer.isActive():
            # The pending search lands on its first match; that is this step.
            self.refresh_matches()
        elif self.matches:
            self.show_match((self.current + delta) % len(self.matches))

    def jump_to(self, topic: str) -> bool:
        """Put the first exact occurrence of ``topic`` at the top of the view."""
        found = self.text.document().find(topic, 0, QTextDocument.FindFlag.FindCaseSensitively)
        if found.isNull():
            return False
        # Scrolling from the end makes ensureCursorVisible stop with the topic on the first line.
        self.text.moveCursor(QTextCursor.MoveOperation.End)
        self.text.ensureCursorVisible()
        self.text.setTextCursor(self._caret(found.selectionStart()))
        self.text.ensureCursorVisible()
        return True

    def copy_all(self) -> None:
        QApplication.clipboard().setText(self.content)

    def _caret(self, position: int) -> QTextCursor:
        caret = QTextCursor(self.text.document())
        caret.setPosition(position)
        return caret

    def _paint(self) -> None:
        selections = []
        for index, match in enumerate(self.matches):
            selection = QTextEdit.ExtraSelection()
            selection.cursor = match
            selection.format = _highlight(CURRENT_COLORS if index == self.current else MATCH_COLORS)
            selections.append(selection)
        self.text.setExtraSelections(selections)


def show_user_guide(parent: QWidget, topic: str = "", path: Path = GUIDE_PATH) -> UserGuideDialog | None:
    """Open the guide beside the window, optionally at ``topic``; report a missing guide or topic."""
    try:
        content = path.read_text(encoding="utf-8")
        if topic and topic not in content:
            raise ValueError(f"The help topic {topic!r} was not found.")
    except (OSError, ValueError) as error:
        logger.error("Could not open user guide: %s", error)
        QMessageBox.critical(parent, "User Guide", f"Could not open the user guide:\n{error}")
        return None
    dialog = UserGuideDialog(content, parent)
    dialog.show()
    if topic:
        dialog.jump_to(topic)
    return dialog


def open_guided_tour(parent: QWidget, path: Path = TOUR_PATH) -> bool:
    """Open the bundled picture tour in the default web browser."""
    if not path.is_file():
        logger.error("Could not open guided tour: %s is missing.", path)
        QMessageBox.critical(parent, "Guided Tour", f"Could not open the guided tour:\n{path} is missing.")
        return False
    return open_local_or_alert(parent, "Guided Tour", path, "the guided tour")
