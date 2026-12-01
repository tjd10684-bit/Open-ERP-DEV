"""Stock labels: layout, colour mode, scannable part-number barcode, Downloads-only saving."""

import tkinter as tk

import pymupdf
import pytest
import zxingcpp
from PIL import Image
from qms_common.company_profile import CompanyProfile
from reportlab.lib.units import mm

from crystal_ball import gui, stock_label
from crystal_ball.projection_model import HistoryEntry, PartRecord
from crystal_ball.stock_label import (
    LABEL_HEIGHT,
    LABEL_WIDTH,
    average_text,
    label_title,
    save_stock_label,
    stock_label_pdf,
)

COLOR = CompanyProfile(packing_label_mode="Color", report_color="#D71920")
MONO = CompanyProfile(packing_label_mode="Monochrome")


def _spans(pdf: bytes):
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        page = document[0]
        size = (page.rect.width, page.rect.height)
        spans = [
            span for block in page.get_text("dict")["blocks"] for line in block.get("lines", [])
            for span in line["spans"]
        ]
    return size, spans


def _decode(png):
    return [(result.format.name, result.text) for result in zxingcpp.read_barcodes(Image.open(png))]


def test_label_is_62_by_25_mm_with_title_and_three_year_average():
    (width, height), spans = _spans(stock_label_pdf("SMT520450", "0", 2026, 50.0, COLOR))
    assert width == pytest.approx(LABEL_WIDTH, abs=0.01)
    assert height == pytest.approx(LABEL_HEIGHT, abs=0.01)
    texts = [span["text"] for span in spans]
    assert texts == ["SMT520450-0", "2026 AVG", "50"]
    for span in spans:  # everything stays inside the QL-800's printable width
        assert span["bbox"][0] >= 2.9 * mm and span["bbox"][2] <= LABEL_WIDTH - 2.9 * mm


def test_part_number_uses_company_colour_and_monochrome_is_all_black():
    _size, colour = _spans(stock_label_pdf("SMT520450", "0", 2026, 50.0, COLOR))
    assert colour[0]["color"] == 0xD71920
    assert all(span["color"] == 0 for span in colour[1:])
    _size, mono = _spans(stock_label_pdf("SMT520450", "0", 2026, 50.0, MONO))
    assert all(span["color"] == 0 for span in mono)


@pytest.mark.parametrize("part_number", ["SMT520450", "12345-678-90123-ABCD", "a1"])
def test_barcode_scans_as_the_part_number_without_revision(tmp_path, part_number):
    png, pdf = save_stock_label("Cust", part_number, "B", 2026, 12.0, company=MONO, folder=tmp_path)
    assert _decode(png) == [("Code128", part_number)]
    assert pdf.suffix == ".pdf" and pdf.is_file()


def test_long_part_numbers_shrink_to_fit_or_are_refused():
    _size, spans = _spans(stock_label_pdf("ABCDEFGHIJ-0123456789-XY", "12", 2026, 3.0, MONO))
    assert spans[0]["size"] < stock_label.PART_SIZE
    assert spans[0]["bbox"][2] <= LABEL_WIDTH - 2.9 * mm
    with pytest.raises(ValueError, match="too long"):
        stock_label_pdf("X" * 60, "0", 2026, 1.0, MONO)


def test_title_average_and_validation():
    assert label_title("SMT520450", "0") == "SMT520450-0"
    assert label_title(" P-1 ", "  ") == "P-1"
    assert average_text(4.6) == "5"
    assert average_text(1234.6) == "1,235"
    with pytest.raises(ValueError, match="blank"):
        stock_label_pdf("  ", "0", 2026, 1.0, MONO)
    with pytest.raises(ValueError, match="cannot print"):
        stock_label_pdf("P\u4e001", "0", 2026, 1.0, MONO)


