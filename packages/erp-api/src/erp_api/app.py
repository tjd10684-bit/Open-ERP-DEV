"""FastAPI routes. Every route needs the bearer token; money is sent as decimal strings."""

import secrets
from datetime import date
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from starlette.middleware.trustedhost import TrustedHostMiddleware

from invoicing.status import InvoiceStatus, invoice_statuses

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

    return app
