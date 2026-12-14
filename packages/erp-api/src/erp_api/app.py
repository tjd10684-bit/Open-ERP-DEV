"""FastAPI routes. Every route needs the bearer token; money is sent as decimal strings."""

import secrets
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Path, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from starlette.middleware.trustedhost import TrustedHostMiddleware

from customer_registry.customer_model import Contact, Customer
from customer_registry.persistence import CustomerInUseError, CustomerStore, StaleCustomerError
from master_schedule.persistence import ScheduleStore
from master_schedule.schedule_model import InvoiceRef, ScheduleRow
from invoicing.status import InvoiceStatus, invoice_statuses
from qms_common.database import database_backend

API_VERSION = "1"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")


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


class ScheduleCommentIn(BaseModel):
    comment: str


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


def _save_customer(customer: Customer, *, as_new: bool, overwrite: bool) -> CustomerModel:
    try:
        CustomerStore.save(customer, as_new=as_new, overwrite=overwrite)
    except StaleCustomerError as error:
        raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
    except ValueError as error:
        raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
    return CustomerModel.from_customer(customer)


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

    @app.get("/v1/master-schedule/rows")
    def master_schedule_rows() -> ScheduleRowsOut:
        rows = ScheduleStore.load_rows(
            include_closed=True,
            include_components=True,
            prepare=database_backend() != "postgresql",
        )
        return ScheduleRowsOut(rows=[ScheduleRowOut.from_row(row) for row in rows])

    @app.put("/v1/master-schedule/rows/{line_id}/comment", status_code=204)
    def set_master_schedule_comment(
        payload: ScheduleCommentIn,
        line_id: Annotated[str, Path(min_length=1, max_length=128)],
    ) -> None:
        rows = ScheduleStore.load_rows(
            include_closed=True,
            include_components=True,
            prepare=database_backend() != "postgresql",
        )
        if not any(row.line_id == line_id for row in rows):
            raise HTTPException(404, "Schedule line not found.")
        ScheduleStore.set_comment(line_id, payload.comment)

    customer_id = Annotated[str, Path(min_length=1, max_length=128)]

    @app.get("/v1/customers")
    def list_customers(
        customers_only: bool = False, suppliers_only: bool = False, active_only: bool = False,
    ) -> CustomerSummaryList:
        summaries = CustomerStore.list_summaries(
            customers_only=customers_only, suppliers_only=suppliers_only, active_only=active_only,
        )
        return CustomerSummaryList(customers=[CustomerSummaryOut(**summary) for summary in summaries])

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

    return app
