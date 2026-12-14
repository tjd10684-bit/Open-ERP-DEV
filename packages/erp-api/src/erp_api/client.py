"""Client for the Open ERP API using only the standard library, so screens never import FastAPI.

The same client talks to the local API (single-user) or the shop server (multi-user); only the
base URL and token differ.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from customer_registry.customer_model import Contact, Customer
from customer_registry.persistence import CustomerInUseError, StaleCustomerError
from invoicing.invoice_model import CloseoutRow, Invoice, InvoiceLineItem
from invoicing.persistence import MissingInvoiceError, PaidInvoiceError, PaymentConflictError, StalePaymentError
from master_schedule.schedule_model import InvoiceRef, ScheduleRow
from po_builder.po_model import PurchaseOrder, PurchaseOrderLineItem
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
        timeout: float | None = None,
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
            with urlopen(request, timeout=self.timeout if timeout is None else timeout) as response:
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

    def customer_by_name(self, name: str) -> Customer | None:
        payload = self._get("/v1/customers/lookup", {"name": name})
        return _customer_from_json(payload) if payload is not None else None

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

    def purchase_order_summaries(
        self, *, exclude_fully_closed: bool = False, exclude_blankets: bool = False,
    ) -> list[dict[str, object]]:
        try:
            return [dict(item) for item in self._get("/v1/purchase-orders", {
                "exclude_fully_closed": _flag(exclude_fully_closed),
                "exclude_blankets": _flag(exclude_blankets),
            })["purchase_orders"]]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid purchase order list.") from error

    def newest_purchase_order_id(
        self, *, exclude_prefix: str = "", exclude_blankets: bool = False,
        exclude_fully_closed: bool = False,
    ) -> str | None:
        try:
            return self._get("/v1/purchase-orders/newest", {
                "exclude_prefix": exclude_prefix,
                "exclude_blankets": _flag(exclude_blankets),
                "exclude_fully_closed": _flag(exclude_fully_closed),
            })["id"]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid newest purchase order.") from error

    def purchase_order(self, entity_id: str) -> PurchaseOrder | None:
        try:
            payload = self._get(f"/v1/purchase-orders/{quote(entity_id, safe='')}")
        except ApiError as error:
            if error.status == 404:
                return None
            raise
        return _purchase_order_from_json(payload)

    def purchase_order_line_usage(self, line_ids: list[str]) -> dict[str, str]:
        try:
            return dict(self._request(
                "POST", "/v1/purchase-orders/line-usage", payload={"line_ids": line_ids},
            )["usage"])
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid purchase order line usage.") from error

    def save_purchase_order(self, order: PurchaseOrder, *, as_new: bool = False) -> PurchaseOrder:
        body = asdict(order)
        for line in body["line_items"]:
            if line["unit_price"] is not None:
                line["unit_price"] = str(line["unit_price"])
        try:
            payload = self._request(
                "POST" if as_new else "PUT",
                "/v1/purchase-orders" if as_new
                else f"/v1/purchase-orders/{quote(order.entity_id, safe='')}",
                payload=body,
            )
        except ApiError as error:
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(error.detail["message"]) from error
            raise
        return _purchase_order_from_json(payload)

    def purchase_order_deletion_references(self, entity_id: str) -> tuple[list[str], str]:
        try:
            result = self._get(
                f"/v1/purchase-orders/{quote(entity_id, safe='')}/deletion-check",
            )
            return list(result["blockers"]), str(result["updated_at"])
        except ApiError:
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid purchase order deletion check.") from error

    def delete_purchase_order(self, entity_id: str, expected_updated_at: str) -> tuple[str, str | None]:
        try:
            result = self._request(
                "DELETE", f"/v1/purchase-orders/{quote(entity_id, safe='')}",
                params={"expected_updated_at": expected_updated_at},
                timeout=max(self.timeout, 150),  # Allow the server's 120s pg_dump budget plus lock time.
            )
            return str(result["snapshot"]), result["folder"]
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "invalid":
                raise ValueError(error.detail["message"]) from error
            if error.status == 503 and _error_kind(error) == "backup_failed":
                raise ApiError(error.detail["message"], status=error.status, detail=error.detail) from error
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid purchase order deletion response.") from error

    def closed_purchase_order_line_ids(self) -> set[str]:
        try:
            return set(self._get("/v1/purchase-orders/closed-line-ids")["line_ids"])
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid closed PO lines.") from error

    def customer_for_record(self, table: str, record_id: str, name: str = "") -> Customer | None:
        try:
            payload = self._get("/v1/customers/for-record", {"table": table, "record_id": record_id, "name": name})
        except ApiError as error:
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(error.detail["message"]) from error
            raise
        return _customer_from_json(payload) if payload is not None else None

    def invoice_summaries(self) -> list[dict[str, str]]:
        try:
            return [dict(item) for item in self._get("/v1/invoices")["invoices"]]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid invoice list.") from error

    def invoice(self, entity_id: str) -> Invoice | None:
        try:
            payload = self._get(f"/v1/invoices/{quote(entity_id, safe='')}")
        except ApiError as error:
            if error.status == 404:
                return None
            raise
        return _invoice_from_json(payload)

    def save_invoice(self, invoice: Invoice, *, as_new: bool = False, allow_paid: bool = False) -> Invoice:
        """Save through the API; raises the same errors as ``InvoiceStore.save``."""
        body = asdict(invoice)
        for line in body["line_items"]:
            line["price_each"] = str(line["price_each"])
            line["extended_price"] = str(line["extended_price"])
        try:
            if as_new:
                payload = self._request("POST", "/v1/invoices", payload=body)
            else:
                payload = self._request(
                    "PUT", f"/v1/invoices/{quote(invoice.entity_id, safe='')}",
                    params={"allow_paid": _flag(allow_paid)}, payload=body,
                )
        except ApiError as error:
            kind = _error_kind(error)
            if error.status == 409 and kind == "paid":
                raise PaidInvoiceError(error.detail["invoice_number"], error.detail["paid_date"]) from error
            if error.status == 400 and kind == "invalid":
                raise ValueError(error.detail["message"]) from error
            raise
        return _invoice_from_json(payload)

    def invoice_closeout_rows(self, invoice_id: str) -> list[CloseoutRow]:
        try:
            rows = self._get(f"/v1/invoices/{quote(invoice_id, safe='')}/closeout-rows")["rows"]
            return [
                CloseoutRow(**{**row, "price_each": None if row["price_each"] is None else float(row["price_each"])})
                for row in rows
            ]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid blanket closeout rows.") from error

    def invoiced_quantity(self, purchase_order_line_item_id: str, exclude_invoice_id: str = "") -> int:
        try:
            return int(self._get("/v1/invoices/invoiced-quantity", {
                "line_id": purchase_order_line_item_id, "exclude_invoice_id": exclude_invoice_id,
            })["quantity"])
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid invoiced quantity.") from error

    def next_invoice_number(self, customer_code: str, invoice_date: date | None = None) -> str:
        params = {"customer_code": customer_code}
        if invoice_date is not None:
            params["invoice_date"] = invoice_date.isoformat()
        try:
            return str(self._get("/v1/invoices/next-number", params)["invoice_number"])
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid invoice number.") from error

    def set_invoice_paid_date(
        self, invoice_id: str, paid_date: str, *, expected: tuple[str, str, str] | None = None,
    ) -> None:
        try:
            self._request(
                "PUT", f"/v1/invoices/{quote(invoice_id, safe='')}/paid-date",
                payload={"paid_date": paid_date, "expected": None if expected is None else list(expected)},
            )
        except ApiError as error:
            kind = _error_kind(error)
            if error.status == 409 and kind == "stale":
                raise StalePaymentError(error.detail["message"]) from error
            if error.status == 404 and kind == "not_found":
                raise MissingInvoiceError(error.detail["message"]) from error
            if error.status == 400 and kind == "invalid":
                raise ValueError(error.detail["message"]) from error
            raise

    def record_invoice_payment(
        self, invoice_ids: list[str], paid_date: str, payment_method: str = "", payment_document: str = "",
        *, expected_payments: Mapping[str, tuple[str, str, str]] | None = None,
    ) -> None:
        try:
            self._request("POST", "/v1/invoices/payments", payload={
                "invoice_ids": list(invoice_ids),
                "paid_date": paid_date,
                "payment_method": payment_method,
                "payment_document": payment_document,
                "expected_payments": None if expected_payments is None else {
                    key: list(value) for key, value in expected_payments.items()
                },
            })
        except ApiError as error:
            kind = _error_kind(error)
            if error.status == 409 and kind == "conflict":
                raise PaymentConflictError(error.detail["message"]) from error
            if error.status == 400 and kind == "invalid":
                raise ValueError(error.detail["message"]) from error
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

    def find_by_name(self, name: str) -> Customer | None:
        return self._client.customer_by_name(name)

    def for_record(self, table: str, record_id: str, name: str = "") -> Customer | None:
        return self._client.customer_for_record(table, record_id, name)


class RemotePurchaseOrderStore:
    """``PurchaseOrderStore``'s screen-facing operations, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_summaries(
        self, exclude_fully_closed: bool = False, exclude_blankets: bool = False,
    ) -> list[dict[str, object]]:
        return self._client.purchase_order_summaries(
            exclude_fully_closed=exclude_fully_closed, exclude_blankets=exclude_blankets,
        )

    def newest_id(
        self, exclude_prefix: str = "", exclude_blankets: bool = False, exclude_fully_closed: bool = False,
    ) -> str | None:
        return self._client.newest_purchase_order_id(
            exclude_prefix=exclude_prefix,
            exclude_blankets=exclude_blankets,
            exclude_fully_closed=exclude_fully_closed,
        )

    def load(self, entity_id: str) -> PurchaseOrder | None:
        return self._client.purchase_order(entity_id)

    def line_usage(self, line_ids) -> dict[str, str]:
        return self._client.purchase_order_line_usage(list(line_ids))

    def closed_line_ids(self) -> set[str]:
        return self._client.closed_purchase_order_line_ids()

    def save(self, order: PurchaseOrder, as_new: bool = False) -> str:
        saved = self._client.save_purchase_order(order, as_new=as_new)
        order.entity_id = saved.entity_id
        order.release_number = saved.release_number
        order.blanket_po_number = saved.blanket_po_number
        for line, stored in zip(order.line_items, saved.line_items):
            line.entity_id = stored.entity_id
        return saved.entity_id


