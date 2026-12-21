import runpy
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest


@pytest.mark.parametrize(("arguments", "qt_called"), [([], True), (["--self-test"], False)])
def test_packaged_entry_selects_client_or_legacy_self_test(monkeypatch, arguments, qt_called):
    qt = ModuleType("master_qt.__main__")
    qt.main = Mock(return_value=4)
    legacy = ModuleType("master_front_end.__main__")
    legacy.run_self_test = Mock(return_value=5)
    monkeypatch.setitem(sys.modules, "master_qt.__main__", qt)
    monkeypatch.setitem(sys.modules, "master_front_end.__main__", legacy)
    monkeypatch.setattr(sys, "argv", ["OpenERP.exe", *arguments])
    entry = Path(__file__).resolve().parents[3] / "packaging" / "launch_open_erp.py"

    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(entry), run_name="__main__")

    assert result.value.code == (4 if qt_called else 5)
    assert qt.main.call_count == int(qt_called)
    assert legacy.run_self_test.call_count == int(not qt_called)
