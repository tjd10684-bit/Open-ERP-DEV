"""The API and the Qt client must not load Tk (ADR 0027), and the server must not need the desktop.

The probe imports every API module (except the Tk schedule preview tool) and every Qt module in a
fresh process and records each module that imports tkinter. The API must stay Tk-free. Qt's remaining Tk importers are listed in
``KNOWN_QT_TK_IMPORTERS`` and may only shrink: a new importer fails, and so does a listed module
that no longer imports tkinter, so the list stays accurate until it is empty. Only imports run
while loading are seen, not ones inside functions, so a second check sets up a new database as a
server install does (packaging/linux/server-requirements.txt): with Tk and the desktop packages
(master-front-end, the Qt client and PySide6) missing, it imports every API module and runs every
server setup step.
"""

import json
import os
import subprocess
import sys

import pytest

PROBE = r"""
import builtins, importlib, json, pkgutil

real_import = builtins.__import__
importers = set()


def recording_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level == 0 and (name == "tkinter" or name.startswith("tkinter.")):
        importer = (globals or {}).get("__name__", "?")
        if not importer.startswith("tkinter"):
            importers.add(importer)
    return real_import(name, globals, locals, fromlist, level)


builtins.__import__ = recording_import
import erp_api
# The server runs on Linux hosts without Tk. The schedule preview is a Tk desktop tool, not the server.
for module in pkgutil.walk_packages(erp_api.__path__, "erp_api."):
    if module.name != "erp_api.schedule_preview":
        importlib.import_module(module.name)
api = sorted(importers)
import master_qt
for module in pkgutil.walk_packages(master_qt.__path__, "master_qt."):
    importlib.import_module(module.name)
print(json.dumps({"api": api, "qt": sorted(importers)}))
"""

# Shrink this list as ADR 0027's first step splits each module's logic from its Tk screens.
KNOWN_QT_TK_IMPORTERS = {
    "PIL.ImageTk",
    "master_front_end.application_icon",
    "master_front_end.document_folder",
    "master_front_end.document_inbox",
    "master_front_end.icon_crop_dialog",
    "master_front_end.module_registry",
    "master_front_end.sync_guard_dialog",
    "qms_common.database_picker",
    "qms_common.file_field",
    "qms_common.folder_actions",
    "qms_common.generated_files",
    "qms_common.gui_helpers",
    "qms_common.pdf_packet",
    "qms_common.search_field",
    "qms_common.theme",
    "qms_common.user_guide",
    "qms_common.window_geometry",
}


@pytest.fixture(scope="module")
def tk_importers():
    environment = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    result = subprocess.run(
        [sys.executable, "-c", PROBE], capture_output=True, text=True, env=environment, timeout=180,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_api_loads_without_tk(tk_importers):
    assert tk_importers["api"] == [], (
        "The API must not import tkinter (ADR 0027); move the logic these modules need into a "
        f"plain module: {tk_importers['api']}"
    )


def test_qt_tk_importers_only_shrink(tk_importers):
    found = set(tk_importers["qt"])
    added = sorted(found - KNOWN_QT_TK_IMPORTERS)
    assert not added, (
        "These modules now load Tk into the Qt client (ADR 0027); import the logic from a plain "
        f"module instead: {added}"
    )
    removed = sorted(KNOWN_QT_TK_IMPORTERS - found)
    assert not removed, f"These no longer load Tk into Qt; remove them from KNOWN_QT_TK_IMPORTERS: {removed}"


SERVER_SETUP = r"""
import importlib, pathlib, pkgutil, sys, tempfile
# As on a server install, which has neither Tk nor the desktop packages: importing them fails.
for name in ("tkinter", "master_front_end", "master_qt", "PySide6"):
    sys.modules[name] = None
import erp_api
for module in pkgutil.walk_packages(erp_api.__path__, "erp_api."):
    if module.name != "erp_api.schedule_preview":
        importlib.import_module(module.name)
from qms_common.database import configure_database, create_database_file, open_connection
from erp_api.server_migration import schema_steps
with tempfile.TemporaryDirectory() as folder:
    path = configure_database(create_database_file(pathlib.Path(folder) / "new.sqlite3"))
    with open_connection(path) as connection:
        for step in schema_steps():
            step(connection)
"""


def test_server_setup_runs_without_tk_or_the_desktop():
    # Setting up a new database seeds starter data, which runs code the import probe never sees.
    result = subprocess.run([sys.executable, "-c", SERVER_SETUP], capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stderr[-3000:]
