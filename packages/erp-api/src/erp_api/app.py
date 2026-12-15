"""FastAPI routes. Every route needs the bearer token; money is sent as decimal strings."""

import base64
import binascii
import logging
import secrets
import sqlite3
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Path, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from customer_registry.customer_model import Contact, Customer
from customer_registry.persistence import CustomerInUseError, CustomerStore, StaleCustomerError
from employee_registry.persistence import Employee, EmployeeStore
from inspection_front_end.stores import LocalMetrologyLookups, LocalProductionLookups
from job_traveler import po_review
from job_traveler.job_model import Job, JobTraveler, JobTree
from material_certificates.persistence import (
    MAX_UPLOAD_BYTES, Certificate, CertificateStore, StaleCertificateError,
)
from master_schedule.board_model import BoardCard, BoardStep
from master_schedule.board_store import BoardStore
from master_schedule.capacity import CapacityStore, Machine
from master_schedule.persistence import ScheduleStore
from master_schedule.schedule_model import InvoiceRef, ScheduleRow
from part_builder import deletion as part_deletion
from part_builder.operation_rates import OperationRate, OperationRates, work_center_choices
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore, ensure_schema as ensure_part_schema
from invoicing.invoice_model import Invoice, InvoiceLineItem
from invoicing.persistence import (
    InvoiceStore, MissingInvoiceError, PaidInvoiceError, PaymentConflictError, StalePaymentError,
)
from invoicing.deletion import InvoiceDeletionSnapshotError
from invoicing.status import InvoiceStatus, invoice_statuses
from po_builder import deletion as po_deletion
from po_builder.persistence import DueDateChange, DueDateHistoryEntry, OrderAction, OrderActionEntry, PurchaseOrderStore
from po_builder.po_model import PurchaseOrder, PurchaseOrderLineItem
from qms_common.database import DatabaseError, StaleRecordError, database_backend, open_connection
from qms_common.document_store import DocumentStoreError
from qms_common.postgresql_backup import PostgreSQLBackupError
from quote_builder.persistence import QuoteSettingsStore, QuoteStore
from quote_builder.quote_model import Quote
from quote_builder.followup import FollowUp, FollowUpStore
from time_tracker.persistence import SessionStore, WorkSession
from tooling_library.churn import ChurnProfile

API_VERSION = "1"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")
logger = logging.getLogger(__name__)


class InvoiceStatusOut(BaseModel):
    id: str
    invoice_number: str
    customer: str
    po_number: str
    invoice_date: str
    terms: str
    due_date: str | None
    total: str
    paid_date: str
    paid: bool
    outstanding: bool
    aging: str
    days_overdue: int

    @classmethod
    def from_status(cls, status: InvoiceStatus) -> "InvoiceStatusOut":
        return cls(
            id=status.entity_id, invoice_number=status.invoice_number, customer=status.customer,
            po_number=status.po_number, invoice_date=status.invoice_date, terms=status.terms,
            due_date=status.due_date, total=str(status.total), paid_date=status.paid_date,
            paid=status.paid, outstanding=status.outstanding, aging=status.aging,
            days_overdue=status.days_overdue,
        )


class InvoiceStatusList(BaseModel):
    as_of: str
    invoices: list[InvoiceStatusOut]


def _decimal_text(value: float) -> str:
    return format(Decimal(str(value)), "f")


_QUOTE_AMOUNT_FIELDS = {
    "part_cost_snapshot", "value_add_cost_snapshot", "non_value_add_cost_snapshot",
    "price_each", "extended_price", "calculated_price_each", "min_charge", "min_cost",
    "value_add_cost", "other_cost", "total_cost", "rounding_increment",
}


def _quote_amounts(value: object, convert) -> object:
    if isinstance(value, dict):
        return {
            key: convert(item) if key in _QUOTE_AMOUNT_FIELDS and item is not None
            else _quote_amounts(item, convert)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_quote_amounts(item, convert) for item in value]
    return value


class ScheduleInvoiceOut(BaseModel):
    invoice_id: str
    invoice_number: str
    date: str
    terms: str
    paid_date: str
    quantity: int
    price_each: str

    @classmethod
    def from_invoice(cls, invoice: InvoiceRef) -> "ScheduleInvoiceOut":
        return cls(**{**asdict(invoice), "price_each": _decimal_text(invoice.price_each)})


class ScheduleRowOut(BaseModel):
    line_id: str
    purchase_order_id: str
    po_number: str
    customer: str
    part_number: str
    revision: str
    quantity: int
    due_date: str
    has_job: bool
    manual_status: str
    comment: str
    closed: bool
    cancellation_state: str
    quoted_price: str | None
    invoices: list[ScheduleInvoiceOut]
    order_type: str
    blanket_order_id: str
    blanket_po_number: str
    released_quantity: int
    traveler_out_of_sync: bool
    release_number: int
    terms: str
    po_unit_price: str | None
    board_location: str
    board_has_steps: bool
    board_unfinished: bool
    line_number: int
    is_component_job: bool
    job_id: str
    parent_job_id: str
    root_line_id: str
    assembly_part_number: str
    parent_part_number: str
    part_build_id: str
    job_status: str
    component_count: int
    components_ready: int
    job_count: int
    invoiced_quantity: int | None
    blanket_closed_out: bool

    @classmethod
    def from_row(cls, row: ScheduleRow) -> "ScheduleRowOut":
        values = asdict(row)
        values["invoices"] = [ScheduleInvoiceOut.from_invoice(invoice) for invoice in row.invoices]
        for field in ("quoted_price", "po_unit_price"):
            if values[field] is not None:
                values[field] = _decimal_text(values[field])
        return cls(**values)


class ScheduleRowsOut(BaseModel):
    rows: list[ScheduleRowOut]


class BoardStepModel(BaseModel):
    station: str
    op_type: str
    description: str
    minutes_each: float | None = None
    completed: bool = False
    operation_number: int = 0
    machine_id: str = ""

    def to_step(self) -> BoardStep:
        return BoardStep(**self.model_dump())


class BoardCardModel(BaseModel):
    row: ScheduleRowOut
    location: str = "New"
    version: int = 0
    source: str = ""
    steps: list[BoardStepModel] = Field(default_factory=list)
    warning: str = ""
    reviewed: bool = False

    def to_card(self) -> BoardCard:
        values = self.row.model_dump()
        values["invoices"] = [
            InvoiceRef(**{**invoice, "price_each": float(invoice["price_each"])})
            for invoice in values["invoices"]
        ]
        for field in ("quoted_price", "po_unit_price"):
            if values[field] is not None:
                values[field] = float(values[field])
        return BoardCard(
            row=ScheduleRow(**values), location=self.location, version=self.version, source=self.source,
            steps=[step.to_step() for step in self.steps], warning=self.warning, reviewed=self.reviewed,
        )

    @classmethod
    def from_card(cls, card: BoardCard) -> "BoardCardModel":
        return cls(
            row=ScheduleRowOut.from_row(card.row), location=card.location, version=card.version,
            source=card.source, steps=[BoardStepModel(**asdict(step)) for step in card.steps],
            warning=card.warning, reviewed=card.reviewed,
        )


class MachineModel(BaseModel):
    name: str
    station: str
    hours_per_day: float = 8
    weekdays: tuple[int, ...] = (0, 1, 2, 3, 4)
    entity_id: str

    def to_machine(self) -> Machine:
        return Machine(**self.model_dump())

    @classmethod
    def from_machine(cls, machine: Machine) -> "MachineModel":
        return cls(**asdict(machine))


class BoardSnapshotOut(BaseModel):
    stages: list[str]
    cards: list[BoardCardModel]
    machines: list[MachineModel]


class BoardProposalOut(BaseModel):
    source: str
    steps: list[BoardStepModel]
    warning: str


class BoardReviewIn(BaseModel):
    card: BoardCardModel
    source: str
    steps: list[BoardStepModel]


class BoardActionIn(BaseModel):
    card: BoardCardModel


class BoardRelocateIn(BoardActionIn):
    station: str


class BoardAdvanceIn(BoardActionIn):
    through: int | None = None


class BoardAssignmentsIn(BoardActionIn):
    choices: list[str]


class BoardStationIn(BaseModel):
    name: str


class MachineIdIn(BaseModel):
    entity_id: str


