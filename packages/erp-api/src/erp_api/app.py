"""FastAPI routes. Every route needs the bearer token; money is sent as decimal strings."""

import base64
import binascii
import logging
import math
import secrets
import sqlite3
import tempfile
from collections.abc import Callable
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path as FilePath, PureWindowsPath
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AfterValidator, BaseModel, Field, StrictInt
from starlette.middleware.trustedhost import TrustedHostMiddleware

from customer_registry.customer_model import Contact, Customer
from customer_registry.persistence import (
    CustomerInUseError, CustomerStore, StaleCustomerError, ensure_schema as ensure_customer_schema,
)
from crystal_ball.persistence import CrystalBallStore
from crystal_ball.pricing import load_analysis as load_crystal_ball_analysis
from crystal_ball.revisions import combine_revisions as combine_crystal_ball_revisions_impl
from crystal_ball.revisions import revision_usage as crystal_ball_revision_usage
from employee_registry.persistence import Employee, EmployeeStore
from expense_tracker.expense_model import Purchase
from expense_tracker.persistence import ExpenseStore
from finance.finance_model import scenario_from_dict
from finance.ledger_store import LocalLedgerStore
from finance.payables import accounts_payable
from finance.persistence import ScenarioStore, ensure_schema as ensure_finance_schema, load_data as load_finance_data
from finance.tax import load_report as load_finance_tax_report, save_mapping as save_finance_tax_mapping
from inspection_front_end.stores import LocalMetrologyLookups, LocalProductionLookups
from inspection_tools import asset_tags as metrology_asset_tags
from inspection_tools import certificates as metrology_certificates
from inspection_tools import db as metrology_db
from inspection_tools.asset_tags import TagSettings, TypeCode
from inspection_tools.models import CalibrationEvent, InspectionTool
from inspection_tools.reference_data import ReferenceData
from job_traveler import po_review
from job_traveler.job_model import Job, JobTraveler, JobTree
from material_certificates.persistence import (
    MAX_UPLOAD_BYTES, Certificate, CertificateStore, ClassAction, StaleCertificateError,
)
from master_schedule.board_model import BoardCard, BoardStep
from master_schedule.board_store import BoardStore
from master_schedule.capacity import CapacityStore, Machine
from master_schedule.persistence import ScheduleStore, ensure_schema as ensure_schedule_schema
from master_schedule.schedule_model import InvoiceRef, ScheduleRow
from material_planner.model import plan_from_dict, plan_to_dict
from material_planner.persistence import (
    MaterialPlanStore, add_order_lines_to_plan, lines_from_purchase_order,
)
from part_builder import deletion as part_deletion
from part_builder.folders import ensure_part_build_folder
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
from po_builder.persistence import (
    DueDateChange, DueDateHistoryEntry, OrderAction, OrderActionEntry, PurchaseOrderStore, QuantityChange,
    QuantityHistoryEntry,
)
from po_builder.po_model import PurchaseOrder, PurchaseOrderLineItem
from qms_common.database import (
    DatabaseError, StaleRecordError, begin_write, create_recovery_snapshot, database_backend, ensure_workspace_id,
    get_database_target, open_connection,
)
from qms_common.company_profile import load_company_profile
from qms_common.document_store import DocumentStoreError, current_document_root
from qms_common.database_targets import PostgreSQLTarget
from qms_common.postgresql_backup import PostgreSQLBackupError, create_postgresql_snapshot
from qms_common.record_folders import relative_folder
from quote_builder.persistence import QuoteSettingsStore, QuoteStore
from quote_builder.margin import load_margin_limits
from quote_builder.quote_model import Quote
from quote_builder.followup import FollowUp, FollowUpStore
from time_tracker.persistence import SessionStore, WorkSession
from tooling_library.churn import ChurnProfile
from tooling_library.churn_store import ChurnProfileStore
from tooling_library.fusion import FusionTool, apply_import as apply_tooling_import, preview_import as preview_tooling_import
from tooling_library.model import SupplierPrice, ToolItem, assembly_from_dict
from tooling_library.persistence import ToolingStore
from qms_common.machines import MachineStore
from . import compatibility
from .money import decimal_text as _decimal_text, quote_amounts as _quote_amounts

API_VERSION = "1"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")
# The only server routes that answer before sign-in: signing in, the contract numbers a client checks
# first, and the shop's public certificate authority, which a new PC checks against its connection
# code (server_pilot.register_connection).
OPEN_ROUTES = frozenset({
    ("POST", "/v1/auth/login"), ("GET", compatibility.COMPATIBILITY_PATH),
    ("GET", "/v1/connection/certificate-authority"),
})
SERVER_CONTRACT = compatibility.ServerContract(compatibility.CONTRACT, compatibility.OLDEST_CLIENT_CONTRACT)
_CONTRACT_REFUSALS = {
    compatibility.CLIENT_TOO_OLD: "This app is too old for this Open ERP server. Update the app, then try again.",
    compatibility.SERVER_TOO_OLD: (
        "This app is newer than this Open ERP server. Ask the server's administrator to update the server, "
        "or use the app version that matches it."
    ),
}
logger = logging.getLogger(__name__)


def _check_contract(request: Request) -> None:
    """Refuse a client whose contract number this server does not accept, before anything else runs.

    A newer client's sign-in goes on to the password check first: the sign-in route refuses it
    afterwards, and with the right password notes which release tried, for the administrators."""
    if request.url.path == compatibility.COMPATIBILITY_PATH:
        return
    try:
        client = compatibility.parse_contract(request.headers.get(compatibility.CONTRACT_HEADER))
    except ValueError as error:
        raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
    problem = compatibility.mismatch(client, SERVER_CONTRACT)
    if problem is None:
        return
    refusal = HTTPException(426, {
        "error": problem, "message": _CONTRACT_REFUSALS[problem], "contract": SERVER_CONTRACT.contract,
        "oldest_client_contract": SERVER_CONTRACT.oldest_client_contract,
    })
    if problem == compatibility.SERVER_TOO_OLD and (request.method, request.url.path) == ("POST", "/v1/auth/login"):
        request.state.contract_refusal = refusal
        request.state.client_contract = client
        return
    raise refusal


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


def _finite_amount(value: str) -> str:
    if not math.isfinite(float(value)):
        raise ValueError("Enter a finite decimal amount.")
    return value


AmountText = Annotated[str, AfterValidator(_finite_amount)]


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


class PilotScheduleRowOut(BaseModel):
    po_number: str
    part_number: str
    revision: str
    quantity: int
    due_date: str
    quoted_price: str | None = None
    po_unit_price: str | None = None

    @classmethod
    def from_row(cls, row: ScheduleRow, *, include_prices: bool) -> "PilotScheduleRowOut":
        result = cls(
            po_number=row.display_number, part_number=row.part_number, revision=row.revision,
            quantity=row.quantity, due_date=row.due_date,
        )
        if include_prices:
            result.quoted_price = _decimal_text(row.quoted_price) if row.quoted_price is not None else None
            result.po_unit_price = _decimal_text(row.po_unit_price) if row.po_unit_price is not None else None
        return result


class PilotScheduleOut(BaseModel):
    show_prices: bool
    rows: list[PilotScheduleRowOut]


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
    rows: list[ScheduleRowOut] | None = None


def _board_snapshot(*, include_rows: bool, full: bool = True) -> BoardSnapshotOut:
    with open_connection() as connection:
        if database_backend() != "postgresql":
            ensure_schedule_schema(connection)
            ensure_customer_schema(connection)
            connection.commit()
        connection.execute("BEGIN")
        rows = ScheduleStore.load_rows(
            include_closed=True, include_components=True, connection=connection, prepare=False,
            include_financials=full, include_comments=full, include_invoice_quantities=full,
        )
        stages, cards, machines = BoardStore.load_state(rows, snapshot_connection=connection)
    result = BoardSnapshotOut(
        stages=list(stages), cards=[BoardCardModel.from_card(card) for card in cards],
        machines=[MachineModel.from_machine(machine) for machine in machines],
    )
    if include_rows:
        result.rows = [ScheduleRowOut.from_row(row) for row in rows]
    return result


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
    choices: dict[int, str]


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


class ScheduleAutoCloseOut(BaseModel):
    line_ids: list[str]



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
    material_class: str = Field(default="", max_length=100)
    material_subclass: str = Field(default="", max_length=100)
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


class MaterialClassChange(BaseModel):
    action: ClassAction
    name: str = Field(min_length=1, max_length=100)
    parent: str = Field(default="", max_length=100)
    new_name: str = Field(default="", max_length=100)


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


class MaterialPlanSaveIn(BaseModel):
    plan: dict[str, object]


class MaterialPlanAddOrderLinesIn(BaseModel):
    plan_name: str
    line_refs: list[tuple[str, str]]
    material: str = ""
    notes: str = ""


class ToolingRecordIn(BaseModel):
    record: dict[str, object]


class ToolingTypeIn(BaseModel):
    name: str
    is_component: bool = False


class ToolingTypeUpdateIn(BaseModel):
    new_name: str
    is_component: bool = False


class ToolingSeriesIn(BaseModel):
    item_type: str
    name: str


class ToolingSeriesUpdateIn(BaseModel):
    item_type: str
    old_name: str
    new_name: str


class ToolingFusionImportIn(BaseModel):
    machine: str
    tools: list[dict[str, object]]


class ToolingChurnProfileIn(BaseModel):
    profile: dict[str, object]


class CrystalBallPartKeyIn(BaseModel):
    customer: str
    part_number: str
    revision: str = ""


class CrystalBallPartInfoIn(CrystalBallPartKeyIn):
    treatment: str = ""
    notes: str = ""


