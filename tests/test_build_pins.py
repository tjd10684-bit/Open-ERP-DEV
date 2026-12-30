"""Every PC (and so every release) must run the Python in .python-version and the libraries in constraints.txt.

packaging/check_build_pins.py makes the comparison; packaging/build.ps1 refuses to build when it finds a
difference, and this test fails on it, so a drifted .venv shows up in the next test run.
"""

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("check_build_pins", REPO / "packaging" / "check_build_pins.py")
pins = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pins)


def test_this_pc_matches_the_pinned_python_and_libraries():
    assert pins.problems() == []


def test_every_kind_of_difference_is_reported():
    found = pins.compare(
        "3.14.7", "3.12.10",
        {"pillow": "13.0.0", "lxml": "6.1.3", "pytest": "9.1.1", "open-erp-api": "0.1.0"},
        {"pillow": "12.0.0", "pytest": "9.1.1", "pyserial": "3.5"},
        {"open-erp-api"},
    )
    assert found == [
        "This PC runs Python 3.12.10; .python-version pins 3.14.7.",
        "open-erp-api is part of the suite; remove its pin from constraints.txt.",
        "lxml 6.1.3 is pinned but not installed.",
        "pillow 12.0.0 is installed; constraints.txt pins 13.0.0.",
        "pyserial 3.5 is installed but not pinned in constraints.txt.",
    ]


@pytest.mark.parametrize("line", ["pillow>=13", "pillow==13.0.0; sys_platform == 'win32'", "-e ./libs/qms_common"])
def test_a_pin_must_be_one_exact_version(tmp_path, line):
    path = tmp_path / "constraints.txt"
    path.write_text(f"# comment\n{line}\n", encoding="utf-8")
    with pytest.raises(ValueError):
        pins.read_pins(path)
