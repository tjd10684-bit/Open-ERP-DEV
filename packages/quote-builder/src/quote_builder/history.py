"""Read-only pricing history and quantity-separated graph data."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from qms_common import desktop_api
from qms_common.customer_links import current_customer_names
from qms_common.database import open_connection
from qms_common.inflation import CPI_ANNUAL, dollar_base_year, inflation_factor

from .persistence import ensure_schema


@dataclass(frozen=True)
class PricePoint:
    row: dict[str, object]
    day: date
    nominal: float
    value: float
    unadjusted: bool = False


def list_history(part_number: str) -> list[dict[str, object]]:
    """Match exact part spelling, ignoring case and surrounding whitespace only."""
    if not part_number.strip():
        raise ValueError("Enter a part number to view quote history.")
    client = desktop_api.current()
    if client is not None:
        return client.quote_history(part_number)
    with open_connection() as connection:
        ensure_schema(connection)
        saved = connection.execute(
            """SELECT li.id, q.id AS quote_id, q.customer, q.customer_id, li.part_number, li.revision,
                      substr(q.created_at,1,10) AS quoted_on, q.quote_number, li.quantity,
                      li.price_each, li.extended_price, '' AS notes, 'Open ERP' AS source,
                      '' AS source_file, '' AS source_sheet, NULL AS source_row
               FROM quote_line_items li JOIN quotes q ON q.id=li.quote_id
               WHERE LOWER(trim(li.part_number))=LOWER(?) AND li.price_each > 0""",
            (part_number.strip(),),
        ).fetchall()
        imported = connection.execute(
            """SELECT id, '' AS quote_id, customer, customer_id, part_number, revision, quoted_on,
                      quote_number, quantity, price_each, extended_price, notes,
                      'Imported Excel' AS source, source_file, source_sheet, source_row
               FROM historical_quote_lines WHERE LOWER(part_number)=LOWER(?)""",
            (part_number.strip(),),
        ).fetchall()
        names = current_customer_names(connection)
    rows = []
    for row in (*saved, *imported):
        record = dict(row)
        record["customer"] = names.get(record.pop("customer_id") or "", record["customer"])
        rows.append(record)
    return sorted(
        rows,
        key=lambda row: (row["quoted_on"], row["quote_number"], row["quantity"], row["id"]),
        reverse=True,
    )


def price_series(
    rows: list[dict[str, object]], *, adjusted: bool = False, today: date | None = None,
) -> tuple[dict[tuple[str, str, int], list[PricePoint]], list[str], int | None]:
    """Never connect different customers, revisions or quantity breaks."""
    today = today or date.today()
    base = dollar_base_year(today) if adjusted else None
    series: dict[tuple[str, str, int], list[PricePoint]] = {}
    excluded: list[str] = []
    for row in rows:
        try:
            day = date.fromisoformat(str(row["quoted_on"]))
        except ValueError:
            excluded.append(f'{row["quote_number"] or row["id"]}: missing/invalid quote date')
            continue
        unadjusted = adjusted and day.year == today.year and day.year not in CPI_ANNUAL
        if adjusted and day.year not in CPI_ANNUAL and not unadjusted:
            excluded.append(f'{day.isoformat()} / {row["quote_number"]}: annual CPI unavailable')
            continue
        nominal = float(row["price_each"])
        value = nominal * inflation_factor(day.year, base) if base is not None and not unadjusted else nominal
        key = (str(row["customer"]), str(row["revision"]), int(row["quantity"]))
        series.setdefault(key, []).append(PricePoint(row, day, nominal, value, unadjusted))
    for points in series.values():
        points.sort(key=lambda point: (point.day, str(point.row["id"])))
    return series, excluded, base
