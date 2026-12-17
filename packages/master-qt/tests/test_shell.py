import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QSettings
from PySide6.QtGui import QPalette

from master_front_end.access import Access
from master_front_end.module_registry import MODULES
from master_qt.shell import MasterQtShell
from qms_common.theme import DARK, LIGHT, PALETTES


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_navigation_reuses_pages_and_history(app):
    window = MasterQtShell()
    try:
        assert list(window.modules) == [entry.module_id for entry in MODULES]
        assert window.active_module_id == "part_builder"
        first = window.stack.currentWidget()
        assert window.stack.count() == 1
        window.navigation.setCurrentItem(window.items["master_schedule"])
        assert window.active_module_id == "master_schedule"
        assert window.back_action.isEnabled()
        window.go_back()
        assert window.stack.currentWidget() is first
        assert window.forward_action.isEnabled()
        window.go_forward()
        assert window.active_module_id == "master_schedule"
        window.go_back()
        window.open_module("invoicing")
        assert not window.forward_action.isEnabled()
        assert window.stack.count() == 3
        window.open_module("invoicing")
        assert window.back_history == ["part_builder"]
    finally:
        window.close()


def test_permissions_filter_navigation_and_reject_direct_access(app):
    window = MasterQtShell(Access(permissions=frozenset({"master_schedule_full"})))
    try:
        assert list(window.items) == ["master_schedule"]
        assert window.active_module_id == "master_schedule"
        assert not window.open_module("employee_registry")
        assert "not permitted" in window.statusBar().currentMessage()
        assert window.stack.count() == 1
    finally:
        window.close()
    with pytest.raises(ValueError, match="no modules"):
        MasterQtShell(Access(permissions=frozenset()))


def test_theme_defaults_dark_switches_and_persists(app, tmp_path):
    path = str(tmp_path / "appearance.ini")
    settings = QSettings(path, QSettings.Format.IniFormat)
    window = MasterQtShell(settings=settings)
    window.show()
    app.processEvents()
    try:
        assert window.theme_mode == DARK
        assert window.palette().color(QPalette.ColorRole.Window).name() == PALETTES[DARK]["bg"]
        first = window.stack.currentWidget()
        window.theme_selector.setCurrentIndex(window.theme_selector.findData(LIGHT))
        app.processEvents()
        assert window.theme_mode == LIGHT
        assert window.stack.currentWidget() is first
        assert first.palette().color(QPalette.ColorRole.Window).name() == PALETTES[LIGHT]["bg"]
        window.open_module("master_schedule")
        assert window.stack.currentWidget().palette().color(
            QPalette.ColorRole.Window
        ).name() == PALETTES[LIGHT]["bg"]
    finally:
        window.close()
    reopened = MasterQtShell(settings=QSettings(path, QSettings.Format.IniFormat))
    try:
        assert reopened.theme_mode == LIGHT
        reopened.theme_selector.setCurrentIndex(reopened.theme_selector.findData(DARK))
        assert reopened.theme_mode == DARK
    finally:
        reopened.close()


def test_invalid_saved_theme_uses_dark(app, tmp_path):
    settings = QSettings(str(tmp_path / "appearance.ini"), QSettings.Format.IniFormat)
    settings.setValue("appearance/theme", "invalid")
    window = MasterQtShell(settings=settings)
    try:
        assert window.theme_mode == DARK
        assert window.theme_selector.currentData() == DARK
    finally:
        window.close()
