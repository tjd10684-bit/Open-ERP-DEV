from itertools import count

from crystal_ball.ordered_together import OrderedLine, ordered_together

_order_numbers = count()


def _orders(customer, *baskets):
    return [
        OrderedLine(f"order-{number}", customer, part, rev, f"2026-0{index % 9 + 1}-01", f"PO {index}")
        for index, basket in enumerate(baskets)
        for number in [next(_order_numbers)]
        for part, rev in basket
    ]


def test_every_recurring_pair_is_kept_alongside_larger_groups():
    a, b, c, d = ("A", "1"), ("B", "1"), ("C", ""), ("D", "2")
    lines = _orders("Acme", [a, b, c], [a, b, c], [a, b, c, d], [a, b], [c, d]) + _orders(" acme ", [("a", "1")])
    groups = ordered_together(lines, min_orders=3)

    assert [(group.parts, group.times) for group in groups] == [
        ((("A", "1"), ("B", "1")), 4),
        ((("A", "1"), ("B", "1"), ("C", "")), 3),
        ((("A", "1"), ("C", "")), 3),
        ((("B", "1"), ("C", "")), 3),
    ]
    assert groups[0].order_labels[0] == "PO 3" and groups[0].last_due_date == "2026-04-01"
    assert [group.parts for group in ordered_together(lines, min_orders=3, pairs_only=True)] == [
        (("A", "1"), ("B", "1")), (("A", "1"), ("C", "")), (("B", "1"), ("C", "")),
    ]


def test_a_larger_group_hides_its_equally_frequent_three_part_subsets_but_not_its_pairs():
    a, b, c, d = ("A", ""), ("B", ""), ("C", ""), ("D", "")
    groups = ordered_together(_orders("Acme", [a, b, c, d], [a, b, c, d]), min_orders=2)

    assert [len(group.parts) for group in groups] == [4, 2, 2, 2, 2, 2, 2]


def test_parts_are_only_grouped_within_one_customer_and_a_part_repeated_on_an_order_counts_once():
    lines = _orders("Acme", [("A", ""), ("A", "")], [("A", ""), ("B", "")]) + _orders("Other", [("A", ""), ("B", "")])
    assert ordered_together(lines, min_orders=2) == []
    assert ordered_together(lines + _orders("Acme", [("B", ""), ("a", "")]), min_orders=2)[0].times == 2
