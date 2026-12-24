import json
import os
from concurrent.futures import ThreadPoolExecutor

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QDialog, QInputDialog, QMessageBox, QPlainTextEdit, QTextEdit, QToolButton
from PySide6.QtCore import QAbstractAnimation, QSettings, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtTest import QSignalSpy, QTest

from master_front_end import __version__
from erp_api.access import FULL_ACCESS, Access
from master_front_end.module_registry import MODULES
from master_qt.connection import WorkspaceSession
from master_qt.shell import MasterQtShell
from master_qt.sidebar import EXPANDED_WIDTH, RAIL_WIDTH
from master_qt.toggle_switch import ToggleSwitch
from qms_common import database
from qms_common.theme import DARK, LIGHT, PALETTES


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def ribbon_labels(window: MasterQtShell) -> list[str]:
    return [
        window.ribbon.widgetForAction(action).text() for action in window.ribbon.actions()
        if action.isVisible() and isinstance(window.ribbon.widgetForAction(action), QToolButton)
    ]


def menu_items(menu) -> dict[str, bool]:
    # Text as Qt displays it: "&&" is a literal ampersand and a lone "&" marks a mnemonic.
    return {
        action.text().replace("&&", "\0").replace("&", "").replace("\0", "&"): action.isEnabled()
        for action in menu.actions() if not action.isSeparator()
    }


def settle(window: MasterQtShell) -> None:
    navigation = window.navigation
    for animation in (navigation.width_animation, *(group.animation for group in navigation.groups.values())):
        if animation.state() == QAbstractAnimation.State.Running:
            assert QSignalSpy(animation.finished).wait(1000)


def double_click(widget) -> None:
    # A real double-click is a click followed by a double-click press; QTest.mouseDClick sends only the second.
    QTest.mouseClick(widget, Qt.MouseButton.LeftButton)
    QTest.mouseDClick(widget, Qt.MouseButton.LeftButton)


def open_groups(window: MasterQtShell) -> list[str]:
    return [name for name, group in window.navigation.groups.items() if group.expanded]


def test_navigation_reuses_pages_and_history(app, tmp_path):
    window = MasterQtShell(settings=QSettings(str(tmp_path / "navigation.ini"), QSettings.Format.IniFormat))
    try:
        assert [key for key in window.modules if key != "shop_board"] == [entry.module_id for entry in MODULES]
        planning = window.navigation.groups["Planning & Reports"]
        assert list(planning.buttons)[:2] == ["master_schedule", "shop_board"]
        assert planning.buttons["shop_board"].label == "Shop Board"
        assert window.active_module_id == "part_builder"
        assert window.statusBar().currentMessage() == "Ready"
        first = window.stack.currentWidget()
        assert window.stack.count() == 1
        buttons = window.navigation.buttons
        buttons["master_schedule"].click()
        assert window.active_module_id == "master_schedule"
        assert buttons["master_schedule"].active and not buttons["part_builder"].active
        assert window.navigation.groups["Planning & Reports"].header.active
        assert window.back_action.isEnabled()
        window.go_back()
        assert window.stack.currentWidget() is first
        assert open_groups(window) == ["Job Pipeline"]  # navigation reveals the open page's group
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


def test_agent_module_hook_uses_v1_contract_and_preserves_pages(app, tmp_path):
    from master_schedule.agent_api import open_erp_module

    access = Access(permissions=frozenset({"master_schedule", "part_builder", "material_planner", "employee_registry"}))
    session = WorkspaceSession(None, access, "test workspace")
    window = MasterQtShell(settings=QSettings(str(tmp_path / "agent.ini"), QSettings.Format.IniFormat), session=session)
    try:
        part = window.pages["part_builder"]
        part.part_number.setText("unfinished")
        modules = window.agent_api_modules()
        assert "employee_registry" not in modules and "shop_board" not in modules
        assert "finance" not in modules
        result = open_erp_module(access, {"module": "Material Planner"}, window.agent_open_module, modules)
        assert result == {"module": "material_planner", "label": "Material Planner", "opened": True}
        assert window.active_module_id == "material_planner"
        assert window.pages["part_builder"] is part and part.part_number.text() == "unfinished"
        with pytest.raises(PermissionError):
            window.agent_open_module("employee_registry")
        with pytest.raises(PermissionError):
            window.agent_open_module("finance")
    finally:
        window.close()


