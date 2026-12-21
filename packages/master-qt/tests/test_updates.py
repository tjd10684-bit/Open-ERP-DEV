import os
import time
from concurrent.futures import Future

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

from master_front_end import __version__
from master_front_end.module_updates import ModuleScan, ModuleUpdate
from master_front_end.updates import DownloadCancelled, Release
from master_qt import updates
from master_qt.updates import DownloadDialog, QtModuleUpdates, UpdateChecker

NEWER = "99.0.0"


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(app, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    widget = QWidget()
    yield widget
    widget.close()


@pytest.fixture
def messages(monkeypatch):
    shown = []
    for kind in ("information", "warning", "critical"):
        monkeypatch.setattr(
            QMessageBox, kind, lambda _parent, title, text, *_args, kind=kind: shown.append((kind, title, text)),
        )
    return shown


def answer(monkeypatch, *replies: bool) -> list[str]:
    asked = []
    queue = list(replies)

    def question(_parent, _title, text, *_args):
        asked.append(text)
        return QMessageBox.StandardButton.Yes if queue.pop(0) else QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", question)
    return asked


def release(version: str, *, installable: bool = True) -> Release:
    url = f"https://github.com/tjd10684-bit/Open-ERP-Downloads/releases/tag/v{version}"
    if not installable:
        return Release(version, url)
    return Release(version, url, installer_url=f"{url}/setup.exe", installer_size=10, checksums_url=f"{url}/sums")


def wait_for(app, condition) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        app.processEvents()
        # processEvents can run slow timers left by earlier tests, so look again before giving up.
        if time.monotonic() > deadline and not condition():
            pytest.fail(f"The update check did not finish (modal: {QApplication.activeModalWidget()!r}, "
                        f"popup: {QApplication.activePopupWidget()!r})")
        time.sleep(0.01)
    app.processEvents()


def test_manual_check_reports_current_version_and_failures(app, window, messages, monkeypatch):
    fetches = []
    monkeypatch.setattr(updates, "fetch_latest_release", lambda: fetches.append(1) or release(__version__))
    checker = UpdateChecker(window)
    checker.check(manual=True)
    wait_for(app, lambda: not checker.running)
    assert messages == [("information", "Check for Updates",
                         f"You are up to date.\nInstalled: {__version__}\nLatest published: {__version__}")]

    # The automatic check runs at most once a day; a manual check always runs.
    checker.check()
    assert not checker.running and len(fetches) == 1

    def offline():
        raise OSError("offline")

    monkeypatch.setattr(updates, "fetch_latest_release", offline)
    checker.check(manual=True)
    wait_for(app, lambda: not checker.running)
    assert messages[-1][0] == "warning" and "Could not check for updates:\noffline" in messages[-1][2]
    checker.stop()


def test_accepted_update_downloads_verifies_then_starts_setup_after_closing(
        app, window, messages, tmp_path, monkeypatch):
    installer = tmp_path / f"OpenERP-Setup-{NEWER}.exe"
    installer.write_bytes(b"setup")

    def download(found, progress, _cancel):
        assert found.version == NEWER
        progress(10, 10)
        return installer

    started, closed = [], []
    monkeypatch.setattr(updates, "fetch_latest_release", lambda: release(NEWER))
    monkeypatch.setattr(updates, "download_installer", download)
    monkeypatch.setattr(updates.os, "startfile", lambda path: started.append(path), raising=False)
    asked = answer(monkeypatch, True, True)
    stay_open = [True]
    checker = UpdateChecker(window, lambda: not stay_open[0], lambda: closed.append(True))

    # The first time, unsaved work keeps the window open, so Setup does not start.
    checker.check(manual=True)
    wait_for(app, lambda: not checker.installing and not checker.running)
    assert f"Open ERP {NEWER} has been released." in asked[0] and "Update now?" in asked[0]
    assert started == [] and closed == []
    assert messages[-1][2].startswith("The update was not installed because Open ERP stayed open.")

    stay_open[0] = False
    checker.check(manual=True)
    wait_for(app, lambda: closed)
    assert started == [str(installer)] and closed == [True]
    checker.stop()


def test_release_without_installer_only_offers_the_download_page(app, window, messages, monkeypatch):
    opened = []
    monkeypatch.setattr(updates, "fetch_latest_release", lambda: release(NEWER, installable=False))
    monkeypatch.setattr(updates.QDesktopServices, "openUrl", lambda url: opened.append(url.toString()) or True)
    asked = answer(monkeypatch, True)
    checker = UpdateChecker(window, lambda: True, lambda: None)
    checker.check(manual=True)
    wait_for(app, lambda: opened)
    assert "Open the download page now?" in asked[0]
    assert opened == [release(NEWER).url]
    checker.stop()


def test_closing_the_download_window_cancels_the_download(app, window):
    def download(_progress, cancel):
        while not cancel.wait(0.01):
            pass
        raise DownloadCancelled()

    outcomes = []
    dialog = DownloadDialog(window, "Downloading...", 10, download, outcomes.append, outcomes.append)
    QTest.keyClick(dialog, Qt.Key.Key_Escape)
    assert dialog.isVisible()
    assert dialog.status.text() == "Canceling..." and not dialog.cancel_button.isEnabled()
    wait_for(app, lambda: outcomes)
    assert outcomes == [None] and QApplication.activeModalWidget() is None


def test_module_update_installs_only_after_yes(app, window, messages, tmp_path, monkeypatch):
    update = ModuleUpdate("gauge", "Gauge Reader", "Example Co", "example/gauge", "1.0.0", "1.1.0",
                          "https://github.com/example/gauge/releases/tag/v1.1.0", "https://example.invalid/pkg",
                          5, "https://example.invalid/sums")
    package = tmp_path / "gauge-1.1.0.zip"
    installed = []

    class Manager:
        def install_package(self, path):
            installed.append(path.name)
            done = Future()
            done.set_result(None)
            return done

    def download(found, progress, _cancel):
        package.write_bytes(b"zip")
        progress(5, 5)
        return package

    modules = QtModuleUpdates()
    monkeypatch.setattr(modules, "scan", lambda: ModuleScan((update,), (), 1))
    monkeypatch.setattr(updates, "download_package", download)
    monkeypatch.setattr(updates, "current_manager", lambda create=False: Manager())
    monkeypatch.setattr(updates, "fetch_latest_release", lambda: release(__version__))
    asked = answer(monkeypatch, False, True)
    checker = UpdateChecker(window, module_updates=modules)

    checker.check(manual=True)
    wait_for(app, lambda: asked)
    assert "Gauge Reader 1.1.0 is available." in asked[0] and installed == []
    checker.check(manual=True)
    wait_for(app, lambda: messages)
    assert installed == ["gauge-1.1.0.zip"] and not package.exists()
    assert messages == [("information", "Measurement Module Update", "Gauge Reader was updated to 1.1.0.")]
    checker.stop()
