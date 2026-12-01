"""Data model for a shop Job and its accompanying Job Traveler (router/work-instruction document).

A Job is the stable record that Job Traveler, Inspection, Invoicing, and Master Schedule's Shop
Board key off via ``job_id``, instead of reaching back into PO Builder's purchase order lines
directly. Most jobs trace back to one ``PurchaseOrderLineItem`` (recorded on
``purchase_order_id``/``purchase_order_line_item_id``), but a Job can also be created standalone
(rework, internal builds, R&D) with those fields left blank. Splitting a single PO line's
quantity across more than one shop run is represented as more than one ``Job`` referencing the
same PO line.

``purchase_order_line_item_id`` is intentionally *not* a database foreign key (see
``persistence.ensure_schema``): PO Builder rewrites every line row of a purchase order on each
save, so a hard constraint on that column would corrupt or block ordinary PO saves once a Job
exists. The id value itself is stable and safe to compare against.

A Job Traveler is the shop-floor document for a Job: its header (Part #/Revision/Quantity/Due
Date/Customer, frozen at creation) plus a frozen, ordered snapshot of the Part Build's operation
list at the moment the traveler was created - the ``TravelerOperationStep`` rows never change
afterward just because the source Part Build's process is later revised. This first version is a
generate-and-print document. Master Schedule's independent Shop Board snapshots a reviewed
route and tracks operation completion without changing these printable instructions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import uuid4

DEFAULT_JOB_STATUS = "Open"


@dataclass
class Job:
    """The stable shop-floor record other modules key off of via ``job_id``."""

    purchase_order_id: str = ""
    purchase_order_line_item_id: str = ""
    part_build_id: str = ""
    part_number: str = ""
    revision: str = ""
    quantity: int = 0
    due_date: str = ""
    customer: str = ""
    po_number: str = ""
    status: str = DEFAULT_JOB_STATUS
    entity_id: str = field(default_factory=lambda: str(uuid4()))
    parent_job_id: str = ""
    quantity_per_parent: int = 1
    due_date_override: bool = False


@dataclass
class TravelerOperationStep:
    """One frozen row of the Part Build's operation list, as it existed when the traveler was
    generated. ``step_kind`` mirrors ``part_builder.part_model.OperationLine.step_kind``
    ("operation" for a costed process step, "note" for a note-only production instruction);
    charge-only lines are pricing detail and are not carried onto the traveler."""

    op_type: str = ""
    description: str = ""
    value_add: bool = False
    step_kind: str = "operation"
    entity_id: str = field(default_factory=lambda: str(uuid4()))


@dataclass
class JobTraveler:
    """The printable router/work-instruction document for a Job."""

    job_id: str = ""
    part_number: str = ""
    revision: str = ""
    quantity: int = 0
    due_date: str = ""
    customer: str = ""
    po_number: str = ""
    operation_steps: list[TravelerOperationStep] = field(default_factory=list)
    entity_id: str = field(default_factory=lambda: str(uuid4()))


@dataclass
class PurchasedComponentRequirement:
    """A purchased component requirement owned by one manufacturing job."""

    parent_job_id: str
    source_expense_id: str
    name: str
    quantity_per_parent: float
    required_quantity: float
    received: bool = False
    entity_id: str = field(default_factory=lambda: str(uuid4()))


@dataclass
class JobTree:
    """A job and traveler with its manufactured and purchased component requirements."""

    job: Job
    traveler: JobTraveler
    children: list[JobTree] = field(default_factory=list)
    purchased_requirements: list[PurchasedComponentRequirement] = field(default_factory=list)
    component_path: tuple[str, ...] = ()
    removed_job_ids: list[str] = field(default_factory=list)