def _board_call(action):
    try:
        return action()
    except ValueError as error:
        raise HTTPException(409, {"error": "invalid", "message": str(error)}) from error
    except (DatabaseError, sqlite3.Error) as error:
        logger.exception("Shop Board API operation failed")
        raise HTTPException(503, {
            "error": "unavailable", "message": "The Shop Board operation could not be completed.",
        }) from error


class ScheduleCommentIn(BaseModel):
    comment: str


class ScheduleStatusIn(BaseModel):
    manual_status: str
    expected: str


class ScheduleCloseIn(BaseModel):
    line_ids: list[Annotated[str, Field(min_length=1, max_length=128)]]


class PartOperationLineModel(BaseModel):
    op_type: str = ""
    description: str = ""
    total_minutes: float = 0.0
    line_charge: str = "0"
    entity_id: str
    work_center: str = ""

    @classmethod
    def from_line(cls, line: OperationLine) -> "PartOperationLineModel":
        return cls(**{**asdict(line), "line_charge": _decimal_text(line.line_charge)})

    def to_line(self) -> OperationLine:
        values = self.model_dump()
        values["line_charge"] = float(values["line_charge"])
        return OperationLine(**values)


class PartExpenseLineModel(BaseModel):
    name: str = ""
    cost: str = "0"
    package_quantity: float = 0.0
    assembly_quantity: float = 0.0
    cost_per_package: str = "0"
    parts_per_container: float = 0.0
    cost_per_container: str = "0"
    stock_kind: str = ""
    bar_length_ft: float = 0.0
    bar_length_in: float = 0.0
    cut_length_in: float = 0.0
    part_dimension_x: float = 0.0
    part_dimension_y: float = 0.0
    plate_dimension_x: float = 0.0
    plate_dimension_y: float = 0.0
    entity_id: str
    linked_operation_id: str | None = None
    component_build_id: str | None = None
    component_quantity: int = 1

    @classmethod
    def from_line(cls, line: ExpenseLine) -> "PartExpenseLineModel":
        values = asdict(line)
        for field in ("cost", "cost_per_package", "cost_per_container"):
            values[field] = _decimal_text(values[field])
        return cls(**values)

    def to_line(self) -> ExpenseLine:
        values = self.model_dump()
        for field in ("cost", "cost_per_package", "cost_per_container"):
            values[field] = float(values[field])
        return ExpenseLine(**values)


class PartBuildModel(BaseModel):
    entity_id: str
    part_number: str = ""
    revision: str = ""
    description: str = ""
    customer: str = ""
    assembly_pricing_policy: str = "component_quantities"
    status: str = "Active"
    status_changed_at: str = ""
    status_changed_by: str = ""
    status_reason: str = ""
    loaded_version: str | None = None
    tooling_churn: list[dict[str, object]] = []
    operation_lines: list[PartOperationLineModel]
    expense_lines: list[PartExpenseLineModel]

    @classmethod
    def from_part_build(cls, build: PartBuild) -> "PartBuildModel":
        values = asdict(build)
        values["operation_lines"] = [PartOperationLineModel.from_line(line) for line in build.operation_lines]
        values["expense_lines"] = [PartExpenseLineModel.from_line(line) for line in build.expense_lines]
        return cls(**values)

    def to_part_build(self) -> PartBuild:
        values = self.model_dump(exclude={"operation_lines", "expense_lines"})
        values["tooling_churn"] = [ChurnProfile.from_dict(item) for item in values["tooling_churn"]]
        return PartBuild(
            **values,
            operation_lines=[line.to_line() for line in self.operation_lines],
            expense_lines=[line.to_line() for line in self.expense_lines],
        )


class PartBuildList(BaseModel):
    parts: list[dict[str, str]]


class QuoteModel(BaseModel):
    entity_id: str
    customer: str = ""
    customer_code: str = ""
    quote_number: str = ""
    date_requested: str = ""
    requested_by: str = ""
    salesperson_id: str = ""
    lead_time_weeks: int = 4
    updated_at: str = ""
    part_number: str = ""
    revision: str = ""
    part_build_id: str = ""
    part_build_path: str = ""
    part_cost_snapshot: str = "0"
    value_add_cost_snapshot: str | None = None
    non_value_add_cost_snapshot: str = "0"
    assembly_pricing_snapshot: dict[str, object] = {}
    quantity_tiers: list[dict[str, object]] = []
    service_operations: list[dict[str, object]] = []
    line_items: list[dict[str, object]] = []

    @classmethod
    def from_quote(cls, quote: Quote) -> "QuoteModel":
        return cls(**_quote_amounts(quote.to_dict(), _decimal_text))

    def to_quote(self) -> Quote:
        values = _quote_amounts(self.model_dump(), float)
        return Quote.from_dict(values)


class QuoteList(BaseModel):
    quotes: list[dict[str, str]]


class QuoteLinePriceOut(BaseModel):
    quote_number: str
    price_each: str
    extended_price: str


class QuoteSettingsOut(BaseModel):
    rounding_increment: str
    closing_messages: list[str]
    default_salesperson_id: str
    sales_contact: dict[str, str]


class QuoteSettingsIn(BaseModel):
    rounding_increment: str
    closing_messages: str


class QuoteSalesContactIn(BaseModel):
    sales_name: str
    sales_address: str
    sales_phone: str
    sales_email: str


class QuoteFollowUpModel(BaseModel):
    quote_id: str
    sent_date: str = ""
    follow_up_date: str = ""
    status: str = "Open"

    @classmethod
    def from_follow_up(cls, follow_up: FollowUp) -> "QuoteFollowUpModel":
        return cls(
            quote_id=follow_up.quote_id,
            sent_date=follow_up.sent_date,
            follow_up_date=follow_up.follow_up_date,
            status=follow_up.status,
        )


class QuoteFollowUpIn(BaseModel):
    sent_date: str
    follow_up_date: str
    status: str


class CertificateModel(BaseModel):
    entity_id: str = Field(min_length=1, max_length=128)
    cert_number: str = Field(max_length=200)
    supplier: str = Field(default="", max_length=200)
    material: str = Field(default="", max_length=2000)
    material_tag: str = Field(default="", max_length=200)
    heat_number: str = Field(default="", max_length=200)
    notes: str = Field(default="", max_length=10000)
    is_finished: bool = False
    file_path: str = ""
    sha256: str = ""
    updated_at: str = Field(default="", max_length=64)

    @classmethod
    def from_certificate(cls, record: Certificate) -> "CertificateModel":
        return cls(**asdict(record))

    def to_certificate(self) -> Certificate:
        return Certificate(**self.model_dump())


class CertificateList(BaseModel):
    certificates: list[CertificateModel]