def test_agent_module_hook_rejects_unsafe_contexts(app, tmp_path):
    access = Access(permissions=frozenset({"master_schedule"}))
    window = MasterQtShell(
        settings=QSettings(str(tmp_path / "agent-safety.ini"), QSettings.Format.IniFormat),
        session=WorkspaceSession(None, access, "test workspace"),
    )
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            with pytest.raises(RuntimeError, match="GUI thread"):
                executor.submit(window.agent_open_module, "master_schedule").result()
        dialog = QDialog(window)
        dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
        dialog.show()
        app.processEvents()
        with pytest.raises(RuntimeError, match="dialog"):
            window.agent_open_module("master_schedule")
        dialog.close()
        window.locked = True
        with pytest.raises(RuntimeError, match="not accepting"):
            window.agent_open_module("master_schedule")
        window.locked = False
    finally:
        window.close()
    with pytest.raises(RuntimeError, match="not accepting"):
        window.agent_open_module("master_schedule")

    preview = MasterQtShell(settings=QSettings(str(tmp_path / "agent-preview.ini"), QSettings.Format.IniFormat))
    try:
        with pytest.raises(RuntimeError, match="not accepting"):
            preview.agent_api_modules()
    finally:
        preview.close()
    access = Access(permissions=frozenset({"part_builder"}))
    restricted = MasterQtShell(
        settings=QSettings(str(tmp_path / "agent-access.ini"), QSettings.Format.IniFormat),
        session=WorkspaceSession(None, access, "test workspace"),
    )
    try:
        with pytest.raises(PermissionError, match="Agent API access"):
            restricted.agent_api_modules()
    finally:
        restricted.close()


def test_resource_modules_open_their_qt_pages_and_keep_time_access(app, tmp_path):
    from master_qt.contact_registry import ContactRegistryPage
    from master_qt.employee_registry import EmployeeRegistryPage
    from master_qt.expense_tracker import ExpenseTrackerPage
    from master_qt.finance import FinancePage
    from master_qt.material_certificates import MaterialCertificatesPage
    from master_qt.metrology_library import MetrologyLibraryPage
    from master_qt.sales import SalesPage
    from master_qt.time_tracker import TimeTrackerPage
    from master_qt.tooling_library import ToolingLibraryPage

    window = MasterQtShell(settings=QSettings(str(tmp_path / "people.ini"), QSettings.Format.IniFormat))
    try:
        for module_id, page_type in (
            ("employee_registry", EmployeeRegistryPage),
            ("time_tracker", TimeTrackerPage),
            ("customer_registry", ContactRegistryPage),
            ("metrology_library", MetrologyLibraryPage),
            ("material_certificates", MaterialCertificatesPage),
            ("tooling_library", ToolingLibraryPage),
            ("sales", SalesPage),
            ("expense_tracker", ExpenseTrackerPage),
            ("finance", FinancePage),
        ):
            assert window.open_module(module_id)
            assert isinstance(window.stack.currentWidget(), page_type)
    finally:
        window.close()

    access = Access("Jordan", frozenset({"time_tracker"}), "EMP-21")
    restricted = MasterQtShell(
        access, settings=QSettings(str(tmp_path / "restricted.ini"), QSettings.Format.IniFormat),
    )
    try:
        assert not restricted.open_module("employee_registry")
        assert not restricted.open_module("shop_board")
        assert restricted.open_module("time_tracker")
        tracker = restricted.stack.currentWidget()
        assert isinstance(tracker, TimeTrackerPage)
        assert tracker.locked_employee_id == "EMP-21"
    finally:
        restricted.close()


