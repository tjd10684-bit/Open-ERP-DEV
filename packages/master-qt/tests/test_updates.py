import hashlib
import logging
import os
import time
from concurrent.futures import Future
from contextlib import closing
from dataclasses import replace
from threading import Event
from unittest.mock import Mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

from erp_api.compatibility import CONTRACT, FIRST_CONTRACT, ServerContract
from master_front_end import __version__
from master_front_end import updates as releases
from master_front_end.diagnostics import logger as application_log
from master_front_end.module_updates import ModuleScan, ModuleUpdate
from master_front_end.updates import DownloadCancelled, Release
from master_qt import updates
from master_qt.shell import MasterQtShell
from master_qt.troubleshooting import TroubleshootingDialog, UpdatesPage
from master_qt.updates import DownloadDialog, InstallState, QtModuleUpdates, UpdateChecker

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


def test_workspace_check_keeps_results_inline_until_review_and_clears_a_stale_offer(
    app, window, messages, monkeypatch,
):
    current = replace(release(NEWER), contract=1)
    fetch = Mock(side_effect=[[current], OSError("offline"), [replace(current, contract=2)]])
    monkeypatch.setattr(updates, "fetch_releases", fetch)
    asked = answer(monkeypatch, False)
    checker = UpdateChecker(window, lambda: True, lambda: True, server=lambda: FIRST_CONTRACT)
    page = UpdatesPage(checker, None, None)
    page.show()
    try:
        checker.check()
        page.check_button.click()
        wait_for(app, lambda: not checker.running)
        assert fetch.call_count == 1 and not asked and not messages
        assert NEWER in page.result.text() and page.review.isVisible() and not page.panel.file_button.isEnabled()
        page.review.click()
        assert len(asked) == 1 and NEWER in asked[0]
        page.check_button.click()
        wait_for(app, lambda: not checker.running)
        assert "offline" in page.result.text() and not page.review.isVisible() and page.release is None
        page.check_button.click()
        wait_for(app, lambda: not checker.running)
        assert "this server does not work with it yet" in page.result.text() and not page.review.isVisible()
        assert not messages and len(asked) == 1
    finally:
        checker.stop()
        page.close()


@pytest.mark.parametrize("sign_in", ["while_checking", "after_decline", "after_held"])
def test_sign_in_keeps_one_desktop_check_and_still_scans_modules(
        app, window, messages, monkeypatch, sign_in):
    latest = replace(release(NEWER), contract=CONTRACT + 2)
    accepted = replace(release("98.0.0"), contract=CONTRACT + 1)
    current = replace(release("97.0.0"), contract=CONTRACT)
    published = [latest, accepted] if sign_in == "after_held" else [latest, accepted, current]
    allow_download = Event()
    fetch = Mock(side_effect=lambda: published if allow_download.wait(10) else [])
    monkeypatch.setattr(updates, "fetch_releases", fetch)
    local_fetch = Mock(return_value=latest)
    monkeypatch.setattr(updates, "fetch_latest_release", local_fetch)
    monkeypatch.setattr(updates, "STARTUP_DELAY_MS", 0)
    asked = answer(monkeypatch, False)
    chooser = UpdateChecker(window)
    chooser.check(before_sign_in=lambda: None)
    if sign_in != "while_checking":
        allow_download.set()
        wait_for(app, lambda: not chooser.running)
        assert len(asked) == (1 if sign_in == "after_decline" else 0)
    chooser.stop()

    modules = QtModuleUpdates()
    scan = Mock(return_value=ModuleScan((), (), 1))
    monkeypatch.setattr(modules, "scan", scan)
    server = None if sign_in == "after_held" else lambda: ServerContract(CONTRACT + 1, CONTRACT)
    connected = UpdateChecker(window, module_updates=modules, server=server)
    connected.schedule_startup(chooser)
    if sign_in == "while_checking":
        wait_for(app, lambda: connected.running)
        allow_download.set()
    wait_for(app, lambda: not connected.startup_timer.isActive() and not connected.running)
    expected = {"while_checking": accepted, "after_decline": current, "after_held": latest}[sign_in]
    assert len(asked) == 1 and f"Open ERP {expected.version} has been released." in asked[0]
    connected.check()
    assert not connected.running and not messages
    scan.assert_called_once_with()
    fetch.assert_called_once_with()
    local_fetch.assert_not_called()
    connected.stop()


