import json
import zipfile

import pytest

from qms_common import database


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    path = database.create_database_file(tmp_path / "erp.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


def fusion_tool(guid, description, part, *, number=1, stick_out=0.75, diameter=0.25, holder="ER16 X 60mm",
                holder_part="202-7496-4", tool_type="flat end mill", unit="inches", vendor="Harvey"):
    entry = {
        "guid": guid, "type": tool_type, "unit": unit, "description": description, "vendor": vendor,
        "product-id": part, "BMC": "carbide",
        "geometry": {"DC": diameter, "SFDM": diameter, "NOF": 3, "LCF": 0.5, "OAL": 2.5, "LB": stick_out},
        "post-process": {"number": number},
    }
    if holder:
        entry["holder"] = {"description": holder, "product-id": holder_part, "vendor": "Techniks",
                           "gaugeLength": 60.96, "unit": "millimeters", "type": "holder"}
    return entry


def write_library(path, entries):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("tools.json", json.dumps({"data": entries, "version": 37}))
    return path


@pytest.fixture
def make_tool():
    return fusion_tool


@pytest.fixture
def make_library():
    return write_library


@pytest.fixture
def library_file(tmp_path):
    return write_library(tmp_path / "TJD - SYIL X7.tools", [
        fusion_tool("g1", '1/4" 3FL', "360014X", number=1, stick_out=0.85),
        fusion_tool("g2", '1/8" 2FL', "33125", number=2, stick_out=0.6, diameter=0.125),
        fusion_tool("g2", '1/8" 2FL duplicate', "33125", number=2),
        {"guid": "h1", "type": "holder", "description": "loose holder"},
        fusion_tool("g3", "PROBE", "", number=99, stick_out=None, holder="", tool_type="probe", unit="millimeters",
                    diameter=2.0, vendor=""),
    ])
