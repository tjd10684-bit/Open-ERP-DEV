"""Client for the Open ERP API using only the standard library, so screens never import FastAPI.

The same client talks to the local API (single-user) or the shop server (multi-user); only the
base URL and token differ.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from customer_registry.customer_model import Contact, Customer
from customer_registry.persistence import CustomerInUseError, StaleCustomerError
from employee_registry.persistence import Employee
from inspection_front_end.modules.asset_traceability import AssetEvidence
from invoicing.invoice_model import CloseoutRow, Invoice, InvoiceLineItem
from invoicing.persistence import MissingInvoiceError, PaidInvoiceError, PaymentConflictError, StalePaymentError
from job_traveler.job_model import Job, JobTraveler, JobTree, PurchasedComponentRequirement, TravelerOperationStep
from job_traveler.po_review import LineReview, OrderReview
from master_schedule.board_model import BoardCard, BoardStep
from master_schedule.capacity import Machine
from master_schedule.schedule_model import InvoiceRef, ScheduleRow
from material_certificates.persistence import (
    CERTS_FOLDER, MAX_UPLOAD_BYTES, Certificate, CertificateStore, StaleCertificateError,
)
from part_builder.operation_rates import OperationRate, OperationRates
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import StaleRecordError
from po_builder.persistence import DueDateChange, DueDateHistoryEntry, OrderAction, OrderActionEntry
from po_builder.po_model import PurchaseOrder, PurchaseOrderLineItem
from qms_common.database import DatabaseError
from qms_common.document_store import DocumentStoreError, current_document_root, to_relative
from quote_builder.quote_model import Quote
from quote_builder.followup import FollowUp
from time_tracker.persistence import WorkSession
from tooling_library.churn import ChurnProfile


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

    def _schedule_action(self, method: str, path: str, payload: dict[str, object] | None = None) -> None:
        try:
            if self._request(method, f"/v1/master-schedule/{path}", payload=payload) is not None:
                raise ApiError("The Open ERP API returned an unexpected response.")
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "stale":
                raise StaleRecordError(_error_message(error)) from error
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def set_master_schedule_status(self, line_id: str, manual_status: str, *, expected: str) -> None:
        self._schedule_action(
            "PUT", f"rows/{quote(line_id, safe='')}/manual-status",
            {"manual_status": manual_status, "expected": expected},
        )

    def close_master_schedule_lines(self, line_ids: list[str]) -> None:
        self._schedule_action("POST", "close", {"line_ids": line_ids})

    def reopen_master_schedule_line(self, line_id: str) -> None:
        self._schedule_action("POST", f"rows/{quote(line_id, safe='')}/reopen")

    def part_build_summaries(self, *, include_obsolete: bool = True) -> list[dict[str, str]]:
        try:
            return [dict(item) for item in self._get(
                "/v1/part-builds", {"include_obsolete": _flag(include_obsolete)},
            )["parts"]]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid part-build list.") from error

    def quote_summaries(self) -> list[dict[str, str]]:
        try:
            return [dict(item) for item in self._get("/v1/quotes")["quotes"]]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid quote list.") from error

    def quote(self, entity_id: str) -> Quote | None:
        try:
            return _quote_from_json(self._get(f"/v1/quotes/{quote(entity_id, safe='')}"))
        except ApiError as error:
            if error.status == 404:
                return None
            raise

    def save_quote(self, saved_quote: Quote, *, as_new: bool = False) -> Quote:
        payload = _quote_to_json(saved_quote)
        try:
            if as_new:
                response = self._request("POST", "/v1/quotes", payload=payload)
            else:
                response = self._request(
                    "PUT", f"/v1/quotes/{quote(saved_quote.entity_id, safe='')}", payload=payload,
                )
            return _quote_from_json(response)
        except ApiError as error:
            kind = _error_kind(error)
            if error.status == 409 and kind == "stale":
                raise StaleRecordError(_error_message(error)) from error
            if error.status == 400 and kind == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def quote_line_price(
        self, customer: str, part_number: str, revision: str, quantity: int,
    ) -> dict[str, str] | None:
        try:
            result = self._get("/v1/quotes/line-price", {
                "customer": customer,
                "part_number": part_number,
                "revision": revision,
                "quantity": str(quantity),
            })
            return None if result is None else dict(result)
        except (TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid quote price.") from error

    def latest_quote_for_part(self, customer: str, part_number: str, revision: str = "") -> Quote | None:
        result = self._get("/v1/quotes/latest-for-part", {
            "customer": customer,
            "part_number": part_number,
            "revision": revision,
        })
        return _quote_from_json(result) if result is not None else None

    def quote_settings(self) -> dict[str, Any]:
        try:
            result = self._get("/v1/quotes/settings")
            return {
                "rounding_increment": float(result["rounding_increment"]),
                "closing_messages": tuple(result["closing_messages"]),
                "default_salesperson_id": result["default_salesperson_id"],
                "sales_contact": dict(result["sales_contact"]),
            }
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid Quote Builder settings.") from error

    def save_quote_settings(self, rounding_increment: float, closing_messages: str) -> None:
        try:
            self._put("/v1/quotes/settings", {
                "rounding_increment": _decimal_text(rounding_increment),
                "closing_messages": closing_messages,
            })
        except ApiError as error:
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def save_quote_sales_contact(self, sales_contact: Mapping[str, str]) -> None:
        self._put("/v1/quotes/sales-contact", dict(sales_contact))

    def sent_quote_follow_ups(self) -> list[dict[str, str]]:
        fields = (
            "quote_id", "quote_number", "customer", "salesperson_id", "salesperson",
            "sent_date", "follow_up_date", "status", "parts",
        )
        try:
            quotes = self._get("/v1/quotes/follow-ups")["quotes"]
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid quote follow-up list.") from error
        if not isinstance(quotes, list) or any(
            not isinstance(item, dict) or any(not isinstance(item.get(field), str) for field in fields)
            for item in quotes
        ):
            raise ApiError("The Open ERP API returned an invalid quote follow-up list.")
        return [{field: item[field] for field in fields} for item in quotes]

    def quote_follow_up(self, quote_id: str) -> FollowUp:
        try:
            return FollowUp(**self._get(f"/v1/quotes/{quote(quote_id, safe='')}/follow-up"))
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid quote follow-up data.") from error

    def save_quote_follow_up(
        self, quote_id: str, *, sent_date: str, follow_up_date: str, status: str,
    ) -> FollowUp:
        try:
            result = self._request(
                "PUT", f"/v1/quotes/{quote(quote_id, safe='')}/follow-up",
                payload={
                    "sent_date": sent_date, "follow_up_date": follow_up_date, "status": status,
                },
            )
            return FollowUp(**result)
        except ApiError as error:
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def clear_quote_follow_up(self, quote_id: str) -> None:
        self._request("DELETE", f"/v1/quotes/{quote(quote_id, safe='')}/follow-up")

    def mark_quote_sent(self, quote_id: str, sent_date: date | None = None) -> FollowUp:
        params = {"sent_date": sent_date.isoformat()} if sent_date else None
        try:
            result = self._request(
                "POST", f"/v1/quotes/{quote(quote_id, safe='')}/follow-up/sent", params=params,
            )
            return FollowUp(**result)
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid quote follow-up data.") from error

    def employee_choices(self, *, include_inactive: bool = False) -> list[Employee]:
        try:
            return [
                Employee(entity_id=item["entity_id"], name=item["name"], active=item["active"],
                         employee_number=item.get("employee_number", ""))
                for item in self._get("/v1/employees/choices", {
                    "include_inactive": _flag(include_inactive),
                })["employees"]
            ]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid employee choices.") from error

    def employees(self, *, include_inactive: bool = False) -> list[Employee]:
        try:
            return [Employee(**item) for item in self._get(
                "/v1/employees", {"include_inactive": _flag(include_inactive)},
            )["employees"]]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid employee list.") from error

    def employee(self, entity_id: str) -> Employee | None:
        try:
            payload = self._get(f"/v1/employees/{quote(entity_id, safe='')}")
        except ApiError as error:
            if error.status == 404:
                return None
            raise
        try:
            return Employee(**payload)
        except TypeError as error:
            raise ApiError("The Open ERP API returned an invalid employee.") from error

    def save_employee(self, employee: Employee, *, overwrite: bool = False) -> Employee:
        try:
            payload = self._request(
                "PUT", f"/v1/employees/{quote(employee.entity_id, safe='')}",
                params={"overwrite": _flag(overwrite)}, payload=asdict(employee),
            )
        except ApiError as error:
            kind = _error_kind(error)
            if error.status == 409 and kind == "stale":
                raise StaleRecordError(_error_message(error)) from error
            if error.status == 400 and kind == "invalid":
                raise ValueError(_error_message(error)) from error
            raise
        try:
            return Employee(**payload)
        except TypeError as error:
            raise ApiError("The Open ERP API returned an invalid employee.") from error

    def time_sessions(self, employee_id: str, first: date, last: date) -> list[WorkSession]:
        try:
            return [WorkSession(**item) for item in self._get("/v1/time-sessions", {
                "employee_id": employee_id, "first": first.isoformat(), "last": last.isoformat(),
            })["sessions"]]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid work sessions.") from error

    def time_session(self, entity_id: str) -> WorkSession | None:
        try:
            payload = self._get(f"/v1/time-sessions/{quote(entity_id, safe='')}")
        except ApiError as error:
            if error.status == 404:
                return None
            raise
        try:
            return WorkSession(**payload)
        except TypeError as error:
            raise ApiError("The Open ERP API returned an invalid work session.") from error

    def save_time_session(self, session: WorkSession) -> None:
        try:
            self._request(
                "PUT", f"/v1/time-sessions/{quote(session.entity_id, safe='')}", payload=asdict(session),
            )
        except ApiError as error:
            if (error.status, _error_kind(error)) in ((400, "invalid"), (409, "conflict")):
                raise ValueError(_error_message(error)) from error
            raise

    def delete_time_session(self, entity_id: str) -> None:
        try:
            self._request("DELETE", f"/v1/time-sessions/{quote(entity_id, safe='')}")
        except ApiError as error:
            if error.status == 404 and _error_kind(error) == "not_found":
                raise ValueError(_error_message(error)) from error
            raise

    def part_build(self, entity_id: str) -> PartBuild | None:
        try:
            return _part_build_from_json(
                self._get(f"/v1/part-builds/{quote(entity_id, safe='')}")
            )
        except ApiError as error:
            if error.status == 404:
                return None
            raise

    def save_part_build(self, build: PartBuild, *, as_new: bool = False) -> PartBuild:
        payload = _part_build_to_json(build)
        try:
            if as_new:
                response = self._request("POST", "/v1/part-builds", payload=payload)
            else:
                response = self._request(
                    "PUT", f"/v1/part-builds/{quote(build.entity_id, safe='')}", payload=payload,
                )
            return _part_build_from_json(response)
        except ApiError as error:
            kind = _error_kind(error)
            if error.status == 409 and kind == "stale":
                raise StaleRecordError(_error_message(error)) from error
            if error.status == 400 and kind == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def set_part_build_status(
        self, entity_id: str, status: str, reason: str, expected_version: str,
    ) -> None:
        try:
            self._put(
                f"/v1/part-builds/{quote(entity_id, safe='')}/status",
                {"status": status, "reason": reason, "expected_version": expected_version},
            )
        except ApiError as error:
            kind = _error_kind(error)
            if error.status == 409 and kind == "stale":
                raise StaleRecordError(_error_message(error)) from error
            if error.status == 400 and kind == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def part_build_deletion_references(self, entity_id: str) -> tuple[list[str], str]:
        try:
            result = self._get(
                f"/v1/part-builds/{quote(entity_id, safe='')}/deletion-check",
            )
            blockers = result["blockers"]
            expected_version = result["expected_version"]
            if not isinstance(blockers, list) or not all(isinstance(item, str) for item in blockers):
                raise TypeError("blockers must be a list of strings")
            if not isinstance(expected_version, str):
                raise TypeError("expected_version must be text")
            return blockers, expected_version
        except ApiError as error:
            if error.status in (404, 409) and _error_kind(error) in ("not_found", "invalid"):
                raise ValueError(_error_message(error)) from error
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid Part Build deletion check.") from error

    def delete_part_build(self, entity_id: str, expected_version: str) -> tuple[str, str | None]:
        try:
            result = self._request(
                "DELETE", f"/v1/part-builds/{quote(entity_id, safe='')}",
                params={"expected_version": expected_version},
                timeout=max(self.timeout, 150),
            )
            snapshot = result["snapshot"]
            folder = result["folder"]
            if not isinstance(snapshot, str) or (folder is not None and not isinstance(folder, str)):
                raise TypeError("snapshot and folder must be text")
            return snapshot, folder
        except ApiError as error:
            kind = _error_kind(error)
            if (error.status, kind) in ((404, "not_found"), (409, "invalid")):
                raise ValueError(_error_message(error)) from error
            if error.status == 503 and kind in ("backup_failed", "not_deleted"):
                raise ApiError(_error_message(error), status=error.status, detail=error.detail) from error
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid Part Build deletion response.") from error

    def operation_rates(self) -> tuple[float, list[OperationRate]]:
        try:
            payload = self._get("/v1/part-builder/operation-rates")
            return float(payload["shop_rate_per_hour"]), [
                _operation_rate_from_json(item) for item in payload["operations"]
            ]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid operation rates.") from error

    def save_operation_rates(self, shop_rate_per_hour: float, operations: list[OperationRate]) -> None:
        body = {
            "shop_rate_per_hour": _decimal_text(shop_rate_per_hour),
            "operations": [_operation_rate_to_json(operation) for operation in operations],
        }
        try:
            if self._request("PUT", "/v1/part-builder/operation-rates", payload=body) is not None:
                raise ApiError("The Open ERP API returned an unexpected response.")
        except ApiError as error:
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def part_builder_work_centers(self) -> list[str]:
        try:
            return list(self._get("/v1/part-builder/work-centers")["choices"])
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid work-center choices.") from error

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

    def material_certificates(self, *, available_only: bool = False) -> list[Certificate]:
        payload = self._get("/v1/material-certificates", {"available_only": _flag(available_only)})
        return [Certificate(**item) for item in payload["certificates"]]

    def material_certificate(self, entity_id: str) -> Certificate:
        try:
            return Certificate(**self._get(f"/v1/material-certificates/{quote(entity_id, safe='')}"))
        except ApiError as error:
            raise _certificate_error(error) from error

    def register_material_certificate(
        self, record: Certificate, source: Path, *, separate_material: bool = False,
    ) -> tuple[Certificate, bool]:
        """Send a new PDF's contents, or just the link when it is already in the shared certificate folder."""
        if not record.cert_number.strip():
            raise ValueError("Enter the supplier-issued certificate number before registering the PDF.")
        source = Path(source)
        if source.suffix.lower() != ".pdf" or not source.is_file():
            raise ValueError("Select an existing PDF certificate.")
        if source.stat().st_size > MAX_UPLOAD_BYTES:
            raise ValueError("Certificate PDFs must be 50 MB or smaller.")
        data = source.read_bytes()
        body: dict[str, Any] = {
            "certificate": asdict(record), "filename": source.name,
            "sha256": hashlib.sha256(data).hexdigest(), "separate_material": separate_material,
        }
        relative = to_relative(current_document_root(), source)
        if relative is not None and relative.split("/")[0] == CERTS_FOLDER:
            body["existing_path"] = relative
        else:
            body["pdf_base64"] = base64.b64encode(data).decode("ascii")
        try:
            payload = self._request(
                "POST", "/v1/material-certificates/register", payload=body, timeout=max(self.timeout, 120.0),
            )
        except ApiError as error:
            raise _certificate_error(error) from error
        return Certificate(**payload["certificate"]), bool(payload["reused"])

    def save_material_certificate(self, record: Certificate) -> Certificate:
        try:
            payload = self._request(
                "PUT", f"/v1/material-certificates/{quote(record.entity_id, safe='')}", payload=asdict(record),
            )
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "stale":
                raise StaleCertificateError(record.cert_number.strip()) from error
            raise _certificate_error(error) from error
        return Certificate(**payload)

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

    def purchase_order_date_history(self, order_id: str, line_id: str) -> list[DueDateHistoryEntry]:
        path = f"/v1/purchase-orders/{quote(order_id, safe='')}/lines/{quote(line_id, safe='')}/date-changes"
        try:
            return [DueDateHistoryEntry(**item) for item in self._request("GET", path)]
        except TypeError as error:
            raise ApiError("The Open ERP API returned invalid PO date history.") from error

    def change_purchase_order_date(self, order_id: str, line_id: str, change: DueDateChange) -> None:
        path = f"/v1/purchase-orders/{quote(order_id, safe='')}/lines/{quote(line_id, safe='')}/date-changes"
        try:
            self._request("POST", path, payload=asdict(change))
        except ApiError as error:
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(error.detail["message"]) from error
            raise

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

    def delete_purchase_order(self, entity_id: str, expected_updated_at: str, action: OrderAction) -> tuple[str, str | None]:
        try:
            result = self._request(
                "DELETE", f"/v1/purchase-orders/{quote(entity_id, safe='')}",
                params={"expected_updated_at": expected_updated_at},
                payload=asdict(action),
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

    def invoice_deletion_references(self, invoice_id: str) -> tuple[list[str], str, bool]:
        try:
            result = self._get(f"/v1/invoices/{quote(invoice_id, safe='')}/deletion-check")
            return list(result["blockers"]), str(result["updated_at"]), bool(result["blanket_closeout"])
        except ApiError:
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid invoice deletion check.") from error

    def delete_invoice(
        self,
        invoice_id: str,
        expected_updated_at: str,
        *,
        confirmed_unissued_and_unshipped: bool,
    ) -> str:
        try:
            result = self._request(
                "DELETE",
                f"/v1/invoices/{quote(invoice_id, safe='')}",
                params={
                    "expected_updated_at": expected_updated_at,
                    "confirmed_unissued_and_unshipped": _flag(confirmed_unissued_and_unshipped),
                },
                timeout=max(self.timeout, 150),
            )
            return str(result["snapshot"])
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "invalid":
                raise ValueError(error.detail["message"]) from error
            if error.status == 503 and _error_kind(error) == "backup_failed":
                raise ApiError(error.detail["message"], status=error.status, detail=error.detail) from error
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid invoice deletion response.") from error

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


class RemoteScheduleStore:
    """Master Schedule actions, with the same eligibility check for single and bulk closes."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def set_manual_status(self, line_id: str, manual_status: str, *, expected: str) -> None:
        self._client.set_master_schedule_status(line_id, manual_status, expected=expected)

    def set_line_closed(self, line_id: str, closed: bool) -> None:
        if closed:
            self.close_confirmed_lines([line_id])
        else:
            self._client.reopen_master_schedule_line(line_id)

    def close_confirmed_lines(self, line_ids: list[str]) -> None:
        self._client.close_master_schedule_lines(line_ids)


def _schedule_row_from_json(item: dict[str, Any]) -> ScheduleRow:
    values = dict(item)
    values["invoices"] = [
        InvoiceRef(**{**invoice, "price_each": float(invoice["price_each"])})
        for invoice in values["invoices"]
    ]
    for field in ("quoted_price", "po_unit_price"):
        if values[field] is not None:
            values[field] = float(values[field])
    return ScheduleRow(**values)


def _board_card_to_json(card: BoardCard) -> dict[str, Any]:
    values = asdict(card)
    row = values["row"]
    row["invoices"] = [
        {**invoice, "price_each": _decimal_text(invoice["price_each"])}
        for invoice in row["invoices"]
    ]
    for field in ("quoted_price", "po_unit_price"):
        if row[field] is not None:
            row[field] = _decimal_text(row[field])
    return values


def _board_card_from_json(payload: dict[str, Any]) -> BoardCard:
    values = dict(payload)
    values["row"] = _schedule_row_from_json(values["row"])
    values["steps"] = [BoardStep(**step) for step in values["steps"]]
    return BoardCard(**values)


class RemoteBoardStore:
    """Shop Board reads and production progress actions, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def _request(self, method: str, path: str, payload: Any = None) -> Any:
        try:
            return self._client._request(method, path, payload=payload)
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def load_state(self, _rows: list[ScheduleRow]) -> tuple[tuple[str, ...], list[BoardCard], list[Machine]]:
        try:
            payload = self._client._get("/v1/shop-board")
            return (
                tuple(payload["stages"]),
                [_board_card_from_json(card) for card in payload["cards"]],
                [Machine(**{**machine, "weekdays": tuple(machine["weekdays"])}) for machine in payload["machines"]],
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid Shop Board response.") from error

    def proposal(self, card: BoardCard) -> tuple[str, list[BoardStep], str]:
        payload = self._request(
            "POST", "/v1/shop-board/proposal", payload={"card": _board_card_to_json(card)},
        )
        try:
            return payload["source"], [BoardStep(**step) for step in payload["steps"]], payload["warning"]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid Shop Board route proposal.") from error

    def review(self, card: BoardCard, source: str, steps: list[BoardStep]) -> None:
        self._request("POST", "/v1/shop-board/review", {
            "card": _board_card_to_json(card), "source": source, "steps": [asdict(step) for step in steps],
        })

    def advance(self, card: BoardCard, through: int | None = None) -> None:
        self._request("POST", "/v1/shop-board/advance", {
            "card": _board_card_to_json(card), "through": through,
        })

    def relocate(self, card: BoardCard, station: str) -> None:
        self._request("POST", "/v1/shop-board/relocate", {
            "card": _board_card_to_json(card), "station": station,
        })

    def undo(self, card: BoardCard) -> None:
        self._request("POST", "/v1/shop-board/undo", {"card": _board_card_to_json(card)})

    def assign_machines(self, card: BoardCard, choices: list[str]) -> None:
        self._request("POST", "/v1/shop-board/assign-machines", {
            "card": _board_card_to_json(card), "choices": choices,
        })

    def add_station(self, name: str) -> None:
        self._request("POST", "/v1/shop-board/stations", {"name": name})

    def history(self, card: BoardCard) -> list[str]:
        payload = self._request(
            "POST", "/v1/shop-board/history", {"card": _board_card_to_json(card)},
        )
        if not isinstance(payload, list) or any(not isinstance(item, str) for item in payload):
            raise ApiError("The Open ERP API returned an invalid Shop Board history response.")
        return payload


class RemoteMachineCapacityStore:
    """Machine capacity registry operations, backed by the Shop Board API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def _request(self, method: str, path: str, payload: Any = None) -> Any:
        try:
            return self._client._request(method, path, payload=payload)
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def load(self) -> list[Machine]:
        try:
            payload = self._client._get("/v1/shop-board/machines")
            return [Machine(**{**machine, "weekdays": tuple(machine["weekdays"])}) for machine in payload]
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned invalid machine capacity data.") from error

    def save(self, machine: Machine) -> None:
        self._request("PUT", "/v1/shop-board/machines", asdict(machine))

    def assigned_operations(self, entity_id: str) -> int:
        payload = self._client._get(
            f"/v1/shop-board/machines/{quote(entity_id, safe='')}/assigned-operations"
        )
        if type(payload) is not int or payload < 0:
            raise ApiError("The Open ERP API returned an invalid assigned-operation count.")
        return payload

    def delete(self, entity_id: str) -> None:
        self._request("DELETE", f"/v1/shop-board/machines/{quote(entity_id, safe='')}")


class RemotePartBuildStore:
    """PartBuildStore's screen-facing operations, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_summaries(self, *, include_obsolete: bool = True) -> list[dict[str, str]]:
        return self._client.part_build_summaries(include_obsolete=include_obsolete)

    def find_id(self, customer: str, part_number: str, revision: str) -> str | None:
        def normalize(text: str | None) -> str:
            return (text or "").strip().casefold()

        matches = [
            summary for summary in self.list_summaries()
            if normalize(summary.get("part_number")) == normalize(part_number)
            and normalize(summary.get("revision")) == normalize(revision)
        ]
        if not matches:
            return None
        same_customer = [
            summary for summary in matches if normalize(summary.get("customer")) == normalize(customer)
        ]
        candidates = same_customer or matches
        return max(candidates, key=lambda summary: summary.get("updated_at") or "")["id"]

    def load(self, entity_id: str) -> PartBuild | None:
        return self._client.part_build(entity_id)

    def save(self, build: PartBuild, as_new: bool = False) -> str:
        saved = self._client.save_part_build(build, as_new=as_new)
        build.entity_id = saved.entity_id
        build.loaded_version = saved.loaded_version
        for name in ("status", "status_changed_at", "status_changed_by", "status_reason"):
            setattr(build, name, getattr(saved, name))
        for line, stored in zip(build.operation_lines, saved.operation_lines):
            line.entity_id = stored.entity_id
        for expense, stored in zip(build.expense_lines, saved.expense_lines):
            expense.entity_id = stored.entity_id
            expense.linked_operation_id = stored.linked_operation_id
        return saved.entity_id

    def set_status(
        self, entity_id: str, status: str, reason: str = "", expected_version: str | None = None,
    ) -> None:
        if expected_version is None:
            raise StaleRecordError("Reload this part build before changing its status.")
        self._client.set_part_build_status(entity_id, status, reason, expected_version)


class RemoteQuoteStore:
    """QuoteStore's screen-facing operations, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_summaries(self) -> list[dict[str, str]]:
        return self._client.quote_summaries()

    def load(self, entity_id: str) -> Quote | None:
        return self._client.quote(entity_id)

    def save(self, quote_record: Quote, as_new: bool = False) -> str:
        saved = self._client.save_quote(quote_record, as_new=as_new)
        for field_name in saved.__dataclass_fields__:
            setattr(quote_record, field_name, getattr(saved, field_name))
        return saved.entity_id

    def find_line_item(
        self, customer: str, part_number: str, revision: str, quantity: int,
    ) -> dict[str, object] | None:
        result = self._client.quote_line_price(customer, part_number, revision, quantity)
        if result is None:
            return None
        return {
            "quote_number": result["quote_number"],
            "price_each": float(result["price_each"]),
            "extended_price": float(result["extended_price"]),
        }

    def find_latest_for_part(self, customer: str, part_number: str, revision: str = "") -> Quote | None:
        return self._client.latest_quote_for_part(customer, part_number, revision)


class RemoteQuoteSettingsStore:
    """QuoteSettingsStore's screen-facing operations, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def get_rounding_increment(self) -> float:
        return self._client.quote_settings()["rounding_increment"]

    def get_closing_messages(self) -> tuple[str, ...]:
        return self._client.quote_settings()["closing_messages"]

    def get_default_salesperson_id(self) -> str:
        return self._client.quote_settings()["default_salesperson_id"]

    def get_sales_contact(self) -> dict[str, str]:
        return self._client.quote_settings()["sales_contact"]

    def save_settings(self, rounding_increment: float, closing_messages: str) -> None:
        self._client.save_quote_settings(rounding_increment, closing_messages)

    def save_sales_contact(self, **sales_contact: str) -> None:
        self._client.save_quote_sales_contact(sales_contact)


class RemoteQuoteFollowUpStore:
    """FollowUpStore's database operations, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_sent(self) -> list[dict[str, str]]:
        return self._client.sent_quote_follow_ups()

    def get(self, quote_id: str) -> FollowUp | None:
        try:
            return self._client.quote_follow_up(quote_id)
        except ApiError as error:
            if error.status == 404:
                return None
            raise

    def save(self, quote_id: str, *, sent_date: str, follow_up_date: str, status: str) -> FollowUp:
        return self._client.save_quote_follow_up(
            quote_id, sent_date=sent_date, follow_up_date=follow_up_date, status=status,
        )

    def clear(self, quote_id: str) -> None:
        self._client.clear_quote_follow_up(quote_id)

    def mark_sent(self, quote_id: str, sent: date | None = None) -> FollowUp:
        return self._client.mark_quote_sent(quote_id, sent)


class RemoteCertificateStore:
    """``CertificateStore`` for screens, backed by the API; PDFs are opened from the shared folder."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_records(self, *, available_only: bool = False) -> list[Certificate]:
        return self._client.material_certificates(available_only=available_only)

    def load(self, entity_id: str) -> Certificate:
        return self._client.material_certificate(entity_id)

    def register(
        self, record: Certificate, source: Path, *, separate_material: bool = False,
    ) -> tuple[Certificate, bool]:
        return self._client.register_material_certificate(record, source, separate_material=separate_material)

    def save_metadata(self, record: Certificate) -> None:
        record.updated_at = self._client.save_material_certificate(record).updated_at

    require_available = staticmethod(CertificateStore.require_available)
    pdf = staticmethod(CertificateStore.pdf)


class RemoteEmployeeStore:
    """Read-only employee choices (name, number, active) for pickers using the API database."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_employees(self, *, include_inactive: bool = False) -> list[Employee]:
        return self._client.employee_choices(include_inactive=include_inactive)


class RemoteEmployeeRegistryStore:
    """``EmployeeStore``'s full profile operations for Employee Registry, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_employees(self, *, include_inactive: bool = False) -> list[Employee]:
        return self._client.employees(include_inactive=include_inactive)

    def load(self, entity_id: str) -> Employee | None:
        return self._client.employee(entity_id)

    def save(self, employee: Employee, *, overwrite: bool = False) -> str:
        saved = self._client.save_employee(employee, overwrite=overwrite)
        # EmployeeStore.save updates the caller's copy in place; the screen relies on that.
        employee.updated_at = saved.updated_at
        return saved.entity_id


class RemoteSessionStore:
    """Time Tracker's ``SessionStore`` operations, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def list_sessions(self, employee_id: str, first: date, last: date) -> list[WorkSession]:
        return self._client.time_sessions(employee_id, first, last)

    def load(self, entity_id: str) -> WorkSession | None:
        return self._client.time_session(entity_id)

    def save(self, session: WorkSession) -> str:
        self._client.save_time_session(session)
        return session.entity_id

    def delete(self, entity_id: str) -> None:
        self._client.delete_time_session(entity_id)


class RemotePartBuildDeletion:
    """Part Build deletion checks and recovery snapshots, backed by the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def references(self, entity_id: str) -> tuple[list[str], str]:
        return self._client.part_build_deletion_references(entity_id)

    def delete_unused(self, entity_id: str, expected_version: str) -> tuple[str, str | None]:
        return self._client.delete_part_build(entity_id, expected_version)


class RemoteOperationRates(OperationRates):
    """OperationRates interface backed by the API instead of a client database connection."""

    def __init__(self, client: ApiClient) -> None:
        super().__init__()
        self._client = client

    def load(self) -> tuple[float, list[OperationRate]]:
        return self._snapshot if self._snapshot is not None else self._client.operation_rates()

    def save(self, shop_rate_per_hour: float, operations: list[OperationRate]) -> None:
        self._validate_save_input(operations)
        self._client.save_operation_rates(shop_rate_per_hour, operations)
        self._snapshot = None

    def work_center_choices(self) -> list[str]:
        return self._client.part_builder_work_centers()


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

    def date_history(self, order_id: str, line_id: str) -> list[DueDateHistoryEntry]:
        return self._client.purchase_order_date_history(order_id, line_id)

    def change_due_date(self, order_id: str, line_id: str, change: DueDateChange) -> None:
        self._client.change_purchase_order_date(order_id, line_id, change)

    def action_history(self, order_id: str) -> list[OrderActionEntry]:
        try:
            return [OrderActionEntry(**entry) for entry in self._client._get(
                f"/v1/purchase-orders/{quote(order_id, safe='')}/actions",
            )]
        except TypeError as error:
            raise ApiError("The Open ERP API returned invalid PO action history.") from error

    def cancel_line(
        self, order_id: str, line_id: str, expected_updated_at: str, action: OrderAction,
        *, finalize: bool = False, documents: list[str] | None = None,
    ) -> OrderActionEntry:
        path = f"/v1/purchase-orders/{quote(order_id, safe='')}/lines/{quote(line_id, safe='')}/cancellation"
        try:
            return OrderActionEntry(**self._client._request(
                "POST", path, params={"expected_updated_at": expected_updated_at, "finalize": _flag(finalize)},
                payload={"action": asdict(action), "documents": documents},
            ))
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "invalid":
                raise ValueError(error.detail["message"]) from error
            raise
        except TypeError as error:
            raise ApiError("The Open ERP API returned an invalid cancellation response.") from error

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

    def delete_order(self, entity_id: str, expected_updated_at: str, action: OrderAction) -> tuple[str, str | None]:
        return self._client.delete_purchase_order(entity_id, expected_updated_at, action)


class RemoteJobReviewStore:
    """PO-driven Job Builder review and transactional save through the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    @staticmethod
    def _order_path(po_id: str) -> str:
        return f"/v1/job-review/orders/{quote(po_id, safe='')}"

    def _request(
        self, method: str, path: str, payload: dict[str, object] | None = None, *, params: dict[str, str] | None = None,
    ) -> Any:
        try:
            return self._client._request(method, path, payload=payload, params=params)
        except ApiError as error:
            if error.status in (400, 409) and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    def production_order_summaries(self) -> list[dict[str, str]]:
        result = self._request("GET", "/v1/job-review/orders")
        try:
            return result["purchase_orders"]
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid Job Builder PO list.") from error

    def newest_order_id(self) -> str | None:
        return self._client.newest_purchase_order_id(
            exclude_prefix="INT", exclude_blankets=True, exclude_fully_closed=True,
        )

    def review_order(self, po_id: str, *, target_id: str = "") -> OrderReview:
        result = self._request("GET", self._order_path(po_id), params={"target_id": target_id} if target_id else None)
        try:
            return OrderReview(
                _purchase_order_from_json(result["order"]), set(result["covered_lines"]), set(result["out_of_sync"]),
                result["selected_line_id"], result["component_job_id"],
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid Job Builder PO review.") from error

    def review_line(
        self, po_id: str, line_id: str, traveler_id: str | None = None, *,
        reviewed_version: str | None = None, due_date_overrides: dict[tuple[str, ...], str] | None = None,
        received_overrides: dict[tuple[str, ...], bool] | None = None,
    ) -> LineReview:
        result = self._request(
            "POST", f"{self._order_path(po_id)}/lines/{quote(line_id, safe='')}/preview",
            _job_review_payload(traveler_id, reviewed_version, due_date_overrides, received_overrides),
        )
        try:
            return LineReview(
                order=_purchase_order_from_json(result["order"]), version=result["version"],
                build=_part_build_from_json(result["build"]) if result["build"] is not None else None,
                choices=result["choices"], relink_candidates=result["relink_candidates"], changes=result["changes"],
                tree=_job_tree_from_json(result["tree"]) if result["tree"] is not None else None,
                job=Job(**result["job"]) if result["job"] is not None else None,
                traveler=_traveler_from_json(result["traveler"]) if result["traveler"] is not None else None,
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid Job Builder line review.") from error

    def save_reviewed(
        self, po_id: str, line_id: str, traveler_id: str | None = None, *, reviewed_version: str,
        due_date_overrides: dict[tuple[str, ...], str] | None = None,
        received_overrides: dict[tuple[str, ...], bool] | None = None, allow_component_removal: bool = False,
    ) -> tuple[Job, JobTraveler]:
        payload = _job_review_payload(traveler_id, reviewed_version, due_date_overrides, received_overrides)
        payload["allow_component_removal"] = allow_component_removal
        result = self._request("POST", f"{self._order_path(po_id)}/lines/{quote(line_id, safe='')}/save", payload)
        try:
            return Job(**result["job"]), _traveler_from_json(result["traveler"])
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid Job Builder save response.") from error

    def relink_build(self, po_id: str, line_id: str, build_id: str, *, reviewed_version: str) -> None:
        result = self._request(
            "PUT", f"{self._order_path(po_id)}/lines/{quote(line_id, safe='')}/build-link",
            {"build_id": build_id, "reviewed_version": reviewed_version},
        )
        if result is not None:
            raise ApiError("The Open ERP API returned an unexpected Job Builder relink response.")


class RemoteProductionLookups:
    """Quality Builder's PO, job and traveler reads through the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def _get(self, path: str, *, params: dict[str, str] | None = None, missing_ok: bool = False) -> Any:
        try:
            return self._client._request("GET", path, params=params)
        except ApiError as error:
            kind = _error_kind(error)
            if missing_ok and error.status == 404 and kind == "not_found":
                return None
            if error.status in (400, 409) and kind == "invalid":
                raise ValueError(_error_message(error)) from error
            raise

    @staticmethod
    def _line_path(po_id: str, line_id: str) -> str:
        return f"/v1/quality/orders/{quote(po_id, safe='')}/lines/{quote(line_id, safe='')}"

    def line_summaries(self, database=None) -> list[dict[str, Any]]:
        # The API host reads its own selected database; ``database`` only matters locally.
        result = self._get("/v1/quality/po-lines")
        try:
            return list(result["lines"])
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid PO line list.") from error

    def production_order_summaries(self) -> list[dict[str, str]]:
        return RemoteJobReviewStore(self._client).production_order_summaries()

    def load_production_order(self, po_id: str) -> PurchaseOrder:
        result = self._get(f"/v1/quality/orders/{quote(po_id, safe='')}")
        try:
            return _purchase_order_from_json(result)
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid purchase order.") from error

    def load_line(self, po_id: str, line_id: str) -> tuple[PurchaseOrder, PurchaseOrderLineItem]:
        result = self._get(self._line_path(po_id, line_id))
        try:
            order = _purchase_order_from_json(result)
            line = next(item for item in order.line_items if item.entity_id == line_id)
        except (KeyError, TypeError, ValueError, StopIteration) as error:
            raise ApiError("The Open ERP API returned an invalid purchase order line.") from error
        return order, line

    def require_current(self, traveler_id: str) -> tuple[Job, JobTraveler]:
        result = self._get(f"/v1/quality/travelers/{quote(traveler_id, safe='')}/current")
        try:
            return Job(**result["job"]), _traveler_from_json(result["traveler"])
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError("The Open ERP API returned an invalid traveler.") from error

    def source_version(self, po_id: str, line_id: str) -> str:
        result = self._get(self._line_path(po_id, line_id) + "/version")
        try:
            return str(result["version"])
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid PO line version.") from error

    def _job(self, path: str) -> Job | None:
        result = self._get(path, missing_ok=True)
        try:
            return None if result is None else Job(**result)
        except TypeError as error:
            raise ApiError("The Open ERP API returned an invalid job.") from error

    def job(self, job_id: str) -> Job | None:
        return self._job(f"/v1/jobs/{quote(job_id, safe='')}")

    def top_level_job(self, job_id: str) -> Job | None:
        return self._job(f"/v1/jobs/{quote(job_id, safe='')}/top-level")

    def child_jobs(self, job_id: str) -> list[Job]:
        result = self._get(f"/v1/jobs/{quote(job_id, safe='')}/children")
        try:
            return [Job(**item) for item in result["jobs"]]
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid job list.") from error

    def travelers_for_job(self, job_id: str) -> list[JobTraveler]:
        result = self._get(f"/v1/jobs/{quote(job_id, safe='')}/travelers")
        try:
            return [_traveler_from_json(item) for item in result["travelers"]]
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid traveler list.") from error


class RemoteMetrologyLookups:
    """Calibrated-equipment reads for Quality Builder through the API."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def asset_options(self) -> list[dict[str, Any]]:
        result = self._client._request("GET", "/v1/metrology/asset-options")
        try:
            return list(result["assets"])
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid asset list.") from error

    def inspection_methods(self) -> list[str]:
        result = self._client._request("GET", "/v1/metrology/inspection-methods")
        try:
            return [str(item) for item in result["methods"]]
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid inspection method list.") from error

    def asset_evidence(
        self, tag: str, measured_on: str, expected_category: str | None = None, *, asset_id: str = "",
    ) -> AssetEvidence:
        payload = {"tag": tag, "measured_on": measured_on, "expected_category": expected_category,
                   "asset_id": asset_id}
        try:
            result = self._client._request("POST", "/v1/metrology/asset-evidence", payload=payload)
        except ApiError as error:
            if error.status == 400 and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            if error.status == 422:
                raise ValueError("Select a valid Asset Tag and measurement date.") from error
            raise
        try:
            return AssetEvidence(**result)
        except TypeError as error:
            raise ApiError("The Open ERP API returned invalid asset evidence.") from error

    def same_asset(self, tag: str, asset_id: str) -> bool:
        if not tag or not asset_id:
            return False
        result = self._client._request("GET", "/v1/metrology/same-asset", params={"tag": tag, "asset_id": asset_id})
        try:
            return bool(result["same"])
        except (KeyError, TypeError) as error:
            raise ApiError("The Open ERP API returned an invalid asset check.") from error


def _job_review_payload(
    traveler_id: str | None, reviewed_version: str | None, due_date_overrides: dict[tuple[str, ...], str] | None,
    received_overrides: dict[tuple[str, ...], bool] | None,
) -> dict[str, object]:
    return {
        "traveler_id": traveler_id, "reviewed_version": reviewed_version,
        "dates": [{"path": path, "value": value} for path, value in (due_date_overrides or {}).items()],
        "receipts": [{"path": path, "value": value} for path, value in (received_overrides or {}).items()],
    }


def _traveler_from_json(payload: dict[str, Any]) -> JobTraveler:
    return JobTraveler(**{
        **payload, "operation_steps": [TravelerOperationStep(**step) for step in payload["operation_steps"]],
    })


def _job_tree_from_json(payload: dict[str, Any]) -> JobTree:
    return JobTree(
        job=Job(**payload["job"]), traveler=_traveler_from_json(payload["traveler"]),
        children=[_job_tree_from_json(child) for child in payload["children"]],
        purchased_requirements=[PurchasedComponentRequirement(**item) for item in payload["purchased_requirements"]],
        component_path=tuple(payload["component_path"]), removed_job_ids=payload["removed_job_ids"],
    )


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

    def deletion_references(self, invoice_id: str) -> tuple[list[str], str, bool]:
        return self._client.invoice_deletion_references(invoice_id)

    def delete_invoice(
        self,
        invoice_id: str,
        expected_updated_at: str,
        *,
        confirmed_unissued_and_unshipped: bool,
    ) -> str:
        return self._client.delete_invoice(
            invoice_id,
            expected_updated_at,
            confirmed_unissued_and_unshipped=confirmed_unissued_and_unshipped,
        )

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


def _error_message(error: ApiError) -> str:
    return error.detail.get("message", str(error)) if isinstance(error.detail, dict) else str(error)


def _certificate_error(error: ApiError) -> Exception:
    """Turn certificate API refusals back into the errors ``CertificateStore`` raises."""
    kind = _error_kind(error)
    if error.status in (400, 404) and kind in ("invalid", "not_found"):
        return ValueError(_error_message(error))
    if error.status == 409 and kind == "document":
        return DocumentStoreError(_error_message(error))
    return error


def _decimal_text(value: float) -> str:
    return format(Decimal(str(value)), "f")


_QUOTE_AMOUNT_FIELDS = {
    "part_cost_snapshot", "value_add_cost_snapshot", "non_value_add_cost_snapshot",
    "price_each", "extended_price", "calculated_price_each", "min_charge", "min_cost",
    "value_add_cost", "other_cost", "total_cost", "rounding_increment",
}


def _quote_amounts(value: Any, convert) -> Any:
    if isinstance(value, dict):
        return {
            key: convert(item) if key in _QUOTE_AMOUNT_FIELDS and item is not None
            else _quote_amounts(item, convert)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_quote_amounts(item, convert) for item in value]
    return value


def _quote_to_json(quote_record: Quote) -> dict[str, Any]:
    return _quote_amounts(quote_record.to_dict(), _decimal_text)


def _quote_from_json(payload: dict[str, Any]) -> Quote:
    return Quote.from_dict(_quote_amounts(payload, float))


def _part_build_to_json(build: PartBuild) -> dict[str, Any]:
    values = asdict(build)
    for line in values["operation_lines"]:
        line["line_charge"] = _decimal_text(line["line_charge"])
    for line in values["expense_lines"]:
        for field in ("cost", "cost_per_package", "cost_per_container"):
            line[field] = _decimal_text(line[field])
    return values


def _part_build_from_json(payload: Any) -> PartBuild:
    try:
        values = dict(payload)
        operation_lines = []
        for line in values.pop("operation_lines"):
            item = dict(line)
            item["line_charge"] = float(item["line_charge"])
            operation_lines.append(OperationLine(**item))
        expense_lines = []
        for line in values.pop("expense_lines"):
            item = dict(line)
            for field in ("cost", "cost_per_package", "cost_per_container"):
                item[field] = float(item[field])
            expense_lines.append(ExpenseLine(**item))
        values["tooling_churn"] = [ChurnProfile.from_dict(item) for item in values["tooling_churn"]]
        return PartBuild(**values, operation_lines=operation_lines, expense_lines=expense_lines)
    except (KeyError, TypeError, ValueError) as error:
        raise ApiError("The Open ERP API returned an invalid part build.") from error


def _operation_rate_to_json(operation: OperationRate) -> dict[str, Any]:
    values = asdict(operation)
    for field in ("min_charge", "min_cost", "standard_line_charge"):
        values[field] = _decimal_text(values[field])
    return values


def _operation_rate_from_json(payload: Any) -> OperationRate:
    values = dict(payload)
    for field in ("min_charge", "min_cost", "standard_line_charge"):
        values[field] = float(values[field])
    return OperationRate(**values)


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