def test_permissions_filter_navigation_and_reject_direct_access(app):
    window = MasterQtShell(Access(permissions=frozenset({"master_schedule_full"})))
    try:
        assert list(window.navigation.buttons) == ["master_schedule", "shop_board"]
        assert list(window.navigation.groups) == ["Planning & Reports"]
        assert window.active_module_id == "master_schedule"
        assert not window.open_module("employee_registry")
        assert "not permitted" in window.statusBar().currentMessage()
        assert window.stack.count() == 1
    finally:
        window.close()
    with pytest.raises(ValueError, match="no modules"):
        MasterQtShell(Access(permissions=frozenset()))


def test_ribbon_replicates_tk_menus_and_follows_active_module(app, tmp_path):
    window = MasterQtShell(settings=QSettings(str(tmp_path / "ribbon.ini"), QSettings.Format.IniFormat))
    try:
        assert ribbon_labels(window) == [
            "◀ Back", "Forward ▶", "Database", "View", "Part Builder", "Help", "To Do",
        ]
        assert not window.todo_action.isEnabled()
        database_items = menu_items(window.database_menu)
        assert "Restore Database from JSON Exports..." in database_items
        assert "Browse and Restore Host Snapshots..." not in database_items
        assert {"Agent API...", "Users & Permissions...", "Margin Colors..."} <= set(database_items)
        assert [text for text, enabled in database_items.items() if enabled] == ["Current Database..."]
        assert [text for text, enabled in menu_items(window.help_menu).items() if enabled] == [
            "User Guide...", "Guided Tour...", "Check for Updates...", "Troubleshoot...", "About Open ERP...",
            "Open Error Log Folder",
        ]
        assert list(menu_items(window.module_menus["part_builder"])) == [
            "Manage Operation Rates...", "Show obsolete in part search", "Delete Part Build...",
        ]

        window.open_module("master_schedule")
        assert ribbon_labels(window)[2:] == ["Database", "View", "Master Schedule", "Help", "To Do"]
        window.open_module("shop_board")
        assert ribbon_labels(window)[4] == "Shop Board"
        window.open_module("quote_builder")
        assert ribbon_labels(window)[4] == "Quote Builder"
        assert menu_items(window.module_menus["quote_builder"]) == {
            "Employee Registry...": False, "Update CPI Data...": False,
        }
        window.open_module("po_builder")
        assert ribbon_labels(window)[4] == "PO Builder"
        assert menu_items(window.module_menus["po_builder"]) == {"Delete PO...": False}
        window.go_back()
        assert ribbon_labels(window)[4] == "Quote Builder"
    finally:
        window.close()


def test_ribbon_shows_tk_items_only_to_permitted_employees(app, tmp_path):
    settings = QSettings(str(tmp_path / "ribbon.ini"), QSettings.Format.IniFormat)
    scheduler = MasterQtShell(Access(permissions=frozenset({"master_schedule_full"})), settings=settings)
    try:
        assert ribbon_labels(scheduler)[-1] == "To Do"
        items = menu_items(scheduler.database_menu)
        assert "Agent API..." in items and "Users & Permissions..." not in items
    finally:
        scheduler.close()
    builder = MasterQtShell(Access(permissions=frozenset({"part_builder"})), settings=settings)
    try:
        assert builder.todo_action is None and "To Do" not in ribbon_labels(builder)
        assert "Agent API..." not in menu_items(builder.database_menu)
    finally:
        builder.close()


def test_current_database_reports_the_connected_workspace(app, tmp_path, monkeypatch):
    shown = []
    monkeypatch.setattr("master_qt.shell.LocalTimeout", lambda _window: None)
    monkeypatch.setattr(QMessageBox, "information", lambda _parent, title, text: shown.append((title, text)))
    monkeypatch.setattr(database, "_database_path", tmp_path / "local.sqlite3")
    settings = QSettings(str(tmp_path / "ribbon.ini"), QSettings.Format.IniFormat)
    server_label = "planner | https://erp.example.test"
    for session, expected in (
        (None, "No workspace is connected."),
        (WorkspaceSession(object(), FULL_ACCESS, server_label), f"Open ERP is using:\n{server_label}"),
        (
            WorkspaceSession(object(), FULL_ACCESS, "local.sqlite3", local_server=object()),
            f"Open ERP is using:\n{tmp_path / 'local.sqlite3'}",
        ),
    ):
        window = MasterQtShell(settings=settings, session=session)
        try:
            assert window.windowTitle().startswith(f"Open ERP {__version__}")
            assert "Qt Client Migration" not in window.windowTitle()
            window.database_menu.actions()[0].trigger()
            assert shown.pop() == ("Current Database", expected)
            if session is not None:
                assert window.windowTitle().endswith(session.label)
                assert "Sign Out" in ribbon_labels(window)
        finally:
            window.close()


