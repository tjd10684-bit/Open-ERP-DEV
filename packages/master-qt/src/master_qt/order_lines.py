"""Shared display preferences and part descriptions for PO and invoice lines."""

from erp_api.client import ApiClient
from po_builder.po_model import PurchaseOrder, PurchaseOrderLineItem

from .widgets import ColumnLayout

ORDER_COLUMNS = ColumnLayout(
    "po_builder/lines",
    widths={
        "Part #": 140, "Revision": 80, "Qty": 100, "Invoiced": 85, "Remaining": 100,
        "Qty Shipped": 105, "Unit Price": 100, "Ext Price": 100, "Due Date": 110, "Description": 280,
    },
    aliases={"Ordered": "Qty", "Qty Invoiced": "Qty", "Unit $": "Unit Price", "Price Each": "Unit Price"},
    legacy=("Part #", "Revision", "Qty", "Unit Price", "Due Date", "Description"),
)


def description_key(line: PurchaseOrderLineItem) -> str:
    return line.part_build_id or unlinked_part_key(line.part_number, line.revision)


def unlinked_part_key(part_number: str, revision: str) -> str:
    return f"{part_number.strip().casefold()}\n{revision.strip().casefold()}"


def line_descriptions(client: ApiClient, order: PurchaseOrder) -> dict[str, str]:
    """Each line's part description, from its linked part build or, for older unlinked lines, a matching one."""
    if not order.line_items:
        return {}
    by_key: dict[str, str] = {}
    customer = order.customer.strip().casefold()
    for row in client.part_build_summaries(include_obsolete=True):
        description = row.get("description", "")
        by_key[row["id"]] = description
        if row["customer"].strip().casefold() == customer:
            by_key.setdefault(unlinked_part_key(row["part_number"], row["revision"]), description)
    keys = {description_key(line) for line in order.line_items}
    return {key: by_key[key] for key in keys if by_key.get(key)}
