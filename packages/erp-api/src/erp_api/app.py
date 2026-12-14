"""FastAPI routes. Every route needs the bearer token; money is sent as decimal strings."""

import logging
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
from invoicing.invoice_model import Invoice, InvoiceLineItem
from invoicing.persistence import (
    InvoiceStore, MissingInvoiceError, PaidInvoiceError, PaymentConflictError, StalePaymentError,
)
from invoicing.status import InvoiceStatus, invoice_statuses
from po_builder import deletion as po_deletion
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder, PurchaseOrderLineItem
from qms_common.database import database_backend
from qms_common.postgresql_backup import PostgreSQLBackupError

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

    @app.get("/v1/purchase-orders/{entity_id}/deletion-check")
    def purchase_order_deletion_check(entity_id: customer_id) -> PurchaseOrderDeletionCheck:
        try:
            blockers, updated_at = po_deletion.references(entity_id)
        except ValueError as error:
            raise HTTPException(404, str(error)) from error
        return PurchaseOrderDeletionCheck(blockers=blockers, updated_at=updated_at)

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
    ) -> PurchaseOrderDeleted:
        try:
            snapshot, folder = po_deletion.delete_order(entity_id, expected_updated_at)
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

    return app
