"""Printable purchase / cut sheet for a material plan."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Callable

from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import LayoutError, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from .model import MaterialPlan, format_inches, material_colors, material_totals, normalize_material

_TABLE_STYLE = TableStyle([
    ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 9),
    ("FONT", (0, 1), (-1, -1), "Helvetica", 9),
    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#d9d9d9")),
    ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
    ("VALIGN", (0, 0), (-1, -1), "TOP"),
])


def _optional(value: float | None, digits: int = 2) -> str:
    return "-" if value is None else f"{value:,.{digits}f}"


def write_plan_pdf(plan: MaterialPlan, path: Path,
                   certificate_label: Callable[[str], str] = lambda certificate_id: certificate_id) -> Path:
    """Write the sheet to ``path``: material to order first, then the cut list by material."""
    styles = getSampleStyleSheet()
    cell = styles["BodyText"].clone("cell", fontSize=8, leading=10)
    totals = material_totals(plan.lines, plan.bar_overrides)
    palette = material_colors(plan.lines)
    story = [
        Paragraph(f"Material Plan: {_escape(plan.name) or 'Untitled'}", styles["Title"]),
        Paragraph(f"Printed {date.today().isoformat()} | Sources: {_escape(', '.join(plan.sources())) or 'None'}",
                  styles["Normal"]),
    ]
    if plan.notes.strip():
        story.append(Paragraph(f"Notes: {_escape(plan.notes)}", styles["Normal"]))
    story += [Spacer(1, 0.15 * inch), Paragraph("Material to Order", styles["Heading2"])]
    rows = [["Material", "Bar (in)", "Bars", "Bar ft", "Total ft", "Parts", "Max cuts (in)", "Drop (in)", "Check"]]
    shading = []
    for total in totals:
        color = palette.get(normalize_material(total.material)) if total.assigned else None
        if color:
            shading.append((len(rows), color))
        bar_text = format_inches(total.bar_length_in) if total.bar_length_in else "-"
        if total.overridden:
            bar_text += " (override)"
        rows.append([
            Paragraph(_escape(total.material), cell),
            Paragraph(bar_text, cell),
            "-" if total.bars is None else str(total.bars), _optional(total.bar_feet),
            f"{total.total_ft:,.2f}", str(total.quantity),
            Paragraph(", ".join(format_inches(cut) for cut in total.max_cuts), cell), _optional(total.drop_in),
            Paragraph(_escape("; ".join(total.problems())) or "OK", cell),
        ])
    story.append(_table(rows, [2.4, 0.7, 0.5, 0.7, 0.7, 0.6, 1.1, 0.8, 2.3], shading))
    story += [Spacer(1, 0.2 * inch), Paragraph("Cut List by Material", styles["Heading2"])]
    for total in totals:
        bar = f" - {format_inches(total.bar_length_in)} in bar" if total.bar_length_in else ""
        if total.overridden:
            original = ", ".join(format_inches(length) for length in total.part_builder_lengths) or "none"
            bar += f" (override; Part Builder bar {original} in)"
        story.append(Paragraph(f"{_escape(total.material)}{bar}", styles["Heading4"]))
        rows = [["Part #", "Rev", "Qty", "Max cut (in)", "Cuts/bar", "Total in", "Stock note", "Cert", "Source"]]
        for line in total.lines:
            rows.append([
                line.part_number, line.revision, str(line.quantity),
                format_inches(line.max_cut_in), str(total.cuts_per_bar(line) or "-"),
                format_inches(line.quantity * line.max_cut_in), Paragraph(_escape(line.stock_note), cell),
                Paragraph(_escape(certificate_label(line.certificate_id)) if line.certificate_id else "", cell),
                Paragraph(_escape(line.source), cell),
            ])
        color = palette.get(normalize_material(total.material)) if total.assigned else None
        story.append(_table(rows, [1.3, 0.5, 0.5, 0.9, 0.7, 0.8, 2.2, 1.1, 1.8],
                            [(row, color) for row in range(1, len(rows))] if color else []))
    path = Path(path)
    document = SimpleDocTemplate(
        str(path), pagesize=landscape(letter), leftMargin=0.5 * inch, rightMargin=0.5 * inch,
        topMargin=0.5 * inch, bottomMargin=0.5 * inch, title=f"Material Plan {plan.name}",
    )
    try:
        document.build(story)
    except LayoutError as error:
        raise ValueError("The cut sheet could not fit on the page. Check for unusually long entries.") from error
    return path


def _table(rows: list[list], widths: list[float], shading: list[tuple[int, str]] = ()) -> Table:
    table = Table(rows, colWidths=[width * inch for width in widths], repeatRows=1, splitInRow=1)
    table.setStyle(_TABLE_STYLE)
    for row, color in shading:
        table.setStyle([("BACKGROUND", (0, row), (-1, row), colors.HexColor(color))])
    return table


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
