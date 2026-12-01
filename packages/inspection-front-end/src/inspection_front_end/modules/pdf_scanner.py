"""Review-assisted extraction of simple dimensional callouts from PDFs."""

from __future__ import annotations

from dataclasses import dataclass
import re
from pathlib import Path
from typing import Optional


class PdfScanError(RuntimeError):
    """Raised when a PDF cannot be scanned."""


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
