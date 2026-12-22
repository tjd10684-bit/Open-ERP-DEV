import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDoubleSpinBox, QLineEdit, QScrollArea, QVBoxLayout, QWidget,
)

from master_qt.wheel_guard import install_wheel_guard


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def turn_wheel_down(widget):
    # Sent through the window like a real mouse, so Qt focuses and propagates it as it would for a user.
    window = widget.window()
    position = widget.mapTo(window, widget.rect().center())
    QTest.wheelEvent(window.windowHandle(), QPointF(position), QPoint(0, -120))
    QApplication.processEvents()


def focus(app, widget):
    widget.window().activateWindow()
    widget.setFocus()
    deadline = time.monotonic() + 5
    while not widget.hasFocus() and time.monotonic() < deadline:
        app.processEvents()
    assert widget.hasFocus()


def test_wheel_scrolls_the_page_until_a_box_is_clicked_into(app):
    guard = install_wheel_guard(app)
    area = QScrollArea()
    body = QWidget()
    layout = QVBoxLayout(body)
    notes = QLineEdit()
    combo = QComboBox()
    combo.addItems(["First", "Second", "Third"])
    number = QDoubleSpinBox()
    number.setValue(5)
    for widget in (notes, combo, number):
        layout.addWidget(widget)
    layout.addSpacing(3000)
    area.setWidget(body)
    area.resize(300, 200)
    area.show()
    app.processEvents()
    scroll = area.verticalScrollBar()
    try:
        # Pointing the wheel at a box must not focus it, or the next notch would change it.
        assert combo.focusPolicy() == number.focusPolicy() == Qt.FocusPolicy.StrongFocus
        focus(app, notes)
        for box in (combo, number):
            scroll.setValue(0)
            turn_wheel_down(box)
            assert scroll.value() > 0
        assert (combo.currentText(), number.value()) == ("First", 5)
        assert notes.hasFocus()

        focus(app, combo)
        scroll.setValue(0)
        turn_wheel_down(combo)
        assert combo.currentText() == "Second" and scroll.value() == 0
    finally:
        area.close()
        app.removeEventFilter(guard)