class CrystalBallStockIn(CrystalBallPartKeyIn):
    stock: int | None
    checked: date | None = None


class CrystalBallHistoryIn(CrystalBallPartKeyIn):
    year: int
    quantity: int
    revenue: float | None = None


class CrystalBallCombineIn(BaseModel):
    customer: str
    part_number: str
    revisions: list[str]
    new_revision: str = ""


class CrystalBallPricingFolderIn(BaseModel):
    build_id: str


class EmployeeChoices(BaseModel):
    employees: list[dict[str, object]]


class EmployeeList(BaseModel):
    employees: list[Employee]


class WorkSessionList(BaseModel):
    sessions: list[WorkSession]


class CheckedWorkSession(BaseModel):
    session: WorkSession
    baseline: WorkSession | None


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
    unit_price: AmountText | None = None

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


class JobBatchReviewOut(BaseModel):
    order: PurchaseOrderModel
    lines: list[po_review.BatchLine]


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


class MetrologyToolOut(BaseModel):
    id: UUID
    name: str
    category: str
    manufacturer: str | None
    model: str | None
    serial_number: str | None
    asset_tag: str | None
    description: str | None
    calibration_interval_days: int | None
    last_calibrated_on: date | None
    next_calibration_due_on: date | None
    status: str
    range_min: float | None
    range_max: float | None
    range_unit: str | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_tool(cls, tool: InspectionTool) -> "MetrologyToolOut":
        return cls(**tool.to_dict())


class MetrologyToolIn(BaseModel):
    name: str = Field(min_length=1, max_length=250)
    category: str = Field(min_length=1, max_length=200)
    manufacturer: str | None = Field(default=None, max_length=200)
    model: str | None = Field(default=None, max_length=200)
    serial_number: str | None = Field(default=None, max_length=200)
    asset_tag: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=4000)
    calibration_interval_days: int | None = Field(default=None, gt=0)
    last_calibrated_on: date | None = None
    next_calibration_due_on: date | None = None
    status: Literal["serviceable", "maintenance", "retired"] = "serviceable"
    range_min: float | None = Field(default=None, ge=0)
    range_max: float | None = Field(default=None, ge=0)
    range_unit: Literal["mm", "in"] | None = None

    def values(self) -> dict[str, object]:
        values = self.model_dump()
        values["asset_tag"] = self.asset_tag or None
        return values


class MetrologyToolList(BaseModel):
    tools: list[MetrologyToolOut]


