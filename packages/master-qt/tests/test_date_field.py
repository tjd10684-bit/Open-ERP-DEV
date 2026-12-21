import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QDate, Qt
from PySide6.QtGui import QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QPushButton, QWidget

from master_qt.date_field import DateField, date_input_dialog, parse_iso_date
from master_qt.editing import edit_fields
from qms_common.theme import DARK, PALETTES


def app():
    return QApplication.instance() or QApplication([])


def test_iso_date_parser_accepts_the_tk_date_formats():
    assert parse_iso_date("2026-12-19") == QDate(2026, 12, 19)
    assert parse_iso_date(" 2026/1/5 ") == QDate(2026, 1, 5)
    assert parse_iso_date("2026.01.05") == QDate(2026, 1, 5)
    assert not parse_iso_date("2026-02-30").isValid()


def test_date_field_normalizes_input_and_supports_spin_keys():
    app()
    field = DateField("2026/1/5")
    field.editingFinished.emit()
    assert field.text() == "2026-01-05"
    QTest.keyClick(field, Qt.Key.Key_Up)
    assert field.text() == "2026-01-06"
    field.clear()
    QTest.keyClick(field, Qt.Key.Key_Up)
    assert field.text() == QDate.currentDate().toString("yyyy-MM-dd")


def test_calendar_popup_selects_and_clears_date():
    app()
    field = DateField()
    field.show()
    field.open_calendar()
    popup = field._popup
    assert popup is not None
    assert popup.calendar.firstDayOfWeek() == Qt.DayOfWeek.Sunday
    assert popup.calendar.verticalHeaderFormat().name == "NoVerticalHeader"
    popup.calendar.activated.emit(QDate(2027, 1, 12))
    assert field.text() == "2027-01-12"

    field.open_calendar()
    popup = field._popup
    assert popup is not None
    clear = next(button for button in popup.findChildren(QPushButton) if button.text() == "Clear")
    clear.click()
    assert field.text() == ""


def test_calendar_popup_uses_the_selected_palette():
    app()
    field = DateField()
    palette = field.palette()
    palette.setColor(QPalette.ColorRole.Window, "#171717")
    field.setPalette(palette)
    field.open_calendar()
    popup = field._popup
    assert popup is not None
    expected = PALETTES[DARK]
    assert popup.calendar.headerTextFormat().background().color().name() == expected["heading"]
    assert popup.calendar.dateTextFormat(QDate.currentDate()).foreground().color().name() == expected["select_bg"]
    popup.close()


def test_date_input_dialog_returns_normalized_iso_or_none(monkeypatch):
    app()

    def accept_with_value(dialog):
        dialog.findChild(DateField).setText("2027/1/5")
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", accept_with_value)
    assert date_input_dialog(QWidget(), "Choose Due Date") == "2027-01-05"

    monkeypatch.setattr(QDialog, "exec", lambda _dialog: QDialog.DialogCode.Rejected)
    assert date_input_dialog(QWidget(), "Choose Due Date") is None


def test_shared_edit_fields_can_opt_into_date_fields(monkeypatch):
    app()

    def accept_with_value(dialog):
        field = dialog.findChild(DateField)
        assert field is not None
        field.setText("2027/1/5")
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", accept_with_value)
    assert edit_fields(
        QWidget(), "Edit Period", {"Start date": "2027-01-01", "Notes": ""},
        date_fields={"Start date"},
    ) == ["2027-01-05", ""]
