"""Simple printable PDF output for the general-ledger reports."""

from __future__ import annotations

from html import escape
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


def export_ledger_pdf(
    path: Path,
    title: str,
    headers: tuple[str, ...],
    rows: list[list[str]],
    summary: str,
) -> None:
    if not headers or not title:
        raise ValueError("Choose a ledger report before exporting.")
    document = SimpleDocTemplate(
        str(path), pagesize=landscape(letter), rightMargin=0.4 * inch,
        leftMargin=0.4 * inch, topMargin=0.45 * inch, bottomMargin=0.45 * inch,
    )
    styles = getSampleStyleSheet()
    story = [
        Paragraph(escape(title), styles["Title"]),
        Paragraph("Cash-basis ledger report; not tax approval.", styles["Normal"]),
        Spacer(1, 0.12 * inch),
    ]
    if summary:
        story.extend((Paragraph(escape(summary), styles["Normal"]), Spacer(1, 0.12 * inch)))
    table = Table([list(headers), *[[str(value) for value in row] for row in rows]], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#23415f")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("LEADING", (0, 0), (-1, -1), 10),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#b7c1cc")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f1f4f7")]),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(table)
    document.build(story)
