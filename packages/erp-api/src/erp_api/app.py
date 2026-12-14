"""FastAPI routes. Every route needs the bearer token; money is sent as decimal strings."""

import secrets
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from starlette.middleware.trustedhost import TrustedHostMiddleware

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

    return app