class RemotePurchaseOrderDeletion:
    """Deletion checks and cascading PO deletion handled by the API process."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def references(self, entity_id: str) -> tuple[list[str], str]:
        return self._client.purchase_order_deletion_references(entity_id)

    def delete_order(self, entity_id: str, expected_updated_at: str) -> tuple[str, str | None]:
        return self._client.delete_purchase_order(entity_id, expected_updated_at)


class RemoteInvoiceStore:
    """``InvoiceStore``'s screen-facing operations, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_summaries(self) -> list[dict[str, str]]:
        return self._client.invoice_summaries()

    def load(self, entity_id: str) -> Invoice | None:
        return self._client.invoice(entity_id)

    def save(self, invoice: Invoice, as_new: bool = False, *, allow_paid: bool = False) -> str:
        saved = self._client.save_invoice(invoice, as_new=as_new, allow_paid=allow_paid)
        # InvoiceStore.save updates the caller's copy in place; the screen relies on that.
        invoice.entity_id = saved.entity_id
        if as_new:
            invoice.paid_date = ""
            invoice.payment_method = ""
            invoice.payment_document = ""
            for line, stored in zip(invoice.line_items, saved.line_items):
                line.entity_id = stored.entity_id
        return saved.entity_id

    def closeout_rows(self, invoice_id: str) -> list[CloseoutRow]:
        return self._client.invoice_closeout_rows(invoice_id)

    def quantity_invoiced_for_line(self, purchase_order_line_item_id: str, exclude_invoice_id: str = "") -> int:
        return self._client.invoiced_quantity(purchase_order_line_item_id, exclude_invoice_id)

    def next_invoice_number(self, customer_code: str, today: date | None = None) -> str:
        return self._client.next_invoice_number(customer_code, today)

    def set_paid_date(
        self, invoice_id: str, paid_date: str, *, expected: tuple[str, str, str] | None = None,
    ) -> None:
        self._client.set_invoice_paid_date(invoice_id, paid_date, expected=expected)

    def record_payment(
        self, invoice_ids: list[str], paid_date: str, payment_method: str = "", payment_document: str = "",
        *, expected_payments: Mapping[str, tuple[str, str, str]] | None = None,
    ) -> None:
        self._client.record_invoice_payment(
            invoice_ids, paid_date, payment_method, payment_document, expected_payments=expected_payments,
        )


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


def _invoice_from_json(payload: Any) -> Invoice:
    try:
        values = dict(payload)
        lines = []
        for line in values.pop("line_items"):
            item = dict(line)
            item["price_each"] = float(item["price_each"])
            item["extended_price"] = float(item["extended_price"])
            lines.append(InvoiceLineItem(**item))
        return Invoice(**values, line_items=lines)
    except (KeyError, TypeError, ValueError) as error:
        raise ApiError("The Open ERP API returned an invalid invoice.") from error


def _purchase_order_from_json(payload: Any) -> PurchaseOrder:
    try:
        values = dict(payload)
        lines = []
        for line in values.pop("line_items"):
            item = dict(line)
            if item["unit_price"] is not None:
                item["unit_price"] = float(item["unit_price"])
            lines.append(PurchaseOrderLineItem(**item))
        return PurchaseOrder(**values, line_items=lines)
    except (KeyError, TypeError, ValueError) as error:
        raise ApiError("The Open ERP API returned an invalid purchase order.") from error