class CertificateRegisterIn(BaseModel):
    certificate: CertificateModel
    filename: str = Field(min_length=1, max_length=260)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    pdf_base64: str | None = Field(default=None, max_length=(MAX_UPLOAD_BYTES * 4) // 3 + 8)
    existing_path: str = Field(default="", max_length=1000)
    separate_material: bool = False


class CertificateRegistered(BaseModel):
    certificate: CertificateModel
    reused: bool


class EmployeeChoices(BaseModel):
    employees: list[dict[str, object]]


class EmployeeList(BaseModel):
    employees: list[Employee]


class WorkSessionList(BaseModel):
    sessions: list[WorkSession]


class PartBuildStatusIn(BaseModel):
    status: str
    reason: str = ""
    expected_version: str


class OperationRateModel(BaseModel):
    name: str
    shop_rate_ratio: float
    min_charge: str = "0"
    min_cost: str = "0"
    markup: float = 1.0
    value_add: bool = True
    is_service: bool = False
    standard_minutes: float = 0.0
    standard_line_charge: str = "0"
    work_center: str = ""
    routing_minutes: float = 0.0

    @classmethod
    def from_rate(cls, rate: OperationRate) -> "OperationRateModel":
        values = asdict(rate)
        for field in ("min_charge", "min_cost", "standard_line_charge"):
            values[field] = _decimal_text(values[field])
        return cls(**values)

    def to_rate(self) -> OperationRate:
        values = self.model_dump()
        for field in ("min_charge", "min_cost", "standard_line_charge"):
            values[field] = float(values[field])
        return OperationRate(**values)


class OperationRatesModel(BaseModel):
    shop_rate_per_hour: str
    operations: list[OperationRateModel]


class OperationRatesIn(BaseModel):
    shop_rate_per_hour: str
    operations: list[OperationRateModel]


class WorkCenterChoicesOut(BaseModel):
    choices: list[str]


class ContactModel(BaseModel):
    entity_id: str
    name: str = ""
    title: str = ""
    role: str = ""
    phone: str = ""
    email: str = ""
    is_primary: bool = False
    invoice_attn: bool = False
    inactive: bool = False


class CustomerModel(BaseModel):
    entity_id: str = ""
    name: str = ""
    customer_code: str = ""
    street_address: str = ""
    city: str = ""
    state: str = ""
    zip_code: str = ""
    phone: str = ""
    email: str = ""
    default_terms: str = ""
    contacts: list[ContactModel] = []
    is_customer: bool = True
    is_supplier: bool = False
    inactive: bool = False
    updated_at: str = ""

    @classmethod
    def from_customer(cls, customer: Customer) -> "CustomerModel":
        return cls(**asdict(customer))

    def to_customer(self) -> Customer:
        values = self.model_dump()
        contacts = [Contact(**contact) for contact in values.pop("contacts")]
        return Customer(**values, contacts=contacts)


class CustomerSummaryOut(BaseModel):
    id: str
    name: str
    customer_code: str | None
    city: str | None
    state: str | None
    phone: str | None
    updated_at: str | None
    status: str
    relationship: str


class CustomerSummaryList(BaseModel):
    customers: list[CustomerSummaryOut]


class PurchaseOrderLineModel(BaseModel):
    entity_id: str
    part_number: str = ""
    revision: str = ""
    quantity: int = 1
    due_date: str = ""
    part_build_id: str = ""
    unit_price: str | None = None

    @classmethod
    def from_line(cls, line: PurchaseOrderLineItem) -> "PurchaseOrderLineModel":
        return cls(**{
            **asdict(line),
            "unit_price": None if line.unit_price is None else _decimal_text(line.unit_price),
        })

    def to_line(self) -> PurchaseOrderLineItem:
        values = self.model_dump()
        price = values.pop("unit_price")
        return PurchaseOrderLineItem(**values, unit_price=None if price is None else float(price))


class PurchaseOrderModel(BaseModel):
    entity_id: str
    po_number: str = ""
    customer: str = ""
    date_received: str = ""
    line_items: list[PurchaseOrderLineModel]
    order_type: str = "Standard"
    blanket_order_id: str = ""
    release_number: int = 0
    blanket_po_number: str = ""

    @classmethod
    def from_purchase_order(cls, order: PurchaseOrder) -> "PurchaseOrderModel":
        values = asdict(order)
        values["line_items"] = [PurchaseOrderLineModel.from_line(line) for line in order.line_items]
        return cls(**values)

    def to_purchase_order(self) -> PurchaseOrder:
        values = self.model_dump(exclude={"line_items"})
        return PurchaseOrder(**values, line_items=[line.to_line() for line in self.line_items])


class PurchaseOrderList(BaseModel):
    purchase_orders: list[dict[str, object]]


class JobOrderReviewOut(BaseModel):
    order: PurchaseOrderModel
    covered_lines: set[str]
    out_of_sync: set[str]
    selected_line_id: str
    component_job_id: str


ReviewStamp = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
JobReviewId = Annotated[str, Field(min_length=1, max_length=128)]


class ComponentDateIn(BaseModel):
    path: tuple[str, ...]
    value: str


class ComponentReceiptIn(BaseModel):
    path: tuple[str, ...]
    value: bool


class JobPreviewIn(BaseModel):
    traveler_id: JobReviewId | None = None
    reviewed_version: ReviewStamp | None = None
    dates: list[ComponentDateIn] = Field(default_factory=list)
    receipts: list[ComponentReceiptIn] = Field(default_factory=list)


class SaveJobReviewIn(JobPreviewIn):
    reviewed_version: ReviewStamp
    allow_component_removal: bool = False


class RelinkJobBuildIn(BaseModel):
    build_id: JobReviewId
    reviewed_version: ReviewStamp


class JobLineReviewOut(BaseModel):
    order: PurchaseOrderModel
    version: ReviewStamp
    build: PartBuildModel | None
    choices: list[dict[str, str | int]]
    relink_candidates: list[dict[str, str]]
    tree: JobTree | None
    job: Job | None
    traveler: JobTraveler | None
    changes: list[str]


class SavedJobOut(BaseModel):
    job: Job
    traveler: JobTraveler


class QualityLineList(BaseModel):
    lines: list[dict[str, object]]


class SourceVersionOut(BaseModel):
    version: str


class JobList(BaseModel):
    jobs: list[Job]


class TravelerList(BaseModel):
    travelers: list[JobTraveler]


class AssetOptionList(BaseModel):
    assets: list[dict[str, object]]


class InspectionMethodList(BaseModel):
    methods: list[str]


class AssetEvidenceIn(BaseModel):
    tag: str = Field(default="", max_length=200)
    measured_on: str = Field(min_length=10, max_length=64)
    expected_category: str | None = Field(default=None, max_length=200)
    asset_id: str = Field(default="", max_length=128)


class AssetEvidenceOut(BaseModel):
    name: str = ""
    event_id: str = ""
    certificate_number: str = ""
    certificate_path: str = ""
    asset_id: str = ""
    current_tag: str = ""


class SameAssetOut(BaseModel):
    same: bool


class PurchaseOrderLineUsageIn(BaseModel):
    line_ids: list[str]


class PurchaseOrderLineUsageOut(BaseModel):
    usage: dict[str, str]


class PurchaseOrderDeletionCheck(BaseModel):
    blockers: list[str]
    updated_at: str


class PurchaseOrderDeleted(BaseModel):
    snapshot: str
    folder: str | None


class PartBuildDeletionCheck(BaseModel):
    blockers: list[str]
    expected_version: str


class PartBuildDeleted(BaseModel):
    snapshot: str
    folder: str | None


class ClosedLineIdsOut(BaseModel):
    line_ids: list[str]


class InvoiceLineModel(BaseModel):
    entity_id: str
    purchase_order_line_item_id: str = ""
    part_number: str = ""
    revision: str = ""
    quantity_invoiced: int = 1
    quantity_shipped: int = 0
    price_each: str = "0"
    extended_price: str = "0"

    @classmethod
    def from_line(cls, line: InvoiceLineItem) -> "InvoiceLineModel":
        return cls(**{
            **asdict(line),
            "price_each": _decimal_text(line.price_each),
            "extended_price": _decimal_text(line.extended_price),
        })

    def to_line(self) -> InvoiceLineItem:
        values = self.model_dump()
        values["price_each"] = float(values["price_each"])
        values["extended_price"] = float(values["extended_price"])
        return InvoiceLineItem(**values)


class InvoiceModel(BaseModel):
    entity_id: str
    invoice_number: str = ""
    date: str = ""
    purchase_order_id: str = ""
    customer: str = ""
    customer_po_number: str = ""
    terms: str = ""
    attn: str = ""
    paid_date: str = ""
    payment_method: str = ""
    payment_document: str = ""
    line_items: list[InvoiceLineModel]

    @classmethod
    def from_invoice(cls, invoice: Invoice) -> "InvoiceModel":
        values = asdict(invoice)
        values["line_items"] = [InvoiceLineModel.from_line(line) for line in invoice.line_items]
        return cls(**values)

    def to_invoice(self) -> Invoice:
        values = self.model_dump(exclude={"line_items"})
        return Invoice(**values, line_items=[line.to_line() for line in self.line_items])


class InvoiceList(BaseModel):
    invoices: list[dict[str, str | None]]


class InvoiceDeletionCheck(BaseModel):
    blockers: list[str]
    updated_at: str
    blanket_closeout: bool


class InvoiceDeleted(BaseModel):
    snapshot: str


class CloseoutRowModel(BaseModel):
    kind: str
    part_number: str
    revision: str
    quantity: int
    label: str = ""
    still_open: bool = False
    price_each: str | None = None


class CloseoutRowList(BaseModel):
    rows: list[CloseoutRowModel]


class PaidDateIn(BaseModel):
    paid_date: str
    expected: tuple[str, str, str] | None = None


class PaymentIn(BaseModel):
    invoice_ids: list[str]
    paid_date: str
    payment_method: str = ""
    payment_document: str = ""
    expected_payments: dict[str, tuple[str, str, str]] | None = None


def _save_customer(customer: Customer, *, as_new: bool, overwrite: bool) -> CustomerModel:
    try:
        CustomerStore.save(customer, as_new=as_new, overwrite=overwrite)
    except StaleCustomerError as error:
        raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
    except ValueError as error:
        raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
    return CustomerModel.from_customer(customer)


def _save_purchase_order(order: PurchaseOrder, *, as_new: bool) -> PurchaseOrderModel:
    try:
        PurchaseOrderStore.save(order, as_new=as_new)
    except ValueError as error:
        raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
    return PurchaseOrderModel.from_purchase_order(order)


def _save_invoice(invoice: Invoice, *, as_new: bool, allow_paid: bool) -> InvoiceModel:
    try:
        InvoiceStore.save(invoice, as_new=as_new, allow_paid=allow_paid)
    except PaidInvoiceError as error:
        raise HTTPException(409, {
            "error": "paid", "invoice_number": error.invoice_number, "paid_date": error.paid_date,
        }) from error
    except ValueError as error:
        raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
    return InvoiceModel.from_invoice(invoice)


def _folder_error(error: OSError) -> str:
    return f"Could not check the part's document folder for inspection history: {error}"


def _save_part_build(build: PartBuild, *, as_new: bool) -> PartBuildModel:
    try:
        PartBuildStore.save(build, as_new=as_new, reject_duplicate_identity=True, reject_missing=True)
    except StaleRecordError as error:
        raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
    except ValueError as error:
        raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
    return PartBuildModel.from_part_build(build)


def _save_quote(quote: Quote, *, as_new: bool) -> QuoteModel:
    try:
        QuoteStore.save(
            quote,
            as_new=as_new,
            reject_stale=True,
            reject_duplicate_identity=True,
        )
    except StaleRecordError as error:
        raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
    except ValueError as error:
        raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
    return QuoteModel.from_quote(quote)


def create_app(token: str, allowed_hosts: tuple[str, ...] = LOOPBACK_HOSTS) -> FastAPI:
    if len(token) < 32:
        raise ValueError("The API token must be at least 32 characters.")
    bearer = HTTPBearer(auto_error=False)

    def require_token(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> None:
        if credentials is None or not secrets.compare_digest(credentials.credentials, token):
            raise HTTPException(401, "Missing or wrong API token.", {"WWW-Authenticate": "Bearer"})

    app = FastAPI(
        title="Open ERP API", version=API_VERSION, docs_url=None, redoc_url=None, openapi_url=None,
        dependencies=[Depends(require_token)],
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(allowed_hosts))

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "api_version": API_VERSION}

    @app.get("/v1/invoices/status")
    def invoice_status(
        as_of: date | None = None,
        number: Annotated[str, Query(max_length=64)] = "",
        open_only: bool = False,
    ) -> InvoiceStatusList:
        as_of = as_of or date.today()
        statuses = invoice_statuses(as_of, number=number, open_only=open_only)
        return InvoiceStatusList(
            as_of=as_of.isoformat(), invoices=[InvoiceStatusOut.from_status(s) for s in statuses],
        )

    invoice_id = Annotated[str, Path(min_length=1, max_length=128)]

    @app.get("/v1/invoices")
    def list_invoices() -> InvoiceList:
        return InvoiceList(invoices=InvoiceStore.list_summaries())

    @app.get("/v1/invoices/next-number")
    def next_invoice_number(
        customer_code: Annotated[str, Query(max_length=64)] = "", invoice_date: date | None = None,
    ) -> dict[str, str]:
        return {"invoice_number": InvoiceStore.next_invoice_number(customer_code, invoice_date)}

    @app.get("/v1/invoices/invoiced-quantity")
    def invoiced_quantity(
        line_id: Annotated[str, Query(min_length=1, max_length=128)],
        exclude_invoice_id: Annotated[str, Query(max_length=128)] = "",
    ) -> dict[str, int]:
        return {"quantity": InvoiceStore.quantity_invoiced_for_line(line_id, exclude_invoice_id)}

    @app.post("/v1/invoices/payments", status_code=204)
    def record_invoice_payment(payload: PaymentIn) -> None:
        try:
            InvoiceStore.record_payment(
                payload.invoice_ids, payload.paid_date, payload.payment_method, payload.payment_document,
                expected_payments=payload.expected_payments,
            )
        except PaymentConflictError as error:
            raise HTTPException(409, {"error": "conflict", "message": str(error)}) from error
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.get("/v1/invoices/{entity_id}")
    def get_invoice(entity_id: invoice_id) -> InvoiceModel:
        invoice = InvoiceStore.load(entity_id)
        if invoice is None:
            raise HTTPException(404, "Invoice not found.")
        return InvoiceModel.from_invoice(invoice)

    @app.get("/v1/invoices/{entity_id}/closeout-rows")
    def invoice_closeout_rows(entity_id: invoice_id) -> CloseoutRowList:
        return CloseoutRowList(rows=[
            CloseoutRowModel(**{
                **asdict(row),
                "price_each": None if row.price_each is None else _decimal_text(row.price_each),
            })
            for row in InvoiceStore.closeout_rows(entity_id)
        ])

    @app.get("/v1/invoices/{entity_id}/deletion-check")
    def invoice_deletion_check(entity_id: invoice_id) -> InvoiceDeletionCheck:
        try:
            blockers, updated_at, blanket_closeout = InvoiceStore.deletion_references(entity_id)
        except ValueError as error:
            raise HTTPException(404, str(error)) from error
        return InvoiceDeletionCheck(
            blockers=blockers, updated_at=updated_at, blanket_closeout=blanket_closeout,
        )

    @app.delete("/v1/invoices/{entity_id}")
    def delete_invoice(
        entity_id: invoice_id,
        expected_updated_at: Annotated[str, Query(min_length=1, max_length=64)],
        confirmed_unissued_and_unshipped: Annotated[bool, Query()],
    ) -> InvoiceDeleted:
        try:
            snapshot = InvoiceStore.delete_invoice(
                entity_id,
                expected_updated_at,
                confirmed_unissued_and_unshipped=confirmed_unissued_and_unshipped,
            )
        except (PostgreSQLBackupError, InvoiceDeletionSnapshotError) as error:
            logger.exception("Could not complete the recovery-safe invoice deletion")
            raise HTTPException(
                503,
                {
                    "error": "backup_failed",
                    "message": "Could not create the recovery snapshot. The invoice was not deleted. "
                    "Check the API host's backup settings and logs before trying again.",
                },
            ) from error
        except ValueError as error:
            raise HTTPException(409, {"error": "invalid", "message": str(error)}) from error
        return InvoiceDeleted(snapshot=str(snapshot))

    @app.post("/v1/invoices", status_code=201)
    def create_invoice(payload: InvoiceModel) -> InvoiceModel:
        return _save_invoice(payload.to_invoice(), as_new=True, allow_paid=False)

    @app.put("/v1/invoices/{entity_id}")
    def update_invoice(payload: InvoiceModel, entity_id: invoice_id, allow_paid: bool = False) -> InvoiceModel:
        invoice = payload.to_invoice()
        invoice.entity_id = entity_id
        return _save_invoice(invoice, as_new=False, allow_paid=allow_paid)

    @app.put("/v1/invoices/{entity_id}/paid-date", status_code=204)
    def set_invoice_paid_date(payload: PaidDateIn, entity_id: invoice_id) -> None:
        try:
            InvoiceStore.set_paid_date(entity_id, payload.paid_date, expected=payload.expected)
        except StalePaymentError as error:
            raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
        except MissingInvoiceError as error:
            raise HTTPException(404, {"error": "not_found", "message": str(error)}) from error
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.get("/v1/master-schedule/rows")
    def master_schedule_rows() -> ScheduleRowsOut:
        rows = ScheduleStore.load_rows(
            include_closed=True,
            include_components=True,
            prepare=database_backend() != "postgresql",
        )
        return ScheduleRowsOut(rows=[ScheduleRowOut.from_row(row) for row in rows])

    @app.get("/v1/shop-board")
    def shop_board_snapshot() -> BoardSnapshotOut:
        def load():
            rows = ScheduleStore.load_rows(
                include_closed=True,
                include_components=True,
                prepare=database_backend() != "postgresql",
            )
            stages, cards, machines = BoardStore.load_state(rows)
            return BoardSnapshotOut(
                stages=list(stages),
                cards=[BoardCardModel.from_card(card) for card in cards],
                machines=[MachineModel.from_machine(machine) for machine in machines],
            )

        return _board_call(load)

    @app.post("/v1/shop-board/proposal")
    def shop_board_proposal(payload: BoardActionIn) -> BoardProposalOut:
        source, steps, warning = _board_call(lambda: BoardStore.proposal(payload.card.to_card()))
        return BoardProposalOut(
            source=source, steps=[BoardStepModel(**asdict(step)) for step in steps], warning=warning,
        )

    @app.post("/v1/shop-board/review", status_code=204)
    def shop_board_review(payload: BoardReviewIn) -> None:
        _board_call(lambda: BoardStore.review(
            payload.card.to_card(), payload.source, [step.to_step() for step in payload.steps],
        ))

    @app.post("/v1/shop-board/advance", status_code=204)
    def shop_board_advance(payload: BoardAdvanceIn) -> None:
        _board_call(lambda: BoardStore.advance(payload.card.to_card(), through=payload.through))

    @app.post("/v1/shop-board/relocate", status_code=204)
    def shop_board_relocate(payload: BoardRelocateIn) -> None:
        _board_call(lambda: BoardStore.relocate(payload.card.to_card(), payload.station))

    @app.post("/v1/shop-board/undo", status_code=204)
    def shop_board_undo(payload: BoardActionIn) -> None:
        _board_call(lambda: BoardStore.undo(payload.card.to_card()))

    @app.post("/v1/shop-board/assign-machines", status_code=204)
    def shop_board_assign_machines(payload: BoardAssignmentsIn) -> None:
        _board_call(lambda: BoardStore.assign_machines(payload.card.to_card(), payload.choices))

    @app.post("/v1/shop-board/stations", status_code=204)
    def shop_board_add_station(payload: BoardStationIn) -> None:
        _board_call(lambda: BoardStore.add_station(payload.name))

    @app.post("/v1/shop-board/history")
    def shop_board_history(payload: BoardActionIn) -> list[str]:
        return _board_call(lambda: BoardStore.history(payload.card.to_card()))

    @app.get("/v1/shop-board/machines")
    def shop_board_machines() -> list[MachineModel]:
        return _board_call(lambda: [MachineModel.from_machine(machine) for machine in CapacityStore.load()])

    @app.put("/v1/shop-board/machines", status_code=204)
    def shop_board_save_machine(payload: MachineModel) -> None:
        _board_call(lambda: CapacityStore.save(payload.to_machine()))

    machine_id = Annotated[str, Path(min_length=1, max_length=128)]

    @app.get("/v1/shop-board/machines/{entity_id}/assigned-operations")
    def shop_board_assigned_operations(entity_id: machine_id) -> int:
        return _board_call(lambda: CapacityStore.assigned_operations(entity_id))

    @app.delete("/v1/shop-board/machines/{entity_id}", status_code=204)
    def shop_board_delete_machine(entity_id: machine_id) -> None:
        _board_call(lambda: CapacityStore.delete(entity_id))

    schedule_line_id = Annotated[str, Path(min_length=1, max_length=128)]

    @app.put("/v1/master-schedule/rows/{line_id}/comment", status_code=204)
    def set_master_schedule_comment(payload: ScheduleCommentIn, line_id: schedule_line_id) -> None:
        rows = ScheduleStore.load_rows(
            include_closed=True,
            include_components=True,
            prepare=database_backend() != "postgresql",
        )
        if not any(row.line_id == line_id for row in rows):
            raise HTTPException(404, "Schedule line not found.")
        ScheduleStore.set_comment(line_id, payload.comment)

    @app.put("/v1/master-schedule/rows/{line_id}/manual-status", status_code=204)
    def set_master_schedule_status(payload: ScheduleStatusIn, line_id: schedule_line_id) -> None:
        try:
            ScheduleStore.set_manual_status(line_id, payload.manual_status, expected=payload.expected)
        except StaleRecordError as error:
            raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.post("/v1/master-schedule/close", status_code=204)
    def close_master_schedule_lines(payload: ScheduleCloseIn) -> None:
        try:
            ScheduleStore.close_confirmed_lines(payload.line_ids)
        except StaleRecordError as error:
            raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.post("/v1/master-schedule/rows/{line_id}/reopen", status_code=204)
    def reopen_master_schedule_line(line_id: schedule_line_id) -> None:
        try:
            ScheduleStore.reopen_confirmed_line(line_id)
        except StaleRecordError as error:
            raise HTTPException(409, {"error": "stale", "message": str(error)}) from error

    @app.get("/v1/quotes")
    def quote_summaries() -> QuoteList:
        return QuoteList(quotes=QuoteStore.list_summaries())

    @app.get("/v1/quotes/line-price")
    def quote_line_price(
        customer: Annotated[str, Query(max_length=200)],
        part_number: Annotated[str, Query(max_length=128)],
        quantity: Annotated[int, Query(gt=0)],
        revision: Annotated[str, Query(max_length=32)] = "",
    ) -> QuoteLinePriceOut | None:
        result = QuoteStore.find_line_item(customer, part_number, revision, quantity)
        if result is None:
            return None
        return QuoteLinePriceOut(
            quote_number=result["quote_number"],
            price_each=_decimal_text(float(result["price_each"])),
            extended_price=_decimal_text(float(result["extended_price"])),
        )

    @app.get("/v1/quotes/latest-for-part")
    def latest_quote_for_part(
        customer: Annotated[str, Query(max_length=200)],
        part_number: Annotated[str, Query(max_length=128)],
        revision: Annotated[str, Query(max_length=32)] = "",
    ) -> QuoteModel | None:
        quote = QuoteStore.find_latest_for_part(customer, part_number, revision)
        return QuoteModel.from_quote(quote) if quote is not None else None

    @app.get("/v1/quotes/settings")
    def quote_settings() -> QuoteSettingsOut:
        return QuoteSettingsOut(
            rounding_increment=_decimal_text(QuoteSettingsStore.get_rounding_increment()),
            closing_messages=list(QuoteSettingsStore.get_closing_messages()),
            default_salesperson_id=QuoteSettingsStore.get_default_salesperson_id(),
            sales_contact=QuoteSettingsStore.get_sales_contact(),
        )

    @app.put("/v1/quotes/settings", status_code=204)
    def save_quote_settings(payload: QuoteSettingsIn) -> None:
        try:
            QuoteSettingsStore.save_settings(float(payload.rounding_increment), payload.closing_messages)
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.put("/v1/quotes/sales-contact", status_code=204)
    def save_quote_sales_contact(payload: QuoteSalesContactIn) -> None:
        QuoteSettingsStore.save_sales_contact(**payload.model_dump())

    @app.get("/v1/quotes/follow-ups")
    def sent_quote_follow_ups() -> QuoteList:
        try:
            return QuoteList(quotes=FollowUpStore.list_sent())
        except (DatabaseError, sqlite3.Error) as error:
            logger.exception("Could not load sent quote follow-ups")
            raise HTTPException(503, "Could not load sent quote follow-ups.") from error

    @app.get("/v1/quotes/{entity_id}/follow-up")
    def get_quote_follow_up(entity_id: Annotated[str, Path(min_length=1, max_length=128)]) -> QuoteFollowUpModel:
        if QuoteStore.load(entity_id) is None:
            raise HTTPException(404, {"error": "not_found", "message": "Quote not found."})
        return QuoteFollowUpModel.from_follow_up(FollowUpStore.get(entity_id) or FollowUp(entity_id))

    @app.put("/v1/quotes/{entity_id}/follow-up")
    def save_quote_follow_up(
        payload: QuoteFollowUpIn,
        entity_id: Annotated[str, Path(min_length=1, max_length=128)],
    ) -> QuoteFollowUpModel:
        if QuoteStore.load(entity_id) is None:
            raise HTTPException(404, {"error": "not_found", "message": "Quote not found."})
        try:
            follow_up = FollowUpStore.save(
                entity_id, sent_date=payload.sent_date,
                follow_up_date=payload.follow_up_date, status=payload.status,
            )
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        return QuoteFollowUpModel.from_follow_up(follow_up)

    @app.delete("/v1/quotes/{entity_id}/follow-up", status_code=204)
    def clear_quote_follow_up(entity_id: Annotated[str, Path(min_length=1, max_length=128)]) -> None:
        if QuoteStore.load(entity_id) is None:
            raise HTTPException(404, {"error": "not_found", "message": "Quote not found."})
        FollowUpStore.clear(entity_id)

    @app.post("/v1/quotes/{entity_id}/follow-up/sent")
    def mark_quote_sent(
        entity_id: Annotated[str, Path(min_length=1, max_length=128)],
        sent_date: date | None = None,
    ) -> QuoteFollowUpModel:
        if QuoteStore.load(entity_id) is None:
            raise HTTPException(404, {"error": "not_found", "message": "Quote not found."})
        try:
            follow_up = FollowUpStore.mark_sent(entity_id, sent_date)
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        return QuoteFollowUpModel.from_follow_up(follow_up)

    @app.get("/v1/quotes/{entity_id}")
    def get_quote(entity_id: Annotated[str, Path(min_length=1, max_length=128)]) -> QuoteModel:
        quote = QuoteStore.load(entity_id)
        if quote is None:
            raise HTTPException(404, {"error": "not_found", "message": "Quote not found."})
        return QuoteModel.from_quote(quote)

    @app.post("/v1/quotes", status_code=201)
    def create_quote(payload: QuoteModel) -> QuoteModel:
        return _save_quote(payload.to_quote(), as_new=True)

    @app.put("/v1/quotes/{entity_id}")
    def update_quote(
        payload: QuoteModel,
        entity_id: Annotated[str, Path(min_length=1, max_length=128)],
    ) -> QuoteModel:
        if payload.entity_id != entity_id:
            raise HTTPException(400, {"error": "invalid", "message": "Quote ID does not match the URL."})
        if QuoteStore.load(entity_id) is None:
            raise HTTPException(404, {"error": "not_found", "message": "Quote not found."})
        return _save_quote(payload.to_quote(), as_new=False)

    @app.get("/v1/employees/choices")
    def employee_choices(include_inactive: bool = False) -> EmployeeChoices:
        return EmployeeChoices(employees=[
            {"entity_id": employee.entity_id, "name": employee.name, "active": employee.active,
             "employee_number": employee.employee_number}
            for employee in EmployeeStore.list_employees(include_inactive=include_inactive)
        ])

    stored_id = Annotated[str, Path(min_length=1, max_length=128)]

    @app.get("/v1/employees")
    def list_employees(include_inactive: bool = False) -> EmployeeList:
        return EmployeeList(employees=EmployeeStore.list_employees(include_inactive=include_inactive))

    @app.get("/v1/employees/{entity_id}")
    def get_employee(entity_id: stored_id) -> Employee:
        employee = EmployeeStore.load(entity_id)
        if employee is None:
            raise HTTPException(404, {"error": "not_found", "message": "Employee not found."})
        return employee

    @app.put("/v1/employees/{entity_id}")
    def save_employee(payload: Employee, entity_id: stored_id, overwrite: bool = False) -> Employee:
        if payload.entity_id != entity_id:
            raise HTTPException(400, {"error": "invalid", "message": "Employee ID does not match the URL."})
        try:
            EmployeeStore.save(payload, overwrite=overwrite)
        except StaleRecordError as error:
            raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        return payload

    @app.get("/v1/time-sessions")
    def list_time_sessions(
        employee_id: Annotated[str, Query(max_length=128)], first: date, last: date,
    ) -> WorkSessionList:
        return WorkSessionList(sessions=SessionStore.list_sessions(employee_id, first, last))

    @app.get("/v1/time-sessions/{entity_id}")
    def get_time_session(entity_id: stored_id) -> WorkSession:
        session = SessionStore.load(entity_id)
        if session is None:
            raise HTTPException(404, {"error": "not_found", "message": "Work session not found."})
        return session

    @app.put("/v1/time-sessions/{entity_id}")
    def save_time_session(payload: WorkSession, entity_id: stored_id) -> WorkSession:
        if payload.entity_id != entity_id:
            raise HTTPException(400, {"error": "invalid", "message": "Work session ID does not match the URL."})
        try:
            SessionStore.save(payload)
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        except (DatabaseError, sqlite3.Error) as error:
            # The database's overlap guard catches a session saved concurrently by another PC.
            raise HTTPException(409, {"error": "conflict", "message": str(error)}) from error
        return payload

    @app.delete("/v1/time-sessions/{entity_id}", status_code=204)
    def delete_time_session(entity_id: stored_id) -> None:
        try:
            SessionStore.delete(entity_id)
        except ValueError as error:
            raise HTTPException(404, {"error": "not_found", "message": str(error)}) from error

    @app.get("/v1/part-builds")
    def part_build_summaries(include_obsolete: bool = True) -> PartBuildList:
        with open_connection() as connection:
            ensure_part_schema(connection)
        return PartBuildList(parts=PartBuildStore.list_summaries(include_obsolete=include_obsolete))

    @app.get("/v1/part-builds/{entity_id}")
    def part_build(entity_id: Annotated[str, Path(min_length=1, max_length=128)]) -> PartBuildModel:
        build = PartBuildStore.load(entity_id)
        if build is None:
            raise HTTPException(404, {"error": "not_found", "message": "Part build not found."})
        return PartBuildModel.from_part_build(build)

    @app.post("/v1/part-builds", status_code=201)
    def create_part_build(payload: PartBuildModel) -> PartBuildModel:
        return _save_part_build(payload.to_part_build(), as_new=True)

    @app.put("/v1/part-builds/{entity_id}")
    def update_part_build(
        payload: PartBuildModel,
        entity_id: Annotated[str, Path(min_length=1, max_length=128)],
    ) -> PartBuildModel:
        if payload.entity_id != entity_id:
            raise HTTPException(400, {"error": "invalid", "message": "Part build ID does not match the URL."})
        return _save_part_build(payload.to_part_build(), as_new=False)

    @app.put("/v1/part-builds/{entity_id}/status", status_code=204)
    def set_part_build_status(
        payload: PartBuildStatusIn,
        entity_id: Annotated[str, Path(min_length=1, max_length=128)],
    ) -> None:
        try:
            PartBuildStore.set_status(
                entity_id, payload.status, payload.reason, expected_version=payload.expected_version,
            )
        except StaleRecordError as error:
            raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.get("/v1/part-builds/{entity_id}/deletion-check")
    def part_build_deletion_check(
        entity_id: Annotated[str, Path(min_length=1, max_length=128)],
    ) -> PartBuildDeletionCheck:
        try:
            blockers, expected_version = part_deletion.deletion_check(entity_id)
        except ValueError as error:
            raise HTTPException(404, {"error": "not_found", "message": str(error)}) from error
        except DocumentStoreError as error:
            raise HTTPException(409, {"error": "invalid", "message": str(error)}) from error
        except OSError as error:
            raise HTTPException(409, {"error": "invalid", "message": _folder_error(error)}) from error
        return PartBuildDeletionCheck(blockers=blockers, expected_version=expected_version)

    @app.delete("/v1/part-builds/{entity_id}")
    def delete_part_build(
        entity_id: Annotated[str, Path(min_length=1, max_length=128)],
        expected_version: Annotated[str, Query(max_length=128)],
    ) -> PartBuildDeleted:
        build = PartBuildStore.load(entity_id)
        if build is None:
            raise HTTPException(404, {"error": "not_found", "message": "This part build no longer exists."})
        try:
            folder = part_deletion.document_folder(build)
            snapshot = part_deletion.delete_unused(entity_id, expected_version)
        except PostgreSQLBackupError as error:
            logger.exception("Could not take a recovery snapshot before Part Build deletion")
            raise HTTPException(
                503,
                {
                    "error": "backup_failed",
                    "message": "Could not create the recovery snapshot. The Part Build was not deleted. "
                    "Check the API host's backup settings and logs before trying again.",
                },
            ) from error
        except ValueError as error:
            raise HTTPException(409, {"error": "invalid", "message": str(error)}) from error
        except DocumentStoreError as error:
            raise HTTPException(409, {"error": "invalid", "message": str(error)}) from error
        except OSError as error:
            raise HTTPException(409, {"error": "invalid", "message": _folder_error(error)}) from error
        except DatabaseError as error:
            logger.exception("Part Build deletion failed")
            raise HTTPException(
                503, {"error": "not_deleted", "message": f"The Part Build was not deleted. {error}"},
            ) from error
        return PartBuildDeleted(snapshot=str(snapshot), folder=str(folder) if folder is not None else None)

    @app.get("/v1/part-builder/operation-rates")
    def operation_rates() -> OperationRatesModel:
        shop_rate, operations = OperationRates().load()
        return OperationRatesModel(
            shop_rate_per_hour=_decimal_text(shop_rate),
            operations=[OperationRateModel.from_rate(rate) for rate in operations],
        )

    @app.put("/v1/part-builder/operation-rates", status_code=204)
    def save_operation_rates(payload: OperationRatesIn) -> None:
        rates = OperationRates()
        try:
            rates.save(
                float(payload.shop_rate_per_hour),
                [operation.to_rate() for operation in payload.operations],
            )
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.get("/v1/part-builder/work-centers")
    def part_builder_work_centers() -> WorkCenterChoicesOut:
        return WorkCenterChoicesOut(choices=list(work_center_choices()))

    customer_id = Annotated[str, Path(min_length=1, max_length=128)]

    @app.get("/v1/customers")
    def list_customers(
        customers_only: bool = False, suppliers_only: bool = False, active_only: bool = False,
    ) -> CustomerSummaryList:
        summaries = CustomerStore.list_summaries(
            customers_only=customers_only, suppliers_only=suppliers_only, active_only=active_only,
        )
        return CustomerSummaryList(customers=[CustomerSummaryOut(**summary) for summary in summaries])

    @app.get("/v1/customers/lookup")
    def lookup_customer(name: Annotated[str, Query(max_length=255)]) -> CustomerModel | None:
        customer = CustomerStore.find_by_name(name)
        return CustomerModel.from_customer(customer) if customer is not None else None

    @app.get("/v1/customers/for-record")
    def customer_for_record(
        table: Annotated[str, Query(min_length=1, max_length=64)],
        record_id: Annotated[str, Query(max_length=128)] = "",
        name: Annotated[str, Query(max_length=255)] = "",
    ) -> CustomerModel | None:
        try:
            customer = CustomerStore.for_record(table, record_id, name)
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        return CustomerModel.from_customer(customer) if customer is not None else None

    @app.get("/v1/customers/{entity_id}")
    def get_customer(entity_id: customer_id) -> CustomerModel:
        customer = CustomerStore.load(entity_id)
        if customer is None:
            raise HTTPException(404, "Contact not found.")
        return CustomerModel.from_customer(customer)

    @app.post("/v1/customers", status_code=201)
    def create_customer(payload: CustomerModel) -> CustomerModel:
        return _save_customer(payload.to_customer(), as_new=True, overwrite=False)

    @app.put("/v1/customers/{entity_id}")
    def update_customer(
        payload: CustomerModel, entity_id: customer_id, overwrite: bool = False,
    ) -> CustomerModel:
        customer = payload.to_customer()
        customer.entity_id = entity_id
        return _save_customer(customer, as_new=False, overwrite=overwrite)

    @app.delete("/v1/customers/{entity_id}", status_code=204)
    def delete_customer(entity_id: customer_id) -> None:
        try:
            CustomerStore.delete(entity_id)
        except CustomerInUseError as error:
            raise HTTPException(409, {"error": "in_use", "usage": error.usage}) from error

    @app.get("/v1/purchase-orders")
    def list_purchase_orders(
        exclude_fully_closed: bool = False, exclude_blankets: bool = False,
    ) -> PurchaseOrderList:
        return PurchaseOrderList(purchase_orders=PurchaseOrderStore.list_summaries(
            exclude_fully_closed=exclude_fully_closed, exclude_blankets=exclude_blankets,
        ))

    @app.get("/v1/purchase-orders/newest")
    def newest_purchase_order(
        exclude_prefix: str = "", exclude_blankets: bool = False, exclude_fully_closed: bool = False,
    ) -> dict[str, str | None]:
        return {"id": PurchaseOrderStore.newest_id(
            exclude_prefix=exclude_prefix,
            exclude_blankets=exclude_blankets,
            exclude_fully_closed=exclude_fully_closed,
        )}

    @app.post("/v1/purchase-orders/line-usage")
    def purchase_order_line_usage(payload: PurchaseOrderLineUsageIn) -> PurchaseOrderLineUsageOut:
        return PurchaseOrderLineUsageOut(usage=PurchaseOrderStore.line_usage(payload.line_ids))

    @app.get("/v1/purchase-orders/closed-line-ids")
    def closed_purchase_order_lines() -> ClosedLineIdsOut:
        return ClosedLineIdsOut(line_ids=sorted(PurchaseOrderStore.closed_line_ids()))

    @app.get("/v1/purchase-orders/{entity_id}/lines/{line_id}/date-changes")
    def purchase_order_date_history(entity_id: customer_id, line_id: customer_id) -> list[DueDateHistoryEntry]:
        return PurchaseOrderStore.date_history(entity_id, line_id)

    @app.post("/v1/purchase-orders/{entity_id}/lines/{line_id}/date-changes")
    def change_purchase_order_date(entity_id: customer_id, line_id: customer_id, payload: DueDateChange) -> None:
        try:
            PurchaseOrderStore.change_due_date(entity_id, line_id, payload)
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.get("/v1/purchase-orders/{entity_id}/deletion-check")
    def purchase_order_deletion_check(entity_id: customer_id) -> PurchaseOrderDeletionCheck:
        try:
            blockers, updated_at = po_deletion.references(entity_id)
        except ValueError as error:
            raise HTTPException(404, str(error)) from error
        return PurchaseOrderDeletionCheck(blockers=blockers, updated_at=updated_at)

    @app.get("/v1/purchase-orders/{entity_id}/actions")
    def order_action_history(entity_id: customer_id) -> list[OrderActionEntry]:
        return PurchaseOrderStore.action_history(entity_id)

    @app.post("/v1/purchase-orders/{entity_id}/lines/{line_id}/cancellation")
    def cancel_purchase_order_line(
        entity_id: customer_id, line_id: customer_id, action: OrderAction,
        expected_updated_at: Annotated[str, Query(min_length=1, max_length=64)],
        finalize: bool = False, documents: list[str] | None = None,
    ) -> OrderActionEntry:
        try:
            return PurchaseOrderStore.cancel_line(
                entity_id, line_id, expected_updated_at, action, finalize=finalize, documents=documents,
            )
        except ValueError as error:
            raise HTTPException(409, {"error": "invalid", "message": str(error)}) from error

    @app.get("/v1/purchase-orders/{entity_id}")
    def get_purchase_order(entity_id: customer_id) -> PurchaseOrderModel:
        order = PurchaseOrderStore.load(entity_id)
        if order is None:
            raise HTTPException(404, "Purchase order not found.")
        return PurchaseOrderModel.from_purchase_order(order)

    @app.post("/v1/purchase-orders", status_code=201)
    def create_purchase_order(payload: PurchaseOrderModel) -> PurchaseOrderModel:
        return _save_purchase_order(payload.to_purchase_order(), as_new=True)

    @app.put("/v1/purchase-orders/{entity_id}")
    def update_purchase_order(payload: PurchaseOrderModel, entity_id: customer_id) -> PurchaseOrderModel:
        order = payload.to_purchase_order()
        order.entity_id = entity_id
        return _save_purchase_order(order, as_new=False)

    @app.delete("/v1/purchase-orders/{entity_id}")
    def delete_purchase_order(
        entity_id: customer_id, expected_updated_at: Annotated[str, Query(min_length=1, max_length=64)],
        action: OrderAction,
    ) -> PurchaseOrderDeleted:
        try:
            snapshot, folder = po_deletion.delete_order(entity_id, expected_updated_at, action)
        except PostgreSQLBackupError as error:
            logger.exception("Could not take a PostgreSQL recovery snapshot before PO deletion")
            raise HTTPException(
                503,
                {
                    "error": "backup_failed",
                    "message": "Could not create the PostgreSQL recovery snapshot. The PO was not deleted. "
                    "Check the API host's backup settings and logs before trying again.",
                },
            ) from error
        except ValueError as error:
            raise HTTPException(409, {"error": "invalid", "message": str(error)}) from error
        return PurchaseOrderDeleted(snapshot=str(snapshot), folder=folder)

    @app.get("/v1/job-review/orders")
    def job_review_orders() -> PurchaseOrderList:
        return PurchaseOrderList(purchase_orders=po_review.production_order_summaries())

    @app.get("/v1/job-review/orders/{po_id}")
    def job_order_review(po_id: customer_id, target_id: Annotated[str, Query(max_length=128)] = "") -> JobOrderReviewOut:
        try:
            review = po_review.review_order(po_id, target_id=target_id)
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        return JobOrderReviewOut(
            order=PurchaseOrderModel.from_purchase_order(review.order),
            covered_lines=review.covered_lines, out_of_sync=review.out_of_sync,
            selected_line_id=review.selected_line_id, component_job_id=review.component_job_id,
        )

    @app.post("/v1/job-review/orders/{po_id}/lines/{line_id}/preview")
    def job_line_review(po_id: customer_id, line_id: customer_id, payload: JobPreviewIn) -> JobLineReviewOut:
        try:
            review = po_review.review_line(
                po_id, line_id, payload.traveler_id, reviewed_version=payload.reviewed_version,
                due_date_overrides={item.path: item.value for item in payload.dates},
                received_overrides={item.path: item.value for item in payload.receipts},
            )
        except ValueError as error:
            raise HTTPException(409, {"error": "invalid", "message": str(error)}) from error
        return JobLineReviewOut(
            order=PurchaseOrderModel.from_purchase_order(review.order), version=review.version,
            build=PartBuildModel.from_part_build(review.build) if review.build is not None else None,
            choices=review.choices, relink_candidates=review.relink_candidates,
            tree=review.tree, job=review.job, traveler=review.traveler, changes=review.changes,
        )

    @app.post("/v1/job-review/orders/{po_id}/lines/{line_id}/save")
    def save_job_review(po_id: customer_id, line_id: customer_id, payload: SaveJobReviewIn) -> SavedJobOut:
        try:
            job, traveler = po_review.save_reviewed(
                po_id, line_id, payload.traveler_id, reviewed_version=payload.reviewed_version,
                due_date_overrides={item.path: item.value for item in payload.dates},
                received_overrides={item.path: item.value for item in payload.receipts},
                allow_component_removal=payload.allow_component_removal,
            )
        except ValueError as error:
            raise HTTPException(409, {"error": "invalid", "message": str(error)}) from error
        return SavedJobOut(job=job, traveler=traveler)

    @app.put("/v1/job-review/orders/{po_id}/lines/{line_id}/build-link", status_code=204)
    def relink_job_build(po_id: customer_id, line_id: customer_id, payload: RelinkJobBuildIn) -> None:
        try:
            po_review.relink_build(po_id, line_id, payload.build_id, reviewed_version=payload.reviewed_version)
        except ValueError as error:
            raise HTTPException(409, {"error": "invalid", "message": str(error)}) from error

    @app.get("/v1/material-certificates")
    def material_certificates(available_only: bool = False) -> CertificateList:
        return CertificateList(certificates=[
            CertificateModel.from_certificate(record)
            for record in CertificateStore.list_records(available_only=available_only)
        ])

    @app.get("/v1/material-certificates/{entity_id}")
    def material_certificate(entity_id: customer_id) -> CertificateModel:
        try:
            return CertificateModel.from_certificate(CertificateStore.load(entity_id))
        except ValueError as error:
            raise HTTPException(404, {"error": "not_found", "message": str(error)}) from error

    @app.post("/v1/material-certificates/register")
    def register_material_certificate(payload: CertificateRegisterIn) -> CertificateRegistered:
        try:
            data = (base64.b64decode(payload.pdf_base64, validate=True)
                    if payload.pdf_base64 is not None else None)
        except binascii.Error as error:
            raise HTTPException(400, {"error": "invalid", "message": "The PDF upload is damaged."}) from error
        try:
            record, reused = CertificateStore.register_upload(
                payload.certificate.to_certificate(), payload.filename, data=data,
                existing_path=payload.existing_path, sha256=payload.sha256,
                separate_material=payload.separate_material,
            )
        except DocumentStoreError as error:
            raise HTTPException(409, {"error": "document", "message": str(error)}) from error
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        return CertificateRegistered(certificate=CertificateModel.from_certificate(record), reused=reused)

    @app.put("/v1/material-certificates/{entity_id}")
    def save_material_certificate(payload: CertificateModel, entity_id: customer_id) -> CertificateModel:
        if payload.entity_id != entity_id:
            raise HTTPException(400, {"error": "invalid", "message": "Certificate ID does not match the URL."})
        record = payload.to_certificate()
        try:
            CertificateStore.save_metadata(record)
        except StaleCertificateError as error:
            raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        return CertificateModel.from_certificate(CertificateStore.load(entity_id))

    # Quality Builder: read-only lookups. Inspection workbooks stay on the user's PC.
    production = LocalProductionLookups()
    metrology = LocalMetrologyLookups()

    @app.get("/v1/quality/po-lines")
    def quality_po_lines() -> QualityLineList:
        return QualityLineList(lines=production.line_summaries())

    @app.get("/v1/quality/orders/{po_id}")
    def quality_order(po_id: customer_id) -> PurchaseOrderModel:
        try:
            return PurchaseOrderModel.from_purchase_order(production.load_production_order(po_id))
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.get("/v1/quality/orders/{po_id}/lines/{line_id}")
    def quality_order_line(po_id: customer_id, line_id: customer_id) -> PurchaseOrderModel:
        try:
            order, _line = production.load_line(po_id, line_id)
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        return PurchaseOrderModel.from_purchase_order(order)

    @app.get("/v1/quality/orders/{po_id}/lines/{line_id}/version")
    def quality_line_version(po_id: customer_id, line_id: customer_id) -> SourceVersionOut:
        try:
            return SourceVersionOut(version=production.source_version(po_id, line_id))
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.get("/v1/quality/travelers/{traveler_id}/current")
    def quality_current_traveler(traveler_id: customer_id) -> SavedJobOut:
        try:
            job, traveler = production.require_current(traveler_id)
        except ValueError as error:
            raise HTTPException(409, {"error": "invalid", "message": str(error)}) from error
        return SavedJobOut(job=job, traveler=traveler)

    @app.get("/v1/jobs/{job_id}")
    def get_job(job_id: customer_id) -> Job:
        job = production.job(job_id)
        if job is None:
            raise HTTPException(404, {"error": "not_found", "message": "Job not found."})
        return job

    @app.get("/v1/jobs/{job_id}/top-level")
    def get_top_level_job(job_id: customer_id) -> Job:
        job = production.top_level_job(job_id)
        if job is None:
            raise HTTPException(404, {"error": "not_found", "message": "Job not found."})
        return job

    @app.get("/v1/jobs/{job_id}/children")
    def get_child_jobs(job_id: customer_id) -> JobList:
        return JobList(jobs=production.child_jobs(job_id))

    @app.get("/v1/jobs/{job_id}/travelers")
    def get_job_travelers(job_id: customer_id) -> TravelerList:
        return TravelerList(travelers=production.travelers_for_job(job_id))

    @app.get("/v1/metrology/asset-options")
    def metrology_asset_options() -> AssetOptionList:
        try:
            return AssetOptionList(assets=metrology.asset_options())
        except RuntimeError as error:
            raise HTTPException(503, {"error": "unavailable", "message": str(error)}) from error

    @app.get("/v1/metrology/inspection-methods")
    def metrology_inspection_methods() -> InspectionMethodList:
        try:
            return InspectionMethodList(methods=metrology.inspection_methods())
        except RuntimeError as error:
            raise HTTPException(503, {"error": "unavailable", "message": str(error)}) from error

    @app.post("/v1/metrology/asset-evidence")
    def metrology_asset_evidence(payload: AssetEvidenceIn) -> AssetEvidenceOut:
        try:
            evidence = metrology.asset_evidence(
                payload.tag, payload.measured_on, payload.expected_category, asset_id=payload.asset_id,
            )
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        return AssetEvidenceOut(**asdict(evidence))

    @app.get("/v1/metrology/same-asset")
    def metrology_same_asset(
        tag: Annotated[str, Query(max_length=200)] = "", asset_id: Annotated[str, Query(max_length=128)] = "",
    ) -> SameAssetOut:
        return SameAssetOut(same=metrology.same_asset(tag, asset_id))

    return app
