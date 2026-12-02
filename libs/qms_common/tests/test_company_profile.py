import struct
import sqlite3
import zlib
from io import BytesIO

import pytest

from qms_common import database
from qms_common.company_profile import (
    MAX_LOGO_BYTES,
    CompanyProfile,
    load_company_profile,
    logo_flowable,
    logo_kind,
    read_logo_file,
    save_company_profile,
)
from qms_common.database import create_database_file, get_config_dir


def tiny_png() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", 2, 1, 8, 2, 0, 0, 0)
    pixels = zlib.compress(b"\x00" + b"\xff\x00\x00" * 2)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")


def test_blank_profile_without_database_or_saved_row(tmp_path):
    assert load_company_profile(tmp_path / "missing.sqlite3") == CompanyProfile()
    path = create_database_file(tmp_path / "suite.sqlite3")
    profile = load_company_profile(path)
    assert profile == CompanyProfile()
    assert profile.letterhead_lines == []
    assert profile.author == "Open ERP"
    assert logo_flowable(profile, 100, 50) == ""


def test_save_and_load_round_trip(tmp_path):
    path = create_database_file(tmp_path / "suite.sqlite3")
    logo = tiny_png()
    save_company_profile(CompanyProfile(" Acme Machine ", "1 Main St\n\nSpringfield, ST 00000\n", "555-0100", "", logo), path)
    profile = load_company_profile(path)
    assert profile.name == "Acme Machine"
    assert profile.logo == logo
    assert profile.letterhead_lines == ["Acme Machine", "1 Main St", "Springfield, ST 00000", "555-0100"]
    assert profile.author == "Acme Machine"
    assert logo_flowable(profile, 100, 50) != ""

    save_company_profile(CompanyProfile(name="Renamed"), path)
    assert load_company_profile(path) == CompanyProfile(name="Renamed")


def test_logo_validation(tmp_path):
    assert logo_kind(tiny_png()) == "PNG"
    assert logo_kind(b"\xff\xd8\xff\xe0rest") == "JPEG"
    assert logo_kind(b"GIF89a") is None
    bad = tmp_path / "logo.gif"
    bad.write_bytes(b"GIF89a")
    with pytest.raises(ValueError, match="PNG or JPEG"):
        read_logo_file(bad)
    with pytest.raises(ValueError, match="Could not read"):
        read_logo_file(tmp_path / "missing.png")
    huge = tmp_path / "huge.png"
    huge.write_bytes(tiny_png() + b"\x00" * MAX_LOGO_BYTES)
    with pytest.raises(ValueError, match="smaller than"):
        read_logo_file(huge)
    path = create_database_file(tmp_path / "suite.sqlite3")
    with pytest.raises(ValueError, match="PNG or JPEG"):
        save_company_profile(CompanyProfile(logo=b"not an image"), path)


def test_config_dir_uses_appdata(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert get_config_dir() == tmp_path / "Open ERP"
    assert database.get_config_dir().is_dir()


def test_legacy_profile_loads_defaults_and_migrates_without_losing_logo(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE company_profile (id INTEGER PRIMARY KEY, name TEXT, address TEXT, "
            "phone TEXT, email TEXT, logo TEXT)"
        )
        connection.execute("INSERT INTO company_profile VALUES (1, 'Legacy Shop', '', '', '', '')")
    profile = load_company_profile(path)
    assert profile.name == "Legacy Shop"
    assert profile.report_color == "#D71920"
    assert profile.packing_label_mode == "Color"
    assert profile.application_icon == b""
    profile.report_color = "#12abEF"
    profile.packing_label_mode = "Monochrome"
    profile.logo = tiny_png()
    profile.application_icon = icon_png()
    save_company_profile(profile, path)
    loaded = load_company_profile(path)
    assert loaded.report_color == "#12ABEF"
    assert loaded.packing_label_mode == "Monochrome"
    assert loaded.logo == tiny_png()
    assert loaded.application_icon == profile.application_icon
    save_company_profile(loaded, path)
    assert load_company_profile(path) == loaded


@pytest.mark.parametrize("color,foreground", [
    ("#D71920", "#FFFFFF"), ("#FFFFFF", "#000000"), ("#FFFF00", "#000000"),
    ("#000000", "#FFFFFF"), ("#003399", "#FFFFFF"),
])
def test_company_color_header_contrast(color, foreground):
    assert CompanyProfile(report_color=color).header_text_color == foreground


@pytest.mark.parametrize("settings", [
    {"report_color": "red"}, {"report_color": "#123"}, {"report_color": "#12345G"},
    {"packing_label_mode": "unexpected"},
])
def test_invalid_print_settings_do_not_replace_saved_profile(tmp_path, settings):
    path = create_database_file(tmp_path / "suite.sqlite3")
    saved = CompanyProfile(name="Original")
    save_company_profile(saved, path)
    with pytest.raises(ValueError):
        save_company_profile(CompanyProfile(**settings), path)
    assert load_company_profile(path) == saved


def icon_png(size=(256, 256)) -> bytes:
    from PIL import Image

    output = BytesIO()
    Image.new("RGBA", size, (0, 200, 80, 128)).save(output, format="PNG")
    return output.getvalue()


def test_application_icon_is_shared_by_the_database_but_separate_from_report_logo(tmp_path):
    first = create_database_file(tmp_path / "first.sqlite3")
    second = create_database_file(tmp_path / "second.sqlite3")
    profile = CompanyProfile(name="Example", logo=tiny_png(), application_icon=icon_png())
    save_company_profile(profile, first)
    assert load_company_profile(first) == profile
    assert load_company_profile(second).application_icon == b""
    profile.application_icon = b""
    save_company_profile(profile, first)
    assert load_company_profile(first).logo == tiny_png()
    assert load_company_profile(first).application_icon == b""


@pytest.mark.parametrize("data", [b"not an image", b"\x89PNG\r\n\x1a\nbroken", icon_png((128, 256))])
def test_invalid_application_icon_does_not_replace_saved_profile(tmp_path, data):
    path = create_database_file(tmp_path / "suite.sqlite3")
    saved = CompanyProfile(name="Original", application_icon=icon_png())
    save_company_profile(saved, path)
    with pytest.raises(ValueError, match="application icon"):
        save_company_profile(CompanyProfile(name="Changed", application_icon=data), path)
    assert load_company_profile(path) == saved


def test_corrupt_saved_icon_is_reported_without_breaking_letterhead(tmp_path, caplog):
    path = create_database_file(tmp_path / "suite.sqlite3")
    save_company_profile(CompanyProfile(name="Example", logo=tiny_png()), path)
    with database.open_connection(path) as connection:
        connection.execute("UPDATE company_profile SET application_icon='not valid base64'")
    profile = load_company_profile(path)
    assert profile.name == "Example" and profile.logo == tiny_png()
    assert profile.application_icon == b""
    assert "Could not load the company application icon" in caplog.text
