"""Client for the Open ERP API using only the standard library, so screens never import FastAPI.

The same client talks to the local API (single-user) or the shop server (multi-user); only the
base URL and token differ.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from master_schedule.schedule_model import InvoiceRef, ScheduleRow


class ApiError(RuntimeError):
    """The API could not be reached or refused the request; the message is safe to show."""


@dataclass(frozen=True)
class RemoteInvoiceStatus:
    id: str
    invoice_number: str
    customer: str
    po_number: str
    invoice_date: str
    terms: str
    due_date: str | None
    total: Decimal
    paid_date: str
    paid: bool
    outstanding: bool
    aging: str
    days_overdue: int


class ApiClient:
    def __init__(self, base_url: str, token: str, *, timeout: float = 10.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.timeout = timeout

    def _get(self, path: str, params: dict[str, str] | None = None) -> dict:
        url = self.base_url + path
        if params:
            url += "?" + urlencode(params)
        request = Request(url, headers={"Authorization": f"Bearer {self._token}", "Accept": "application/json"})
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            if error.code == 401:
                raise ApiError("The Open ERP API rejected this app's token.") from error
            raise ApiError(f"The Open ERP API returned an error ({error.code}).") from error
        except (URLError, TimeoutError, OSError) as error:
            raise ApiError(f"Could not reach the Open ERP API at {self.base_url}.") from error

    def health(self) -> dict:
        return self._get("/health")

    def invoice_statuses(
        self, as_of: date | None = None, *, number: str = "", open_only: bool = False,
    ) -> list[RemoteInvoiceStatus]:
        params = {"open_only": "true" if open_only else "false"}
        if as_of is not None:
            params["as_of"] = as_of.isoformat()
        if number.strip():
            params["number"] = number.strip()
        payload = self._get("/v1/invoices/status", params)
        return [
            RemoteInvoiceStatus(**{**item, "total": Decimal(item["total"])})
            for item in payload["invoices"]
        ]

    def master_schedule_rows(self) -> list[ScheduleRow]:
        """Load the same complete schedule snapshot used by the Master Schedule screen."""
        try:
            payload = self._get("/v1/master-schedule/rows")
            rows = []
            for item in payload["rows"]:
                values = dict(item)
                values["invoices"] = [
                    InvoiceRef(**{**invoice, "price_each": float(invoice["price_each"])})
                    for invoice in values["invoices"]
                ]
                for field in ("quoted_price", "po_unit_price"):
                    if values[field] is not None:
                        values[field] = float(values[field])
                rows.append(ScheduleRow(**values))
            return rows
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid Master Schedule response.") from error
