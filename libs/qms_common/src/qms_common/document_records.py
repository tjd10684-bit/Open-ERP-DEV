"""Record lookups for document workflows. Keep standalone module imports lazy."""

from . import desktop_api, record_folders

# Document Inbox labels and the corresponding stored record types.
CUSTOMER = "Contact"
PART_BUILD = "Part Build"
PURCHASE_ORDER = "Purchase Order"
JOB = "Job"
INBOX_TYPES = {
    PART_BUILD: record_folders.PART_BUILD, PURCHASE_ORDER: record_folders.PURCHASE_ORDER,
    JOB: record_folders.JOB, CUSTOMER: record_folders.CUSTOMER,
}


def customers():
    client = desktop_api.current()
    if client is not None:
        from erp_api.client import RemoteCustomerStore
        return RemoteCustomerStore(client)
    from customer_registry.persistence import CustomerStore
    return CustomerStore


def builds():
    client = desktop_api.current()
    if client is not None:
        from erp_api.client import RemotePartBuildStore
        return RemotePartBuildStore(client)
    from part_builder.persistence import PartBuildStore
    return PartBuildStore


def orders():
    client = desktop_api.current()
    if client is not None:
        from erp_api.client import RemotePurchaseOrderStore
        return RemotePurchaseOrderStore(client)
    from po_builder.persistence import PurchaseOrderStore
    return PurchaseOrderStore


def quotes():
    client = desktop_api.current()
    if client is not None:
        from erp_api.client import RemoteQuoteStore
        return RemoteQuoteStore(client)
    from quote_builder.persistence import QuoteStore
    return QuoteStore


def load_job(job_id: str):
    client = desktop_api.current()
    if client is not None:
        from erp_api.client import RemoteProductionLookups
        return RemoteProductionLookups(client).job(job_id)
    from job_traveler.persistence import JobStore
    return JobStore.load(job_id)


def job_summaries(purchase_order_id: str | None = None) -> list[dict]:
    client = desktop_api.current()
    if client is not None:
        params = {} if purchase_order_id is None else {"purchase_order_id": purchase_order_id}
        return client._get("/v1/documents/jobs", params)["jobs"]
    from job_traveler.persistence import JobStore
    if purchase_order_id is None:
        return JobStore.list_summaries()
    return JobStore.list_for_purchase_order(purchase_order_id)


def record_choices(kind: str) -> list[tuple[str, str]]:
    """(record id, label) pairs for the records files can be filed to."""
    if kind == CUSTOMER:
        return [
            (row["id"], (f"{row['customer_code']} - {row['name']}" if row["customer_code"] else row["name"])
             + (" (inactive)" if row["status"] == "Inactive" else ""))
            for row in customers().list_summaries()
        ]
    if kind == PART_BUILD:
        return [
            (row["id"], f"{row['part_number']}  REV {row['revision'] or '-'}  |  {row['customer']}"
             + (f"  |  {row['description']}" if row["description"] else ""))
            for row in builds().list_summaries()
        ]
    if kind == PURCHASE_ORDER:
        return [
            (row["id"], f"PO {row['display_number']}  |  {row['customer']}  |  {row['order_type']}"
             f"  |  received {row['date_received']}")
            for row in orders().list_summaries()
        ]
    if kind == JOB:
        return [
            (row["id"], f"PO {row['display_po_number']}  |  {row['part_number']} REV {row['revision'] or '-'}"
             f"  |  QTY {row['quantity']}  |  due {row['due_date']}  |  {row['customer']}")
            for row in job_summaries()
        ]
    raise ValueError(f"Unknown record type: {kind}")