def test_characters_a_barcode_would_silently_drop_are_refused():
    # reportlab would encode "P–1" (en dash) as "P1": a barcode for a different part number.
    with pytest.raises(ValueError, match="barcode cannot hold"):
        stock_label_pdf("P\u20131", "0", 2026, 1.0, MONO)
    with pytest.raises(ValueError, match="barcode cannot hold"):
        stock_label_pdf("P\u00e91", "0", 2026, 1.0, MONO)


def test_reprinting_the_same_label_reuses_the_file_and_changes_get_numbered(tmp_path):
    first, _ = save_stock_label("Sampleton", "SMT520450", "0", 2026, 50.0, company=MONO, folder=tmp_path)
    again, _ = save_stock_label("Sampleton", "SMT520450", "0", 2026, 50.0, company=MONO, folder=tmp_path)
    changed, _ = save_stock_label("Sampleton", "SMT520450", "0", 2026, 51.0, company=MONO, folder=tmp_path)
    assert first == again
    assert first.name == "Stock Label SMT520450-0 2026 - Sampleton.png"
    assert changed != first and changed.parent == tmp_path
    assert sorted(path.suffix for path in tmp_path.iterdir()) == [".pdf", ".pdf", ".png", ".png"]


@pytest.fixture
def screen(monkeypatch, tmp_path):
    part = PartRecord(
        "Sampleton", "SMT520450", "0",
        history={2023: HistoryEntry(2023, 40), 2024: HistoryEntry(2024, 50), 2025: HistoryEntry(2025, 60)},
    )
    monkeypatch.setattr(gui.CrystalBallStore, "load_parts", lambda: [part])
    monkeypatch.setattr(stock_label, "downloads_folder", lambda: tmp_path / "Downloads")
    monkeypatch.setattr(stock_label, "load_company_profile", lambda: MONO)
    root = tk.Tk()
    root.geometry("900x650")
    frame = gui.CrystalBallFrame(root)
    frame.pack(fill=tk.BOTH, expand=True)
    frame.year_var.set("2026")
    root.update()
    yield frame
    root.destroy()


def test_right_click_menu_prints_a_stock_label_to_downloads_only(screen, tmp_path, monkeypatch):
    row = screen.tree.get_children()[0]
    menu = screen.part_menu()
    labels = [menu.entrycget(index, "label") for index in range(menu.index("end") + 1)
              if menu.type(index) == "command"]
    assert labels == ["Print Stock Label...", "Update Stock...", "Edit Part Info...", "Edit History..."]
    assert menu.entrycget(0, "state") == tk.DISABLED  # nothing selected yet

    screen.tree.selection_set(row)
    screen.update()
    assert screen.part_menu().entrycget(0, "state") == tk.NORMAL
    prompts = []
    monkeypatch.setattr(gui, "show_generated_files", lambda *args, **kwargs: prompts.append((args, kwargs)))
    screen._print_stock_label()

    folder = tmp_path / "Downloads" / "Open ERP - Stock Labels"
    png = folder / "Stock Label SMT520450-0 2026 - Sampleton.png"
    assert png.is_file() and png.with_suffix(".pdf").is_file()
    assert _decode(png) == [("Code128", "SMT520450")]
    assert prompts[0][0][2] == png
    assert prompts[0][1]["folder"] == folder
    assert "2026 AVG 50" in prompts[0][1]["details"]


def test_right_click_on_a_row_selects_it_and_opens_the_menu(screen, monkeypatch):
    shown = []
    monkeypatch.setattr(tk.Menu, "tk_popup", lambda menu, *args: shown.append(menu))
    row = screen.tree.get_children()[0]
    screen.tree.see(row)
    screen.update()
    x, y, _width, height = screen.tree.bbox(row, "part")
    screen.tree.event_generate("<Button-3>", x=x + 5, y=y + height // 2)
    screen.update()
    assert screen.tree.selection() == (row,)
    assert shown and shown[0].entrycget(0, "label") == "Print Stock Label..."
    assert shown[0].entrycget(0, "state") == tk.NORMAL
