"""Bench build sheets for tool assemblies: one page per assembly."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from .model import ToolAssembly, ToolItem, format_inches, format_money

_TABLE_STYLE = TableStyle([
    ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 9),
    ("FONT", (0, 1), (-1, -1), "Helvetica", 9),
    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#d9d9d9")),
    ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
    ("VALIGN", (0, 0), (-1, -1), "TOP"),
])


def _escape(text: str) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _table(rows: list[list], widths: list[float]) -> Table:
    table = Table(rows, colWidths=[width * inch for width in widths], repeatRows=1)
    table.setStyle(_TABLE_STYLE)
    return table


def _assembly_story(assembly: ToolAssembly, items: dict[str, ToolItem], include_cost: bool) -> list:
    styles = getSampleStyleSheet()
    cell = styles["BodyText"].clone("cell", fontSize=8, leading=10)
    stick_out = assembly.stick_out()
    stick_text = f'{format_inches(stick_out)}" ({assembly.stick_out_source()})' if stick_out is not None else "-"
    story = [
        Paragraph(f"Tool Assembly Build Sheet: {_escape(assembly.label())}", styles["Title"]),
        _table([
            ["Machine", "Tool #", "Stick-out (holder face to tip)", "Printed"],
            [_escape(assembly.machine) or "-", f"T{assembly.tool_number}" if assembly.tool_number else "-",
             Paragraph(f"<b>{_escape(stick_text)}</b>", cell), date.today().isoformat()],
        ], [1.6, 0.8, 3.2, 1.9]),
        Spacer(1, 0.15 * inch),
        Paragraph("Components", styles["Heading2"]),
    ]
    header = ["Qty", "Role", "Description", "Size", "Supplier / part #"]
    widths = [0.4, 0.7, 2.4, 1.8, 2.2]
    if include_cost:
        header.append("Ext $")
        widths = [0.4, 0.7, 2.1, 1.7, 2.0, 0.6]
    rows = [header]
    for component in assembly.components:
        item = items.get(component.item_id)
        if item is None:
            rows.append([str(component.quantity), component.role, "(no longer in the catalog)", "", ""]
                        + ([""] if include_cost else []))
            continue
        supplier = item.preferred_supplier()
        description = item.label() + (f" - {component.notes}" if component.notes else "")
        if not item.is_active:
            description += " (DISCONTINUED)"
        row = [
            str(component.quantity), component.role, Paragraph(_escape(description), cell),
            Paragraph(_escape(item.size_text()), cell),
            Paragraph(_escape(" / ".join(part for part in (supplier.supplier, supplier.supplier_part) if part))
                      if supplier else "", cell),
        ]
        if include_cost:
            price = item.unit_price()
            row.append(format_money(price * component.quantity) if price is not None else "-")
        rows.append(row)
    story.append(_table(rows, widths))
    if include_cost:
        total, complete = assembly.cost(items)
        story.append(Paragraph(f"Assembly cost: {format_money(total)}{'' if complete else ' (some prices missing)'}",
                               styles["Normal"]))
    if assembly.notes:
        story += [Paragraph("Notes", styles["Heading2"]), Paragraph(_escape(assembly.notes), styles["Normal"])]
    problems = assembly.problems(items)
    if problems:
        story += [Paragraph("Check before building", styles["Heading2"]),
                  Paragraph(_escape("; ".join(problems)), styles["Normal"])]
    story += [
        Spacer(1, 0.3 * inch),
        _table([
            ["Measured stick-out", "Tool length offset (H)", "Built by", "Date"],
            ["", "", "", ""],
        ], [1.9, 1.9, 1.9, 1.8]),
    ]
    return story


def write_build_sheets(assemblies: list[ToolAssembly], items: dict[str, ToolItem], path: Path, *,
                       include_cost: bool = False) -> Path:
    if not assemblies:
        raise ValueError("Choose at least one tool assembly.")
    story: list = []
    for index, assembly in enumerate(assemblies):
        if index:
            story.append(PageBreak())
        story += _assembly_story(assembly, items, include_cost)
    path = Path(path)
    document = SimpleDocTemplate(
        str(path), pagesize=letter, leftMargin=0.5 * inch, rightMargin=0.5 * inch, topMargin=0.5 * inch,
        bottomMargin=0.5 * inch, title="Tool Assembly Build Sheet",
    )
    document.build(story)
    return path
