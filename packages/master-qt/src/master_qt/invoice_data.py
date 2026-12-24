"""Invoice snapshots and validation for the connected workspace."""

from dataclasses import dataclass, field
from datetime import date

from customer_registry.customer_model import Customer
from erp_api.client import (
    ApiClient, RemoteOperationRates, RemotePartBuildStore, RemoteProductionLookups, RemoteQuoteStore,
)
from invoicing.invoice_model import CloseoutRow, Invoice, fallback_customer_code
from invoicing.pricing import PricingBasis, find_pricing_basis
from job_traveler import po_review
from job_traveler.scanning import traveler_id_from_scan
from po_builder.po_model import PurchaseOrder, PurchaseOrderLineItem

from .order_lines import description_key, line_descriptions


@dataclass
class InvoiceData:
    invoice: Invoice
    order: PurchaseOrder | None
    customer: Customer | None
    billed: dict[str, int]
    closed: set[str]
    closeout: list[CloseoutRow]
    saved: bool
    descriptions: dict[str, str] = field(default_factory=dict)

    def remaining(self, line: PurchaseOrderLineItem) -> int:
        pending = sum(item.quantity_invoiced for item in self.invoice.line_items
                      if item.purchase_order_line_item_id == line.entity_id)
        return line.quantity - self.billed[line.entity_id] - pending


def read_invoice(client: ApiClient, *, invoice_id: str = "", po_id: str = "", line_id: str = "") -> InvoiceData:
    invoice = client.invoice(invoice_id) if invoice_id else Invoice()
    if invoice is None:
        raise ValueError("This invoice no longer exists.")
    order = client.purchase_order(invoice.purchase_order_id if invoice_id else po_id)
    closed = client.closed_purchase_order_line_ids()
    if invoice_id:
        customer = client.customer_for_record("invoices", invoice_id, invoice.customer)
        closeout = client.invoice_closeout_rows(invoice_id)
    else:
        if order is None:
            raise ValueError("This purchase order no longer exists.")
        if order.order_type == "Blanket":
            raise ValueError("Select a linked Release, not the Blanket commitment.")
        if line_id and not any(line.entity_id == line_id for line in order.line_items):
            raise ValueError("This line is no longer on the purchase order.")
        if line_id in closed:
            raise ValueError("Reopen the closed PO line before invoicing it.")
        customer = client.customer_for_record("purchase_orders", po_id, order.customer)
        invoice.purchase_order_id = po_id
        invoice.customer = order.customer
        invoice.customer_po_number = order.po_number
        if customer:
            invoice.terms = customer.default_terms or invoice.terms
            invoice.attn = customer.attn_text()
        closeout = []
    billed = client.invoiced_quantities([line.entity_id for line in order.line_items], invoice_id) if order else {}
    descriptions = {}
    if order:
        parts = line_descriptions(client, order)
        descriptions = {line.entity_id: parts.get(description_key(line), "") for line in order.line_items}
    return InvoiceData(invoice, order, customer, billed, closed, closeout, bool(invoice_id), descriptions)


def read_scan(client: ApiClient, scan: str) -> tuple[InvoiceData, str]:
    lookups = RemoteProductionLookups(client)
    identity = traveler_id_from_scan(scan)
    job, _ = lookups.require_current(identity)
    po_review.require_invoiceable(job, top_level_job=lookups.top_level_job)
    po_id, line_id = job.purchase_order_id, job.purchase_order_line_item_id
    version = lookups.source_version(po_id, line_id)
    data = read_invoice(client, po_id=po_id, line_id=line_id)
    current, _ = lookups.require_current(identity)
    if (current.purchase_order_id, current.purchase_order_line_item_id) != (po_id, line_id) or (
        lookups.source_version(po_id, line_id) != version
    ):
        raise ValueError("The PO or traveler changed during the scan. Scan again.")
    return data, line_id


def line_price(
    client: ApiClient, customer: str, line: PurchaseOrderLineItem,
) -> float | tuple[PricingBasis, float]:
    if line.entity_id in client.closed_purchase_order_line_ids():
        raise ValueError("Reopen the closed PO line before invoicing it.")
    if line.unit_price is not None:
        return line.unit_price
    match = client.quote_line_price(customer, line.part_number, line.revision, line.quantity)
    if match is not None:
        return float(match["price_each"])
    basis = find_pricing_basis(
        customer, line.part_number, line.revision, quote_store=RemoteQuoteStore(client),
        part_store=RemotePartBuildStore(client), rates=RemoteOperationRates(client),
    )
    if not basis:
        raise ValueError("No matching Quote or Part Build. Build or quote this part before invoicing it.")
    return basis, client.quote_settings()["rounding_increment"]


def save_invoice(
    client: ApiClient, draft: Invoice, code: str, *, baseline: Invoice | None, allow_paid: bool,
) -> Invoice:
    invoice_date = date.fromisoformat(draft.date)
    new = baseline is None
    order = client.purchase_order(draft.purchase_order_id)
    if order is None:
        raise ValueError("This purchase order no longer exists.")
    if new and (order.customer, order.po_number) != (draft.customer, draft.customer_po_number):
        raise ValueError("The purchase order changed. Reload it before invoicing.")
    closed = client.closed_purchase_order_line_ids()
    original = {item.entity_id: item for item in baseline.line_items} if baseline else {}
    ordered = {line.entity_id: line for line in order.line_items}
    wanted: dict[str, int] = {}
    for item in draft.line_items:
        key = item.purchase_order_line_item_id
        line = ordered.get(key)
        previous = original.pop(item.entity_id, None)
        if not line or (previous is None and (line.part_number, line.revision) != (item.part_number, item.revision)):
            raise ValueError(f"The PO line for {item.part_number} was changed or removed. Reload the order.")
        if key in closed and previous is None:
            raise ValueError("Reopen the closed PO line before invoicing it.")
        wanted[key] = wanted.get(key, 0) + item.quantity_invoiced
    if any(item.purchase_order_line_item_id in closed for item in original.values()):
        raise ValueError("Reopen the closed PO line before removing it from the invoice.")
    billed = client.invoiced_quantities(list(wanted), "" if new else draft.entity_id)
    for key, quantity in wanted.items():
        if billed[key] + quantity > ordered[key].quantity:
            raise ValueError("This would exceed the ordered quantity. Reload the order or reduce the quantity.")
    code = code or fallback_customer_code(draft.customer)
    if new or not draft.invoice_number:
        draft.invoice_number = client.next_invoice_number(code, invoice_date)
    try:
        return client.save_invoice(draft, as_new=new, allow_paid=allow_paid, baseline=baseline)
    except ValueError as error:
        if not new or "already in use" not in str(error):
            raise
        draft.invoice_number = client.next_invoice_number(code, invoice_date)
        return client.save_invoice(draft, as_new=True)
