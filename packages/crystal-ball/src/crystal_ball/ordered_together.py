"""Pure (Tk- and database-free) search for groups of a customer's parts that keep being ordered together.

An "order" is one customer PO or release (or, more loosely, every line one customer has due on the
same day). A group is a set of two or more of that customer's parts, keyed like Crystal Ball by part
number and revision, that appears in at least ``min_orders`` different orders. Every recurring pair is
reported, with larger groups alongside them. A group of three or more parts is left out only when a
larger group was ordered together just as often, because the larger group already says so.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from itertools import combinations

MAX_GROUP_SIZE = 6


@dataclass(frozen=True)
class OrderedLine:
    order_ref: str
    customer: str
    part_number: str
    revision: str
    due_date: str
    order_label: str = ""


@dataclass
class OrderedTogether:
    customer: str
    parts: tuple[tuple[str, str], ...]
    order_labels: list[str] = field(default_factory=list)
    last_due_date: str = ""

    @property
    def times(self) -> int:
        return len(self.order_labels)


def _key(text: str) -> str:
    return text.strip().casefold()


def ordered_together(
    lines: list[OrderedLine],
    *,
    min_orders: int = 3,
    max_group_size: int = MAX_GROUP_SIZE,
    pairs_only: bool = False,
) -> list[OrderedTogether]:
    """Groups ordered together at least ``min_orders`` times, most frequent (then largest) first."""
    if min_orders < 2:
        raise ValueError("min_orders must be at least 2.")
    names: dict[str, str] = {}
    spellings: dict[tuple[str, str, str], tuple[str, str]] = {}
    orders: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    labels: dict[tuple[str, str], str] = {}
    due: dict[tuple[str, str], str] = {}
    for line in sorted(lines, key=lambda line: line.due_date):
        customer = _key(line.customer)
        part = (_key(line.part_number), _key(line.revision))
        if not customer or not part[0]:
            continue
        names[customer] = line.customer.strip()
        spellings[(customer, *part)] = (line.part_number.strip(), line.revision.strip())
        order = (customer, line.order_ref)
        orders[order].add(part)
        labels[order] = line.order_label or line.order_ref
        due[order] = max(due.get(order, ""), line.due_date)

    largest = 2 if pairs_only else max(2, max_group_size)
    by_customer: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for order, parts in orders.items():
        if len(parts) > 1:
            by_customer[order[0]].append(order)

    results: list[OrderedTogether] = []
    for customer, customer_orders in by_customer.items():
        support: dict[frozenset, list[tuple[str, str]]] = {}
        frequent = {
            frozenset([part]) for part, count in _count_parts(orders, customer_orders).items() if count >= min_orders
        }
        size = 2
        while frequent and size <= largest:
            candidates: dict[frozenset, list[tuple[str, str]]] = defaultdict(list)
            items = sorted({part for group in frequent for part in group})
            for order in customer_orders:
                present = [part for part in items if part in orders[order]]
                for combo in combinations(present, size):
                    group = frozenset(combo)
                    if all(group - {part} in frequent for part in group):
                        candidates[group].append(order)
            frequent = {group for group, found in candidates.items() if len(found) >= min_orders}
            support.update({group: candidates[group] for group in frequent})
            size += 1

        for group, found in support.items():
            if len(group) > 2 and any(group < other and len(support[other]) == len(found) for other in support):
                continue
            found = sorted(found, key=lambda order: due[order], reverse=True)
            results.append(OrderedTogether(
                customer=names[customer],
                parts=tuple(sorted(spellings[(customer, *part)] for part in group)),
                order_labels=[labels[order] for order in found],
                last_due_date=due[found[0]],
            ))
    return sorted(results, key=lambda group: (-group.times, -len(group.parts), group.customer.casefold(), group.parts))


def _count_parts(orders: dict, customer_orders: list) -> dict[tuple[str, str], int]:
    counts: dict[tuple[str, str], int] = defaultdict(int)
    for order in customer_orders:
        for part in orders[order]:
            counts[part] += 1
    return counts
