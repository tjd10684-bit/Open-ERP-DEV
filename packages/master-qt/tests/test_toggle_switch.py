import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QAbstractAnimation, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from master_qt.toggle_switch import ToggleSwitch


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_switch_colors_follow_palette_unless_overridden(app):
    window = QWidget()
    palette = window.palette()
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#112233"))
    palette.setColor(QPalette.ColorRole.Mid, QColor("#445566"))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#778899"))
    window.setPalette(palette)
    switch = ToggleSwitch("Include obsolete", window)
    try:
        assert (switch.onColor.name(), switch.offColor.name(), switch.knobColor.name()) == (
            "#112233", "#445566", "#778899",
        )
        palette.setColor(QPalette.ColorRole.Mid, QColor("#000001"))
        window.setPalette(palette)
        assert switch.offColor.name() == "#000001"

        switch.offColor = QColor("#abcdef")
        assert switch.offColor.name() == "#abcdef"
        switch.setProperty("offColor", QColor())
        assert switch.offColor.name() == "#000001"

        window.setStyleSheet("ToggleSwitch { qproperty-onColor: #fedcba; }")
        switch.ensurePolished()
        assert switch.onColor.name() == "#fedcba"
    finally:
        window.deleteLater()


def test_switch_jumps_while_hidden_and_slides_when_shown(app):
    window = QWidget()
    layout = QVBoxLayout(window)
    switch = ToggleSwitch("Include obsolete")
    layout.addWidget(switch)
    toggled = QSignalSpy(switch.toggled)
    try:
        switch.setChecked(True)
        assert switch.knob_position == 1.0
        assert switch.knob_animation.state() == QAbstractAnimation.State.Stopped
        assert switch.sizeHint().width() > switch.fontMetrics().horizontalAdvance("Include obsolete")

        window.show()
        app.processEvents()
        QTest.mouseClick(switch, Qt.MouseButton.LeftButton)
        assert not switch.isChecked()
        assert switch.knob_animation.state() == QAbstractAnimation.State.Running
        assert QSignalSpy(switch.knob_animation.finished).wait(1000)
        assert switch.knob_position == 0.0
        assert toggled.count() == 2
    finally:
        window.close()
        window.deleteLater()
