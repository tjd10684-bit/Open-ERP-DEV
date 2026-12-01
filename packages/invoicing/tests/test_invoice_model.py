from invoicing.invoice_model import Invoice, InvoiceLineItem


def test_add_line_item_freezes_values_and_computes_extended_price():
    invoice = Invoice(invoice_number="SMT260928", customer="Acme Co")

    line = invoice.add_line_item("po-line-1", "SMT520760", "A", quantity_invoiced=8, price_each=21.0)

    assert invoice.line_items == [line]
    assert line.purchase_order_line_item_id == "po-line-1"
    assert line.quantity_invoiced == 8
    assert line.price_each == 21.0
    assert line.extended_price == 168.0


def test_add_line_item_defaults_quantity_shipped_to_quantity_invoiced():
    invoice = Invoice()

    line = invoice.add_line_item("po-line-1", "SMT520760", "A", quantity_invoiced=5, price_each=10.0)

    assert line.quantity_shipped == 5


def test_add_line_item_honors_an_explicit_quantity_shipped():
    invoice = Invoice()

    line = invoice.add_line_item(
        "po-line-1", "SMT520760", "A", quantity_invoiced=8, price_each=10.0, quantity_shipped=5
    )

    assert line.quantity_shipped == 5


def test_invoice_line_item_post_init_fills_in_missing_quantity_shipped():
    line = InvoiceLineItem(quantity_invoiced=4, quantity_shipped=0)

    assert line.quantity_shipped == 4


def test_invoice_total_sums_every_line_items_extended_price():
    invoice = Invoice()
    invoice.add_line_item("po-line-1", "SMT520760", "A", quantity_invoiced=4, price_each=21.0)
    invoice.add_line_item("po-line-2", "SMT520760", "A", quantity_invoiced=8, price_each=18.0)

    assert invoice.total == 4 * 21.0 + 8 * 18.0


def test_invoice_due_date_adds_net_terms_days():
    from invoicing.invoice_model import invoice_due_date

    assert invoice_due_date("2026-09-28", "NET30") == "2026-10-28"
    assert invoice_due_date("2026-09-28", "Net 45") == "2026-11-12"
    assert invoice_due_date("2026-09-28", "net10") == "2026-10-08"
    assert invoice_due_date("2026-09-28", "2/10 NET 30") == "2026-10-28"
    assert invoice_due_date("2026-09-28", "30") == "2026-10-28"
    assert invoice_due_date("2026-09-28", "Terms 30") is None
    assert invoice_due_date("2026-09-28", "Due on Receipt") == "2026-09-28"
    assert invoice_due_date("2026-09-28", "COD") == "2026-09-28"
    assert invoice_due_date("2026-09-28", "Credit Card") is None
    assert invoice_due_date("not a date", "NET30") is None
    assert Invoice(date="2026-09-28", terms="NET30").due_date == "2026-10-28"
