import os
import time
from io import BytesIO

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QPoint, QSettings, Qt
from PySide6.QtGui import QColor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QColorDialog, QDialog, QFileDialog, QMessageBox

from erp_api.client import ApiClient, ApiError
from erp_api.local import LocalApiServer
from erp_api.access import FULL_ACCESS, Access, role_template
from master_qt import company_profile
from master_qt.company_profile import CompanyProfileForm, IconCropDialog, apply_window_icon
from master_qt.company_settings import CompanySettingsPage
from master_qt.connection import WorkspaceSession
from master_qt.shell import MasterQtShell
from qms_common import database
from qms_common.company_profile import CompanyProfile


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def client(app, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "workspace.sqlite3"))
    with LocalApiServer() as server:
        yield ApiClient(server.base_url, server.token)


@pytest.fixture
def errors(monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "critical", lambda _parent, title, text, *_args: shown.append((title, text)))
    return shown


def png(path, size=(600, 300), color="navy"):
    Image.new("RGB", size, color).save(path, format="PNG")
    return path


def wait_for(app, condition) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        app.processEvents()
        # processEvents can run slow timers left by earlier tests, so look again before giving up.
        if time.monotonic() > deadline and not condition():
            pytest.fail("The workspace request did not finish")
        time.sleep(0.01)
    app.processEvents()


def test_database_menu_saves_the_shared_profile_and_applies_its_icon(app, client, tmp_path, monkeypatch):
    client.save_company_profile(CompanyProfile(name="Old Name", address="1 Main St"))
    icons = []
    monkeypatch.setattr(company_profile, "apply_window_icon", lambda data=b"": icons.append(data) or True)
    window = MasterQtShell(
        session=WorkspaceSession(client, FULL_ACCESS, "Test"),
        settings=QSettings(str(tmp_path / "shell.ini"), QSettings.Format.IniFormat),
    )
    try:
        action = next(a for a in window.database_menu.actions() if a.text() == "Company Settings")
        assert action.isEnabled()
        action.trigger()
        page = window.stack.currentWidget()
        assert isinstance(page, CompanySettingsPage)
        wait_for(app, lambda: not page.busy)
        form = page.profile
        assert (form.name.text(), form.address.toPlainText()) == ("Old Name", "1 Main St")
        form.name.setText("Example Precision Machining")
        form.packing.setCurrentText("Monochrome")
        form.set_color("#1e63b5")
        form.set_logo_file(png(tmp_path / "logo.png"))
        window.resize(1000, 600)
        window.show()
        app.processEvents()
        assert page.tabs.currentWidget().horizontalScrollBar().maximum() == 0
        window.go_back()
        assert window.active_module_id == "part_builder"
        window.go_forward()
        assert page is window.stack.currentWidget() and page.dirty and not page.busy
        page.save.click()
        wait_for(app, lambda: not page.busy)
        assert not page.dirty
    finally:
        window.close()
    saved = client.company_profile()
    assert (saved.name, saved.address, saved.report_color, saved.packing_label_mode) == (
        "Example Precision Machining", "1 Main St", "#1E63B5", "Monochrome",
    )
    assert saved.logo == (tmp_path / "logo.png").read_bytes()
    assert icons == [b""]


def test_logo_color_and_icon_controls(app, tmp_path, errors, monkeypatch):
    dialog = CompanyProfileForm()
    try:
        assert dialog.logo_status.text() == "No logo" and not dialog.use_logo_button.isEnabled()
        assert dialog.icon_status.text() == "Default Open ERP icon"
        bad = tmp_path / "logo.txt"
        bad.write_text("not an image", encoding="utf-8")
        assert not dialog.set_logo_file(bad)
        assert errors == [("Company Logo", "The logo must be a PNG or JPEG image.")]

        logo = png(tmp_path / "logo.png")
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_args: (str(logo), ""))
        dialog.choose_logo()
        assert dialog.logo_status.text().startswith("PNG image,") and dialog.use_logo_button.isEnabled()
        assert dialog.logo_preview.pixmap().size().toTuple() == (220, 90)

        def choose(picker):
            picker.setCurrentColor(QColor("#ffeb3b"))
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(QColorDialog, "exec", choose)
        dialog.choose_color()
        assert dialog.color_value.text() == "#FFEB3B" and "color: #000000" in dialog.color_sample.styleSheet()

        def crop(self):
            self.use_crop()
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(IconCropDialog, "exec", crop)
        dialog.use_logo_for_icon()
        assert dialog.icon_status.text() == "Custom icon"
        with Image.open(BytesIO(dialog.icon_data)) as icon:
            assert (icon.format, icon.size) == ("PNG", (256, 256))
        dialog.clear_icon()
        dialog.clear_logo()
        assert dialog.icon_data == b"" and dialog.logo_status.text() == "No logo"
    finally:
        dialog.close()