def test_sidebar_folds_to_icon_rail_and_remembers(app, tmp_path):
    path = str(tmp_path / "navigation.ini")
    window = MasterQtShell(settings=QSettings(path, QSettings.Format.IniFormat))
    window.show()
    app.processEvents()
    navigation = window.navigation
    try:
        assert navigation.expanded and navigation.width() == EXPANDED_WIDTH
        assert window.stack.x() == EXPANDED_WIDTH
        assert open_groups(window) == ["Job Pipeline"]

        QTest.mouseClick(navigation.toggle_button, Qt.MouseButton.LeftButton)
        assert navigation.width_animation.state() == QAbstractAnimation.State.Running
        settle(window)
        assert navigation.width() == RAIL_WIDTH and window.stack.x() == RAIL_WIDTH
        assert open_groups(window) == []
        assert not any(group.drawer.isVisible() for group in navigation.groups.values())
        assert navigation.toggle_button.angle == 180
        assert not QSettings(path, QSettings.Format.IniFormat).value("navigation/expanded", True, type=bool)
    finally:
        window.close()

    reopened = MasterQtShell(settings=QSettings(path, QSettings.Format.IniFormat))
    reopened.show()
    app.processEvents()
    navigation = reopened.navigation
    try:
        assert not navigation.expanded
        assert navigation.width_animation.state() == QAbstractAnimation.State.Stopped
        assert navigation.width() == RAIL_WIDTH and reopened.stack.x() == RAIL_WIDTH
        assert navigation.groups["Job Pipeline"].header.active  # the rail marks the open page's group

        QTest.mouseClick(navigation.groups["Business Operations"].header, Qt.MouseButton.LeftButton)
        settle(reopened)
        assert navigation.expanded and navigation.width() == EXPANDED_WIDTH
        assert reopened.stack.x() == EXPANDED_WIDTH
        assert open_groups(reopened) == ["Business Operations"]
        assert QSettings(path, QSettings.Format.IniFormat).value("navigation/expanded", type=bool)
    finally:
        reopened.close()


