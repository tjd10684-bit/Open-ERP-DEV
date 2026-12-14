"""Client for the Open ERP API using only the standard library, so screens never import FastAPI.

The same client talks to the local API (single-user) or the shop server (multi-user); only the
base URL and token differ.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from customer_registry.customer_model import Contact, Customer
from customer_registry.persistence import CustomerInUseError, StaleCustomerError
from master_schedule.schedule_model import InvoiceRef, ScheduleRow
from qms_common.database import DatabaseError


class ApiError(DatabaseError):
    """The API could not be reached or refused the request; the message is safe to show.

    It is a ``DatabaseError`` so screens report API failures the same way as local ones."""

    def __init__(self, message: str, *, status: int | None = None, detail: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail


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

    def _request(
        self, method: str, path: str, *, params: dict[str, str] | None = None, payload: Any = None,
    ) -> Any:
        """Send one request; returns the decoded JSON body, or None for an empty response."""
        url = self.base_url + path
        if params:
            url += "?" + urlencode(params)
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                body = response.read()
                return json.loads(body.decode("utf-8")) if body else None
        except HTTPError as error:
            if error.code == 401:
                raise ApiError("The Open ERP API rejected this app's token.", status=401) from error
            try:
                detail = json.loads(error.read().decode("utf-8")).get("detail")
            except (OSError, ValueError, AttributeError):
                detail = None
            raise ApiError(
                f"The Open ERP API returned an error ({error.code}).", status=error.code, detail=detail,
            ) from error
        except (URLError, TimeoutError, OSError) as error:
            raise ApiError(f"Could not reach the Open ERP API at {self.base_url}.") from error

    def _get(self, path: str, params: dict[str, str] | None = None) -> dict:
        return self._request("GET", path, params=params)

    def _put(self, path: str, payload: dict[str, str]) -> None:
        if self._request("PUT", path, payload=payload) is not None:
            raise ApiError("The Open ERP API returned an unexpected response.")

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

    def set_master_schedule_comment(self, line_id: str, comment: str) -> None:
        """Set a schedule-line comment through the authenticated API."""
        self._put(
            f"/v1/master-schedule/rows/{quote(line_id, safe='')}/comment",
            {"comment": comment},
        )

    def customer_summaries(
        self, *, customers_only: bool = False, suppliers_only: bool = False, active_only: bool = False,
    ) -> list[dict[str, str]]:
        params = {
            "customers_only": _flag(customers_only),
            "suppliers_only": _flag(suppliers_only),
            "active_only": _flag(active_only),
        }
        try:
            return [dict(item) for item in self._get("/v1/customers", params)["customers"]]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid contact list.") from error

    def customer(self, entity_id: str) -> Customer | None:
        try:
            payload = self._get(f"/v1/customers/{quote(entity_id, safe='')}")
        except ApiError as error:
            if error.status == 404:
                return None
            raise
        return _customer_from_json(payload)

    def save_customer(self, customer: Customer, *, as_new: bool = False, overwrite: bool = False) -> Customer:
        """Save through the API; raises the same errors as ``CustomerStore.save``."""
        body = asdict(customer)
        try:
            if as_new:
                payload = self._request("POST", "/v1/customers", payload=body)
            else:
                payload = self._request(
                    "PUT", f"/v1/customers/{quote(customer.entity_id, safe='')}",
                    params={"overwrite": _flag(overwrite)}, payload=body,
                )
        except ApiError as error:
            kind = _error_kind(error)
            if error.status == 409 and kind == "stale":
                raise StaleCustomerError(customer.name.strip()) from error
            if error.status == 400 and kind == "invalid":
                raise ValueError(error.detail["message"]) from error
            raise
        return _customer_from_json(payload)

    def delete_customer(self, entity_id: str) -> None:
        try:
            self._request("DELETE", f"/v1/customers/{quote(entity_id, safe='')}")
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "in_use":
                raise CustomerInUseError(dict(error.detail["usage"])) from error
            raise


class RemoteCustomerStore:
    """``CustomerStore``'s interface for screens, backed by the API instead of the database."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_summaries(
        self, *, customers_only: bool = False, suppliers_only: bool = False, active_only: bool = False,
    ) -> list[dict[str, str]]:
        return self._client.customer_summaries(
            customers_only=customers_only, suppliers_only=suppliers_only, active_only=active_only,
        )

    def load(self, entity_id: str) -> Customer | None:
        return self._client.customer(entity_id)

    def save(self, customer: Customer, as_new: bool = False, *, overwrite: bool = False) -> str:
        saved = self._client.save_customer(customer, as_new=as_new, overwrite=overwrite)
        # CustomerStore.save updates the caller's copy in place; screens rely on that.
        customer.entity_id = saved.entity_id
        customer.updated_at = saved.updated_at
        for contact, stored in zip(customer.contacts, saved.contacts):
            contact.entity_id = stored.entity_id
        return saved.entity_id

    def delete(self, entity_id: str) -> None:
        self._client.delete_customer(entity_id)


def _flag(value: bool) -> str:
    return "true" if value else "false"


def _error_kind(error: ApiError) -> str:
    return error.detail.get("error", "") if isinstance(error.detail, dict) else ""


def _customer_from_json(payload: Any) -> Customer:
    try:
        values = dict(payload)
        contacts = [Contact(**contact) for contact in values.pop("contacts")]
        return Customer(**values, contacts=contacts)
    except (KeyError, TypeError, ValueError) as error:
        raise ApiError("The Open ERP API returned an invalid contact.") from error
