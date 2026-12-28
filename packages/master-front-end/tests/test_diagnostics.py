"""Tests for the version, error log, Help menu and packaged-build self-test."""

import gc
import logging
import sys
import tkinter as tk
from tkinter import messagebox

import pytest

from master_front_end import __main__ as entry
from master_front_end import __version__, diagnostics, module_registry, shell as shell_module
from master_front_end.shell import MasterShell
from qms_common import theme


@pytest.fixture
def isolated_log(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    loggers = [diagnostics.logger, logging.getLogger("asyncio"), logging.getLogger("uvicorn")]
    before = {id(each): list(each.handlers) for each in loggers}
    yield diagnostics.log_path()
    for each in loggers:
        for handler in each.handlers[:]:
            if handler not in before[id(each)]:
                each.removeHandler(handler)
                handler.close()


def test_local_api_and_client_failures_reach_the_log(isolated_log):
    diagnostics.setup_logging()
    logging.getLogger("asyncio").error("Accept failed on a socket")
    logging.getLogger("uvicorn.error").error("uvicorn stopped")
    logging.getLogger("open_erp.api").warning("GET /health to the Open ERP API failed")
    for handler in diagnostics.logger.handlers:
        handler.flush()
    log_text = isolated_log.read_text(encoding="utf-8")
    assert "Accept failed on a socket" in log_text
    assert "uvicorn stopped" in log_text
    assert "GET /health to the Open ERP API failed" in log_text


def test_error_handler_logs_details_and_tells_user_where(isolated_log, monkeypatch):
    shown = []
    monkeypatch.setattr(messagebox, "showerror", lambda title, message, **_: shown.append((title, message)))
    diagnostics.setup_logging()
    root = tk.Tk()
    try:
        root.withdraw()
        entry.install_error_handler(root)
        try:
            raise ValueError("boom in a button")
        except ValueError:
            root.report_callback_exception(*sys.exc_info())
    finally:
        root.destroy()
    for handler in diagnostics.logger.handlers:
        handler.flush()
    log_text = isolated_log.read_text(encoding="utf-8")
    assert f"Open ERP {__version__} starting" in log_text
    assert "ValueError: boom in a button" in log_text
    assert shown and shown[0][0] == "Open ERP Error"
    assert str(isolated_log) in shown[0][1]


def test_window_title_and_help_menu_show_version(tmp_path, monkeypatch):
    from qms_common import database

    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    database_path = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", database_path)
    shown = []
    monkeypatch.setattr(shell_module.messagebox, "showinfo", lambda title, message, **_: shown.append(message))
    root = tk.Tk()
    try:
        shell = MasterShell(root)
        root.update()
        assert root.title() == f"Open ERP {__version__}"
        menu = shell._menu_model
        assert menu.entrycget("end", "label") == "Help"
        help_menu = root.nametowidget(menu.entrycget("end", "menu"))
        help_menu.invoke("About Open ERP...")
    finally:
        root.destroy()
    assert f"version {__version__}" in shown[0]
    assert str(database_path) in shown[0]
    assert "GNU Affero General Public License" in shown[0] and "NO WARRANTY" in shown[0]


def test_about_text_carries_the_legal_notices(isolated_log, monkeypatch, tmp_path):
    from master_front_end import updates

    text = diagnostics.about_text(tmp_path / "erp.sqlite3")
    assert diagnostics.COPYRIGHT_NOTICE in text
    assert "version 3 or (at your option) any later version" in text
    assert "NO WARRANTY" in text
    assert diagnostics.SOURCE_URL in text
    # The source is offered from the same place as the installers.
    assert diagnostics.SOURCE_URL.startswith(updates.REPOSITORY_URL)
    # From source, the licence sits in the repository root and the About box says where.
    assert diagnostics.license_folder() == diagnostics.Path(diagnostics.__file__).resolve().parents[4]
    assert str(diagnostics.license_folder()) in text
    # An installed build also ships THIRD-PARTY-NOTICES.txt, and the About box then says so.
    folder = tmp_path / "install"
    folder.mkdir()
    (folder / "LICENSE").write_text("licence", encoding="utf-8")
    (folder / "THIRD-PARTY-NOTICES.txt").write_text("notices", encoding="utf-8")
    monkeypatch.setattr(diagnostics, "license_folder", lambda: folder)
    assert f"licence and third-party notices are in:\n{folder}" in diagnostics.about_text(None)
    # With no LICENSE file to point at, the About box simply leaves that line out.
    monkeypatch.setattr(diagnostics, "license_folder", lambda: None)
    assert "The full licence" not in diagnostics.about_text(None)


@pytest.mark.parametrize("api_setting", ["0", "1"])
def test_self_test_opens_every_module_and_restores_dialogs(isolated_log, monkeypatch, api_setting, tmp_path):
    from inspection_front_end import stores
    from inspection_tools import db as metrology_db

    monkeypatch.setenv("OPEN_ERP_API", api_setting)
    metrology_before = tmp_path / "metrology-before.sqlite3"
    monkeypatch.setattr(metrology_db, "_database_path", metrology_before)
    originals = (messagebox.showinfo, messagebox.askyesno)
    # A shell from an earlier test stays registered for module switching and theme changes until
    # the self-test's shell replaces it, after the self-test's API has started. Free it here, on
    # the main thread: freed on the API's thread, each Tk variable waits a second for a Tk main
    # loop that isn't running, and the self-test's API calls time out.
    module_registry.set_module_opener(None)
    theme._listeners.clear()
    gc.collect()
    assert entry.run_self_test() == 0
    assert (messagebox.showinfo, messagebox.askyesno) == originals
    # Shared screens must not keep using the stopped self-test API or its deleted database.
    assert isinstance(stores.active().metrology, stores.LocalMetrologyLookups)
    assert metrology_db._database_path == metrology_before
    for handler in diagnostics.logger.handlers:
        handler.flush()
    log_text = isolated_log.read_text(encoding="utf-8")
    assert "Self-test passed" in log_text
    assert ("Self-test is using the local API" in log_text) == (api_setting == "1")
    assert "Self-test checked PDF and barcodes" in log_text