def test_workspace_tracks_sidebar_during_resize_and_reversal(app, tmp_path):
    window = MasterQtShell(settings=QSettings(str(tmp_path / "navigation.ini"), QSettings.Format.IniFormat))
    window.open_module("quote_builder")
    window.show()
    app.processEvents()
    try:
        page = window.stack.currentWidget()
        navigation = window.navigation
        animation = navigation.width_animation
        navigation.toggle()
        animation.setCurrentTime(animation.duration() // 2)
        visible = navigation.width()
        assert RAIL_WIDTH < visible < EXPANDED_WIDTH
        assert window.stack.x() == visible
        assert page.width() == window.content_root.width() - visible

        window.resize(1000, 600)
        assert page.width() == window.content_root.width() - visible
        navigation.toggle()
        assert window.stack.x() == visible
        animation.setCurrentTime(animation.duration() * 3 // 4)
        assert visible < window.stack.x() < EXPANDED_WIDTH
        assert window.stack.x() == navigation.width()
        assert page.width() == window.content_root.width() - window.stack.x()
        settle(window)
        assert page.width() == window.content_root.width() - EXPANDED_WIDTH
    finally:
        window.close()


def test_groups_open_as_an_accordion_and_select_modules(app, tmp_path):
    window = MasterQtShell(settings=QSettings(str(tmp_path / "navigation.ini"), QSettings.Format.IniFormat))
    window.show()
    app.processEvents()
    groups = window.navigation.groups
    pipeline, planning = groups["Job Pipeline"], groups["Planning & Reports"]
    try:
        QTest.mouseClick(planning.header, Qt.MouseButton.LeftButton)
        assert planning.animation.state() == QAbstractAnimation.State.Running
        assert pipeline.animation.state() == QAbstractAnimation.State.Running
        settle(window)
        assert open_groups(window) == ["Planning & Reports"]
        assert planning.drawer.height() == planning.drawer.open_height
        assert planning.header.chevron_angle == 180
        assert not pipeline.drawer.isVisible() and pipeline.header.chevron_angle == 0

        QTest.mouseClick(window.navigation.buttons["crystal_ball"], Qt.MouseButton.LeftButton)
        assert window.active_module_id == "crystal_ball"
        assert window.navigation.buttons["crystal_ball"].active
        assert not window.navigation.buttons["part_builder"].active
        assert planning.header.active and not pipeline.header.active

        QTest.mouseClick(planning.header, Qt.MouseButton.LeftButton)
        settle(window)
        assert open_groups(window) == []
    finally:
        window.close()


def test_double_click_keeps_a_group_always_open(app, tmp_path):
    path = str(tmp_path / "navigation.ini")
    window = MasterQtShell(settings=QSettings(path, QSettings.Format.IniFormat))
    window.show()
    app.processEvents()
    navigation = window.navigation
    planning = navigation.groups["Planning & Reports"]
    try:
        double_click(planning.header)
        settle(window)
        assert planning.always_open and open_groups(window) == ["Planning & Reports"]
        saved = QSettings(path, QSettings.Format.IniFormat).value("navigation/always_open")
        assert json.loads(saved) == ["Planning & Reports"]

        QTest.mouseClick(navigation.groups["Business Operations"].header, Qt.MouseButton.LeftButton)
        settle(window)
        assert open_groups(window) == ["Planning & Reports", "Business Operations"]
        QTest.mouseClick(planning.header, Qt.MouseButton.LeftButton)
        settle(window)
        assert planning.expanded

        navigation.toggle()
        settle(window)
        assert open_groups(window) == []
        navigation.toggle()
        settle(window)
        assert open_groups(window) == ["Job Pipeline", "Planning & Reports"]
    finally:
        window.close()

    reopened = MasterQtShell(settings=QSettings(path, QSettings.Format.IniFormat))
    reopened.show()
    app.processEvents()
    planning = reopened.navigation.groups["Planning & Reports"]
    try:
        assert planning.always_open
        assert open_groups(reopened) == ["Job Pipeline", "Planning & Reports"]
        double_click(planning.header)
        settle(reopened)
        assert not planning.always_open and planning.expanded
        assert json.loads(QSettings(path, QSettings.Format.IniFormat).value("navigation/always_open")) == []
        QTest.mouseClick(planning.header, Qt.MouseButton.LeftButton)
        settle(reopened)
        assert not planning.expanded
    finally:
        reopened.close()


def test_selections_match_navigation_despite_system_accent(app, tmp_path):
    from master_qt.tooling_catalog import ToolItemDialog
    from tooling_library.model import SupplierPrice, ToolItem

    original = app.palette()
    system = QPalette(original)
    system.setColor(QPalette.ColorRole.Highlight, QColor("#a94dc1"))
    system.setColor(QPalette.ColorRole.HighlightedText, QColor("black"))
    window = editor = None
    try:
        app.setPalette(system)
        window = MasterQtShell(settings=QSettings(str(tmp_path / "selection.ini"), QSettings.Format.IniFormat))
        window.show()
        part = window.stack.currentWidget()
        suggestions = part.part_completer.popup()
        assert window.open_module("tooling_library")
        tooling = window.stack.currentWidget()
        item = ToolItem(description="End mill", suppliers=[SupplierPrice(supplier="Tools")])
        editor = ToolItemDialog(tooling, item=item)
        editor.show()
        suppliers = editor.supplier_table
        suppliers.selectRow(0)
        controls = (
            part.operations, suggestions, tooling.catalog, suppliers,
            editor.description, editor.notes, editor.item_type.view(),
        )
        for mode in (DARK, LIGHT):
            if window.theme_mode != mode:
                window.dark_mode_action.trigger()
            app.processEvents()
            colors = window.navigation.colors
            for widget in controls:
                widget.ensurePolished()
                palette = widget.palette()
                for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
                    assert palette.color(group, QPalette.ColorRole.Highlight).name() == colors["select_bg"]
                    assert palette.color(group, QPalette.ColorRole.HighlightedText).name() == colors["select_fg"]
            # Sample a blank cell, away from the current cell's keyboard focus indication.
            cell = suppliers.visualItemRect(suppliers.item(0, 2))
            image = suppliers.viewport().grab(cell).toImage()
            assert image.pixelColor(image.rect().center()).name() == colors["select_bg"]
    finally:
        if editor is not None:
            editor.close()
        if window is not None:
            window.close()
        app.setPalette(original)


def test_theme_defaults_dark_switches_and_persists(app, tmp_path):
    path = str(tmp_path / "appearance.ini")
    settings = QSettings(path, QSettings.Format.IniFormat)
    window = MasterQtShell(settings=settings)
    window.show()
    app.processEvents()
    try:
        assert window.theme_mode == DARK
        assert window.palette().color(QPalette.ColorRole.Window).name() == PALETTES[DARK]["bg"]
        switch = ToggleSwitch("Probe", window.stack.currentWidget())
        switch.ensurePolished()
        assert switch.onColor.name() == PALETTES[DARK]["select_bg"]
        assert switch.offColor.name() == PALETTES[DARK]["border"]
        assert window.navigation.colors == PALETTES[DARK]
        first = window.stack.currentWidget()
        assert window.dark_mode_action.isChecked()
        window.dark_mode_action.trigger()
        app.processEvents()
        assert window.theme_mode == LIGHT
        assert switch.offColor.name() == PALETTES[LIGHT]["border"]
        assert window.navigation.colors == PALETTES[LIGHT]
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
        assert not reopened.dark_mode_action.isChecked()
        reopened.dark_mode_action.trigger()
        assert reopened.theme_mode == DARK
    finally:
        reopened.close()


def test_multiline_editors_use_theme_field_background(app, tmp_path):
    window = MasterQtShell(settings=QSettings(str(tmp_path / "editors.ini"), QSettings.Format.IniFormat))
    window.show()
    app.processEvents()
    try:
        page = window.stack.currentWidget()
        editors = (QTextEdit(page), QPlainTextEdit(page))
        for index, editor in enumerate(editors):
            editor.setGeometry(10, 10 + index * 100, 240, 90)
            editor.show()

        for mode in (DARK, LIGHT):
            if window.theme_mode != mode:
                window.dark_mode_action.trigger()
            app.processEvents()
            expected = PALETTES[mode]["field"]
            for editor in editors:
                assert editor.viewport().grab().toImage().pixelColor(20, 20).name() == expected
    finally:
        window.close()


def test_invalid_saved_theme_uses_dark(app, tmp_path):
    settings = QSettings(str(tmp_path / "appearance.ini"), QSettings.Format.IniFormat)
    settings.setValue("appearance/theme", "invalid")
    window = MasterQtShell(settings=settings)
    try:
        assert window.theme_mode == DARK
        assert window.dark_mode_action.isChecked()
    finally:
        window.close()


def test_unanswered_pop_up_is_recorded_instead_of_waiting_forever(unanswered_dialogs):
    assert QMessageBox.warning(None, "Save PO", "Folder not moved") == QMessageBox.StandardButton.Ok
    assert QInputDialog.getText(None, "Delete PO", "Reason") == ("", False)

    assert unanswered_dialogs == [
        "QMessageBox.warning: Save PO - Folder not moved", "QInputDialog.getText: Delete PO - Reason",
    ]
    unanswered_dialogs.clear()
