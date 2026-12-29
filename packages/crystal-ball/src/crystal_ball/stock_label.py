"""Printable 62 x 25 mm stock labels for parts on the shelf (Brother QL-800, 62 mm roll).

A label shows the part number and revision in large type, the Crystal Ball year and its
three-year average below it, and a Code 128 barcode of the part number that a scanner types
into any part-number field. Labels are a convenience: they are saved only to the user's
Downloads folder, never to the database or the document folder.
"""

from __future__ import annotations

import tempfile
from io import BytesIO
from pathlib import Path

from qms_common.company_profile import CompanyProfile, load_company_profile
from qms_common.document_store import copy_into_folder
from qms_common.documents import downloads_folder
from reportlab.graphics.barcode.code128 import Code128
from reportlab.lib.colors import HexColor
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas

LABEL_WIDTH = 62 * mm
LABEL_HEIGHT = 25 * mm
LABEL_DPI = 300
DOWNLOADS_SUBFOLDER = "Open ERP - Stock Labels"

# The QL-800 cannot print the outer ~2 mm of a 62 mm roll, so text keeps 3 mm clear.
_SIDE_MARGIN = 3 * mm
TEXT_WIDTH = LABEL_WIDTH - 2 * _SIDE_MARGIN
_TOP_MARGIN = 1.5 * mm
_BOTTOM_MARGIN = 1.5 * mm
_FONT = "Helvetica-Bold"
PART_SIZE = 20
_MIN_PART_SIZE = 10
DETAIL_SIZE = 12
_DETAIL_GAP = 4 * mm  # space between "2026 AVG" and the number, as on the hand-made labels
_LEADING = 1.12

# Barcode bars are whole printer dots wide so the 300-DPI PNG stays crisp and scannable.
_DOT = 72 / LABEL_DPI
_MAX_BAR_DOTS = 4
_MIN_BAR_DOTS = 2
_QUIET_MODULES = 10  # Code 128 needs 10 narrow bars of white space on each side


def _checked(text: str, label: str) -> str:
    value = " ".join(str(text or "").split())
    if not value:
        raise ValueError(f"{label} is blank; a stock label needs it.")
    try:
        value.encode("winansi")
    except UnicodeEncodeError as error:
        character = value[error.start]
        raise ValueError(
            f"{label} contains a character the label font cannot print: {character!r} (U+{ord(character):04X})."
        ) from error
    return value


def label_title(part_number: str, revision: str) -> str:
    """The large line: ``PART-REV``, or just the part number when there is no revision."""
    part = _checked(part_number, "Part number")
    revision = " ".join(str(revision or "").split())
    return f"{part}-{revision}" if revision else part


def average_text(average: float) -> str:
    """Whole-number average with thousands separators, matching the Crystal Ball table."""
    return f"{round(average):,}"


def _part_font_size(title: str) -> float:
    size = PART_SIZE
    while stringWidth(title, _FONT, size) > TEXT_WIDTH:
        if size <= _MIN_PART_SIZE:
            raise ValueError(
                f"Part number {title!r} is too long to fit a 62 mm stock label even at {_MIN_PART_SIZE} pt."
            )
        size -= 0.5
    return size


def _barcode(part_number: str) -> Code128:
    """Largest whole-dot Code 128 whose bars stay printable and whose quiet zones stay on the label."""
    value = _checked(part_number, "Part number")
    # reportlab silently drops characters Code 128 cannot hold, which would scan as a different
    # part number (e.g. "P–1" with an en dash scans as "P1"), so refuse them instead.
    unsupported = sorted({character for character in value if not 32 <= ord(character) <= 126})
    if unsupported:
        shown = ", ".join(f"{character!r} (U+{ord(character):04X})" for character in unsupported)
        raise ValueError(
            f"Part number {value!r} contains {shown}, which a barcode cannot hold. "
            "Retype it with plain keyboard characters (for example a normal hyphen)."
        )
    modules = Code128(value, barWidth=1, quiet=0).width
    for dots in range(_MAX_BAR_DOTS, _MIN_BAR_DOTS - 1, -1):
        bar = dots * _DOT
        if modules * bar <= TEXT_WIDTH and (modules + 2 * _QUIET_MODULES) * bar <= LABEL_WIDTH:
            return Code128(value, barWidth=bar, barHeight=1, quiet=0)
    raise ValueError(
        f"Part number {value!r} is too long for a scannable barcode on a 62 mm stock label."
    )


