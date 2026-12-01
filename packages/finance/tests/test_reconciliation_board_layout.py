from finance.reconciliation_board import _layout_rows


def _source(kind, identity):
    return {"kind": kind, "id": identity}


def _bank(identity, *sources):
    return {"id": identity, "allocations": [
        {"source": kind, "source_id": source_id} for kind, source_id in sources
    ]}


def _columns(expenses=(), debits=(), credits=(), invoices=()):
    return [("Expenses", expenses), ("Debits", debits), ("Credits", credits), ("Invoices", invoices)]


def test_one_to_one_alignment_does_not_move_unconfirmed_suggestions():
    first, second = _source("Expense", "a"), _source("Expense", "b")
    bank = _bank("debit", ("Expense", "b"))
    unmatched = _bank("open")
    rows, _ = _layout_rows(_columns([first, second], [unmatched, bank]), [unmatched, bank])
    assert rows[("Expense", "b")] == rows[("Bank", "debit")] == 0
    assert rows[("Expense", "a")] == rows[("Bank", "open")] == 1
    empty_rows, _ = _layout_rows(_columns([first, second], [unmatched]), [unmatched])
    assert empty_rows[("Expense", "a")] == empty_rows[("Bank", "open")] == 0
    assert empty_rows[("Expense", "b")] == 1


def test_grouped_payment_centers_bank_and_keeps_linked_cards_together():
    expenses = [_source("Expense", identity) for identity in ("a", "b", "c")]
    bank = _bank("payment", *[("Expense", item["id"]) for item in expenses])
    following = _bank("later", ("Expense", "d"))
    columns = _columns(expenses + [_source("Expense", "d")], [bank, following])
    rows, count = _layout_rows(columns, [bank, following])
    assert [rows[("Expense", identity)] for identity in ("a", "b", "c")] == [0, 1, 2]
    assert rows[("Bank", "payment")] == 1
    assert rows[("Expense", "d")] == rows[("Bank", "later")] == 3
    assert count == 4


def test_two_sources_center_one_bank_between_them():
    expense_a, expense_b = _source("Expense", "a"), _source("Expense", "b")
    bank = _bank("payment", ("Expense", "a"), ("Expense", "b"))
    rows, count = _layout_rows(_columns([expense_a, expense_b], [bank]), [bank])
    assert rows[("Expense", "a")] == 0
    assert rows[("Expense", "b")] == 1
    assert rows[("Bank", "payment")] == 0.5
    assert count == 2


def test_split_payments_and_cross_column_groups_do_not_overlap():
    expense = _source("Expense", "shared")
    invoice = _source("Invoice", "invoice")
    first = _bank("debit1", ("Expense", "shared"))
    second = _bank("debit2", ("Expense", "shared"))
    refund = _bank("credit", ("Expense", "shared"), ("Invoice", "invoice"))
    columns = _columns([expense], [first, second], [refund], [invoice])
    rows, count = _layout_rows(columns, [first, second, refund])
    assert rows[("Bank", "debit1")] == 0 and rows[("Bank", "debit2")] == 1
    assert rows[("Expense", "shared")] == rows[("Bank", "credit")] == rows[("Invoice", "invoice")] == 0.5
    assert count == 2


def test_independent_groups_share_rows_and_missing_sources_do_not_create_cards():
    expense = _source("Expense", "expense")
    invoice = _source("Invoice", "invoice")
    debit = _bank("debit", ("Expense", "expense"), ("Expense", "outside"))
    credit = _bank("credit", ("Invoice", "invoice"))
    rows, count = _layout_rows(_columns([expense], [debit], [credit], [invoice]), [debit, credit])
    assert rows[("Expense", "expense")] == rows[("Bank", "debit")] == 0
    assert rows[("Invoice", "invoice")] == rows[("Bank", "credit")] == 0
    assert ("Expense", "outside") not in rows and count == 1
