"""Printable material tags and the scanner payload that identifies a registry record."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
import tempfile
from uuid import UUID

from qms_common.company_profile import CompanyProfile, load_company_profile
from qms_common.document_store import copy_into_folder
from qms_common.documents import downloads_folder
from reportlab.graphics import renderPDF
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib.colors import HexColor
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas

from .persistence import LABELS_FOLDER, Certificate, CertificateStore

SCAN_PREFIX = "OPEN-ERP:CERT:"
LABEL_WIDTH = 62 * mm
LABEL_HEIGHT = 88 * mm
LABEL_DPI = 300
QR_ERROR_CORRECTION = "H"
_MARGIN = 3 * mm
TEXT_WIDTH = LABEL_WIDTH - 2 * _MARGIN
HEADER_TEXT = "MATERIAL CERT"
HEADER_SIZE = 14
MATERIAL_TAG_PREFIX = "Mat"
MATERIAL_TAG_SIZE = 12
MATERIAL_TAG_LINES = 2
SUPPLIER_SIZE = 10
CERT_SIZE = 10
HEAT_SIZE = 6
_MIN_SHRINK_SIZE = 6
_LEADING = 1.15
# Every line has a fixed slot (two for Mat:), so the QR never moves or changes size.
_TEXT_BLOCK_HEIGHT = _LEADING * (
    HEADER_SIZE + MATERIAL_TAG_LINES * MATERIAL_TAG_SIZE + SUPPLIER_SIZE + CERT_SIZE + HEAT_SIZE
)
QR_BOTTOM = 2 * mm
# The QR's own four-module white border separates it from the text above.
QR_SIZE = min(TEXT_WIDTH, LABEL_HEIGHT - _MARGIN - _TEXT_BLOCK_HEIGHT - 0.5 * mm - QR_BOTTOM)


def _canonical_id(value: str) -> str:
    try:
        identity = UUID(value)
    except (ValueError, AttributeError) as error:
        raise ValueError("This material tag does not contain a valid certificate ID.") from error
    if str(identity) != value.lower():
        raise ValueError("This material tag does not contain a valid certificate ID.")
    return str(identity)


def scan_payload(record: Certificate) -> str:
    return SCAN_PREFIX + _canonical_id(record.entity_id)


def certificate_id_from_scan(text: str) -> str:
    """Accept our QR payload (with an optional scanner Enter/Tab suffix), never cert numbers."""
    value = text.strip()
    if not value.startswith(SCAN_PREFIX):
        raise ValueError("Scan an Open ERP material tag, not a supplier barcode or certificate number.")
    return _canonical_id(value[len(SCAN_PREFIX):])


def _wrap(text: str, font_size: float, width: float) -> list[str]:
    lines: list[str] = []
    line = ""
    for word in text.split():
        if stringWidth(word, "Helvetica", font_size) > width:
            if line:
                line += " "
            for character in word:
                if stringWidth(line + character, "Helvetica", font_size) > width:
                    lines.append(line.rstrip())
                    line = ""
                line += character
            continue
        candidate = f"{line} {word}".strip()
        if stringWidth(candidate, "Helvetica", font_size) <= width:
            line = candidate
        else:
            if line:
                lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines


def _field_text(label: str, value: str) -> str:
    text = f"{label}: {value.strip() or 'Not recorded'}"
    if any(ord(character) < 32 and not character.isspace() for character in text):
        raise ValueError(f"{label} contains unsupported control characters.")
    text = " ".join(text.split())
    try:
        text.encode("winansi")
    except UnicodeEncodeError as error:
        character = text[error.start]
        raise ValueError(
            f"{label} contains a character the label font cannot print: "
            f"{character!r} (U+{ord(character):04X})."
        ) from error
    return text


def material_tag_lines(value: str) -> list[str]:
    """Wrap 'Mat: ...' at its fixed size; raise if it is empty or needs more than two lines."""
    if not value.strip():
        raise ValueError(
            "Enter a Material Tag Line for this certificate before printing a label. "
            "It is the short material description printed on the tag."
        )
    lines = _wrap(_field_text(MATERIAL_TAG_PREFIX, value), MATERIAL_TAG_SIZE, TEXT_WIDTH)
    if len(lines) > MATERIAL_TAG_LINES:
        raise ValueError(
            f"Material Tag Line is too long: it needs {len(lines)} lines at {MATERIAL_TAG_SIZE} pt "
            f"but the tag has room for {MATERIAL_TAG_LINES}. Shorten it in the registry."
        )
    return lines


def material_tag_fit(value: str) -> str:
    """Short status for the registry form while typing the Material Tag Line."""
    if not value.strip():
        return "Required for labels (prints after \"Mat:\" on up to 2 lines)."
    try:
        lines = material_tag_lines(value)
    except ValueError as error:
        return str(error)
    used = stringWidth(lines[-1], "Helvetica", MATERIAL_TAG_SIZE) / TEXT_WIDTH
    return f"Fits: {len(lines)} of {MATERIAL_TAG_LINES} lines, last line {used:.0%} full."


def _single_line(label: str, value: str, size: float, *, shrink: bool) -> tuple[str, float]:
    text = _field_text(label, value)
    while stringWidth(text, "Helvetica", size) > TEXT_WIDTH:
        if not shrink or size <= _MIN_SHRINK_SIZE:
            raise ValueError(
                f"{label} is too long to fit on one line of the 62 x 88 mm label. "
                "Shorten this field in the registry before printing; label information "
                "will not be truncated."
            )
        size -= 0.5
    return text, size


def _label_pdf_bytes(record: Certificate, company: CompanyProfile | None = None) -> bytes:
    payload = scan_payload(record)
    material = material_tag_lines(record.material_tag)
    supplier = _single_line("Supplier", record.supplier, SUPPLIER_SIZE, shrink=True)
    cert = _single_line("Cert", record.cert_number, CERT_SIZE, shrink=True)
    heat = _single_line("Heat / Lot", record.heat_number, HEAT_SIZE, shrink=False)
    company = company if company is not None else load_company_profile()
    company.validate_print_settings()
    output = BytesIO()
    canvas = Canvas(output, pagesize=(LABEL_WIDTH, LABEL_HEIGHT))
    canvas.setTitle(f"Material tag - {record.cert_number}")
    canvas.setAuthor("Open ERP")
    top = LABEL_HEIGHT - _MARGIN

    def draw(text: str, font: str, size: float, slot: float) -> None:
        nonlocal top
        canvas.setFont(font, size)
        # Baseline leaves room for descenders inside the line's slot.
        canvas.drawString(_MARGIN, top - slot * _LEADING + slot * 0.25, text)
        top -= slot * _LEADING

    if company.packing_label_mode == "Color":
        canvas.setFillColor(HexColor(company.report_color))
    else:
        canvas.setFillColorRGB(0, 0, 0)
    draw(HEADER_TEXT, "Helvetica-Bold", HEADER_SIZE, HEADER_SIZE)
    canvas.setFillColorRGB(0, 0, 0)
    for index in range(MATERIAL_TAG_LINES):
        if index < len(material):
            draw(material[index], "Helvetica", MATERIAL_TAG_SIZE, MATERIAL_TAG_SIZE)
        else:
            top -= MATERIAL_TAG_SIZE * _LEADING
    draw(supplier[0], "Helvetica", supplier[1], SUPPLIER_SIZE)
    draw(cert[0], "Helvetica", cert[1], CERT_SIZE)
    draw(heat[0], "Helvetica", heat[1], HEAT_SIZE)
    qr = QrCodeWidget(
        payload, barLevel=QR_ERROR_CORRECTION, barWidth=QR_SIZE, barHeight=QR_SIZE, barBorder=4,
    )
    drawing = Drawing(QR_SIZE, QR_SIZE)
    drawing.add(qr)
    renderPDF.draw(drawing, canvas, (LABEL_WIDTH - QR_SIZE) / 2, QR_BOTTOM)
    canvas.showPage()
    canvas.save()
    return output.getvalue()


def write_label_pdf(
    record: Certificate, destination: Path, company: CompanyProfile | None = None,
) -> Path:
    """One 62 x 88 mm tag with fixed text sizes, within the QL-800's 58 mm printable width."""
    data = _label_pdf_bytes(record, company)
    destination = Path(destination)
    destination.write_bytes(data)
    return destination


def write_label_png(
    record: Certificate, destination: Path, company: CompanyProfile | None = None,
) -> Path:
    """Render the same tag at 300 DPI for importing into P-touch Editor."""
    import fitz

    with fitz.open(stream=_label_pdf_bytes(record, company), filetype="pdf") as document:
        image = document[0].get_pixmap(dpi=LABEL_DPI, alpha=False)
        image.save(str(destination))
    return Path(destination)


def save_material_label(record: Certificate) -> Path:
    """Keep tags beside their verified certificate, without replacing any existing files."""
    certificate = CertificateStore.pdf(record)
    with tempfile.TemporaryDirectory(prefix="open-erp-material-label-") as temporary:
        image = write_label_png(record, Path(temporary) / f"Material Tag {record.entity_id}.png")
        folder = certificate.parent / LABELS_FOLDER
        folder.mkdir(parents=True, exist_ok=True)
        return copy_into_folder(image, folder).path


def copy_label_to_downloads(source: Path) -> Path:
    folder = downloads_folder() / "Open ERP - Material Labels"
    folder.mkdir(parents=True, exist_ok=True)
    return copy_into_folder(source, folder).path
