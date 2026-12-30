"""Shop settings and shared report data. Local drive paths stay on the desktop."""

import base64
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal
import logging
from pathlib import PureWindowsPath
import sqlite3

from fastapi import APIRouter, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field, StrictFloat

from qms_common import inflation, session_core, todo_settings
from qms_common.company_profile import CompanyProfile, MAX_LOGO_BYTES, load_company_profile, save_company_profile
from qms_common.database import DatabaseError, begin_write, open_connection
from qms_common.document_store import DocumentRootSetting, load_root_setting, read_root_setting, write_root_setting
from quote_builder.history import list_history
from quote_builder.margin import MarginLimits, save_margin_limits

from . import audit, server_routes

logger = logging.getLogger(__name__)


@contextmanager
def _operation():
    try:
        yield
    except ValueError as error:
        raise HTTPException(400, {"error": "invalid", "message": str(error)}) from error
    except (DatabaseError, OSError, sqlite3.Error) as error:
        logger.exception("Shared settings operation failed")
        raise HTTPException(503, {"error": "unavailable", "message": "Shop data is unavailable."}) from error


class Profile(BaseModel):
    name: str
    address: str
    phone: str
    email: str
    report_color: str
    packing_label_mode: str
    logo: str = Field(max_length=4 * ((MAX_LOGO_BYTES + 2) // 3))
    application_icon: str = Field(max_length=4 * ((MAX_LOGO_BYTES + 2) // 3))


class RootChange(BaseModel):
    expected: DocumentRootSetting | None
    setting: DocumentRootSetting


class Timeout(BaseModel):
    minutes: int


class Margins(BaseModel):
    red_below: Decimal
    green_above: Decimal


class Check(BaseModel):
    manual: bool
    updated_by: str


class AnnualUpdate(BaseModel):
    values: dict[int, StrictFloat]
    updated_by: str


def register_company(app: FastAPI | APIRouter) -> None:
    register_company_read(app)
    register_company_write(app)


def register_company_read(app: FastAPI | APIRouter) -> None:
    @app.get("/v1/settings/company")
    def company() -> Profile:
        with _operation():
            data = asdict(load_company_profile(strict=True))
            for key in ("logo", "application_icon"):
                data[key] = base64.b64encode(data[key]).decode("ascii")
            return Profile(**data)


def register_company_write(app: FastAPI | APIRouter) -> None:
    @app.put("/v1/settings/company", status_code=204)
    def save_company(profile: Profile, request: Request) -> None:
        with _operation():
            data = profile.model_dump()
            for key in ("logo", "application_icon"):
                data[key] = base64.b64decode(data[key], validate=True)
            save_company_profile(
                CompanyProfile(**data),
                before_commit=audit.setup_before_commit(request, "setup.company.update", "company_profile"),
            )


def register_timeout_read(app: FastAPI | APIRouter) -> None:
    @app.get("/v1/settings/timeout")
    def timeout() -> Timeout:
        with _operation():
            return Timeout(minutes=session_core.get_timeout_minutes(strict=True))


def register(app: FastAPI) -> None:
    register_company(app)
    register_timeout_read(app)

    @app.get("/v1/settings/todo")
    def todo() -> todo_settings.TodoSettings:
        with _operation():
            return todo_settings.load_settings(strict=True)

    @app.put("/v1/settings/todo", status_code=204)
    def save_todo(settings: todo_settings.TodoSettings) -> None:
        with _operation():
            todo_settings.save_settings(settings)

    @app.put("/v1/settings/timeout", status_code=204)
    def save_timeout(payload: Timeout) -> None:
        with _operation():
            session_core.set_timeout_minutes(payload.minutes)

    @app.put("/v1/settings/margin-limits", status_code=204)
    def save_margins(payload: Margins) -> None:
        with _operation():
            save_margin_limits(MarginLimits(payload.red_below, payload.green_above))

    @app.get("/v1/settings/document-root")
    def root() -> DocumentRootSetting | None:
        with _operation():
            return load_root_setting()

    @app.put("/v1/settings/document-root", status_code=204)
    def change_root(payload: RootChange) -> None:
        setting = payload.setting
        with _operation():
            if (not setting.root_id.strip() or not setting.name.strip() or setting.name in (".", "..")
                    or PureWindowsPath(setting.name).name != setting.name or ":" in setting.name):
                raise ValueError("A document root needs an ID and a folder name, not a path.")
            with open_connection() as connection:
                begin_write(connection)
                existing = read_root_setting(connection)
                if existing != payload.expected or (existing and existing.root_id != setting.root_id):
                    raise HTTPException(409, {"error": "stale", "message": "Document folder changed. Refresh and retry."})
                write_root_setting(connection, setting)

    @app.get("/v1/settings/cpi")
    def cpi() -> dict[int, float]:
        with _operation(), open_connection() as connection:
            inflation.ensure_schema(connection)
            return inflation.read_cpi(connection)

    # On a server, the signed-in person is recorded rather than the name the PC sends.
    @app.post("/v1/settings/cpi/check")
    def check(payload: Check, request: Request) -> bool:
        with _operation():
            return inflation.claim_cpi_check(
                datetime.now(timezone.utc), manual=payload.manual,
                updated_by=server_routes.signed_in_name(request) or payload.updated_by,
            )

    @app.put("/v1/settings/cpi")
    def update(payload: AnnualUpdate, request: Request) -> dict[int, float]:
        with _operation():
            inflation.save_cpi_update(
                payload.values, updated_by=server_routes.signed_in_name(request) or payload.updated_by,
            )
            return cpi()

    @app.get("/v1/quote-history")
    def history(part_number: str) -> list[dict]:
        with _operation():
            return list_history(part_number)
