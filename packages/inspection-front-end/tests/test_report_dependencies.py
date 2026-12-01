import subprocess
import sys

import pytest


@pytest.mark.parametrize("module", [
    "inspection_front_end.modules.report_paths",
    "inspection_front_end.modules.asset_report",
])
def test_report_helpers_do_not_import_report_generator(module):
    code = f"""
import importlib
import importlib.abc
import sys
class BlockGenerator(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "inspection_front_end.modules.report_generator":
            raise AssertionError("Report helpers depend on their caller")
sys.meta_path.insert(0, BlockGenerator())
importlib.import_module({module!r})
"""
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
