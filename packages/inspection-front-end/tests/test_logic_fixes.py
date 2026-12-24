import sqlite3
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

from openpyxl import Workbook
import pytest

from inspection_front_end.gui.inspection import is_value_within_tolerance
from inspection_front_end.modules import lookup_lists, tool_lookup
from inspection_front_end.modules.drawing_callouts import parse_callout
from inspection_front_end.modules.excel_storage import MEASUREMENT_HEADERS, _write_summary
from inspection_front_end.modules.report_generator import _result_status


def test_result_status_marks_mixed_pass_skip_incomplete():
    assert _result_status(["PASS", "PASS"]) == "PASS"
    assert _result_status(["PASS", "SKIP"]) == "INCOMPLETE"
    assert _result_status(["PASS", ""]) == "INCOMPLETE"
    assert _result_status(["FAIL", "SKIP"]) == "FAIL"


def test_tolerance_comparison_rounds_binary_float_edges():
    characteristic = SimpleNamespace(
        nominal=0.4,
        minus_tolerance=0.1,
        plus_tolerance=0.1,
    )

    assert is_value_within_tolerance(characteristic, 0.300)
    assert not is_value_within_tolerance(characteristic, 0.299999)


@pytest.mark.parametrize("callout, lower, upper, units", [
    ("1.250 +/- .005", "1.245", "1.255", ""),
    ('Ø1.250 ±.005"', "1.245", "1.255", "in"),
    ("1.205 +0.005 / -0.000", "1.205", "1.210", ""),
    ("1.250 +.005/−.002 in", "1.248", "1.255", "in"),
    ("1.245 - 1.255", "1.245", "1.255", ""),
    ("⌀50 H7", "50", "50.025", "mm"),
    ("50.001H7", "50.001", "50.031", "mm"),
    ("Ø60mm H7", "60", "60.030", "mm"),
    ("60 h7", "59.970", "60", "mm"),
    ("80 H7", "80", "80.030", "mm"),
    ("80.001 H7", "80.001", "80.036", "mm"),
    ("25 g6", "24.980", "24.993", "mm"),
    ("25 G7", "25.007", "25.028", "mm"),
    ("25 JS7", "24.9895", "25.0105", "mm"),
    ("3 h6", "2.994", "3", "mm"),
    ("500 H9", "500", "500.155", "mm"),
])
def test_drawing_callout_limits(callout, lower, upper, units):
    result = parse_callout(callout)
    assert (result.lower, result.upper, result.units) == (Decimal(lower), Decimal(upper), units)


@pytest.mark.parametrize("callout", [
    "60", "60H7/g6", "60 in H7", "0 H7", "501 H7", "60 H99", "1.25 ±", "1.25 ± .01 REF",
    "⌖ Ø0.1 Ⓜ", "1.25 mm ±.005 in", "1.255 - 1.245", "1.25 ± .0000001",
])
def test_drawing_callout_never_guesses_partial_or_unsupported_dimensions(callout):
    with pytest.raises(ValueError):
        parse_callout(callout)


def test_tool_lookup_uses_selected_database_and_filters_unserviceable_tools(tmp_path, monkeypatch):
    database_path = tmp_path / "tools.db"
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            """
            CREATE TABLE inspection_tools (
                id TEXT PRIMARY KEY,
                asset_tag TEXT,
                name TEXT,
                status TEXT,
                next_calibration_due_on TEXT,
                category TEXT DEFAULT 'Caliper'
            )
            """
        )
        connection.executemany(
            "INSERT INTO inspection_tools(id,asset_tag,name,status,next_calibration_due_on) VALUES (?, ?, ?, ?, ?)",
            [
                ("1", "OK-1", "Current Caliper", "serviceable", date.today().isoformat()),
                ("2", "OLD-1", "Overdue Mic", "serviceable", (date.today() - timedelta(days=1)).isoformat()),
                ("3", "MAINT-1", "Maintenance Gauge", "maintenance", None),
                ("4", "RET-1", "Retired Gauge", "retired", None),
            ],
        )
        connection.commit()
    finally:
        connection.close()

    monkeypatch.setattr(tool_lookup, "get_database_path", lambda: database_path)

    assert tool_lookup.load_asset_tag_options() == [
        {"id": "1", "tag": "OK-1", "aliases": [], "name": "Current Caliper",
         "display": "OK-1 - Current Caliper", "category": "Caliper"}
    ]


def test_inspection_method_options_use_metrology_reference_data(monkeypatch):
    categories = ["ID Micrometer", "Custom Method"]

    class StubReferenceData:
        def get_categories(self):
            return categories

    monkeypatch.setattr(lookup_lists, "ReferenceData", StubReferenceData)

    assert lookup_lists.load_inspection_method_options() == categories


def test_summary_measurement_formulas_use_result_column():
    workbook = Workbook()
    sheet = workbook.active

    _write_summary(sheet)

    result_column = chr(ord("A") + MEASUREMENT_HEADERS.index("Result"))
    assert sheet["B11"].value == f'=COUNTIF(Measurements!{result_column}2:{result_column}1000,"PASS")'
    assert sheet["B12"].value == f'=COUNTIF(Measurements!{result_column}2:{result_column}1000,"FAIL")'
