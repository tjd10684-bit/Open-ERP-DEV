"""Where Quality Builder reads and writes shared ERP records.

The defaults use the selected database directly. The master shell swaps in API-backed
stores (``configure``) when the application API is enabled. Qt handles inspection jobs
separately: the API uses ``job_service`` to read and save workbooks on its host. Reusable
plan editing, drawings, images and reports still use the desktop's document folder.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from customer_registry.persistence import CustomerStore
from employee_registry.persistence import EmployeeStore
from job_traveler import po_review
from job_traveler.job_model import Job, JobTraveler
from job_traveler.persistence import JobStore, JobTravelerStore
from material_certificates.job_links import JobCertificateStore
from material_certificates.persistence import CertificateStore
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderLineSummary, PurchaseOrderStore
from po_builder.po_model import PurchaseOrder, PurchaseOrderLineItem


class ProductionLookups(Protocol):
    def line_summaries(self, database=None) -> list[PurchaseOrderLineSummary]: ...
    def production_order_summaries(self) -> list[dict[str, str]]: ...
    def load_production_order(self, po_id: str) -> PurchaseOrder: ...
    def load_line(self, po_id: str, line_id: str) -> tuple[PurchaseOrder, PurchaseOrderLineItem]: ...
    def require_current(self, traveler_id: str) -> tuple[Job, JobTraveler]: ...
    def source_version(self, po_id: str, line_id: str) -> str: ...
    def job(self, job_id: str) -> Job | None: ...
    def top_level_job(self, job_id: str) -> Job | None: ...
    def child_jobs(self, job_id: str) -> list[Job]: ...
    def travelers_for_job(self, job_id: str) -> list[JobTraveler]: ...


class MetrologyLookups(Protocol):
    def asset_options(self) -> list[dict[str, Any]]: ...
    def asset_evidence(self, tag: str, measured_on: str, expected_category: str | None = None,
                       *, asset_id: str = "") -> Any: ...
    def same_asset(self, tag: str, asset_id: str) -> bool: ...
    def inspection_methods(self) -> list[str]: ...


class LocalProductionLookups:
    """PO, job and traveler reads from the selected database."""

    def line_summaries(self, database=None) -> list[PurchaseOrderLineSummary]:
        return PurchaseOrderStore.list_line_summaries(database)

    def production_order_summaries(self) -> list[dict[str, str]]:
        return po_review.production_order_summaries()

    def load_production_order(self, po_id: str) -> PurchaseOrder:
        return po_review.load_production_order(po_id)

    def load_line(self, po_id: str, line_id: str) -> tuple[PurchaseOrder, PurchaseOrderLineItem]:
        return po_review.load_line(po_id, line_id)

    def require_current(self, traveler_id: str) -> tuple[Job, JobTraveler]:
        return po_review.require_current(traveler_id)

    def source_version(self, po_id: str, line_id: str) -> str:
        return po_review.review_stamp(po_review.source_version(po_id, line_id))

    def job(self, job_id: str) -> Job | None:
        return JobStore.load(job_id)

    def top_level_job(self, job_id: str) -> Job | None:
        return JobStore.top_level(job_id)

    def child_jobs(self, job_id: str) -> list[Job]:
        return JobStore.children(job_id)

    def travelers_for_job(self, job_id: str) -> list[JobTraveler]:
        return JobTravelerStore.list_for_job(job_id)


class LocalMetrologyLookups:
    """Calibrated-equipment reads from the selected database."""

    def asset_options(self) -> list[dict[str, Any]]:
        from .modules.tool_lookup import local_asset_tag_options

        return local_asset_tag_options()

    def asset_evidence(self, tag: str, measured_on: str, expected_category: str | None = None,
                       *, asset_id: str = ""):
        from .modules.asset_traceability import local_asset_evidence

        return local_asset_evidence(tag, measured_on, expected_category, asset_id=asset_id)

    def same_asset(self, tag: str, asset_id: str) -> bool:
        from .modules.asset_traceability import local_same_asset

        return local_same_asset(tag, asset_id)

    def inspection_methods(self) -> list[str]:
        from .modules.lookup_lists import ReferenceData

        return ReferenceData().get_categories()


@dataclass
class QualityStores:
    part_builds: Any = PartBuildStore
    purchase_orders: Any = PurchaseOrderStore
    certificates: Any = CertificateStore
    job_certificates: Any = JobCertificateStore
    customers: Any = CustomerStore
    employees: Any = EmployeeStore
    production: ProductionLookups = field(default_factory=LocalProductionLookups)
    metrology: MetrologyLookups = field(default_factory=LocalMetrologyLookups)


_active = QualityStores()


def active() -> QualityStores:
    return _active


def configure(stores: QualityStores | None) -> None:
    """Use ``stores`` for Quality Builder; ``None`` restores direct database access."""
    global _active
    _active = stores if stores is not None else QualityStores()