def test_icon_crop_drags_and_resizes_a_square_inside_the_image(app, tmp_path):
    crop = IconCropDialog(None, png(tmp_path / "wide.png").read_bytes())
    try:
        assert crop.crop_box() == (150, 0, 450, 300)
        crop.size.setValue(50)
        assert crop.crop_box() == (225, 75, 375, 225)
        # Click the left edge of the image: the square centres there but stays inside the image.
        view = crop.view
        QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=QPoint(round(view.offset[0]) + 1, 160))
        assert crop.crop_box()[0] == 0 and crop.crop_box()[2] - crop.crop_box()[0] == 150
        assert "Small crop" in crop.notice.text()
        crop.center_crop()
        assert crop.crop_box() == (150, 0, 450, 300) and "256 x 256" in crop.notice.text()
        crop.use_crop()
        with Image.open(BytesIO(crop.result)) as icon:
            assert icon.size == (256, 256)
    finally:
        crop.close()


def test_logo_help_save_failure_and_window_icon(app, client, errors, monkeypatch):
    topics = []
    monkeypatch.setattr(company_profile, "show_user_guide", lambda _parent, topic: topics.append(topic))
    page = CompanySettingsPage(client, FULL_ACCESS, server=False, setup_admin=False)
    page.show()
    wait_for(app, lambda: not page.busy)
    try:
        page.profile.logo_menu().actions()[0].trigger()
        assert topics == ["COMPANY LOGO: CHOOSING AN IMAGE"]

        def refuse(_profile):
            raise ApiError("The server refused the change.")

        monkeypatch.setattr(client, "save_company_profile", refuse)
        page.profile.name.setText("Shop")
        page.save.click()
        wait_for(app, lambda: not page.busy)
        assert page.isVisible() and page.dirty and page.save.isEnabled()
        assert errors == [("Company Settings", "Not saved: Company Profile\nThe server refused the change.")]
    finally:
        page.close()

    assert not apply_window_icon(b"not a png")
    assert not QApplication.windowIcon().isNull()  # the default icon replaced the unusable one


def test_quote_popout_tracks_unsaved_edits_without_generating_a_document(app, client, tmp_path, monkeypatch):
    client.save_quote_settings(.25, "First\nSecond")
    monkeypatch.setattr(client, "generate_quote", lambda *_a, **_kw: pytest.fail("Preview generated a quote"))
    page = CompanySettingsPage(client, FULL_ACCESS, server=False, setup_admin=False)
    page.resize(740, 540)
    page.show()
    try:
        wait_for(app, lambda: not page.busy)
        assert page.preview is None
        page.preview_button.click()
        app.processEvents()
        preview = page.preview
        assert preview.isWindow() and preview.isVisible() and not preview.isModal()
        assert page.profile.color_sample.isVisible() and page.profile.logo_preview.isVisible()
        sample = preview.page
        before = sample.grab().toImage()
        page.profile.set_logo_file(png(tmp_path / "new.png"))
        assert sample.grab().toImage() != before
        assert not sample.logo.isNull()
        page.profile.clear_logo()
        assert sample.logo.isNull()
        page.profile.set_color("#FFDD68")
        page.profile.address.setPlainText("45 Test Street")
        QTest.keyClicks(page.profile.phone, "555-1234")
        assert sample.profile.phone == "555-1234" and sample.profile.address == "45 Test Street"
        assert sample.profile.report_color == "#FFDD68"
        page.tabs.setCurrentIndex(1)
        page.quote_messages.moveCursor(page.quote_messages.textCursor().MoveOperation.End)
        assert sample.message == "Second"
        page.quote_messages.clear()
        assert sample.message == ""
        preview.zoom.setCurrentIndex(2)
        preview.close()
        page.quote_messages.setPlainText("For our customers")
        page.preview_button.click()
        assert preview is page.preview and preview.zoom.currentIndex() == 2
        assert sample.message == "For our customers" and preview.isVisible()
        assert client.company_profile() == CompanyProfile()
        assert client.quote_settings()["closing_messages"] == ("First", "Second")
    finally:
        page.close()
    assert not preview.isVisible()


