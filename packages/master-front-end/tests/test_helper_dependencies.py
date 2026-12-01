"""Suite integration: helpers must not depend back on their calling screens/stores."""

import subprocess
import sys

import pytest


@pytest.mark.parametrize("module,blocked", [
    ("qms_common.window_geometry", ["qms_common.theme", "qms_common.gui_helpers"]),
    ("qms_common.theme", ["qms_common.gui_helpers"]),
    ("part_builder.reference_checks", ["part_builder.lifecycle", "part_builder.folder_cleanup"]),
    ("part_builder.folder_cleanup", ["part_builder.lifecycle"]),
    ("tooling_library.churn_schema", ["tooling_library.churn_store", "tooling_library.persistence"]),
    ("tooling_library.persistence", ["tooling_library.churn_store"]),
    ("tooling_library.editor_helpers", ["tooling_library.gui", "tooling_library.churn_gui"]),
    ("tooling_library.churn_gui", ["tooling_library.gui"]),
])
def test_shared_helpers_import_without_their_callers(module, blocked):
    code = f"""
import importlib
import importlib.abc
import sys
class BlockCaller(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {blocked!r}:
            raise AssertionError("Reverse helper dependency: " + fullname)
sys.meta_path.insert(0, BlockCaller())
importlib.import_module({module!r})
"""
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
