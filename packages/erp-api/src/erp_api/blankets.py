"""Master Schedule blanket workflows. Only the server builds and commits invoice/job trees."""

from dataclasses import replace
from hashlib import sha256
from typing import Annotated
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from invoicing.persistence import InvoiceStore
from master_schedule.blanket_closeout import BlanketCloseoutPlan, build_closeout_plan, save_closeout
from master_schedule.blanket_traveler import BlanketTravelerPlan, load_fresh_blanket, plan_blanket_traveler
from qms_common.database import StaleRecordError

from .client import ApiClient, ApiError, _error_kind, _error_message

_BASE = "/v1/master-schedule/blankets"
_OrderId = Annotated[str, Path(min_length=1, max_length=128)]
_STALE = "The blanket or its linked records changed since preview. Refresh and close out again."


class _Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reviewed_version: str = Field(pattern=r"^[0-9a-f]{64}$")


def _version(plan: BlanketCloseoutPlan) -> str:
    # Preview and save generate independent UUIDs. Hash the actual billing data, printed history
    # (including $0 closeouts), and the same source snapshots validated inside the job transaction.
    invoice = replace(plan.invoice, entity_id="", line_items=[
        replace(line, entity_id="") for line in plan.invoice.line_items
    ])
    source = (plan.reviewed_version, invoice, plan.customer_code, plan.parts, plan.rows,
              [job.source_version for job in plan.jobs])
    return sha256(repr(source).encode()).hexdigest()


def _response(plan: BlanketCloseoutPlan, version: str) -> BlanketCloseoutPlan:
    # Raw database snapshots are private to the server, not needed for display or inspection.
    return replace(plan, reviewed_version=version, jobs=[replace(job, source_version=()) for job in plan.jobs])


def register(app: FastAPI) -> None:
    @app.get(_BASE + "/{po_id}/closeout")
    def existing(po_id: _OrderId) -> tuple[str, str] | None:
        return InvoiceStore.closeout_invoices().get(po_id)

    @app.get(_BASE + "/{po_id}/closeout/preview")
    def preview(po_id: _OrderId) -> BlanketCloseoutPlan:
        try:
            plan = build_closeout_plan(po_id)
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
        return _response(plan, _version(plan))

    @app.post(_BASE + "/{po_id}/closeout")
    def save(po_id: _OrderId, confirmation: _Confirmation) -> BlanketCloseoutPlan:
        try:
            plan = build_closeout_plan(po_id)
        except ValueError as error:
            raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
        if _version(plan) != confirmation.reviewed_version:
            raise HTTPException(409, {"error": "stale", "message": _STALE})
        try:
            save_closeout(plan)
        except StaleRecordError as error:
            raise HTTPException(409, {"error": "stale", "message": str(error)}) from error
        except ValueError as error:
            raise HTTPException(409, {"error": "invalid", "message": str(error)}) from error
        return _response(plan, confirmation.reviewed_version)

    @app.get(_BASE + "/temporary-traveler")
    def temporary_traveler(key: Annotated[str, Query(min_length=1, max_length=1024)]) -> BlanketTravelerPlan:
        try:
            blanket, unavailable = load_fresh_blanket(key)
            return plan_blanket_traveler(blanket, unavailable)
        except ValueError as error:
            raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error


class RemoteBlanketActions:
    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def _request(self, method, path, result_type, **kwargs):
        try:
            result = self._client._request(method, _BASE + path, **kwargs)
            return TypeAdapter(result_type).validate_python(result)
        except ApiError as error:
            if error.status == 409 and _error_kind(error) == "stale":
                raise StaleRecordError(_error_message(error)) from error
            if error.status in (400, 409) and _error_kind(error) == "invalid":
                raise ValueError(_error_message(error)) from error
            raise
        except ValidationError as error:
            raise ApiError("The Open ERP API returned an invalid blanket response.") from error

    def existing_closeout(self, po_id: str) -> tuple[str, str] | None:
        return self._request("GET", f"/{quote(po_id, safe='')}/closeout", tuple[str, str] | None)

    def preview_closeout(self, po_id: str) -> BlanketCloseoutPlan:
        return self._request("GET", f"/{quote(po_id, safe='')}/closeout/preview", BlanketCloseoutPlan)

    def save_closeout(self, plan: BlanketCloseoutPlan) -> str:
        saved = self._request(
            "POST", f"/{quote(plan.purchase_order_id, safe='')}/closeout", BlanketCloseoutPlan,
            payload={"reviewed_version": plan.reviewed_version},
        )
        # Inspection must use the committed IDs, never the unsaved preview's UUIDs.
        plan.invoice, plan.jobs = saved.invoice, saved.jobs
        return saved.invoice.entity_id

    def temporary_traveler(self, key: str) -> BlanketTravelerPlan:
        return self._request("GET", "/temporary-traveler", BlanketTravelerPlan, params={"key": key})