class MetrologyCalibrationIn(BaseModel):
    performed_on: date
    next_due_on: date | None = None
    performed_by: str | None = Field(default=None, max_length=250)
    certificate_number: str | None = Field(default=None, max_length=250)
    offset_notes: str | None = Field(default=None, max_length=4000)
    notes: str | None = Field(default=None, max_length=8000)
    certificate_base64: str | None = Field(default=None, max_length=(MAX_UPLOAD_BYTES * 4) // 3 + 8)

    def values(self) -> dict[str, object]:
        return self.model_dump(exclude={"certificate_base64"})


class MetrologyCalibrationOut(BaseModel):
    id: UUID
    tool_id: UUID
    performed_on: date
    next_due_on: date | None
    performed_by: str | None
    certificate_number: str | None
    offset_notes: str | None
    notes: str | None
    created_at: datetime
    certificate_path: str = ""

    @classmethod
    def from_event(cls, event: CalibrationEvent) -> "MetrologyCalibrationOut":
        return cls(**event.to_dict())


class MetrologyCalibrationList(BaseModel):
    events: list[MetrologyCalibrationOut]


class MetrologyCertificateIn(BaseModel):
    pdf_base64: str = Field(min_length=1, max_length=(MAX_UPLOAD_BYTES * 4) // 3 + 8)


class MetrologyTagSettingsOut(BaseModel):
    prefix: str
    next_sequence: int

    @classmethod
    def from_settings(cls, settings: TagSettings) -> "MetrologyTagSettingsOut":
        return cls(prefix=settings.prefix, next_sequence=settings.next_sequence)


class MetrologyAssetTagPreviewOut(BaseModel):
    tag: str


class MetrologyPrefixIn(BaseModel):
    prefix: str = Field(min_length=1, max_length=8)
    expected: str | None = Field(default=None, max_length=8)


class MetrologyTypeCodeOut(BaseModel):
    category: str
    code: str
    stored: bool

    @classmethod
    def from_type_code(cls, row: TypeCode) -> "MetrologyTypeCodeOut":
        return cls(category=row.category, code=row.code, stored=row.stored)


class MetrologyTypeCodeList(BaseModel):
    rows: list[MetrologyTypeCodeOut]


class MetrologyTypeCodeIn(BaseModel):
    category: str = Field(min_length=1, max_length=200)
    code: str = Field(min_length=2, max_length=4)
    expected: str | None = Field(default=None, max_length=4)


class MetrologyLookupListsOut(BaseModel):
    categories: list[str]
    manufacturers: list[str]


class MetrologyLookupListIn(BaseModel):
    key: Literal["categories", "manufacturers"]
    values: list[str]
    expected: list[str]


class MetrologyRetagIn(BaseModel):
    expected: dict[str, str]


class MetrologyRetagOut(BaseModel):
    tags: dict[str, str]


class PurchaseOrderLineUsageIn(BaseModel):
    line_ids: list[str]


class PurchaseOrderLineUsageOut(BaseModel):
    usage: dict[str, str]


class PurchaseOrderLineDateChange(BaseModel):
    line_id: str = Field(min_length=1, max_length=128)
    change: DueDateChange


class PurchaseOrderDateChangesIn(BaseModel):
    lines: list[PurchaseOrderLineDateChange] = Field(min_length=1, max_length=1000)


class PurchaseOrderDateChangesOut(BaseModel):
    skipped_line_ids: list[str]


class PurchaseOrderLineQuantityChange(BaseModel):
    line_id: str = Field(min_length=1, max_length=128)
    change: QuantityChange


class PurchaseOrderQuantityChangesIn(BaseModel):
    lines: list[PurchaseOrderLineQuantityChange] = Field(min_length=1, max_length=1000)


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
    price_each: AmountText = "0"
    extended_price: AmountText = "0"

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


class InvoicedQuantitiesIn(BaseModel):
    line_ids: list[Annotated[str, Field(min_length=1, max_length=128)]]
    exclude_invoice_id: str = Field(default="", max_length=128)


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


def _save_purchase_order(
    order: PurchaseOrder, *, as_new: bool, baseline: PurchaseOrder | None = None,
) -> PurchaseOrderModel:
    try:
        PurchaseOrderStore.save(order, as_new=as_new, baseline=baseline)
    except StaleRecordError as error:
        raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
    except ValueError as error:
        raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
    return PurchaseOrderModel.from_purchase_order(order)


def _save_invoice(
    invoice: Invoice, *, as_new: bool, allow_paid: bool, baseline: Invoice | None = None,
) -> InvoiceModel:
    try:
        InvoiceStore.save(invoice, as_new=as_new, allow_paid=allow_paid, baseline=baseline)
    except StaleRecordError as error:
        raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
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


class ExpenseSupplierIn(BaseModel):
    name: str


class ExpenseReferenceIn(ExpenseSupplierIn):
    description: str = ""
    entity_id: str | None = None
    active: bool = True


class FinanceTaxMappingIn(BaseModel):
    category_id: str
    tax_category: str


class FinanceScenarioIn(BaseModel):
    scenario: dict


class FinanceReconciliationActionIn(BaseModel):
    action: str
    args: list = Field(default_factory=list)
    kwargs: dict = Field(default_factory=dict)


class FinanceJournalLineIn(BaseModel):
    account_id: str
    debit_cents: StrictInt = 0
    credit_cents: StrictInt = 0
    description: str = ""


class FinanceJournalIn(BaseModel):
    entry_date: date
    memo: str
    lines: list[FinanceJournalLineIn]


class FinanceReversalIn(BaseModel):
    reversal_date: date
    memo: str


class FinanceCashPostingIn(BaseModel):
    start: date
    end: date
    expected_signature: str = Field(min_length=1)


class FinanceOpeningBalancesIn(BaseModel):
    balances: dict[str, StrictInt]


class FinanceOpeningConfirmationIn(FinanceOpeningBalancesIn):
    actor: str
    expected_signature: str = Field(min_length=1)


class FinanceOpeningAccountIn(BaseModel):
    name: str
    account_type: str


class FinancePeriodCloseIn(BaseModel):
    actor: str
    expected_snapshot: str = Field(min_length=1)


class FinancePeriodReopenIn(BaseModel):
    actor: str
    reason: str
    expected: str = Field(min_length=1)


class FinanceBankImportIn(BaseModel):
    account_id: str = Field(min_length=1, max_length=128)
    preview: dict
    csv_filename: str = Field(min_length=1, max_length=255)
    csv_base64: str = Field(min_length=1, max_length=(MAX_UPLOAD_BYTES * 4) // 3 + 8)
    pdf_filename: str | None = Field(default=None, max_length=255)
    pdf_base64: str | None = Field(default=None, max_length=(MAX_UPLOAD_BYTES * 4) // 3 + 8)
    period_id: str | None = None
    complete_interim: bool = False
    expected_period: str | None = None
    create_period: list | None = None
    saved_name: str | None = None


class FinanceBankFilesIn(BaseModel):
    identity: str = Field(min_length=1, max_length=128)
    csv_filename: str | None = Field(default=None, max_length=255)
    csv_base64: str | None = Field(default=None, max_length=(MAX_UPLOAD_BYTES * 4) // 3 + 8)
    pdf_filename: str | None = Field(default=None, max_length=255)
    pdf_base64: str | None = Field(default=None, max_length=(MAX_UPLOAD_BYTES * 4) // 3 + 8)


@contextmanager
def _expense_operation():
    try:
        yield
    except ValueError as error:
        raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
    except (DatabaseError, sqlite3.Error) as error:
        logger.exception("Expense Tracker API database operation failed")
        raise HTTPException(503, {
            "error": "unavailable", "message": "The Expense Tracker database operation failed.",
        }) from error


@contextmanager
def _finance_operation():
    try:
        yield
    except (ValueError, DocumentStoreError) as error:
        raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
    except (DatabaseError, sqlite3.Error, OSError) as error:
        logger.exception("Finance API database operation failed")
        raise HTTPException(503, {
            "error": "unavailable", "message": "The Finance database operation failed.",
        }) from error


def _finance_import_preview(payload: dict):
    from finance.bank_statement_pdf import StatementEvidence
    from finance.reconciliation import BankRow, ImportPreview

    try:
        preview = dict(payload)
        evidence = preview.get("evidence")
        preview["rows"] = tuple(
            BankRow(**{
                **row,
                "amount": Decimal(row["amount"]),
                "balance": Decimal(row["balance"]) if row.get("balance") is not None else None,
            })
            for row in preview["rows"]
        )
        preview["pending"] = tuple(preview["pending"])
        preview["warnings"] = tuple(preview["warnings"])
        if evidence is not None:
            preview["evidence"] = StatementEvidence(**{
                **evidence,
                "opening": Decimal(evidence["opening"]),
                "closing": Decimal(evidence["closing"]),
                "daily": {key: Decimal(value) for key, value in evidence["daily"].items()},
                "activity": Counter({
                    (when, Decimal(value)): count for when, value, count in evidence["activity"]
                }),
            })
        return ImportPreview(**preview)
    except (KeyError, TypeError, InvalidOperation) as error:
        raise ValueError("The bank import preview is malformed.") from error


def _finance_upload_bytes(encoded: str) -> bytes:
    try:
        contents = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as error:
        raise HTTPException(400, {"error": "invalid", "message": "The bank file upload is damaged."}) from error
    if len(contents) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, {"error": "invalid", "message": "The bank file exceeds the 50 MB upload limit."})
    return contents


def _finance_filename(name: str) -> str:
    """The plain filename of a bank file upload, so it is always written inside the temporary folder."""
    safe = PureWindowsPath(name).name
    if not safe or safe in (".", "..") or ":" in safe:
        raise HTTPException(400, {"error": "invalid", "message": "Choose a bank file with a valid filename."})
    return safe


def create_app(
    token: str | None,
    allowed_hosts: tuple[str, ...] = LOOPBACK_HOSTS,
    *,
    workspace_preparer: Callable[[], None] | None = None,
) -> FastAPI:
    if token is not None and len(token) < 32:
        raise ValueError("The API token must be at least 32 characters.")
    bearer = HTTPBearer(auto_error=False)

    def require_token(
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> None:
        if token is not None:
            if credentials is not None and secrets.compare_digest(credentials.credentials, token):
                return
            raise HTTPException(401, "Missing or invalid API token.", {"WWW-Authenticate": "Bearer"})
        if (request.method, request.url.path) in OPEN_ROUTES:
            return
        if credentials is not None:
            from .accounts import resolve_session

            with auth.account_errors():
                session = resolve_session(credentials.credentials)
            if session is not None:
                request.state.user_session = session
                return
        raise HTTPException(401, "Missing or invalid API credential.", {"WWW-Authenticate": "Bearer"})

    from . import server_routes

    app = FastAPI(
        title="Open ERP API", version=API_VERSION, docs_url=None, redoc_url=None, openapi_url=None,
        dependencies=[Depends(_check_contract), Depends(require_token)]
        + ([Depends(server_routes.gate)] if token is None else []),
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(allowed_hosts))
    from . import auth

    @app.get(compatibility.COMPATIBILITY_PATH)
    def compatibility_numbers() -> dict[str, object]:
        return {
            "api_version": API_VERSION, "contract": SERVER_CONTRACT.contract,
            "oldest_client_contract": SERVER_CONTRACT.oldest_client_contract,
        }

    @app.get("/health")
    def health() -> dict[str, object]:
        return {
            "status": "ok", "api_version": API_VERSION,
            "features": ["invoiced-quantities", "batch-preview", "scenario-versions", "files", "generated-documents",
                         "material-recall", "material-labels", "inspection-jobs", "inspection-plans",
                         "inspection-reports", "shop-board-documents", "document-inbox", "part-drawings",
                         "folder-cleanup", "folder-cleanup-rebuild", "crystal-ball-reports", "record-folder-moves",
                         "sales-documents",
                         *(["backup-status", "newer-clients", "server-monitoring", "server-updates"]
                           if token is None else [])],
        }

    @app.get("/v1/workspace")
    def workspace() -> dict[str, str]:
        with open_connection() as connection:
            return {
                "workspace_id": ensure_workspace_id(connection),
                "backend": database_backend(),
                "api_version": API_VERSION,
            }

    if token is None:
        from . import (
            files, folder_cleanup, generated, inspection_jobs, inspection_plans, job_certificates, server_pilot,
            server_schedule,
        )
        from .accounts import AccessRole

        auth.register(app)
        server_pilot.register_connection(app)
        server_pilot.register_setup(app)
        server_schedule.register(app)
        job_certificates.register_server(app)
        files.register(app, server=True)
        folder_cleanup.register(app, server=True)
        generated.register(app, server=True)
        inspection_jobs.register(app, server=True)
        inspection_plans.register(app, server=True)

        @app.get("/v1/pilot/schedule", response_model_exclude_unset=True)
        def pilot_schedule(
            response: Response, role: Annotated[AccessRole, Depends(auth.require_schedule)],
        ) -> PilotScheduleOut:
            show_prices = role.schedule_full and role.sees_prices
            try:
                rows = ScheduleStore.load_rows(
                    prepare=False, include_financials=show_prices,
                    include_comments=False, include_traveler_sync=False,
                )
            except (DatabaseError, sqlite3.Error) as error:
                logger.exception("Could not load the server schedule preview")
                raise HTTPException(503, "The server could not load the schedule. Check workspace setup.") from error
            response.headers["Cache-Control"] = "no-store"
            return PilotScheduleOut(show_prices=show_prices, rows=[
                PilotScheduleRowOut.from_row(row, include_prices=show_prices)
                for row in rows if not row.is_blanket_balance
            ])

        # Everything registered so far makes its own role checks and audit records. The shared routes
        # below are then trimmed to server_routes.SERVER_ROUTES, which adds both automatically.
        self_managed = list(app.router.routes)

    from . import (
        agent_reads, blankets, desktop_access, documents, files, folder_cleanup, generated, inspection_jobs,
        inspection_plans, job_certificates, maintenance, material_recall, settings,
    )

    agent_reads.register(app)
    blankets.register(app)
    desktop_access.register(app)
    documents.register(app)
    job_certificates.register_local(app)
    maintenance.register(app)
    material_recall.register(app)
    settings.register(app)
    if token is not None:
        files.register(app, server=False)
        folder_cleanup.register(app, server=False)
        generated.register(app, server=False)
        inspection_jobs.register(app, server=False)
        inspection_plans.register(app, server=False)

    @app.post("/v1/workspace/prepare", status_code=204)
    def prepare_workspace() -> None:
        if workspace_preparer is None:
            raise HTTPException(503, "Workspace preparation is unavailable on this API host.")
        try:
            workspace_preparer()
        except (DatabaseError, OSError, sqlite3.Error) as error:
            logger.exception("Workspace schema preparation failed")
            raise HTTPException(503, "The Open ERP workspace could not be prepared.") from error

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

    @app.post("/v1/invoices/invoiced-quantities")
    def invoiced_quantities(payload: InvoicedQuantitiesIn) -> dict[str, int]:
        return InvoiceStore.quantities_invoiced_for_lines(payload.line_ids, payload.exclude_invoice_id)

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

    @app.post("/v1/invoices/{entity_id}/checked")
    def save_checked_invoice(
        invoice: InvoiceModel, baseline: InvoiceModel, entity_id: invoice_id, allow_paid: bool = False,
    ) -> InvoiceModel:
        if invoice.entity_id != entity_id:
            raise HTTPException(400, {"error": "invalid", "message": "Invoice ID does not match the URL."})
        return _save_invoice(invoice.to_invoice(), as_new=False, allow_paid=allow_paid, baseline=baseline.to_invoice())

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

    @app.get("/v1/shop-board", response_model_exclude_unset=True)
    def shop_board_snapshot(include_rows: bool = False) -> BoardSnapshotOut:
        return _board_call(lambda: _board_snapshot(include_rows=include_rows))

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

    @app.post("/v1/master-schedule/auto-close")
    def auto_close_paid_lines() -> ScheduleAutoCloseOut:
        return ScheduleAutoCloseOut(line_ids=ScheduleStore.auto_close_paid_lines())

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

    def require_own_time(request: Request, *employee_ids: str) -> None:
        """On a server, accounts without the Admin role reach only their own employee's time."""
        owner = server_routes.own_employee(request)
        if owner is not None and any(employee_id != owner for employee_id in employee_ids):
            raise HTTPException(403, "You can only see and change your own time.")

    @app.get("/v1/time-sessions")
    def list_time_sessions(
        request: Request, employee_id: Annotated[str, Query(max_length=128)], first: date, last: date,
    ) -> WorkSessionList:
        require_own_time(request, employee_id)
        return WorkSessionList(sessions=SessionStore.list_sessions(employee_id, first, last))

    @app.get("/v1/time-sessions/{entity_id}")
    def get_time_session(request: Request, entity_id: stored_id) -> WorkSession:
        session = SessionStore.load(entity_id)
        if session is None:
            raise HTTPException(404, {"error": "not_found", "message": "Work session not found."})
        require_own_time(request, session.employee_id)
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

    @app.post("/v1/time-sessions/{entity_id}/checked")
    def save_checked_time_session(
        request: Request, payload: CheckedWorkSession, entity_id: stored_id,
    ) -> WorkSession:
        if payload.session.entity_id != entity_id:
            raise HTTPException(400, {"error": "invalid", "message": "Work session ID does not match the URL."})
        # The update only replaces a row that still matches the baseline, so checking both employees
        # keeps every changed row the account's own; a new session cannot replace an existing one.
        require_own_time(request, payload.session.employee_id, *(
            [payload.baseline.employee_id] if payload.baseline is not None else []
        ))
        try:
            SessionStore.save_checked(payload.session, payload.baseline)
        except StaleRecordError as error:
            raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        except (DatabaseError, sqlite3.Error) as error:
            raise HTTPException(409, {"error": "conflict", "message": str(error)}) from error
        return payload.session

    @app.delete("/v1/time-sessions/{entity_id}", status_code=204)
    def delete_time_session(request: Request, entity_id: stored_id) -> None:
        owner = server_routes.own_employee(request)
        if owner is not None and (session := SessionStore.load(entity_id)) is not None:
            require_own_time(request, session.employee_id)
        try:
            SessionStore.delete(entity_id, employee_id=owner)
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

    @app.post("/v1/purchase-orders/{entity_id}/date-changes")
    def change_purchase_order_dates(
        entity_id: customer_id, payload: PurchaseOrderDateChangesIn,
    ) -> PurchaseOrderDateChangesOut:
        try:
            skipped = PurchaseOrderStore.change_due_dates(
                entity_id, [(item.line_id, item.change) for item in payload.lines],
            )
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        return PurchaseOrderDateChangesOut(skipped_line_ids=skipped)

    @app.get("/v1/purchase-orders/{entity_id}/lines/{line_id}/quantity-changes")
    def purchase_order_quantity_history(
        entity_id: customer_id, line_id: customer_id,
    ) -> list[QuantityHistoryEntry]:
        return PurchaseOrderStore.quantity_history(entity_id, line_id)

    @app.post("/v1/purchase-orders/{entity_id}/quantity-changes")
    def change_purchase_order_quantities(entity_id: customer_id, payload: PurchaseOrderQuantityChangesIn) -> None:
        try:
            PurchaseOrderStore.change_quantities(
                entity_id, [(item.line_id, item.change) for item in payload.lines],
            )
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

    @app.post("/v1/purchase-orders/{entity_id}/checked")
    def save_checked_purchase_order(
        order: PurchaseOrderModel, baseline: PurchaseOrderModel, entity_id: customer_id,
    ) -> PurchaseOrderModel:
        if order.entity_id != entity_id:
            raise HTTPException(400, {"error": "invalid", "message": "PO ID does not match the URL."})
        return _save_purchase_order(order.to_purchase_order(), as_new=False, baseline=baseline.to_purchase_order())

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

    @app.post("/v1/job-review/orders/{po_id}/batch-preview")
    def job_batch_review(po_id: customer_id) -> JobBatchReviewOut:
        try:
            plan = po_review.review_batch(po_id)
        except ValueError as error:
            raise HTTPException(409, {"error": "invalid", "message": str(error)}) from error
        return JobBatchReviewOut(order=PurchaseOrderModel.from_purchase_order(plan.order), lines=plan.lines)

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

    @app.get("/v1/material-plans")
    def material_plans() -> dict[str, object]:
        return {"plans": MaterialPlanStore.list_summaries()}

    @app.get("/v1/material-plans/material-suggestions")
    def material_plan_suggestions() -> dict[str, list[str]]:
        return {"materials": MaterialPlanStore.material_suggestions()}

    @app.get("/v1/material-plans/remembered-material")
    def remembered_material(
        part_number: Annotated[str, Query(max_length=200)],
        revision: Annotated[str, Query(max_length=100)] = "",
    ) -> dict[str, str]:
        return {"material": MaterialPlanStore.remembered_material(part_number, revision)}

    @app.get("/v1/material-plans/purchase-orders/{order_id}/lines")
    def material_plan_lines_from_purchase_order(order_id: customer_id) -> dict[str, list[dict[str, object]]]:
        try:
            lines = lines_from_purchase_order(order_id)
        except ValueError as error:
            raise HTTPException(404, {"error": "not_found", "message": str(error)}) from error
        return {"lines": [asdict(line) for line in lines]}

    @app.post("/v1/material-plans/add-order-lines")
    def add_material_plan_order_lines(payload: MaterialPlanAddOrderLinesIn) -> dict[str, object]:
        try:
            result = add_order_lines_to_plan(
                payload.plan_name, payload.line_refs, material=payload.material, notes=payload.notes,
            )
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        return {**result, "added": [asdict(line) for line in result["added"]]}

    @app.get("/v1/material-plans/{entity_id}")
    def material_plan(entity_id: customer_id) -> dict[str, object]:
        try:
            return plan_to_dict(MaterialPlanStore.load(entity_id))
        except ValueError as error:
            raise HTTPException(404, {"error": "not_found", "message": str(error)}) from error

    @app.put("/v1/material-plans/{entity_id}", status_code=204)
    def save_material_plan(payload: MaterialPlanSaveIn, entity_id: customer_id) -> None:
        plan = plan_from_dict(payload.plan)
        if plan.entity_id != entity_id:
            raise HTTPException(400, {"error": "invalid", "message": "Material plan ID does not match the URL."})
        try:
            MaterialPlanStore.save(plan)
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.delete("/v1/material-plans/{entity_id}", status_code=204)
    def delete_material_plan(entity_id: customer_id) -> None:
        try:
            MaterialPlanStore.load(entity_id)
        except ValueError as error:
            raise HTTPException(404, {"error": "not_found", "message": str(error)}) from error
        MaterialPlanStore.delete(entity_id)

    @app.get("/v1/tooling/items")
    def tooling_items() -> dict[str, list[dict[str, object]]]:
        return {"items": [asdict(item) for item in ToolingStore.items().values()]}

    @app.put("/v1/tooling/items/{entity_id}", status_code=204)
    def save_tooling_item(payload: ToolingRecordIn, entity_id: str) -> None:
        values = dict(payload.record)
        if values.get("entity_id") != entity_id:
            raise HTTPException(400, {"error": "invalid", "message": "Tool item ID does not match the URL."})
        try:
            values["suppliers"] = [SupplierPrice(**dict(row)) for row in values.get("suppliers", [])]
            ToolingStore.save_item(ToolItem(**values))
        except (TypeError, ValueError) as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.delete("/v1/tooling/items/{entity_id}", status_code=204)
    def delete_tooling_item(entity_id: str) -> None:
        try:
            ToolingStore.delete_item(entity_id)
        except ValueError as error:
            raise HTTPException(409, {"error": "invalid", "message": str(error)}) from error

    @app.get("/v1/tooling/assemblies")
    def tooling_assemblies() -> dict[str, list[dict[str, object]]]:
        return {"assemblies": [asdict(assembly) for assembly in ToolingStore.assemblies()]}

    @app.put("/v1/tooling/assemblies/{entity_id}", status_code=204)
    def save_tooling_assembly(payload: ToolingRecordIn, entity_id: str) -> None:
        values = dict(payload.record)
        if values.get("entity_id") != entity_id:
            raise HTTPException(400, {"error": "invalid", "message": "Tool assembly ID does not match the URL."})
        try:
            ToolingStore.save_assembly(assembly_from_dict(values))
        except (TypeError, ValueError) as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.delete("/v1/tooling/assemblies/{entity_id}", status_code=204)
    def delete_tooling_assembly(entity_id: str) -> None:
        ToolingStore.delete_assembly(entity_id)

    @app.get("/v1/tooling/usage")
    def tooling_usage() -> dict[str, dict[str, int]]:
        return {"usage": ToolingStore.usage()}

    @app.get("/v1/tooling/machines")
    def tooling_machines() -> dict[str, list[dict[str, object]]]:
        return {"machines": [asdict(machine) for machine in MachineStore.load()]}

    @app.get("/v1/tooling/machines/by-name")
    def tooling_machine_by_name(name: str) -> dict[str, object] | None:
        machine = MachineStore.find(name)
        return asdict(machine) if machine is not None else None

    @app.get("/v1/tooling/types")
    def tooling_types() -> dict[str, dict[str, bool]]:
        return {"types": ToolingStore.custom_types()}

    @app.post("/v1/tooling/types")
    def add_tooling_type(payload: ToolingTypeIn) -> dict[str, str]:
        try:
            return {"name": ToolingStore.add_type(payload.name, payload.is_component)}
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    # Type and series names may contain "/" (such as "1/4 Shank"), so they can't be single URL segments.
    @app.put("/v1/tooling/types/{old_name:path}")
    def update_tooling_type(old_name: str, payload: ToolingTypeUpdateIn) -> dict[str, int]:
        try:
            count = ToolingStore.update_type(old_name, payload.new_name, payload.is_component)
            return {"items_changed": count}
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.delete("/v1/tooling/types/{name:path}", status_code=204)
    def remove_tooling_type(name: str) -> None:
        try:
            ToolingStore.remove_type(name)
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.get("/v1/tooling/series")
    def tooling_series() -> dict[str, dict[str, list[str]]]:
        return {"series": ToolingStore.stored_series()}

    @app.post("/v1/tooling/series")
    def add_tooling_series(payload: ToolingSeriesIn) -> dict[str, str]:
        try:
            return {"name": ToolingStore.add_series(payload.item_type, payload.name)}
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.put("/v1/tooling/series")
    def rename_tooling_series(payload: ToolingSeriesUpdateIn) -> dict[str, int]:
        try:
            count = ToolingStore.rename_series(payload.item_type, payload.old_name, payload.new_name)
            return {"items_changed": count}
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.delete("/v1/tooling/series")
    def remove_tooling_series(item_type: str, name: str) -> dict[str, int]:
        try:
            count = ToolingStore.remove_series(item_type, name)
            return {"items_changed": count}
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.get("/v1/tooling/churn-profiles")
    def tooling_churn_profiles() -> dict[str, list[dict[str, object]]]:
        return {"profiles": [asdict(profile) for profile in ChurnProfileStore.profiles()]}

    @app.put("/v1/tooling/churn-profiles/{entity_id}", status_code=204)
    def save_tooling_churn_profile(payload: ToolingChurnProfileIn, entity_id: str) -> None:
        values = dict(payload.profile)
        if values.get("entity_id") != entity_id:
            raise HTTPException(400, {"error": "invalid", "message": "Churn profile ID does not match the URL."})
        try:
            ChurnProfileStore.save(ChurnProfile.from_dict(values))
        except (TypeError, ValueError) as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.delete("/v1/tooling/churn-profiles/{entity_id}", status_code=204)
    def delete_tooling_churn_profile(entity_id: str) -> None:
        ChurnProfileStore.delete(entity_id)

    def tooling_fusion_tools(payload: ToolingFusionImportIn) -> list[FusionTool]:
        tools = []
        try:
            for entry in payload.tools:
                cutter_values = dict(entry["cutter"])
                cutter_values["suppliers"] = [SupplierPrice(**dict(row)) for row in cutter_values.get("suppliers", [])]
                holder_values = entry.get("holder")
                if holder_values is not None:
                    holder_values = dict(holder_values)
                    holder_values["suppliers"] = [
                        SupplierPrice(**dict(row)) for row in holder_values.get("suppliers", [])
                    ]
                tools.append(FusionTool(
                    guid=str(entry["guid"]), description=str(entry["description"]),
                    cutter=ToolItem(**cutter_values),
                    holder=ToolItem(**holder_values) if holder_values is not None else None,
                    tool_number=entry.get("tool_number"), stick_out_in=entry.get("stick_out_in"),
                ))
        except (KeyError, TypeError, ValueError) as error:
            raise HTTPException(400, {"error": "invalid", "message": f"Invalid Fusion tool data: {error}"}) from error
        return tools

    def tooling_import_result(result) -> dict[str, object]:
        return {"rows": [asdict(row) for row in result.rows], "summary": result.summary()}

    @app.post("/v1/tooling/fusion-import/preview")
    def preview_tooling_fusion_import(payload: ToolingFusionImportIn) -> dict[str, object]:
        try:
            return tooling_import_result(preview_tooling_import(tooling_fusion_tools(payload), payload.machine))
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.post("/v1/tooling/fusion-import/apply")
    def apply_tooling_fusion_import(payload: ToolingFusionImportIn) -> dict[str, object]:
        try:
            return tooling_import_result(apply_tooling_import(tooling_fusion_tools(payload), payload.machine))
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

    @app.get("/v1/finance/data")
    def get_finance_data() -> dict:
        from qms_common.session_core import jsonable

        with _finance_operation():
            return jsonable(load_finance_data())

    @app.get("/v1/finance/accounts-payable")
    def get_finance_accounts_payable(as_of: str) -> list[dict]:
        from qms_common.database import open_connection
        from qms_common.session_core import jsonable

        with _finance_operation():
            with open_connection() as connection:
                ensure_finance_schema(connection)
                return jsonable(accounts_payable(connection, as_of))

    @app.get("/v1/finance/tax-report")
    def get_finance_tax_report(year: int, as_of: date) -> dict:
        from qms_common.session_core import jsonable

        with _finance_operation():
            return jsonable(load_finance_tax_report(year, as_of))

    @app.put("/v1/finance/tax-mapping", status_code=204)
    def put_finance_tax_mapping(payload: FinanceTaxMappingIn) -> None:
        with _finance_operation():
            save_finance_tax_mapping(payload.category_id, payload.tax_category)

    @app.get("/v1/finance/scenarios")
    def get_finance_scenarios() -> list[dict]:
        with _finance_operation():
            return ScenarioStore.list_summaries()

    @app.get("/v1/finance/scenarios/{entity_id}")
    def get_finance_scenario(entity_id: str) -> dict:
        from qms_common.session_core import jsonable

        with _finance_operation():
            try:
                return jsonable(ScenarioStore.load(entity_id))
            except ValueError as error:
                raise HTTPException(404, {
                    "error": "not_found", "message": "The selected scenario no longer exists.",
                }) from error

    @app.put("/v1/finance/scenarios")
    def put_finance_scenario(payload: FinanceScenarioIn) -> dict[str, str]:
        with _finance_operation():
            try:
                scenario = scenario_from_dict(payload.scenario)
            except (KeyError, TypeError, InvalidOperation) as error:
                raise ValueError("Invalid Finance scenario data.") from error
            try:
                ScenarioStore.save(scenario)
            except StaleRecordError as error:
                raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
            return {"id": scenario.entity_id, "updated_at": scenario.updated_at}

    @app.get("/v1/finance/document-root")
    def finance_document_root() -> dict | None:
        from qms_common.document_store import load_root_setting
        from qms_common.session_core import jsonable

        with _finance_operation():
            return jsonable(load_root_setting())

    @app.get("/v1/finance/ledger/report-accounts")
    def finance_ledger_report_accounts() -> dict:
        with _finance_operation(), LocalLedgerStore.reports() as reports:
            return reports.report_accounts()

    @app.get("/v1/finance/ledger/report")
    def finance_ledger_report(name: str, start: date, end: date, account_id: str = "") -> list[dict]:
        from qms_common.session_core import jsonable

        with _finance_operation():
            if start > end:
                raise ValueError("Choose a valid date range.")
            if name == "Accounts Payable":
                return get_finance_accounts_payable(end.isoformat())
            with LocalLedgerStore.reports() as reports:
                return jsonable(reports.report(name, start.isoformat(), end.isoformat(), account_id))

    @app.get("/v1/finance/ledger/accounts")
    def finance_ledger_accounts() -> list[dict]:
        with _finance_operation():
            return LocalLedgerStore.accounts()

    @app.post("/v1/finance/ledger/journals", status_code=201)
    def finance_ledger_post(payload: FinanceJournalIn) -> dict[str, str]:
        from ledger.persistence import JournalLine

        with _finance_operation():
            lines = [JournalLine(**line.model_dump()) for line in payload.lines]
            return {"id": LocalLedgerStore.post(payload.entry_date.isoformat(), payload.memo, lines)}

    @app.post("/v1/finance/ledger/journals/{entry_id}/reverse", status_code=201)
    def finance_ledger_reverse(entry_id: str, payload: FinanceReversalIn) -> dict[str, str]:
        with _finance_operation():
            return {"id": LocalLedgerStore.reverse(entry_id, payload.reversal_date.isoformat(), payload.memo)}

    @app.get("/v1/finance/ledger/cash-postings")
    def finance_cash_preview(start: date, end: date) -> dict:
        from qms_common.session_core import jsonable

        with _finance_operation():
            return jsonable(LocalLedgerStore.preview_cash_postings(start.isoformat(), end.isoformat()))

    @app.post("/v1/finance/ledger/cash-postings")
    def finance_cash_post(payload: FinanceCashPostingIn) -> dict:
        from qms_common.session_core import jsonable

        with _finance_operation():
            return jsonable(LocalLedgerStore.post_cash_postings(
                payload.start.isoformat(), payload.end.isoformat(), expected_signature=payload.expected_signature,
            ))

    @app.get("/v1/finance/ledger/opening-accounts")
    def finance_opening_accounts() -> list[dict]:
        with _finance_operation():
            return LocalLedgerStore.opening_balance_accounts()

    @app.post("/v1/finance/ledger/opening-accounts", status_code=201)
    def finance_opening_account(payload: FinanceOpeningAccountIn) -> dict[str, str]:
        with _finance_operation():
            return {"id": LocalLedgerStore.add_opening_balance_account(payload.name, payload.account_type)}

    @app.get("/v1/finance/ledger/opening-balances")
    def finance_opening_balances() -> list[dict]:
        with _finance_operation():
            return LocalLedgerStore.confirmed_opening_balances()

    @app.post("/v1/finance/ledger/opening-balances/preview")
    def finance_opening_preview(payload: FinanceOpeningBalancesIn) -> dict:
        from qms_common.session_core import jsonable

        with _finance_operation():
            return jsonable(LocalLedgerStore.preview_opening_balances(payload.balances))

    @app.post("/v1/finance/ledger/opening-balances")
    def finance_opening_confirm(payload: FinanceOpeningConfirmationIn) -> dict[str, str | None]:
        with _finance_operation():
            return {"id": LocalLedgerStore.confirm_opening_balances(
                payload.balances, payload.actor, payload.expected_signature,
            )}

    @app.get("/v1/finance/ledger/periods/{year}/{month}")
    def finance_period_readiness(year: int, month: int) -> dict:
        with _finance_operation():
            return LocalLedgerStore.period_close_readiness(year, month)

    @app.post("/v1/finance/ledger/periods/{year}/{month}/close")
    def finance_period_close(year: int, month: int, payload: FinancePeriodCloseIn, request: Request) -> dict:
        with _finance_operation():
            return LocalLedgerStore.close_period(
                year, month, server_routes.signed_in_name(request) or payload.actor,
                expected_snapshot=payload.expected_snapshot,
            )

    @app.post("/v1/finance/ledger/periods/{starts}/reopen")
    def finance_period_reopen(starts: date, payload: FinancePeriodReopenIn, request: Request) -> dict:
        with _finance_operation():
            return LocalLedgerStore.reopen_period(
                starts.isoformat(), server_routes.signed_in_name(request) or payload.actor, payload.reason,
                payload.expected,
            )

    @app.post("/v1/finance/reconciliation/action")
    def finance_reconciliation_action(payload: FinanceReconciliationActionIn, request: Request) -> object:
        if (payload.action in ("import_csv", "attach_import_files")
                and getattr(request.state, "user_session", None) is not None):
            # These record links to files the PC already copied; a server copies uploads itself.
            raise HTTPException(400, {
                "error": "invalid",
                "message": "On a server, add bank files through the bank file upload so the server keeps the copies.",
            })
        from finance.reconciliation import (
            ReconciliationStore,
            allocation_effect, connection as reconciliation_connection, source_record, transaction,
        )
        from finance.reconciliation_html import reconciliation_snapshot
        from finance.reconciliation_board_model import load_board
        from finance.bank_import_files import verify_import_files
        from finance.reconciliation_store import LocalReconciliationStore
        from ledger.persistence import JournalStore
        from qms_common.session_core import jsonable

        actions = {
            "accounts": ReconciliationStore.accounts,
            "bank_rules": ReconciliationStore.bank_rules,
            "save_bank_rule": ReconciliationStore.save_bank_rule,
            "delete_bank_rule": ReconciliationStore.delete_bank_rule,
            "payee_choices": ReconciliationStore.payee_choices,
            "payee_rules": ReconciliationStore.payee_rules,
            "save_payee_rule": ReconciliationStore.save_payee_rule,
            "delete_payee_rule": ReconciliationStore.delete_payee_rule,
            "add_account": ReconciliationStore.add_account,
            "rename_account": ReconciliationStore.rename_account,
            "periods": ReconciliationStore.periods,
            "save_period": ReconciliationStore.save_period,
            "import_csv": ReconciliationStore.import_csv,
            "attach_import_files": ReconciliationStore.attach_import_files,
            "candidates": ReconciliationStore.candidates,
            "match": ReconciliationStore.match,
            "classify": ReconciliationStore.classify,
            "annotate": ReconciliationStore.annotate,
            "create_expense": ReconciliationStore.create_expense,
            "mark_owner_paid": ReconciliationStore.mark_owner_paid,
            "mark_paid_to_owner": ReconciliationStore.mark_paid_to_owner,
            "invoice_payment_eligible": ReconciliationStore.invoice_payment_eligible,
            "record_invoice_payment": ReconciliationStore.record_invoice_payment,
            "report": ReconciliationStore.report,
            "review": ReconciliationStore.review,
            "open_items": ReconciliationStore.open_items,
            "allocated_amount": LocalReconciliationStore.allocated_amount,
            "duplicate_expense_hashes": LocalReconciliationStore.duplicate_expense_hashes,
        }
        with _finance_operation():
            action = payload.action
            args = list(payload.args)
            if action == "load_board":
                result = load_board(*args, **payload.kwargs)
            elif action == "journal_accounts":
                result = JournalStore.accounts()
            elif action == "verify_import_files":
                result = verify_import_files(*args, **payload.kwargs)
            elif action == "reconciliation_snapshot":
                result = reconciliation_snapshot(*args, **payload.kwargs, include_invoice_links=True)
            elif action in ("source_record", "transaction", "allocation_effect"):
                with reconciliation_connection() as connection:
                    if action == "source_record":
                        result = source_record(connection, *args, **payload.kwargs)
                    elif action == "transaction":
                        result = transaction(connection, *args, **payload.kwargs)
                    else:
                        result = allocation_effect(connection, *args, **payload.kwargs)
            else:
                method = actions.get(action)
                if method is None:
                    raise HTTPException(404, {"error": "not_found", "message": "Unknown Finance reconciliation action."})
                if action == "import_csv":
                    args[1] = _finance_import_preview(args[1])
                elif action == "create_expense":
                    from expense_tracker.expense_model import purchase_from_dict

                    args[1] = purchase_from_dict(args[1])
                result = method(*args, **payload.kwargs)
            return jsonable(result)

    @app.post("/v1/finance/reconciliation/import")
    def finance_reconciliation_import(payload: FinanceBankImportIn) -> dict[str, int]:
        from finance.bank_import_files import import_with_files

        csv_name = _finance_filename(payload.csv_filename)
        pdf_name = _finance_filename(payload.pdf_filename) if payload.pdf_filename else None
        if bool(payload.pdf_filename) != bool(payload.pdf_base64):
            raise HTTPException(400, {"error": "invalid", "message": "Choose both the statement PDF and its data."})
        with _finance_operation():
            with tempfile.TemporaryDirectory(prefix="finance-bank-") as directory:
                csv_path = FilePath(directory) / csv_name
                csv_path.write_bytes(_finance_upload_bytes(payload.csv_base64))
                pdf_path = None
                if payload.pdf_base64 and pdf_name:
                    pdf_path = FilePath(directory) / pdf_name
                    pdf_path.write_bytes(_finance_upload_bytes(payload.pdf_base64))
                count = import_with_files(
                    payload.account_id, _finance_import_preview(payload.preview), csv_path,
                    pdf_path=pdf_path, period_id=payload.period_id,
                    complete_interim=payload.complete_interim, expected_period=payload.expected_period,
                    create_period=tuple(payload.create_period) if payload.create_period else None,
                    saved_name=payload.saved_name, filename=csv_name,
                )
                return {"imported": count}

    @app.post("/v1/finance/reconciliation/attach-files", status_code=204)
    def finance_reconciliation_attach_files(payload: FinanceBankFilesIn) -> None:
        from finance.bank_import_files import attach_import_files

        if bool(payload.csv_filename) != bool(payload.csv_base64) or bool(payload.pdf_filename) != bool(payload.pdf_base64):
            raise HTTPException(400, {"error": "invalid", "message": "Choose each bank file together with its data."})
        if not payload.csv_base64 and not payload.pdf_base64:
            raise HTTPException(400, {"error": "invalid", "message": "Choose at least one original bank file."})
        csv_name = _finance_filename(payload.csv_filename) if payload.csv_filename else None
        pdf_name = _finance_filename(payload.pdf_filename) if payload.pdf_filename else None
        with _finance_operation():
            with tempfile.TemporaryDirectory(prefix="finance-bank-") as directory:
                csv_path = None
                pdf_path = None
                if payload.csv_base64 and csv_name:
                    csv_path = FilePath(directory) / csv_name
                    csv_path.write_bytes(_finance_upload_bytes(payload.csv_base64))
                if payload.pdf_base64 and pdf_name:
                    pdf_path = FilePath(directory) / pdf_name
                    pdf_path.write_bytes(_finance_upload_bytes(payload.pdf_base64))
                attach_import_files(payload.identity, csv_path=csv_path, pdf_path=pdf_path)

    @app.get("/v1/expenses/purchases")
    def list_expense_purchases() -> list[Purchase]:
        with _expense_operation():
            return ExpenseStore.all_purchases()

    @app.put("/v1/expenses/purchases")
    def save_expense_purchase(payload: Purchase) -> dict[str, str]:
        with _expense_operation():
            return {"id": ExpenseStore.save(payload)}

    @app.post("/v1/expenses/purchases/duplicate-references")
    def expense_duplicate_references(payload: Purchase) -> list[Purchase]:
        with _expense_operation():
            return ExpenseStore.duplicate_references(payload)

    @app.get("/v1/expenses/purchases/{entity_id}")
    def get_expense_purchase(entity_id: str) -> Purchase:
        with _expense_operation():
            purchase = ExpenseStore.load(entity_id)
        if purchase is None:
            raise HTTPException(404, {"error": "not_found", "message": "This purchase no longer exists."})
        return purchase

    @app.get("/v1/expenses/purchases/{entity_id}/credit-status")
    def expense_credit_status(entity_id: str) -> dict[str, Decimal]:
        with _expense_operation():
            return ExpenseStore.credit_status(entity_id)

    @app.get("/v1/expenses/supplier-choices")
    def expense_supplier_choices() -> list[dict]:
        with _expense_operation():
            return ExpenseStore.supplier_choices()

    @app.post("/v1/expenses/supplier-choices/resolve")
    def resolve_expense_supplier(payload: ExpenseSupplierIn) -> dict[str, str]:
        with _expense_operation():
            return {"id": ExpenseStore.resolve_supplier(payload.name)}

    @app.get("/v1/expenses/references/{kind}")
    def list_expense_references(kind: Literal["suppliers", "categories"], active_only: bool = False) -> list[dict]:
        with _expense_operation():
            return ExpenseStore.references(kind, active_only=active_only)

    @app.put("/v1/expenses/references/{kind}")
    def save_expense_reference(kind: Literal["suppliers", "categories"], payload: ExpenseReferenceIn) -> dict[str, str]:
        with _expense_operation():
            return {"id": ExpenseStore.save_reference(
                kind, payload.name, payload.description, entity_id=payload.entity_id, active=payload.active,
            )}

    @app.get("/v1/crystal-ball/parts")
    def crystal_ball_parts() -> dict[str, list[dict[str, object]]]:
        try:
            parts = CrystalBallStore.load_parts()
        except (DatabaseError, sqlite3.Error, OSError, ValueError) as error:
            logger.exception("Crystal Ball API could not load part history")
            raise HTTPException(503, {
                "error": "unavailable", "message": "Crystal Ball part history could not be loaded.",
            }) from error
        rows = []
        for part in parts:
            row = asdict(part)
            row["history"] = [asdict(entry) for entry in part.history.values()]
            row["orders"] = [asdict(order) for order in part.orders]
            rows.append(row)
        return {"parts": rows}

    @app.put("/v1/crystal-ball/part-info", status_code=204)
    def save_crystal_ball_part_info(payload: CrystalBallPartInfoIn) -> None:
        try:
            CrystalBallStore.save_part_info(
                payload.customer, payload.part_number, payload.revision, payload.treatment, payload.notes,
            )
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        except (DatabaseError, sqlite3.Error) as error:
            logger.exception("Crystal Ball API could not save part information")
            raise HTTPException(503, {
                "error": "unavailable", "message": "Crystal Ball part information could not be saved.",
            }) from error

    @app.get("/v1/crystal-ball/stock")
    def crystal_ball_stock_counts() -> dict[str, list[dict[str, object]]]:
        try:
            counts = CrystalBallStore.stock_counts()
        except (DatabaseError, sqlite3.Error) as error:
            logger.exception("Crystal Ball API could not load stock counts")
            raise HTTPException(503, {
                "error": "unavailable", "message": "Crystal Ball stock counts could not be loaded.",
            }) from error
        return {"counts": [
            {
                "customer": customer, "part_number": part_number, "revision": revision,
                "stock": stock, "checked": checked,
            }
            for (customer, part_number, revision), (stock, checked) in sorted(counts.items())
        ]}

    @app.put("/v1/crystal-ball/stock", status_code=204)
    def set_crystal_ball_stock(payload: CrystalBallStockIn) -> None:
        try:
            CrystalBallStore.set_stock(
                payload.customer, payload.part_number, payload.revision, payload.stock, payload.checked,
            )
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        except (DatabaseError, sqlite3.Error) as error:
            logger.exception("Crystal Ball API could not update stock")
            raise HTTPException(503, {
                "error": "unavailable", "message": "Crystal Ball stock could not be updated.",
            }) from error

    @app.put("/v1/crystal-ball/history", status_code=204)
    def save_crystal_ball_history(payload: CrystalBallHistoryIn) -> None:
        try:
            CrystalBallStore.set_history(
                payload.customer, payload.part_number, payload.revision,
                payload.year, payload.quantity, payload.revenue,
            )
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        except (DatabaseError, sqlite3.Error) as error:
            logger.exception("Crystal Ball API could not save yearly history")
            raise HTTPException(503, {
                "error": "unavailable", "message": "Crystal Ball yearly history could not be saved.",
            }) from error

    @app.delete("/v1/crystal-ball/history", status_code=204)
    def delete_crystal_ball_history(
        customer: Annotated[str, Query(max_length=128)],
        part_number: Annotated[str, Query(max_length=128)],
        revision: Annotated[str, Query(max_length=64)],
        year: Annotated[int, Query(ge=1900, le=2999)],
    ) -> None:
        try:
            CrystalBallStore.delete_history(customer, part_number, revision, year)
        except (DatabaseError, sqlite3.Error) as error:
            logger.exception("Crystal Ball API could not delete yearly history")
            raise HTTPException(503, {
                "error": "unavailable", "message": "Crystal Ball yearly history could not be deleted.",
            }) from error

    @app.get("/v1/crystal-ball/revision-usage")
    def crystal_ball_revisions(
        customer: Annotated[str, Query(max_length=128)],
        part_number: Annotated[str, Query(max_length=128)],
    ) -> dict[str, list[dict[str, object]]]:
        try:
            usages = crystal_ball_revision_usage(customer, part_number)
        except (DatabaseError, sqlite3.Error, OSError) as error:
            logger.exception("Crystal Ball API could not read revision usage")
            raise HTTPException(503, {
                "error": "unavailable", "message": "Crystal Ball revision usage could not be loaded.",
            }) from error
        return {"revisions": [asdict(usage) for usage in usages]}

    @app.post("/v1/crystal-ball/revisions/combine")
    def combine_crystal_ball_revisions(payload: CrystalBallCombineIn) -> dict[str, dict[str, int]]:
        try:
            target = get_database_target()
            if isinstance(target, PostgreSQLTarget):
                create_postgresql_snapshot(target)
            else:
                create_recovery_snapshot(target)
        except (DatabaseError, PostgreSQLBackupError, OSError) as error:
            logger.exception("Could not take a recovery snapshot before Crystal Ball revision update")
            raise HTTPException(503, {
                "error": "backup_failed",
                "message": "Could not create the recovery snapshot. The revision was not changed. "
                "Check the API host's backup settings and logs before trying again.",
            }) from error
        try:
            changed = combine_crystal_ball_revisions_impl(
                payload.customer, payload.part_number, payload.revisions, payload.new_revision,
            )
        except ValueError as error:
            raise HTTPException(409, {"error": "invalid", "message": str(error)}) from error
        except (DatabaseError, sqlite3.Error) as error:
            logger.exception("Crystal Ball API could not combine revisions")
            raise HTTPException(503, {
                "error": "unavailable", "message": "Crystal Ball revisions could not be updated.",
            }) from error
        return {"changed": changed}

    @app.get("/v1/crystal-ball/pricing-analysis")
    def crystal_ball_pricing_analysis(
        customer: Annotated[str, Query(max_length=128)],
        part_number: Annotated[str, Query(max_length=128)],
        revision: Annotated[str, Query(max_length=64)],
        year: Annotated[int, Query(ge=1900, le=2999)],
    ) -> dict[str, object]:
        try:
            analysis = load_crystal_ball_analysis(customer, part_number, revision, year)
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        except (DatabaseError, sqlite3.Error, OSError) as error:
            logger.exception("Crystal Ball API could not load pricing analysis")
            raise HTTPException(503, {
                "error": "unavailable", "message": "Crystal Ball pricing analysis could not be loaded.",
            }) from error

        def encode(value: object) -> object:
            if isinstance(value, Decimal):
                return str(value)
            if isinstance(value, dict):
                return {str(key): encode(item) for key, item in value.items()}
            if isinstance(value, (tuple, list)):
                return [encode(item) for item in value]
            return value

        return {key: encode(value) for key, value in asdict(analysis).items()}

    @app.get("/v1/crystal-ball/margin-limits")
    def crystal_ball_margin_limits() -> dict[str, str]:
        limits = load_margin_limits()
        return {"red_below": str(limits.red_below), "green_above": str(limits.green_above)}

    @app.get("/v1/crystal-ball/stock-label-settings")
    def crystal_ball_stock_label_settings() -> dict[str, str]:
        profile = load_company_profile()
        return {
            "report_color": profile.report_color,
            "packing_label_mode": profile.packing_label_mode,
        }

    @app.post("/v1/crystal-ball/pricing-folder")
    def prepare_crystal_ball_pricing_folder(payload: CrystalBallPricingFolderIn) -> dict[str, str]:
        try:
            build = PartBuildStore.load(payload.build_id)
            if build is None:
                raise HTTPException(
                    404, {"error": "not_found", "message": "The Part Builder record no longer exists."},
                )
            root = current_document_root()
            folder = ensure_part_build_folder(root, build)
            return {"folder": relative_folder(root, folder).as_posix()}
        except HTTPException:
            raise
        except (DatabaseError, DocumentStoreError, sqlite3.Error, OSError) as error:
            logger.exception("Could not prepare the Crystal Ball pricing report folder")
            raise HTTPException(503, {
                "error": "unavailable",
                "message": "The pricing report folder could not be prepared on the API host.",
            }) from error

    @app.get("/v1/material-classes")
    def material_classes() -> dict[str, list[str]]:
        return CertificateStore.class_choices()

    @app.post("/v1/material-classes")
    def change_material_class(payload: MaterialClassChange) -> dict[str, list[str]]:
        try:
            return CertificateStore.change_class(
                payload.action, payload.name, parent=payload.parent, new_name=payload.new_name,
            )
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error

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
            # Older clients omit both fields. An explicit pair of empty strings clears them.
            CertificateStore.save_metadata(
                record, preserve_classification=payload.model_fields_set.isdisjoint(
                    {"material_class", "material_subclass"}
                ),
            )
        except StaleCertificateError as error:
            raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        return CertificateModel.from_certificate(CertificateStore.load(entity_id))

    # Quality Builder's record lookups. Workbook routes are registered separately.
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

    @app.get("/v1/jobs/{job_id}/purchased-requirements")
    def purchased_requirements(job_id: customer_id) -> dict:
        from job_traveler.persistence import JobStore

        return {"requirements": [asdict(item) for item in JobStore.purchased_requirements(job_id)]}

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

    def ensure_metrology_schema(connection) -> None:
        metrology_db.initialize_schema(connection)
        metrology_asset_tags.ensure_schema(connection)
        from inspection_tools.reference_data import ensure_schema as ensure_lookup_schema

        ensure_lookup_schema(connection)

    def metrology_tool_or_404(connection, tool_id: UUID) -> InspectionTool:
        tool = metrology_db.get_tool(connection, tool_id)
        if tool is None:
            raise HTTPException(404, {"error": "not_found", "message": "Metrology tool not found."})
        return tool

    def temporary_certificate(encoded: str | None) -> FilePath | None:
        if encoded is None:
            return None
        try:
            contents = base64.b64decode(encoded, validate=True)
        except binascii.Error as error:
            raise HTTPException(400, {"error": "invalid", "message": "The PDF upload is damaged."}) from error
        if len(contents) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, {"error": "invalid", "message": "The PDF exceeds the 50 MB upload limit."})
        with tempfile.NamedTemporaryFile(prefix="metrology-", suffix=".pdf", delete=False) as handle:
            handle.write(contents)
            return FilePath(handle.name)

    @app.get("/v1/metrology/tools")
    def metrology_tools() -> MetrologyToolList:
        with metrology_db.open_connection() as connection:
            ensure_metrology_schema(connection)
            tools = metrology_db.list_tools(connection)
        return MetrologyToolList(tools=[MetrologyToolOut.from_tool(tool) for tool in tools])

    @app.get("/v1/metrology/tools/by-tag")
    def metrology_tool_by_tag(tag: Annotated[str, Query(min_length=1, max_length=200)]) -> MetrologyToolOut:
        with metrology_db.open_connection() as connection:
            ensure_metrology_schema(connection)
            tool = metrology_db.find_tool_by_asset_tag(connection, tag)
        if tool is None:
            raise HTTPException(404, {"error": "not_found", "message": "No Metrology tool has that asset tag."})
        return MetrologyToolOut.from_tool(tool)

    @app.post("/v1/metrology/tools", status_code=201)
    def create_metrology_tool(payload: MetrologyToolIn) -> MetrologyToolOut:
        try:
            with metrology_db.open_connection() as connection:
                begin_write(connection)
                ensure_metrology_schema(connection)
                tool = metrology_asset_tags.add_tool_with_new_tag(connection, payload.values())
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        except sqlite3.IntegrityError as error:
            raise HTTPException(409, {"error": "conflict", "message": str(error)}) from error
        return MetrologyToolOut.from_tool(tool)

    @app.get("/v1/metrology/tools/{tool_id}")
    def get_metrology_tool(tool_id: UUID) -> MetrologyToolOut:
        with metrology_db.open_connection() as connection:
            ensure_metrology_schema(connection)
            tool = metrology_tool_or_404(connection, tool_id)
        return MetrologyToolOut.from_tool(tool)

    @app.put("/v1/metrology/tools/{tool_id}")
    def update_metrology_tool(
        payload: MetrologyToolIn, tool_id: UUID,
        expected_updated_at: Annotated[datetime, Query()],
    ) -> MetrologyToolOut:
        try:
            with metrology_db.open_connection() as connection:
                begin_write(connection)
                ensure_metrology_schema(connection)
                current = metrology_tool_or_404(connection, tool_id)
                if current.updated_at != expected_updated_at:
                    raise HTTPException(
                        409, {"error": "stale", "message": "This tool changed on another computer. Refresh and retry."},
                    )
                tool = metrology_db.update_tool(connection, tool_id, payload.values())
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        return MetrologyToolOut.from_tool(tool)

    @app.get("/v1/metrology/tag-settings")
    def metrology_tag_settings() -> MetrologyTagSettingsOut:
        with metrology_db.open_connection() as connection:
            ensure_metrology_schema(connection)
            settings = metrology_asset_tags.get_settings(connection)
        return MetrologyTagSettingsOut.from_settings(settings)

    @app.get("/v1/metrology/tag-settings/preview")
    def preview_metrology_asset_tag(
        category: Annotated[str, Query(max_length=200)] = "",
    ) -> MetrologyAssetTagPreviewOut:
        with metrology_db.open_connection() as connection:
            ensure_metrology_schema(connection)
            return MetrologyAssetTagPreviewOut(tag=metrology_asset_tags.preview_asset_tag(connection, category))

    @app.put("/v1/metrology/tag-settings/prefix")
    def update_metrology_prefix(payload: MetrologyPrefixIn) -> MetrologyTagSettingsOut:
        try:
            with metrology_db.open_connection() as connection:
                ensure_metrology_schema(connection)
                prefix = metrology_asset_tags.set_prefix(connection, payload.prefix, expected=payload.expected)
                settings = metrology_asset_tags.get_settings(connection)
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        except RuntimeError as error:
            raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
        return MetrologyTagSettingsOut(prefix=prefix, next_sequence=settings.next_sequence)

    @app.get("/v1/metrology/type-codes")
    def metrology_type_codes() -> MetrologyTypeCodeList:
        categories = ReferenceData().get_categories()
        with metrology_db.open_connection() as connection:
            ensure_metrology_schema(connection)
            rows = metrology_asset_tags.list_type_codes(connection, categories)
        return MetrologyTypeCodeList(rows=[MetrologyTypeCodeOut.from_type_code(row) for row in rows])

    @app.put("/v1/metrology/type-codes")
    def update_metrology_type_code(payload: MetrologyTypeCodeIn) -> MetrologyTypeCodeList:
        categories = ReferenceData().get_categories()
        try:
            with metrology_db.open_connection() as connection:
                ensure_metrology_schema(connection)
                metrology_asset_tags.set_type_code(
                    connection, payload.category, payload.code, expected=payload.expected,
                    known_categories=categories,
                )
                rows = metrology_asset_tags.list_type_codes(connection, categories)
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        except RuntimeError as error:
            raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
        return MetrologyTypeCodeList(rows=[MetrologyTypeCodeOut.from_type_code(row) for row in rows])

    @app.get("/v1/metrology/lookup-lists")
    def metrology_lookup_lists() -> MetrologyLookupListsOut:
        reference = ReferenceData()
        try:
            return MetrologyLookupListsOut(**reference.load())
        except RuntimeError as error:
            raise HTTPException(503, {"error": "unavailable", "message": str(error)}) from error

    @app.put("/v1/metrology/lookup-lists")
    def update_metrology_lookup_list(payload: MetrologyLookupListIn) -> MetrologyLookupListsOut:
        reference = ReferenceData()
        try:
            current = reference.load()
            if current[payload.key] != payload.expected:
                raise HTTPException(
                    409, {"error": "stale", "message": f"The {payload.key} list changed on another computer."},
                )
            if payload.key == "categories":
                reference.set_categories(payload.values)
            else:
                reference.set_manufacturers(payload.values)
            return MetrologyLookupListsOut(**reference.load())
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        except RuntimeError as error:
            raise HTTPException(409, {"error": "stale", "message": str(error)}) from error

    @app.post("/v1/metrology/retag-legacy")
    def retag_metrology_tools(payload: MetrologyRetagIn) -> MetrologyRetagOut:
        try:
            with metrology_db.open_connection() as connection:
                ensure_metrology_schema(connection)
                result = metrology_asset_tags.retag_legacy_tools(connection, payload.expected)
        except ValueError as error:
            raise HTTPException(409, {"error": "invalid", "message": str(error)}) from error
        return MetrologyRetagOut(tags=result)

    @app.get("/v1/metrology/tools/{tool_id}/calibrations")
    def metrology_calibrations(tool_id: UUID) -> MetrologyCalibrationList:
        with metrology_db.open_connection() as connection:
            ensure_metrology_schema(connection)
            metrology_tool_or_404(connection, tool_id)
            events = metrology_db.list_calibration_events(connection, tool_id)
        return MetrologyCalibrationList(events=[MetrologyCalibrationOut.from_event(event) for event in events])

    @app.get("/v1/metrology/calibrations/{event_id}")
    def get_metrology_calibration(event_id: UUID) -> MetrologyCalibrationOut:
        with metrology_db.open_connection() as connection:
            ensure_metrology_schema(connection)
            event = metrology_db.get_calibration_event(connection, event_id)
        if event is None:
            raise HTTPException(
                404, {"error": "not_found", "message": "Calibration event not found."},
            )
        return MetrologyCalibrationOut.from_event(event)

    @app.post("/v1/metrology/tools/{tool_id}/calibrations", status_code=201)
    def record_metrology_calibration(tool_id: UUID, payload: MetrologyCalibrationIn) -> MetrologyCalibrationOut:
        with metrology_db.open_connection() as connection:
            ensure_metrology_schema(connection)
            metrology_tool_or_404(connection, tool_id)
        temporary_path = temporary_certificate(payload.certificate_base64)
        try:
            event = metrology_certificates.record_calibration_event(
                tool_id, payload.values(), temporary_path,
            )
        except DocumentStoreError as error:
            raise HTTPException(409, {"error": "document", "message": str(error)}) from error
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
        return MetrologyCalibrationOut.from_event(event)

    @app.put("/v1/metrology/calibrations/{event_id}/certificate")
    def attach_metrology_certificate(
        event_id: UUID, payload: MetrologyCertificateIn,
    ) -> MetrologyCalibrationOut:
        try:
            data = base64.b64decode(payload.pdf_base64, validate=True)
        except binascii.Error as error:
            raise HTTPException(400, {"error": "invalid", "message": "The PDF upload is damaged."}) from error
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, {"error": "invalid", "message": "The PDF exceeds the 50 MB upload limit."})
        with tempfile.NamedTemporaryFile(prefix="metrology-", suffix=".pdf", delete=False) as handle:
            handle.write(data)
            temporary_path = FilePath(handle.name)
        try:
            event = metrology_certificates.attach_calibration_certificate(event_id, temporary_path)
        except DocumentStoreError as error:
            raise HTTPException(409, {"error": "document", "message": str(error)}) from error
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        finally:
            temporary_path.unlink(missing_ok=True)
        return MetrologyCalibrationOut.from_event(event)

    if token is None:
        server_routes.install(app, self_managed)
    return app
