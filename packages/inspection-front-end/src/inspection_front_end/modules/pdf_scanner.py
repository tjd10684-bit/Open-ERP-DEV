"""Review-assisted extraction of simple dimensional callouts from PDFs."""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
import sys
from pathlib import Path
from typing import Optional


class PdfScanError(RuntimeError):
    """Raised when a PDF cannot be scanned."""


@dataclass(frozen=True)
class CalloutScan:
    text: str
    preview: bytes
    used_ocr: bool


def ocr_callout(preview: bytes) -> str:
    """Recognize only the rendered selection using MuPDF's local Tesseract engine."""
    import fitz

    try:
        import tessdata
    except ImportError as error:
        raise PdfScanError("OCR requires the tessdata.fast-eng package. Install it or repair Open ERP.") from error
    bundle = getattr(sys, "_MEIPASS", None)
    folder = Path(bundle) / "share" / "tessdata" if bundle else Path(tessdata.data_path())
    if not (folder / "eng.traineddata").is_file():
        raise PdfScanError("The English OCR model is missing. Reinstall tessdata.fast-eng or repair Open ERP.")
    try:
        pdf = fitz.Pixmap(preview).pdfocr_tobytes(language="eng", tessdata=str(folder))
        with fitz.open("pdf", pdf) as result:
            text = " ".join(result[0].get_text().split())
    except (OSError, fitz.FileDataError, ValueError, fitz.mupdf.FzErrorBase) as error:
        raise PdfScanError(f"Could not read the selection with OCR: {error}") from error
    if not text:
        raise PdfScanError("No text found. Draw a box around one complete callout or enter it manually.")
    return text


def scan_callout(pdf_path: str | Path, page_number: int, box: tuple[float, float, float, float]) -> CalloutScan:
    """Read a single stored balloon rectangle, not the rest of the page or the drawing."""
    import fitz

    if not all(math.isfinite(value) for value in box) or box[0] >= box[2] or box[1] >= box[3]:
        raise PdfScanError("Set a valid balloon location before scanning.")
    try:
        with fitz.open(pdf_path) as document:
            if not document.is_pdf or document.needs_pass:
                raise PdfScanError("Choose an unlocked inspection PDF.")
            if not 1 <= page_number <= len(document):
                raise PdfScanError(f"Page {page_number} is not in this drawing. Set the location again.")
            page = document[page_number - 1]
            # Text coordinates are unrotated, but get_pixmap clips in displayed coordinates.
            clip = fitz.Rect(box)
            shown = clip * page.rotation_matrix
            if shown.is_empty or not page.rect.contains(shown):
                raise PdfScanError("The balloon location is outside the page. Set the location again.")
            text = " ".join(page.get_text("text", clip=clip).split())
            # Keep even an accidentally large selection bounded on wide-format drawings.
            dpi = min(400, int(72 * 2000 / max(shown.width, shown.height)))
            if dpi < 72:
                raise PdfScanError("Select a smaller area around one callout.")
            pixmap = page.get_pixmap(clip=shown, dpi=dpi, colorspace=fitz.csRGB, alpha=False)
            preview = pixmap.tobytes("png")
    except (OSError, fitz.FileNotFoundError, fitz.FileDataError, ValueError, fitz.mupdf.FzErrorBase) as error:
        raise PdfScanError(f"Could not scan the selected PDF area: {error}") from error
    return CalloutScan(text or ocr_callout(preview), preview, not text)


@dataclass
class ProposedDimension:
    """A dimension proposed for review before becoming a characteristic."""

    text: str
    nominal: float
    plus_tolerance: float = 0.0
    minus_tolerance: float = 0.0
    units: str = ""
    description: str = "Extracted dimension"
    measurement_type: str = "direct"
    inspection_method: str = ""
    page: int = 0
    x: float = 0.0
    y: float = 0.0
    width: float = 0.0
    height: float = 0.0


def _number(value: str) -> float:
    return float(value.replace(",", "").strip())


