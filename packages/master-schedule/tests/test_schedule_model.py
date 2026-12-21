from datetime import date
import pytest

from master_schedule.schedule_model import (
    BLANKET,
    CLOSED,
    COMPLETE,
    DELIVERED,
    IN_PROCESS,
    NEW,
    PAID,
    TAG_BLANKET,
    TAG_CLOSED,
    TAG_DONE,
    TAG_LATE,
    TAG_SOON,
    TAG_STOCKED,
    TAG_INVOICE_SOON,
    InvoiceRef,
    ScheduleRow,
    apply_stock,
    blanket_lines,
    due_to_auto_close,
    filter_rows,
    paid_view_start,
    sort_key,
    summarize,
    summarize_blankets,
)

TODAY = date(2026, 10, 1)


def _row(**overrides) -> ScheduleRow:
    values = dict(
        line_id="line",
        purchase_order_id="po",
        po_number="12357",
        customer="Sampleton",
        part_number="SMT520760",
        revision="A",
        quantity=10,
        due_date="2026-10-20",
    )
    values.update(overrides)
    return ScheduleRow(**values)


def _invoice(quantity: int, paid: str = "", invoice_date: str = "2026-09-01", number: str = "INV1") -> InvoiceRef:
    return InvoiceRef(
        invoice_id=number, invoice_number=number, date=invoice_date, terms="NET30",
        paid_date=paid, quantity=quantity, price_each=5.0,
    )


def test_status_precedence():
    assert _row().status == NEW
    assert _row(has_job=True).status == NEW
    assert _row(has_job=True, manual_status=COMPLETE).status == NEW
    assert _row(board_location="Material").status == IN_PROCESS
    assert _row(board_location="Inspection", board_has_steps=True, board_unfinished=False).status == COMPLETE
    assert _row(manual_status=COMPLETE, invoices=[_invoice(4)]).status == NEW
    assert _row(invoices=[_invoice(4), _invoice(6, number="INV2")]).status == NEW
    assert _row(board_location="Delivered", invoices=[_invoice(10)]).status == DELIVERED
    assert _row(invoices=[_invoice(10, paid="2026-09-20")]).billing_status == PAID
    assert _row(invoices=[_invoice(10, paid="2026-09-20")], closed=True).status == CLOSED
    assert _row(board_location="Delivered", invoices=[_invoice(10, paid="2026-09-20")]).can_close
    assert not _row(invoices=[_invoice(10, paid="2026-09-20")]).can_close
    assert not _row(invoices=[_invoice(10)]).can_close


def test_paid_auto_close_counts_from_the_latest_payment_delivery_or_reopening():
    row = _row(board_location="Delivered",
               invoices=[_invoice(4, paid="2026-07-20"), _invoice(6, paid="2026-07-25", number="INV2")])
    delivered = "2026-07-10T12:00:00+00:00"
    assert paid_view_start(row, delivered) == date(2026, 7, 25)
    assert paid_view_start(row, "2026-07-30T12:00:00+00:00") == date(2026, 7, 30)
    assert paid_view_start(row, delivered, ["2026-07-01T12:00:00+00:00", "2026-08-15T12:00:00+00:00"]) == date(2026, 8, 15)
    assert not due_to_auto_close(row, delivered, [], date(2026, 9, 22))
    assert due_to_auto_close(row, delivered, [], date(2026, 9, 23))
    assert not due_to_auto_close(row, delivered, ["2026-08-15T12:00:00+00:00"], date(2026, 9, 23))
    # Out of Paid, or a date that can't be read, never closes on a guess.
    assert paid_view_start(_row(board_location="Delivered", invoices=[_invoice(10)]), delivered) is None
    assert paid_view_start(_row(invoices=[_invoice(10, paid="2026-07-20")]), delivered) is None
    assert paid_view_start(row, "x") is None


def test_unit_price_prefers_latest_invoice_over_quote():
    assert _row().unit_price is None
    assert _row(quoted_price=4.0).total_price == 40.0
    row = _row(
        quoted_price=4.0,
        invoices=[_invoice(2, invoice_date="2026-09-01"), InvoiceRef("b", "INV2", "2026-09-15", "NET30", "", 3, 6.0)],
    )
    assert row.latest_invoice.invoice_number == "INV2"
    assert row.unit_price == 6.0
    assert row.open_value == 5 * 6.0