def stock_label_pdf(
    part_number: str, revision: str, year: int, average: float, company: CompanyProfile | None = None,
) -> bytes:
    """One 62 x 25 mm label as PDF bytes."""
    title = label_title(part_number, revision)
    detail_left = f"{int(year)} AVG"
    detail_right = average_text(average)
    part_size = _part_font_size(title)
    barcode = _barcode(part_number)
    company = company if company is not None else load_company_profile()
    company.validate_print_settings()

    output = BytesIO()
    # invariant=1 leaves out the creation time, so reprinting an identical label gives an
    # identical file that copy_into_folder reuses instead of numbering a duplicate.
    canvas = Canvas(output, pagesize=(LABEL_WIDTH, LABEL_HEIGHT), invariant=1)
    canvas.setTitle(f"Stock label - {title}")
    canvas.setAuthor("Open ERP")

    title_width = stringWidth(title, _FONT, part_size)
    detail_width = (
        stringWidth(detail_left, _FONT, DETAIL_SIZE) + _DETAIL_GAP + stringWidth(detail_right, _FONT, DETAIL_SIZE)
    )
    title_x = (LABEL_WIDTH - title_width) / 2
    # The second line starts under the part number, like the hand-made labels.
    detail_x = max(_SIDE_MARGIN, min(title_x, (LABEL_WIDTH - detail_width) / 2))

    top = LABEL_HEIGHT - _TOP_MARGIN
    # Fixed slots (sized for the full font) keep the barcode in the same place on every label.
    title_baseline = top - PART_SIZE * 0.8
    detail_baseline = title_baseline - PART_SIZE * 0.25 - DETAIL_SIZE * _LEADING
    if company.packing_label_mode == "Color":
        canvas.setFillColor(HexColor(company.report_color))
    else:
        canvas.setFillColorRGB(0, 0, 0)
    canvas.setFont(_FONT, part_size)
    canvas.drawString(title_x, title_baseline, title)
    canvas.setFillColorRGB(0, 0, 0)
    canvas.setFont(_FONT, DETAIL_SIZE)
    canvas.drawString(detail_x, detail_baseline, detail_left)
    canvas.drawRightString(detail_x + detail_width, detail_baseline, detail_right)

    bar_top = detail_baseline - DETAIL_SIZE * 0.35 - 1 * mm
    barcode.barHeight = bar_top - _BOTTOM_MARGIN
    # Snap the left edge to the dot grid so every bar lands on whole printer dots.
    bar_x = round((LABEL_WIDTH - barcode.width) / 2 / _DOT) * _DOT
    barcode.drawOn(canvas, bar_x, _BOTTOM_MARGIN)
    canvas.showPage()
    canvas.save()
    return output.getvalue()


def stock_label_png(pdf: bytes, destination: Path) -> Path:
    """Render label PDF bytes at 300 DPI for P-touch Editor."""
    import fitz

    with fitz.open(stream=pdf, filetype="pdf") as document:
        document[0].get_pixmap(dpi=LABEL_DPI, alpha=False).save(str(destination))
    return Path(destination)


def stock_label_stem(customer: str, part_number: str, revision: str, year: int) -> str:
    """The label's file name without its suffix. ``customer`` only keeps file names distinct when two
    customers share a part number."""
    customer = " ".join(str(customer or "").split())
    return f"Stock Label {label_title(part_number, revision)} {year}" + (f" - {customer}" if customer else "")


def keep_stock_label(png: Path, pdf: Path, stem: str, folder: Path | None = None) -> tuple[Path, Path]:
    """Copy a drawn label into ``folder`` (Downloads\\Open ERP - Stock Labels); returns (png, pdf).

    Existing files are never overwritten: an identical label is reused, a different one is numbered.
    """
    target = Path(folder) if folder is not None else downloads_folder() / DOWNLOADS_SUBFOLDER
    target.mkdir(parents=True, exist_ok=True)
    return copy_into_folder(png, target, f"{stem}.png").path, copy_into_folder(pdf, target, f"{stem}.pdf").path


def save_stock_label(
    customer: str, part_number: str, revision: str, year: int, average: float,
    company: CompanyProfile | None = None, folder: Path | None = None,
) -> tuple[Path, Path]:
    """Draw the label and keep it as PNG and PDF (``keep_stock_label``); returns (png, pdf)."""
    pdf = stock_label_pdf(part_number, revision, year, average, company)
    stem = stock_label_stem(customer, part_number, revision, year)
    with tempfile.TemporaryDirectory(prefix="open-erp-stock-label-") as temporary:
        pdf_path = Path(temporary) / "label.pdf"
        pdf_path.write_bytes(pdf)
        png_path = stock_label_png(pdf, Path(temporary) / "label.png")
        return keep_stock_label(png_path, pdf_path, stem, folder)
