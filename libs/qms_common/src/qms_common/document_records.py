"""Record lookups for local document workflows. Keep standalone module imports lazy."""

from . import desktop_api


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
