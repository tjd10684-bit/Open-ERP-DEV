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
from master_front_end.access import FULL_ACCESS
from master_qt import company_profile, shell as shell_module
from master_qt.company_profile import CompanyProfileDialog, IconCropDialog, apply_window_icon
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
    opened = []

    class Edited(CompanyProfileDialog):
        def exec(self):
            opened.append(self)
            assert (self.name.text(), self.address.toPlainText()) == ("Old Name", "1 Main St")
            self.name.setText("Example Precision Machining")
            self.packing.setCurrentText("Monochrome")
            self.set_color("#1e63b5")
            self.set_logo_file(png(tmp_path / "logo.png"))
            self.accept()
            wait_for(app, lambda: not self.busy)
            return self.saved

    monkeypatch.setattr(shell_module, "CompanyProfileDialog", Edited)
    window = MasterQtShell(
        session=WorkspaceSession(client, FULL_ACCESS, "Test"),
        settings=QSettings(str(tmp_path / "shell.ini"), QSettings.Format.IniFormat),
    )
    try:
        action = next(a for a in window.database_menu.actions() if a.text() == "Company Profile...")
        assert action.isEnabled()
        action.trigger()
        wait_for(app, lambda: opened and opened[0].saved)
    finally:
        window.close()
    saved = client.company_profile()
    assert (saved.name, saved.address, saved.report_color, saved.packing_label_mode) == (
        "Example Precision Machining", "1 Main St", "#1E63B5", "Monochrome",
    )
    assert saved.logo == (tmp_path / "logo.png").read_bytes()
    assert icons == [b""]


def test_logo_color_and_icon_controls(app, client, tmp_path, errors, monkeypatch):
    dialog = CompanyProfileDialog(None, client, CompanyProfile())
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

        monkeypatch.setattr(QColorDialog, "getColor", lambda *_args: QColor("#ffeb3b"))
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
    dialog = CompanyProfileDialog(None, client, CompanyProfile(name="Shop"))
    try:
        dialog.logo_menu().actions()[0].trigger()
        assert topics == ["COMPANY LOGO: CHOOSING AN IMAGE"]

        def refuse(_profile):
            raise ApiError("The server refused the change.")

        monkeypatch.setattr(client, "save_company_profile", refuse)
        dialog.show()
        dialog.accept()
        wait_for(app, lambda: not dialog.busy)
        assert dialog.isVisible() and not dialog.saved
        assert errors == [("Company Profile", "Could not save the company profile:\nThe server refused the change.")]
    finally:
        dialog.close()

    assert not apply_window_icon(b"not a png")
    assert not QApplication.windowIcon().isNull()  # the default icon replaced the unusable one
