"""Card content, filtering and row alignment shared by the reconciliation boards."""

from __future__ import annotations

from .reconciliation import amount


CardKey = tuple[str, str]
CARD_COLORS = {
    "open": "#9c3131", "partial": "#e6b842", "matched": "#286b3a",
    "changed": "#9c3131", "classified": "#58616b",
}


def card_key(column: int, item: dict) -> CardKey:
    return ("Bank", item["id"]) if column in (1, 2) else (item["kind"], item["id"])


def _neighbors(entries, visible):
    neighbors = {}
    for entry in entries:
        bank = ("Bank", entry["id"])
        if bank not in visible:
            continue
        for allocation in entry["allocations"]:
            source = (allocation["source"], allocation["source_id"])
            if source in visible:
                neighbors.setdefault(bank, set()).add(source)
                neighbors.setdefault(source, set()).add(bank)
    return neighbors


def _connected(keys, neighbors):
    seen = set(keys)
    pending = list(seen)
    while pending:
        for other in neighbors.get(pending.pop(), ()):
            if other not in seen:
                seen.add(other)
                pending.append(other)
    return seen


def visible_records(
    data: dict, query: str, selected_bank: str | None, selected_source: CardKey | None, show_suggestions: bool,
) -> tuple[list[dict], list[dict]]:
    entries = data["report"]["entries"]
    sources = [*data["expenses"], *data["invoices"]]
    sources.extend(
        dict(item, kind="Delivery", reference=item["po_number"],
             description="Delivered; invoice required", state="open")
        for item in data["delivery_exceptions"]
    )
    query = query.strip().casefold()
    if not query:
        return entries, sources

    def matches(item):
        return query in " ".join(str(item.get(key, "")) for key in (
            "kind", "date", "description", "reference", "po", "customer", "part_number", "amount", "total",
            "remaining", "state", "status", "classification", "notes",
        )).casefold()

    records = {("Bank", entry["id"]): entry for entry in entries}
    records.update({(item["kind"], item["id"]): item for item in sources})
    keep = {key for key, item in records.items() if matches(item)}
    keep.update(key for key in (("Bank", selected_bank), selected_source) if key in records)
    # Include direct suggestions, but follow confirmed links through the entire group.
    if show_suggestions:
        initial = keep.copy()
        for suggestion in data["suggestions"]:
            bank = ("Bank", suggestion["bank_id"])
            source = (suggestion["source"], suggestion["source_id"])
            if bank in initial or source in initial:
                keep.update((bank, source))
    keep = _connected(keep, _neighbors(entries, records))
    return (
        [entry for entry in entries if ("Bank", entry["id"]) in keep],
        [item for item in sources if (item["kind"], item["id"]) in keep],
    )


def board_columns(entries: list[dict], sources: list[dict]) -> list[tuple[str, list[dict]]]:
    return [
        ("Expense purchases", [item for item in sources if item["kind"] == "Expense"]),
        ("Bank expenses", [entry for entry in entries if amount(entry["amount"]) < 0]),
        ("Bank credits", [entry for entry in entries if amount(entry["amount"]) >= 0]),
        ("Invoices / delivered POs", [item for item in sources if item["kind"] != "Expense"]),
    ]


def layout_rows(columns, entries) -> tuple[dict[CardKey, float], int]:
    """Group confirmed connected records, centering smaller sides within each group."""
    column_for = {}
    order = {}
    for column, (_heading, items) in enumerate(columns):
        for index, item in enumerate(items):
            key = card_key(column, item)
            column_for[key] = column
            order[key] = index
    neighbors = _neighbors(entries, column_for)
    groups, visited = [], set()
    for node in neighbors:
        if node not in visited:
            group = _connected([node], neighbors)
            groups.append(group)
            visited.update(group)
    bank_order = {entry["id"]: index for index, entry in enumerate(entries)}
    groups.sort(key=lambda group: min(bank_order[key[1]] for key in group if key[0] == "Bank"))
    rows, next_row = {}, [0, 0, 0, 0]
    for group in groups:
        by_column = {}
        for key in group:
            by_column.setdefault(column_for[key], []).append(key)
        for keys in by_column.values():
            keys.sort(key=order.__getitem__)
        start = max(next_row[column] for column in by_column)
        height = max(len(keys) for keys in by_column.values())
        for column, keys in by_column.items():
            for index, key in enumerate(keys):
                rows[key] = start + (index + 0.5) * height / len(keys) - 0.5
            next_row[column] = start + height
    for key, column in column_for.items():
        if key not in rows:
            rows[key] = next_row[column]
            next_row[column] += 1
    return rows, max(next_row, default=0)


def link_state(entry: dict, source: dict) -> str:
    if entry["status"] == "Changed source" or source["state"] == "changed":
        return "changed"
    return "matched" if entry["status"] == "Matched" and source["state"] == "matched" else "partial"


def card_content(column: int, item: dict) -> tuple[str, list[str]]:
    if column in (1, 2):
        state = ("matched" if item["status"] == "Matched" else
                 "partial" if item["status"] == "Partial match" else
                 "open" if item["status"] in ("Unresolved", "Refund Pending Allocation", "Changed source")
                 else "classified")
        outside = len(item["outside_expense_links"])
        heading = f'{item["date"]} | {item["status"]}' if outside else item["date"]
        status = f"Outside period: {outside}" if outside else item["status"]
        return state, [heading, f'${amount(item["amount"]):,.2f}', item["description"], status]
    if item["kind"] == "Delivery":
        return "open", [f'PO {item["po_number"]}', item["customer"], item["part_number"],
                        f'Invoice required: {item["invoiced"]}/{item["quantity"]}']
    state = item["state"]
    reference = f'PO {item["po"]} | ' if item["po"] else ""
    status = state.title() + ((" | Paid" if item["paid_date"] else " | Not paid")
                              if item["kind"] == "Invoice" else "")
    return state, [f'{item["date"]} | {status}', f'{item["reference"]} | {reference}{item["description"]}',
                   f'Total ${item["total"]:,.2f}', f'Open ${item["remaining"]:,.2f}']