def test_accepted_update_retries_interruption_then_checks_close_before_starting_setup(
        app, window, messages, tmp_path, monkeypatch):
    installer = tmp_path / f"OpenERP-Setup-{NEWER}.exe"
    installer.write_bytes(b"setup")

    attempts = []

    def download(found, progress, _cancel):
        assert found.version == NEWER
        attempts.append(found)
        if len(attempts) == 1:
            raise updates.IncompleteDownload("interrupted")
        progress(10, 10)
        return installer

    process, closed = Mock(), []
    process.startDetached.return_value = True
    monkeypatch.setattr(updates, "fetch_latest_release", lambda: release(NEWER))
    monkeypatch.setattr(updates, "download_installer", download)
    monkeypatch.setattr(updates, "DOWNLOAD_RETRIES", (0,))
    monkeypatch.setattr(updates, "QProcess", lambda: process)
    asked = answer(monkeypatch, True, True)
    stay_open = [True]
    checker = UpdateChecker(window, lambda: not stay_open[0], lambda: closed.append(True))

    # The first time, unsaved work keeps the window open, so Setup does not start.
    checker.check(manual=True)
    wait_for(app, lambda: not checker.installing and not checker.running)
    assert f"Open ERP {NEWER} has been released." in asked[0] and "Update now?" in asked[0]
    assert len(attempts) == 2 and closed == []
    process.startDetached.assert_not_called()
    assert messages[-1][2].startswith("The update was not installed because Open ERP stayed open.")

    stay_open[0] = False
    checker.check(manual=True)
    wait_for(app, lambda: closed)
    process.setProgram.assert_called_once_with(str(installer))
    process.startDetached.assert_called_once()
    assert closed == [True] and not checker.installing
    checker.stop()


def test_update_closes_real_shell_once_and_confirms_only_the_installed_version(
        app, window, messages, monkeypatch, tmp_path):
    shell = MasterQtShell()
    shell.show()
    page = Mock()
    page.confirm_close.side_effect = [True, False]
    shell.pages["probe"] = page
    process = Mock()
    process.startDetached.return_value = (True, 123)
    monkeypatch.setattr(updates, "QProcess", lambda: process)
    checker = shell.update_checker
    checker.installing = True
    try:
        checker._downloaded(release(NEWER), tmp_path / "verified.exe")
        assert not shell.isVisible() and not checker.installing
        page.confirm_close.assert_called_once()
    finally:
        del shell.pages["probe"]
        shell.close()
    monkeypatch.setattr(updates, "is_packaged", lambda: True)
    updates.check_previous_install(window)
    updates.check_previous_install(window)
    assert len(messages) == 1 and "still" in messages[0][2]
    monkeypatch.setattr(updates, "__version__", NEWER)
    updates.check_previous_install(window)
    assert updates.app_settings().value("updates/outcome") == InstallState.CONFIRMED.value


def test_signed_in_check_offers_only_releases_the_server_accepts(app, window, messages, monkeypatch):
    latest = Mock(return_value=None)
    published = [replace(release(NEWER), contract=2), release(__version__)]
    monkeypatch.setattr(updates, "fetch_latest_release", latest)
    monkeypatch.setattr(updates, "fetch_releases", lambda: published)
    asked = answer(monkeypatch, False)
    checker = UpdateChecker(window, lambda: True, lambda: True, server=lambda: FIRST_CONTRACT)
    checker.check(manual=True)
    wait_for(app, lambda: not checker.running)
    assert asked == []
    assert f"Open ERP {NEWER} has been released, but this server does not work with it yet." in messages[-1][2]

    published.append(release("98.0.0"))
    checker.check(manual=True)
    wait_for(app, lambda: not checker.running)
    assert len(asked) == 1 and "Open ERP 98.0.0 has been released." in asked[0]
    latest.assert_not_called()
    checker.stop()


def test_setup_for_an_older_version_is_confirmed_only_by_that_version(window, messages, monkeypatch):
    monkeypatch.setattr(updates, "is_packaged", lambda: True)
    updates._record_install("0.0.1", InstallState.STARTED)
    updates.check_previous_install(window)
    assert messages[-1][2].startswith(f"Setup for 0.0.1 started, but this copy is still {__version__}.")
    monkeypatch.setattr(updates, "__version__", "0.0.1")
    updates.check_previous_install(window)
    assert updates.app_settings().value("updates/outcome") == InstallState.CONFIRMED.value


