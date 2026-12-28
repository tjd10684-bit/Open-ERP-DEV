"""Material Recall: every job that used one Material Library certificate.

Three records say a job used a certificate: the certificate document in its inspection workbook
(indexed by ``material_certificates.inspection_links``), the tag a phone scanned at the saw
(``job_material_certificates``) and material plan lines, which are planned rather than proof of use.
The uses route merges them into one row per job, keyed by the inspection record ID they share.
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Path
from pydantic import BaseModel, Field

from material_certificates.inspection_links import InspectionCertificateLink, InspectionLinkStore, rebuild
from material_certificates.persistence import CertificateStore, ensure_schema
from po_builder.po_model import order_display_number
from qms_common.database import DatabaseError, open_connection, table_exists
from qms_common.document_store import DocumentStoreError, current_document_root

logger = logging.getLogger(__name__)

INSPECTION, SAW_SCAN, PLANNED = "Inspection", "Saw scan", "Planned"
UNREADABLE_LISTED = 20
CertificateKey = Annotated[str, Path(min_length=1, max_length=128)]


class CertificateUseOut(BaseModel):
    sources: list[str]
    # Only matched by a certificate PDF that several material lines share.
    possible: bool = False
    record_id: str = ""
    po_number: str = ""
    customer: str = ""
    part_number: str = ""
    revision: str = ""
    quantity: int = 0
    date: str = ""
    detail: str = ""
    # The inspection workbook, relative to the document folder.
    workbook_path: str = ""


class CertificateUsesOut(BaseModel):
    uses: list[CertificateUseOut]


class InspectionLinkIn(BaseModel):
    workbook_path: str = Field(min_length=1, max_length=1024)
    certificate_id: str = Field(default="", max_length=128)
    record_id: str = Field(default="", max_length=128)
    po_number: str = Field(default="", max_length=200)
    customer: str = Field(default="", max_length=200)
    part_number: str = Field(default="", max_length=200)
    revision: str = Field(default="", max_length=100)
    quantity: int = Field(default=0, ge=0)
    inspection_date: str = Field(default="", max_length=40)


class RebuildOut(BaseModel):
    workbooks: int
    linked: int
    possible: int
    unmatched: int
    unreadable_count: int
    unreadable: list[str]


@contextmanager
def _operation():
    try:
        yield
    except HTTPException:
        raise
    except ValueError as error:
        raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
    except DocumentStoreError as error:
        raise HTTPException(409, {"error": "document", "message": str(error)}) from error
    except (DatabaseError, sqlite3.Error, OSError) as error:
        logger.exception("Material Recall operation failed")
        raise HTTPException(503, {
            "error": "unavailable", "message": "The server could not read the material records.",
        }) from error


def _add(uses: dict[str, dict[str, Any]], key: str, source: str, values: dict[str, Any]) -> None:
    """Fold one record into its job's row; earlier sources fill a field first."""
    row = uses.setdefault(key, {"sources": [], "possible": values.get("possible", False), "details": []})
    if source not in row["sources"]:
        row["sources"].append(source)
    if source != PLANNED and not values.get("possible", False):
        row["possible"] = False  # An exact match or a saw scan confirms a possible match.
    for name, value in values.items():
        if name == "detail":
            if value and value not in row["details"]:
                row["details"].append(value)
        elif name != "possible" and value and not row.get(name):
            row[name] = value