def _dimension_from_match(match: re.Match[str]) -> Optional[ProposedDimension]:
    text = match.group(0).strip()
    normalized = text.replace(" ", "")
    normalized = normalized.lstrip("Ø⌀")

    bilateral = re.fullmatch(
        r"(?P<nominal>[+-]?\d+(?:\.\d+)?)"
        r"(?:±|\+/-)(?P<tol>\d+(?:\.\d+)?)",
        normalized,
    )
    unilateral = re.fullmatch(
        r"(?P<nominal>[+-]?\d+(?:\.\d+)?)"
        r"\+(?P<plus>\d+(?:\.\d+)?)/-(?P<minus>\d+(?:\.\d+)?)",
        normalized,
    )
    plain = re.fullmatch(r"(?P<nominal>[+-]?\d+(?:\.\d+)?)", normalized)

    if bilateral:
        tolerance = _number(bilateral.group("tol"))
        nominal = _number(bilateral.group("nominal"))
        return ProposedDimension(text, nominal, tolerance, tolerance)
    if unilateral:
        return ProposedDimension(
            text,
            _number(unilateral.group("nominal")),
            _number(unilateral.group("plus")),
            _number(unilateral.group("minus")),
        )
    if plain:
        return ProposedDimension(text, _number(plain.group("nominal")))
    return None


def extract_dimensions(text: str) -> list[ProposedDimension]:
    """Extract simple decimal dimensions and common tolerance formats."""
    pattern = re.compile(
        r"(?:[Ø⌀]\s*)?"
        r"[+-]?\d+(?:,\d{3})*(?:\.\d+)?"
        r"(?:\s*±\s*\d+(?:\.\d+)?"
        r"|\s*\+/-\s*\d+(?:\.\d+)?"
        r"|\s*\+\s*\d+(?:\.\d+)?\s*/\s*-\s*\d+(?:\.\d+)?)?"
    )
    dimensions = []
    seen = set()
    for match in pattern.finditer(text):
        raw_text = match.group(0)
        if (
            "." not in raw_text
            and "±" not in raw_text
            and "+/-" not in raw_text
            and "Ø" not in raw_text
            and "⌀" not in raw_text
        ):
            continue
        candidate = _dimension_from_match(match)
        if candidate is None:
            continue
        key = (
            candidate.nominal,
            candidate.plus_tolerance,
            candidate.minus_tolerance,
        )
        if key not in seen:
            seen.add(key)
            dimensions.append(candidate)
    return dimensions


def scan_pdf(pdf_path: str | Path) -> list[ProposedDimension]:
    """Read a PDF and return proposed dimensions with page coordinates."""
    path = Path(pdf_path)
    if not path.is_file():
        raise PdfScanError(f"PDF does not exist: {path}")
    if path.suffix.lower() != ".pdf":
        raise PdfScanError(f"Selected file is not a PDF: {path.name}")
    try:
        import fitz
    except ImportError as exc:
        raise PdfScanError(
            "PDF scanning requires PyMuPDF. "
            "Install it with: python -m pip install pymupdf"
        ) from exc

    dimensions = []
    seen = set()
    try:
        document = fitz.open(path)
        for page_number, page in enumerate(document, start=1):
            for block in page.get_text("blocks"):
                block_text = block[4]
                for dimension in extract_dimensions(block_text):
                    key = (
                        page_number,
                        round(block[0], 2),
                        round(block[1], 2),
                        dimension.nominal,
                        dimension.plus_tolerance,
                        dimension.minus_tolerance,
                    )
                    if key in seen:
                        continue
                    seen.add(key)
                    dimension.page = page_number
                    dimension.x = block[0]
                    dimension.y = block[1]
                    dimension.width = block[2] - block[0]
                    dimension.height = block[3] - block[1]
                    dimensions.append(dimension)
        document.close()
    except Exception as exc:
        raise PdfScanError(f"Could not scan PDF '{path}': {exc}") from exc
    return dimensions
