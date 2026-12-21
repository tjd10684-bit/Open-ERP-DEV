import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from master_qt import opening, user_guide
from master_qt.shell import MasterQtShell
from master_qt.user_guide import (
    CURRENT_COLORS, MATCH_COLORS, UserGuideDialog, open_guided_tour, show_user_guide,
)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def guide(tmp_path):
    lines = [f"Line {number}: general notes" for number in range(1, 301)]
    lines[9] = "Quote Builder saves quotes."
    lines[219] = "QUALITY BUILDER"
    lines[249] = "Every quote has a number."
    path = tmp_path / "user-guide.txt"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def search(dialog: UserGuideDialog, text: str) -> None:
    QTest.keyClicks(dialog.search, text)
    QTest.keyClick(dialog.search, Qt.Key.Key_Return)  # runs the pending search; lands on the first match


def highlights(dialog: UserGuideDialog) -> list[str]:
    return [selection.format.background().color().name() for selection in dialog.text.extraSelections()]


def first_visible_line(dialog: UserGuideDialog) -> str:
    return dialog.text.cursorForPosition(QPoint(4, 4)).block().text()


def test_help_menu_opens_the_shared_guide_and_tour(app, tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(opening, "open_local", lambda path: opened.append(path) or True)
    window = MasterQtShell(settings=QSettings(str(tmp_path / "help.ini"), QSettings.Format.IniFormat))
    try:
        actions = {action.text(): action for action in window.help_menu.actions()}
        actions["User Guide..."].trigger()
        dialog = window.findChild(UserGuideDialog)
        assert dialog is not None and dialog.isVisible()
        assert dialog.text.toPlainText().startswith("OPEN ERP USER GUIDE")
        dialog.close()
        actions["Guided Tour..."].trigger()
        assert opened == [user_guide.TOUR_PATH]
    finally:
        window.close()


def test_search_highlights_every_match_and_steps_both_ways(app, guide):
    dialog = show_user_guide(None, path=guide)
    try:
        search(dialog, "quote")
        assert dialog.isVisible()  # Enter stepped the search instead of pressing a dialog button
        assert len(dialog.matches) == 3 and dialog.match_label.text() == "1 of 3"
        assert highlights(dialog) == [CURRENT_COLORS[0], MATCH_COLORS[0], MATCH_COLORS[0]]
        QTest.keyClick(dialog.search, Qt.Key.Key_Return)
        assert dialog.match_label.text() == "2 of 3"
        QTest.keyClick(dialog.search, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
        dialog.previous_button.click()
        assert dialog.match_label.text() == "3 of 3"
        assert dialog.text.textCursor().block().text() == "Every quote has a number."
        current = dialog.text.cursorRect()
        assert dialog.text.viewport().height() / 4 < current.center().y() < dialog.text.viewport().height() * 3 / 4

        dialog.search.clear()
        search(dialog, "missing words")
        assert dialog.match_label.text() == "No matches" and not highlights(dialog)
        dialog.search.clear()
        dialog.refresh_matches()
        assert dialog.match_label.text() == "" and not highlights(dialog)
    finally:
        dialog.close()


def test_topic_opens_at_the_top_and_copy_all_keeps_the_guide_read_only(app, guide):
    dialog = show_user_guide(None, "QUALITY BUILDER", path=guide)
    assert first_visible_line(dialog) == "QUALITY BUILDER"
    assert dialog.text.isReadOnly()
    dialog.copy_all()
    assert QApplication.clipboard().text() == guide.read_text(encoding="utf-8")
    QTest.keyClick(dialog, Qt.Key.Key_Escape)
    assert not dialog.isVisible()


def test_missing_guide_topic_or_tour_reports_an_error(app, guide, tmp_path, monkeypatch):
    errors = []
    monkeypatch.setattr(QMessageBox, "critical", lambda _parent, title, text: errors.append((title, text)))
    assert show_user_guide(None, "NO SUCH TOPIC", path=guide) is None
    assert show_user_guide(None, path=tmp_path / "missing.txt") is None
    assert not open_guided_tour(None, tmp_path / "missing-tour.html")
    assert [title for title, _text in errors] == ["User Guide", "User Guide", "Guided Tour"]
    assert "'NO SUCH TOPIC' was not found" in errors[0][1]
    assert "missing-tour.html is missing" in errors[2][1]