def test_row_tags():
    assert _row(due_date="2026-09-30").tag(TODAY) == TAG_LATE
    assert _row(due_date="2026-10-06").tag(TODAY) == TAG_SOON
    assert _row(due_date="2026-10-07").tag(TODAY) == ""
    assert _row(due_date="").tag(TODAY) == ""
    assert _row(board_location="Delivered", due_date="2026-09-01", invoices=[_invoice(10, paid="2026-09-20")]).tag(TODAY) == TAG_DONE
    # Delivered on time, but the invoice (2026-08-01 + 30 days) is past due and unpaid.
    assert _row(invoices=[_invoice(10, invoice_date="2026-08-01")]).tag(TODAY) == TAG_LATE
    assert _row(closed=True, due_date="2026-09-01").tag(TODAY) == TAG_CLOSED


@pytest.mark.parametrize("invoice_day,paid,expected", [
    ("2026-09-01", "", TAG_INVOICE_SOON),
    ("2026-09-06", "", TAG_INVOICE_SOON),
    ("2026-09-07", "", TAG_DONE),
    ("2026-08-31", "", TAG_LATE),
    ("2026-09-01", "2026-10-01", TAG_DONE),
])
def test_invoice_due_soon_boundaries(invoice_day, paid, expected):
    row = _row(board_location="Delivered", invoices=[_invoice(10, paid=paid, invoice_date=invoice_day)])
    assert row.tag(TODAY) == expected


def test_due_soon_keeps_late_sync_and_closed_priorities():
    invoice = _invoice(4, invoice_date="2026-09-02")
    assert _row(invoices=[invoice], due_date="2026-09-30").tag(TODAY) == TAG_LATE
    assert _row(invoices=[invoice], traveler_out_of_sync=True).tag(TODAY) == "traveler_out_of_sync"
    assert _row(invoices=[invoice], closed=True).tag(TODAY) == TAG_CLOSED
    assert _row(invoices=[invoice], due_date="2026-10-20").tag(TODAY) == TAG_INVOICE_SOON
    assert _row(invoices=[invoice], due_date="2026-10-20").tag(TODAY, include_invoice_soon=False) == ""
    invalid = InvoiceRef("bad", "BAD", "bad", "NET30", "", 10, 1)
    assert _row(invoices=[invalid]).tag(TODAY) == ""

def test_summary_ignores_closed_rows():
    rows = [
        _row(line_id="late", due_date="2026-09-25", quoted_price=2.0),
        _row(line_id="week", due_date="2026-10-05"),
        _row(line_id="not_due", invoices=[_invoice(10, invoice_date="2026-09-20", number="A")]),
        _row(line_id="past_due", invoices=[_invoice(4, invoice_date="2026-08-01", number="B")]),
        _row(line_id="closed", closed=True, due_date="2026-09-01", quoted_price=99.0),
    ]
    summary = summarize(rows, TODAY)
    assert summary.line_count == 4
    assert summary.late_count == 1
    assert summary.due_this_week == 1
    assert summary.invoiced_not_due == 50.0
    assert summary.past_due_invoice_count == 1
    assert summary.past_due_invoice_amount == 20.0
    assert summary.open_value == 10 * 2.0 + 6 * 5.0


def test_filter_and_sort():
    rows = [
        _row(line_id="a", customer="Acme", due_date=""),
        _row(line_id="b", customer="Sampleton", comment="rush job", due_date="2026-10-02"),
        _row(line_id="c", customer="Sampleton", board_location="Material", due_date="2026-10-01"),
    ]
    assert [r.line_id for r in filter_rows(rows, customer="sampleton")] == ["b", "c"]
    assert [r.line_id for r in filter_rows(rows, search="RUSH")] == ["b"]
    assert [r.line_id for r in filter_rows(rows, status=IN_PROCESS)] == ["c"]
    assert [r.line_id for r in sorted(rows, key=sort_key)] == ["c", "b", "a"]


def test_search_matches_any_linked_invoice_number():
    rows = [
        _row(line_id="invoiced", invoices=[
            _invoice(4, number="SMT261005"),
            _invoice(6, invoice_date="2026-09-10", number="SMT261006"),
        ]),
        _row(line_id="other", invoices=[_invoice(10, number="OTHER")]),
        _row(line_id="unbilled"),
    ]
    assert [row.line_id for row in filter_rows(rows, search="  smt261005  ")] == ["invoiced"]
    assert [row.line_id for row in filter_rows(rows, search="1006")] == ["invoiced"]
    assert filter_rows(rows, search="missing") == []
    assert filter_rows(rows, search="SMT261005", customer="Other") == []