def test_launch_refusal_logged_and_manual_fallback_does_not_block_retry(
        window, monkeypatch, tmp_path, messages):
    finish = Mock(return_value=False)
    checker = UpdateChecker(window, lambda: True, finish)
    opened = Mock()
    monkeypatch.setattr(checker, "_open_download_page", opened)
    asked = answer(monkeypatch, True, False)
    log = tmp_path / "primary.log"
    with closing(logging.FileHandler(log)) as handler:
        application_log.addHandler(handler)
        try:
            checker.installing = True
            checker._downloaded(release(NEWER), tmp_path / "missing.exe")
        finally:
            application_log.removeHandler(handler)
    assert "Could not start update installer" in log.read_text()
    assert "download page" in asked[0] and not checker.installing
    opened.assert_called_once()
    finish.assert_not_called()
    process = Mock()
    process.startDetached.return_value = True
    monkeypatch.setattr(updates, "QProcess", lambda: process)
    checker.installing = True
    checker._downloaded(release(NEWER), tmp_path / "verified.exe")
    assert not checker.installing and "still open" in messages[-1][2]
    checker.offer_update(release(NEWER))
    assert "Update now?" in asked[-1]


def test_failed_verification_is_not_retried_and_shows_in_report(app, window, monkeypatch):
    download = Mock(side_effect=ValueError("SHA-256 mismatch"))
    monkeypatch.setattr(updates, "download_installer", download)
    monkeypatch.setattr(updates, "DOWNLOAD_RETRIES", (0, 0))
    asked = answer(monkeypatch, True, False)
    checker = UpdateChecker(window, lambda: True, lambda: True)
    checker.offer_update(release(NEWER))
    wait_for(app, lambda: not checker.installing)
    download.assert_called_once()
    assert "SHA-256" in asked[-1]
    dialog = TroubleshootingDialog(window, None)
    try:
        assert InstallState.FAILED.value in dialog.panel.report.toPlainText()
        assert not dialog.panel.file_button.isEnabled()
    finally:
        dialog.close()


def test_diagnostics_check_cached_installer_without_running_or_replacing_it(app, window, monkeypatch, tmp_path):
    current = release(NEWER)
    cached = tmp_path / current.installer_name
    body = b"test setup"
    cached.write_bytes(body)
    monkeypatch.setattr(releases, "fetch_latest_release", lambda: current)
    monkeypatch.setattr(releases, "fetch_expected_sha256", lambda *_: hashlib.sha256(body).hexdigest())
    monkeypatch.setattr(releases, "update_folder", lambda: tmp_path)
    dialog = TroubleshootingDialog(window, None)
    try:
        dialog.panel.update_button.click()
        wait_for(app, lambda: not dialog.panel.busy)
        assert "Cached installer verified" in dialog.panel.report.toPlainText()
        cached.write_bytes(body[::-1])
        dialog.panel.update_button.click()
        wait_for(app, lambda: not dialog.panel.busy)
        assert "checksum mismatch" in dialog.panel.report.toPlainText()
        assert cached.read_bytes() == body[::-1]
    finally:
        dialog.close()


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
    scan = Mock(return_value=ModuleScan((update,), (), 1))
    monkeypatch.setattr(modules, "scan", scan)
    monkeypatch.setattr(updates, "download_package", download)
    monkeypatch.setattr(updates, "current_manager", lambda create=False: Manager())
    monkeypatch.setattr(updates, "fetch_latest_release", lambda: release(__version__))
    asked = answer(monkeypatch, False, True)
    # The chooser has already checked the desktop, so only the module scan is due at sign-in.
    previous = UpdateChecker(window)
    previous.check()
    wait_for(app, lambda: not previous.running)
    previous.stop()
    checker = UpdateChecker(window, module_updates=modules)
    page = UpdatesPage(checker, None, None)
    checker.check()
    page.check_button.click()
    wait_for(app, lambda: asked)
    scan.assert_called_once_with()
    assert "Latest published:" in page.result.text() and "Measurement modules are up to date" not in page.result.text()
    assert page.check_button.isEnabled() and not messages
    assert "Gauge Reader 1.1.0 is available." in asked[0] and installed == []
    checker.check(manual=True)
    wait_for(app, lambda: messages)
    assert installed == ["gauge-1.1.0.zip"] and not package.exists()
    assert messages == [("information", "Measurement Module Update", "Gauge Reader was updated to 1.1.0.")]
    checker.stop()
    page.close()
