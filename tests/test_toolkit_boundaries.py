"""The API and the Qt client must not load Tk (ADR 0027).

The probe imports the API and every Qt module in a fresh process and records each module that
imports tkinter. The API must stay Tk-free. Qt's remaining Tk importers are listed in
``KNOWN_QT_TK_IMPORTERS`` and may only shrink: a new importer fails, and so does a listed module
that no longer imports tkinter, so the list stays accurate until it is empty. Only imports run
while loading are seen, not ones inside functions.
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
for name in ("erp_api.app", "erp_api.client"):
    importlib.import_module(name)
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
    "master_front_end.diagnostics",
    "master_front_end.document_folder",
    "master_front_end.document_inbox",
    "master_front_end.icon_crop_dialog",
    "master_front_end.module_registry",
    "master_front_end.module_updates",
    "master_front_end.sync_guard_dialog",
    "master_front_end.todo_summary",
    "master_front_end.updates",
    "master_front_end.user_guide",
    "qms_common.administrator",
    "qms_common.cpi_updates",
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