def test_blanket_balance_is_never_late_or_due_this_week():
    balance = _row(manual_status=BLANKET, due_date="2026-09-01")
    assert balance.status == BLANKET
    assert not balance.is_late(TODAY)
    assert balance.tag(TODAY) == TAG_BLANKET
    soon = _row(manual_status=BLANKET, due_date="2026-10-03")
    assert summarize([balance, soon], TODAY).late_count == 0
    assert summarize([balance, soon], TODAY).due_this_week == 0


def test_blanket_lines_group_releases_with_their_balance():
    rows = [
        _row(line_id="r1", part_number="P1", quantity=36, due_date="2026-09-18", closed=True, invoices=[_invoice(36, paid="2026-10-01")]),
        _row(line_id="r2", part_number="p1 ", quantity=12, due_date="2026-10-02", invoices=[_invoice(12)]),
        _row(line_id="b1", part_number="P1", quantity=96, due_date="2026-12-31", manual_status=BLANKET),
        _row(line_id="b2", part_number="P2", quantity=20, due_date="2026-10-15", manual_status=BLANKET),
        _row(line_id="other", purchase_order_id="po2", part_number="P1", quantity=5),
        _row(line_id="b3", part_number="P3", quantity=10, due_date="2026-12-31", manual_status=BLANKET,
             invoices=[_invoice(10)]),
    ]
    blankets = {blanket.part_number: blanket for blanket in blanket_lines(rows)}

    p1 = blankets["P1"]
    assert (p1.blanket_quantity, p1.released, p1.delivered, p1.remaining) == (144, 48, 48, 96)
    assert (p1.end_date, p1.last_release, p1.unit_price, p1.remaining_value) == ("2026-12-31", "2026-10-02", 5.0, 480.0)
    assert p1.tag(TODAY) == ""
    assert blankets["P2"].tag(TODAY) == TAG_SOON
    assert blankets["P3"].remaining == 0 and blankets["P3"].tag(TODAY) == TAG_DONE

    totals = summarize_blankets(list(blankets.values()))
    assert (totals.open_count, totals.po_count) == (2, 1)
    assert (totals.blanket_quantity, totals.released, totals.remaining) == (164, 48, 116)
    assert totals.remaining_value == 96 * 5.0  # P2 has no known price


def test_apply_stock_shares_the_shelf_count_and_flags_covered_blankets():
    rows = [
        _row(line_id="r1", part_number="P1", quantity=10, due_date="2026-10-05"),  # released, not delivered
        _row(line_id="b1", part_number="P1", quantity=30, due_date="2026-12-31", manual_status=BLANKET),
        _row(line_id="b2", purchase_order_id="po2", part_number="P1", quantity=50, due_date="2027-03-01",
             manual_status=BLANKET),
        _row(line_id="b3", part_number="P2", quantity=20, due_date="2026-12-31", manual_status=BLANKET),
        _row(line_id="b4", part_number="P3", quantity=20, due_date="2026-12-31", manual_status=BLANKET),
    ]
    blankets = {(blanket.purchase_order_id, blanket.part_number): blanket for blanket in blanket_lines(rows)}
    counts = {
        ("sampleton", "p1", "a"): (60, "2026-10-01"),
        ("sampleton", "p2", "a"): (25, "2026-09-30"),
    }
    apply_stock(list(blankets.values()), counts)

    first, second = blankets[("po", "P1")], blankets[("po2", "P1")]
    assert (first.needed, first.stock, first.to_make) == (40, 60, 0)  # soonest end date takes from stock first
    assert first.covered_by_stock and first.tag(TODAY) == TAG_STOCKED
    assert (second.stock, second.to_make, second.stock_checked) == (20, 30, "2026-10-01")
    assert blankets[("po", "P2")].stock == 25 and blankets[("po", "P2")].to_make == 0
    never_counted = blankets[("po", "P3")]
    assert never_counted.stock is None and never_counted.to_make == 20 and not never_counted.covered_by_stock

    totals = summarize_blankets(list(blankets.values()))
    assert (totals.stock, totals.to_make, totals.covered_count) == (80, 50, 2)  # P2's extra 5 not counted