def test_save_validates_all_tabs_then_retries_only_the_unsaved_groups(app, client, errors, monkeypatch):
    page = CompanySettingsPage(client, FULL_ACCESS, server=False, setup_admin=False)
    wait_for(app, lambda: not page.busy)
    calls = []
    save_todo = client.save_todo_settings
    save_quotes = client.save_quote_settings

    def todo(values):
        calls.append("todo")
        save_todo(values)

    def quotes(increment, messages):
        raise ApiError("Offline")

    monkeypatch.setattr(client, "save_todo_settings", todo)
    monkeypatch.setattr(client, "save_quote_settings", quotes)
    monkeypatch.setattr(client, "save_company_profile", lambda _: pytest.fail("Unchanged profile written"))
    try:
        page.todo_messages.setPlainText("Finished")
        page.rounding.setText("nan")
        page.minutes.setValue(45)
        page.save.click()
        assert not page.busy and not calls and "$0.01" in page.notice.text()
        page.rounding.setText("0.25")
        page.save.click()
        wait_for(app, lambda: not page.busy)
        assert errors == [("Company Settings", "Saved: To Do\nNot saved: Quote Builder, Session Timeout\nOffline")]
        assert page.dirty and client.timeout_minutes() == 60
        assert client.todo_settings().messages == ("Finished",)
        monkeypatch.setattr(client, "save_quote_settings", save_quotes)
        page.save.click()
        wait_for(app, lambda: not page.busy)
        assert calls == ["todo"] and not page.dirty
        assert client.timeout_minutes() == 45 and client.quote_settings()["rounding_increment"] == .25
    finally:
        page.close()


def test_unavailable_settings_are_not_overwritten_by_an_unrelated_save(app, client, monkeypatch):
    client.save_quote_settings(.1, "Existing message")
    client.save_company_profile(CompanyProfile(name="Shop", address="1 Mill Rd\r\nFairview"))
    get_quotes = client.quote_settings

    def unavailable():
        raise ApiError("Try again later")

    monkeypatch.setattr(client, "quote_settings", unavailable)
    page = CompanySettingsPage(client, FULL_ACCESS, server=False, setup_admin=False)
    try:
        wait_for(app, lambda: not page.busy)
        assert not page.dirty and not page.rounding.isEnabled() and not page.quote_messages.isEnabled()
        assert "Try again later" in page.problem.text()
        page.minutes.setValue(20)
        page.save.click()
        wait_for(app, lambda: not page.busy)
        assert client.timeout_minutes() == 20 and get_quotes()["closing_messages"] == ("Existing message",)
        assert client.company_profile().address == "1 Mill Rd\r\nFairview"
        monkeypatch.setattr(client, "quote_settings", get_quotes)
        page.reload.click()
        wait_for(app, lambda: not page.busy)
        assert page.quote_messages.isEnabled() and page.quote_messages.toPlainText() == "Existing message"
        assert not page.problem.text()
    finally:
        page.close()


def test_view_only_server_role_cannot_save_profile_or_quote_options(app, client):
    access = Access(permissions=role_template("auditor").permissions)
    page = CompanySettingsPage(client, access, server=True, setup_admin=False)
    try:
        wait_for(app, lambda: not page.busy)
        assert not page.profile.name.isEnabled() and not page.rounding.isEnabled()
        assert not page.quote_messages.isEnabled() and not page.save.isEnabled()
        assert page.preview_button.isEnabled()
    finally:
        page.close()