def certificate_uses(certificate_id: str) -> list[CertificateUseOut]:
    uses: dict[str, dict[str, Any]] = {}
    for link in InspectionLinkStore.for_certificate(certificate_id):
        _add(uses, link.record_id or f"workbook:{link.workbook_path.casefold()}", INSPECTION, {
            "possible": link.possible, "record_id": link.record_id, "po_number": link.po_number,
            "customer": link.customer, "part_number": link.part_number, "revision": link.revision,
            "quantity": link.quantity, "date": link.inspection_date, "workbook_path": link.workbook_path,
            "detail": "Its certificate PDF is shared by several material lines" if link.possible else "",
        })
    with open_connection() as connection:
        ensure_schema(connection)
        jobs = table_exists(connection, "jobs")
        scans = connection.execute(
            "SELECT s.record_id, s.attached_at, s.attached_by_name"
            + (", j.po_number, j.customer, j.part_number, j.revision, j.quantity "
               "FROM job_material_certificates s LEFT JOIN jobs j ON j.id = s.job_id " if jobs
               else " FROM job_material_certificates s ")
            + "WHERE s.certificate_id=? ORDER BY s.attached_at",
            (certificate_id,),
        ).fetchall()
        plans, orders = [], False
        if table_exists(connection, "material_plan_lines"):
            orders = table_exists(connection, "purchase_orders")
            plans = connection.execute(
                "SELECT l.source_line_id, l.part_number, l.revision, l.customer, l.quantity, l.source, "
                "p.name AS plan_name, p.updated_at"
                + (", o.po_number, o.order_type, o.release_number, parent.po_number AS parent_number "
                   "FROM material_plan_lines l JOIN material_plans p ON p.id = l.plan_id "
                   "LEFT JOIN purchase_orders o ON o.id = l.source_order_id "
                   "LEFT JOIN purchase_orders parent ON parent.id = o.blanket_order_id " if orders
                   else " FROM material_plan_lines l JOIN material_plans p ON p.id = l.plan_id ")
                + "WHERE l.certificate_id=? ORDER BY p.updated_at DESC, l.position",
                (certificate_id,),
            ).fetchall()
    for scan in scans:
        values = {
            "record_id": scan["record_id"], "date": scan["attached_at"][:10],
            "detail": f"Scanned at the saw by {scan['attached_by_name']}",
        }
        if jobs:
            values.update({name: scan[name] or "" for name in ("po_number", "customer", "part_number", "revision")})
            values["quantity"] = int(scan["quantity"] or 0)
        _add(uses, scan["record_id"], SAW_SCAN, values)
    for line in plans:
        po_number = ""
        if orders and line["po_number"] is not None:
            po_number = order_display_number(
                (line["parent_number"] or line["po_number"]) if line["order_type"] == "Release" else line["po_number"],
                line["order_type"], line["release_number"],
            )
        key = line["source_line_id"] or f"plan:{line['plan_name']}:{line['part_number']}"
        _add(uses, key, PLANNED, {
            "record_id": line["source_line_id"], "po_number": po_number, "customer": line["customer"],
            "part_number": line["part_number"], "revision": line["revision"], "quantity": line["quantity"],
            "date": (line["updated_at"] or "")[:10], "detail": f"Plan: {line['plan_name']}",
        })
    rows = [
        CertificateUseOut(**{name: value for name, value in row.items() if name != "details"},
                          detail="; ".join(row["details"]))
        for row in uses.values()
    ]
    rows.sort(key=lambda use: (use.date, use.po_number), reverse=True)
    return rows


def register(app: FastAPI) -> None:
    @app.get("/v1/material-certificates/{entity_id}/uses")
    def material_certificate_uses(entity_id: CertificateKey) -> CertificateUsesOut:
        with _operation():
            try:
                CertificateStore.load(entity_id)
            except ValueError as error:
                raise HTTPException(404, {"error": "not_found", "message": str(error)}) from error
            return CertificateUsesOut(uses=certificate_uses(entity_id))

    @app.put("/v1/inspection-certificate-links", status_code=204)
    def record_inspection_certificate(payload: InspectionLinkIn) -> None:
        with _operation():
            InspectionLinkStore.record(InspectionCertificateLink(**payload.model_dump()))

    @app.post("/v1/inspection-certificate-links/rebuild")
    def rebuild_inspection_certificates() -> RebuildOut:
        with _operation():
            result = rebuild(current_document_root())
        return RebuildOut(
            workbooks=result.workbooks, linked=result.linked, possible=result.possible,
            unmatched=result.unmatched, unreadable_count=len(result.unreadable),
            unreadable=result.unreadable[:UNREADABLE_LISTED],
        )
