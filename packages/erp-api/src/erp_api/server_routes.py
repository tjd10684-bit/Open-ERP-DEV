"""Which shared API routes a private server answers, and which screens may call each one.

Desktop (local) mode registers every route for its one signed-in person. Server mode registers the
same routes, then keeps only the ones listed in ``SERVER_ROUTES``; the rest answer 404 until their
screen has been checked on the server. Every kept route:

* needs a signed-in account whose business roles open at least one of the route's screens (403 otherwise);
* records each saved change in the server audit log, in the same transaction, as the person, the
  route (``"PUT /v1/customers/{entity_id}"``) and the record path (``"/v1/customers/<id>"``).
  If the audit record cannot be written, the change is not saved;
* answers accounts whose roles lack the prices permission (such as Shop Floor) with prices, costs and
  contact details blanked, as ``NO_PRICE_VIEWS`` says. Every route a price-free screen
  (``access.PRICE_FREE_SCREENS``) calls must be listed there, even when nothing needs hiding, so the
  server will not start if a new route is forgotten. Such an account is refused every other route,
  and an answer that cannot be blanked is replaced by an error instead of being sent whole.

``auth.require_role`` also refuses every change (anything but GET, HEAD and OPTIONS) to an account
whose roles lack the make-changes permission, such as the Auditor template.

Time Tracker routes also call ``own_employee``: an account sees and changes only the time of the
employee linked to it, unless its roles include everyone's time.

Finance records who closed or reopened a month as the signed-in person (``signed_in_name``), not the
name the PC sends, and only roles with Users & Permissions may reopen one, as on the desktop. Bank
statement files reach the server as uploads that it copies into its own document folder; the
reconciliation actions that only record a link to a file already copied there are refused on a server.

Shop-wide settings (idle timeout, margin colors, To Do settings, the CPI update) and Folder Cleanup
are for roles with Users & Permissions; every role reads the idle timeout. The CPI update records the
signed-in person as who updated it. Changing the document folder stays on the desktop: the server PC
sets up its folder (``server_pilot --document-folder``). Accounts and roles are managed through
``/v1/auth`` (Server Accounts) or on the server PC (``auth_admin``).

Routes registered before the shared ones (sign-in, setup, schedule and board, phone material tags,
and the document files in ``erp_api.files``, which check each path's area) make their own role
checks and audit records, so they are not listed here.
"""

from __future__ import annotations

import copy
import json
import logging
from collections.abc import Iterator
from types import UnionType
from typing import Annotated, Union, get_args, get_origin

from fastapi import FastAPI, HTTPException, Request
from fastapi.routing import APIRoute
from pydantic import BaseModel
from starlette.routing import BaseRoute
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from qms_common import commit_hooks

from . import access, accounts, audit, auth

logger = logging.getLogger(__name__)

CUSTOMERS, PART_BUILDER, QUOTES, ORDERS, JOBS, INVOICES, SCHEDULE = (
    "customer_registry", "part_builder", "quote_builder", "po_builder", "job_traveler", "invoicing",
    "master_schedule",
)
QUALITY, CERTS, METROLOGY, TIME, EMPLOYEES = (
    "inspection_front_end", "material_certificates", "metrology_library", "time_tracker", "employee_registry",
)
CRYSTAL_BALL, PLANNER, EXPENSES, FINANCE, TOOLING, SALES = (
    "crystal_ball", "material_planner", "expense_tracker", "finance", "tooling_library", "sales",
)
# The Schedule's Office parts (blankets, quote follow-ups, stock); Shop Floor sees the Schedule without them.
SCHEDULE_FULL = accounts.SCHEDULE_FULL_PERMISSION
# Users & Permissions holders' parts of a screen, such as Metrology's Asset Tag settings.
ADMIN = accounts.ADMIN_PERMISSION
ALL_EMPLOYEES = access.ALL_EMPLOYEES_PERMISSION
PRICE_FREE_SCREENS = access.PRICE_FREE_SCREENS
NEEDS_PRICES = "Your roles do not include prices, costs and contact details, which this screen needs on the server."

# Screens (desktop module ids) a server workspace opens. Add a screen once every route it calls is listed below.
SERVER_MODULES: frozenset[str] = frozenset({
    CUSTOMERS, PART_BUILDER, QUOTES, ORDERS, JOBS, INVOICES, SCHEDULE, QUALITY, CERTS, METROLOGY, TIME, EMPLOYEES,
    CRYSTAL_BALL, PLANNER, EXPENSES, FINANCE, TOOLING, SALES,
})


def _on(*screens: str) -> frozenset[str]:
    return frozenset(screens)


_FOLDER_SCREENS = (PART_BUILDER, QUOTES, ORDERS, JOBS, INVOICES, SCHEDULE)
_DOCUMENTS = _on(*_FOLDER_SCREENS)
_PO = "/v1/purchase-orders/{entity_id}"
_INVOICE = "/v1/invoices/{entity_id}"
_JOB = "/v1/jobs/{job_id}"
_JOB_LINE = "/v1/job-review/orders/{po_id}/lines/{line_id}"
_BLANKET = "/v1/master-schedule/blankets"
_CERT = "/v1/material-certificates"
_TOOL = "/v1/metrology/tools/{tool_id}"
_CALIBRATION = "/v1/metrology/calibrations/{event_id}"
_TAGS = "/v1/metrology/tag-settings"
_TIME = "/v1/time-sessions"
_PLAN = "/v1/material-plans"
_EXPENSE = "/v1/expenses"
_LEDGER = "/v1/finance/ledger"
_BANK = "/v1/finance/reconciliation"
_TOOLING = "/v1/tooling"

# (method, path template) -> screens whose users may call it. A route shared by screens lists each one.
SERVER_ROUTES: dict[tuple[str, str], frozenset[str]] = {
    # Contacts (TOOLING: supplier suggestions)
    ("GET", "/v1/customers"): _on(CUSTOMERS, PART_BUILDER, QUOTES, ORDERS, INVOICES, CERTS, TOOLING, SALES),
    ("POST", "/v1/customers"): _on(CUSTOMERS, QUOTES),
    ("GET", "/v1/customers/{entity_id}"): _on(CUSTOMERS),
    ("PUT", "/v1/customers/{entity_id}"): _on(CUSTOMERS, QUOTES),
    ("DELETE", "/v1/customers/{entity_id}"): _on(CUSTOMERS),
    ("GET", "/v1/customers/lookup"): _on(PART_BUILDER, QUOTES, ORDERS, JOBS, INVOICES, SCHEDULE),
    ("GET", "/v1/customers/for-record"): _on(QUOTES, INVOICES),
    # Part builds and their rates and tooling
    ("GET", "/v1/part-builds"): _on(PART_BUILDER, QUOTES, ORDERS, JOBS, INVOICES, QUALITY, PLANNER),
    ("GET", "/v1/part-builds/{entity_id}"): _on(
        PART_BUILDER, QUOTES, ORDERS, JOBS, INVOICES, SCHEDULE, QUALITY, PLANNER,
    ),
    ("POST", "/v1/part-builds"): _on(PART_BUILDER, QUOTES, INVOICES),
    ("PUT", "/v1/part-builds/{entity_id}"): _on(PART_BUILDER, INVOICES),
    ("PUT", "/v1/part-builds/{entity_id}/status"): _on(PART_BUILDER, QUOTES),
    ("GET", "/v1/part-builds/{entity_id}/deletion-check"): _on(PART_BUILDER),
    ("DELETE", "/v1/part-builds/{entity_id}"): _on(PART_BUILDER),
    ("GET", "/v1/part-builder/operation-rates"): _on(PART_BUILDER, QUOTES, INVOICES),
    ("PUT", "/v1/part-builder/operation-rates"): _on(PART_BUILDER, QUOTES),
    ("GET", "/v1/part-builder/work-centers"): _on(PART_BUILDER),
    ("GET", "/v1/tooling/churn-profiles"): _on(PART_BUILDER, TOOLING),
    ("GET", "/v1/tooling/items"): _on(PART_BUILDER, TOOLING),
    ("GET", "/v1/tooling/types"): _on(PART_BUILDER, TOOLING),
    # Quotes
    ("GET", "/v1/quotes"): _on(QUOTES, JOBS, INVOICES, SCHEDULE),
    ("POST", "/v1/quotes"): _on(QUOTES, INVOICES),
    ("GET", "/v1/quotes/{entity_id}"): _on(QUOTES, INVOICES),
    ("PUT", "/v1/quotes/{entity_id}"): _on(QUOTES, INVOICES),
    ("GET", "/v1/quotes/{entity_id}/follow-up"): _on(QUOTES, SCHEDULE_FULL),
    ("PUT", "/v1/quotes/{entity_id}/follow-up"): _on(QUOTES, SCHEDULE_FULL),
    ("DELETE", "/v1/quotes/{entity_id}/follow-up"): _on(QUOTES),
    ("POST", "/v1/quotes/{entity_id}/follow-up/sent"): _on(QUOTES),
    ("GET", "/v1/quotes/follow-ups"): _on(QUOTES, SCHEDULE_FULL),
    ("GET", "/v1/quotes/settings"): _on(QUOTES, INVOICES),
    ("PUT", "/v1/quotes/settings"): _on(QUOTES),
    ("GET", "/v1/quotes/line-price"): _on(QUOTES, ORDERS, INVOICES),
    ("GET", "/v1/quotes/latest-for-part"): _on(INVOICES),
    ("GET", "/v1/quote-history"): _on(QUOTES),
    ("GET", "/v1/crystal-ball/margin-limits"): _on(QUOTES),
    # Employees (QUOTES: the salesperson list)
    ("GET", "/v1/employees/choices"): _on(QUOTES, TIME),
    ("GET", "/v1/employees"): _on(EMPLOYEES),
    ("GET", "/v1/employees/{entity_id}"): _on(QUOTES, EMPLOYEES),
    ("PUT", "/v1/employees/{entity_id}"): _on(EMPLOYEES),
    # Purchase orders
    ("GET", "/v1/purchase-orders"): _on(ORDERS, INVOICES, PLANNER),
    ("POST", "/v1/purchase-orders"): _on(ORDERS),
    ("GET", "/v1/purchase-orders/newest"): _on(ORDERS, JOBS),
    ("POST", "/v1/purchase-orders/line-usage"): _on(ORDERS),
    ("GET", "/v1/purchase-orders/closed-line-ids"): _on(ORDERS, INVOICES, QUALITY),
    ("GET", _PO): _on(ORDERS, JOBS, INVOICES, SCHEDULE, QUALITY),
    ("PUT", _PO): _on(ORDERS),
    ("DELETE", _PO): _on(ORDERS),
    ("GET", _PO + "/actions"): _on(ORDERS),
    ("GET", _PO + "/deletion-check"): _on(ORDERS),
    ("POST", _PO + "/checked"): _on(ORDERS),
    ("POST", _PO + "/date-changes"): _on(ORDERS),
    ("GET", _PO + "/lines/{line_id}/date-changes"): _on(ORDERS),
    ("POST", _PO + "/lines/{line_id}/date-changes"): _on(ORDERS),
    ("POST", _PO + "/quantity-changes"): _on(ORDERS),
    ("GET", _PO + "/lines/{line_id}/quantity-changes"): _on(ORDERS),
    ("POST", _PO + "/lines/{line_id}/cancellation"): _on(ORDERS),
    # Invoices
    ("GET", "/v1/invoices"): _on(INVOICES),
    ("POST", "/v1/invoices"): _on(INVOICES),
    ("GET", "/v1/invoices/next-number"): _on(INVOICES),
    ("GET", "/v1/invoices/invoiced-quantity"): _on(INVOICES),
    ("POST", "/v1/invoices/invoiced-quantities"): _on(INVOICES),
    ("POST", "/v1/invoices/payments"): _on(INVOICES),
    ("GET", _INVOICE): _on(INVOICES),
    ("PUT", _INVOICE): _on(INVOICES),
    ("DELETE", _INVOICE): _on(INVOICES),
    ("GET", _INVOICE + "/closeout-rows"): _on(INVOICES),
    ("GET", _INVOICE + "/deletion-check"): _on(INVOICES),
    ("POST", _INVOICE + "/checked"): _on(INVOICES),
    ("PUT", _INVOICE + "/paid-date"): _on(INVOICES),
    # Job Builder
    ("GET", "/v1/job-review/orders"): _on(JOBS),
    ("GET", "/v1/job-review/orders/{po_id}"): _on(JOBS),
    ("POST", "/v1/job-review/orders/{po_id}/batch-preview"): _on(JOBS),
    ("POST", _JOB_LINE + "/preview"): _on(JOBS, QUALITY),
    ("POST", _JOB_LINE + "/save"): _on(JOBS),
    ("PUT", _JOB_LINE + "/build-link"): _on(JOBS),
    ("GET", _JOB): _on(JOBS, SCHEDULE, QUALITY),
    ("GET", _JOB + "/top-level"): _on(JOBS, INVOICES, QUALITY),
    ("GET", _JOB + "/children"): _on(JOBS),
    ("GET", _JOB + "/travelers"): _on(JOBS),
    ("GET", _JOB + "/purchased-requirements"): _on(JOBS),
    ("GET", "/v1/quality/orders/{po_id}/lines/{line_id}/version"): _on(JOBS, QUALITY),
    ("GET", "/v1/quality/travelers/{traveler_id}/current"): _on(JOBS, INVOICES, QUALITY),
    ("GET", "/v1/quality/po-lines"): _on(SCHEDULE, QUALITY),
    # Quality Builder's record lookups. Workbook and report routes check their own access.
    ("GET", "/v1/quality/orders/{po_id}/lines/{line_id}"): _on(QUALITY),
    ("GET", "/v1/metrology/asset-options"): _on(QUALITY),
    ("GET", "/v1/metrology/inspection-methods"): _on(QUALITY),
    ("POST", "/v1/metrology/asset-evidence"): _on(QUALITY),
    ("GET", "/v1/metrology/same-asset"): _on(QUALITY),
    # Material Certs (Quality Builder picks a certificate for a job; Material Planner one for a plan line)
    ("GET", _CERT): _on(CERTS, QUALITY, PLANNER),
    ("GET", _CERT + "/{entity_id}"): _on(CERTS, QUALITY, PLANNER),
    ("PUT", _CERT + "/{entity_id}"): _on(CERTS),
    ("POST", _CERT + "/register"): _on(CERTS),
    ("GET", "/v1/material-classes"): _on(CERTS, QUALITY),
    ("POST", "/v1/material-classes"): _on(CERTS),
    # Material Recall: Quality Builder records the certificate a job workbook names when it saves the job;
    # Material Planner lists every job that used a certificate and can re-read all the workbooks.
    ("GET", _CERT + "/{entity_id}/uses"): _on(PLANNER),
    ("PUT", "/v1/inspection-certificate-links"): _on(QUALITY),
    ("POST", "/v1/inspection-certificate-links/rebuild"): _on(PLANNER),
    # Metrology. Asset Tag settings are for the Admin role only, as on the desktop.
    ("GET", "/v1/metrology/lookup-lists"): _on(METROLOGY),
    ("GET", "/v1/metrology/tools"): _on(METROLOGY),
    ("POST", "/v1/metrology/tools"): _on(METROLOGY),
    ("GET", "/v1/metrology/tools/by-tag"): _on(METROLOGY),
    ("GET", _TOOL): _on(METROLOGY),
    ("PUT", _TOOL): _on(METROLOGY),
    ("GET", _TOOL + "/calibrations"): _on(METROLOGY),
    ("POST", _TOOL + "/calibrations"): _on(METROLOGY),
    ("GET", _CALIBRATION): _on(METROLOGY),
    ("PUT", _CALIBRATION + "/certificate"): _on(METROLOGY),
    ("GET", _TAGS): _on(ADMIN),
    ("GET", _TAGS + "/preview"): _on(ADMIN),
    ("PUT", _TAGS + "/prefix"): _on(ADMIN),
    ("GET", "/v1/metrology/type-codes"): _on(ADMIN),
    ("PUT", "/v1/metrology/type-codes"): _on(ADMIN),
    ("POST", "/v1/metrology/retag-legacy"): _on(ADMIN),
    # Time Tracker: each route also limits the account to its own time (own_employee). The plain PUT,
    # an unchecked overwrite, is left out; the screen saves through /checked.
    ("GET", _TIME): _on(TIME),
    ("GET", _TIME + "/{entity_id}"): _on(TIME),
    ("POST", _TIME + "/{entity_id}/checked"): _on(TIME),
    ("DELETE", _TIME + "/{entity_id}"): _on(TIME),
    # The Schedule's Office parts
    ("GET", _BLANKET + "/{po_id}/closeout"): _on(SCHEDULE_FULL),
    ("GET", _BLANKET + "/{po_id}/closeout/preview"): _on(SCHEDULE_FULL),
    ("POST", _BLANKET + "/{po_id}/closeout"): _on(SCHEDULE_FULL),
    ("GET", _BLANKET + "/temporary-traveler"): _on(SCHEDULE_FULL),
    # Quality Builder reads stock counts for its production counts, as on the desktop.
    ("GET", "/v1/crystal-ball/stock"): _on(SCHEDULE_FULL, QUALITY),
    # Crystal Ball. The server makes the pricing report folder; the PC writes the report into it.
    ("GET", "/v1/crystal-ball/parts"): _on(CRYSTAL_BALL),
    ("PUT", "/v1/crystal-ball/part-info"): _on(CRYSTAL_BALL),
    ("PUT", "/v1/crystal-ball/stock"): _on(CRYSTAL_BALL),  # Job Builder offers Update Stock with Crystal Ball.
    ("PUT", "/v1/crystal-ball/history"): _on(CRYSTAL_BALL),
    ("DELETE", "/v1/crystal-ball/history"): _on(CRYSTAL_BALL),
    ("GET", "/v1/crystal-ball/revision-usage"): _on(CRYSTAL_BALL),
    ("POST", "/v1/crystal-ball/revisions/combine"): _on(CRYSTAL_BALL),
    ("GET", "/v1/crystal-ball/pricing-analysis"): _on(CRYSTAL_BALL),
    ("GET", "/v1/crystal-ball/stock-label-settings"): _on(CRYSTAL_BALL),
    ("POST", "/v1/crystal-ball/pricing-folder"): _on(CRYSTAL_BALL),
    # Inflation figures for Crystal Ball and Quote history. The Admin role updates them: the PC downloads
    # the published figures and sends them, and the server records the signed-in person.
    ("GET", "/v1/settings/cpi"): _on(CRYSTAL_BALL, QUOTES),
    ("POST", "/v1/settings/cpi/check"): _on(ADMIN),
    ("PUT", "/v1/settings/cpi"): _on(ADMIN),
    # Material Planner
    ("GET", _PLAN): _on(PLANNER),
    ("GET", _PLAN + "/material-suggestions"): _on(PLANNER),
    ("GET", _PLAN + "/remembered-material"): _on(PLANNER),
    ("GET", _PLAN + "/purchase-orders/{order_id}/lines"): _on(PLANNER),
    ("GET", _PLAN + "/{entity_id}"): _on(PLANNER),
    ("PUT", _PLAN + "/{entity_id}"): _on(PLANNER),
    ("DELETE", _PLAN + "/{entity_id}"): _on(PLANNER),
    # Expense Tracker; Finance also opens and adds purchases. Qt uses the file routes for receipts.
    ("GET", _EXPENSE + "/purchases"): _on(EXPENSES, FINANCE),
    ("PUT", _EXPENSE + "/purchases"): _on(EXPENSES, FINANCE),
    ("POST", _EXPENSE + "/purchases/duplicate-references"): _on(EXPENSES, FINANCE),
    ("GET", _EXPENSE + "/purchases/{entity_id}"): _on(EXPENSES, FINANCE),
    ("GET", _EXPENSE + "/supplier-choices"): _on(EXPENSES, FINANCE),
    ("POST", _EXPENSE + "/supplier-choices/resolve"): _on(EXPENSES, FINANCE),
    ("GET", _EXPENSE + "/references/{kind}"): _on(EXPENSES, FINANCE),
    ("PUT", _EXPENSE + "/references/{kind}"): _on(EXPENSES, FINANCE),
    ("GET", "/v1/finance/document-root"): _on(EXPENSES, FINANCE),
    # Finance
    ("GET", "/v1/finance/data"): _on(FINANCE),
    ("GET", "/v1/finance/tax-report"): _on(FINANCE),
    ("PUT", "/v1/finance/tax-mapping"): _on(FINANCE),
    ("GET", "/v1/finance/scenarios"): _on(FINANCE),
    ("GET", "/v1/finance/scenarios/{entity_id}"): _on(FINANCE),
    ("PUT", "/v1/finance/scenarios"): _on(FINANCE),
    ("GET", _LEDGER + "/report-accounts"): _on(FINANCE),
    ("GET", _LEDGER + "/report"): _on(FINANCE),
    ("GET", _LEDGER + "/accounts"): _on(FINANCE),
    ("POST", _LEDGER + "/journals"): _on(FINANCE),
    ("POST", _LEDGER + "/journals/{entry_id}/reverse"): _on(FINANCE),
    ("GET", _LEDGER + "/cash-postings"): _on(FINANCE),
    ("POST", _LEDGER + "/cash-postings"): _on(FINANCE),
    ("GET", _LEDGER + "/opening-accounts"): _on(FINANCE),
    ("POST", _LEDGER + "/opening-accounts"): _on(FINANCE),
    ("GET", _LEDGER + "/opening-balances"): _on(FINANCE),
    ("POST", _LEDGER + "/opening-balances/preview"): _on(FINANCE),
    ("POST", _LEDGER + "/opening-balances"): _on(FINANCE),
    ("GET", _LEDGER + "/periods/{year}/{month}"): _on(FINANCE),
    ("POST", _LEDGER + "/periods/{year}/{month}/close"): _on(FINANCE),
    ("POST", _LEDGER + "/periods/{starts}/reopen"): _on(ADMIN),
    ("POST", _BANK + "/action"): _on(FINANCE),
    ("POST", _BANK + "/import"): _on(FINANCE),
    ("POST", _BANK + "/attach-files"): _on(FINANCE),
    # Tooling Library. The PC reads a Fusion library file and sends its tools as data.
    ("GET", _TOOLING + "/assemblies"): _on(TOOLING),
    ("PUT", _TOOLING + "/assemblies/{entity_id}"): _on(TOOLING),
    ("DELETE", _TOOLING + "/assemblies/{entity_id}"): _on(TOOLING),
    ("PUT", _TOOLING + "/items/{entity_id}"): _on(TOOLING),
    ("DELETE", _TOOLING + "/items/{entity_id}"): _on(TOOLING),
    ("GET", _TOOLING + "/usage"): _on(TOOLING),
    ("GET", _TOOLING + "/machines"): _on(TOOLING),
    ("GET", _TOOLING + "/machines/by-name"): _on(TOOLING),
    ("POST", _TOOLING + "/types"): _on(TOOLING),
    ("PUT", _TOOLING + "/types/{old_name:path}"): _on(TOOLING),
    ("DELETE", _TOOLING + "/types/{name:path}"): _on(TOOLING),
    ("GET", _TOOLING + "/series"): _on(TOOLING),
    ("POST", _TOOLING + "/series"): _on(TOOLING),
    ("PUT", _TOOLING + "/series"): _on(TOOLING),
    ("DELETE", _TOOLING + "/series"): _on(TOOLING),
    ("PUT", _TOOLING + "/churn-profiles/{entity_id}"): _on(TOOLING),
    ("DELETE", _TOOLING + "/churn-profiles/{entity_id}"): _on(TOOLING),
    ("POST", _TOOLING + "/fusion-import/preview"): _on(TOOLING),
    ("POST", _TOOLING + "/fusion-import/apply"): _on(TOOLING),
    # Document folders (Crystal Ball, Material Planner and Tooling Library write their reports into it)
    ("GET", "/v1/settings/document-root"): _on(
        *_FOLDER_SCREENS, QUALITY, CERTS, EMPLOYEES, CRYSTAL_BALL, PLANNER, TOOLING,
    ),
    ("GET", "/v1/documents/jobs"): _DOCUMENTS,
    ("GET", "/v1/documents/folder"): _on(*_FOLDER_SCREENS, QUALITY, EMPLOYEES),
    ("PUT", "/v1/documents/folder"): _on(*_FOLDER_SCREENS, EMPLOYEES),
    ("PUT", "/v1/documents/move"): _DOCUMENTS,
    # Folder Cleanup and its monthly reminder. The PC checks and changes the folders it can see.
    ("GET", "/v1/documents/reminder"): _on(ADMIN),
    ("PUT", "/v1/documents/reminder"): _on(ADMIN),
    ("GET", "/v1/documents/cleanup"): _on(ADMIN),
    ("POST", "/v1/documents/cleanup/check"): _on(ADMIN),
    ("PUT", "/v1/documents/cleanup/deleted"): _on(ADMIN),
    ("PUT", "/v1/documents/cleanup/renamed"): _on(ADMIN),
    # Setup registers the idle timeout read for business roles and IT-only accounts.
    # Only the Admin role changes these settings.
    ("PUT", "/v1/settings/timeout"): _on(ADMIN),
    ("GET", "/v1/settings/todo"): _on(SCHEDULE),
    ("PUT", "/v1/settings/todo"): _on(ADMIN),
    ("PUT", "/v1/settings/margin-limits"): _on(ADMIN),
}

# What a role without prices sees of each route a price-free screen calls:
# field path -> the value sent instead of the real one.
# "order.line_items[].unit_price" is the unit_price of every item in the order's line_items list.
_ORDER_PRICES: dict[str, object] = {"line_items[].unit_price": None}
_BUILD_COSTS: dict[str, object] = {
    "operation_lines[].line_charge": "0",
    "expense_lines[].cost": "0",
    "expense_lines[].cost_per_package": "0",
    "expense_lines[].cost_per_container": "0",
    "tooling_churn[].lines[].unit_cost": None,
}
_CONTACT_DETAILS: dict[str, object] = {
    **dict.fromkeys(("street_address", "city", "state", "zip_code", "phone", "email", "default_terms"), ""),
    "contacts": [],
}


def _under(field: str, view: dict[str, object]) -> dict[str, object]:
    return {f"{field}.{path}": blank for path, blank in view.items()}


NO_PRICE_VIEWS: dict[tuple[str, str], dict[str, object]] = {
    ("GET", "/v1/customers/lookup"): _CONTACT_DETAILS,
    ("GET", "/v1/part-builds/{entity_id}"): _BUILD_COSTS,
    ("GET", _PO): _ORDER_PRICES,
    ("GET", "/v1/job-review/orders/{po_id}"): _under("order", _ORDER_PRICES),
    ("POST", "/v1/job-review/orders/{po_id}/batch-preview"): _under("order", _ORDER_PRICES),
    ("POST", _JOB_LINE + "/preview"): {**_under("order", _ORDER_PRICES), **_under("build", _BUILD_COSTS)},
    ("GET", "/v1/quality/orders/{po_id}/lines/{line_id}"): _ORDER_PRICES,
    # Checked: nothing to hide.
    **{key: {} for key in (
        ("GET", "/v1/part-builds"),
        ("GET", "/v1/quotes"),
        ("GET", "/v1/purchase-orders/newest"),
        ("GET", "/v1/job-review/orders"),
        ("POST", _JOB_LINE + "/save"),
        ("PUT", _JOB_LINE + "/build-link"),
        ("GET", _JOB),
        ("GET", _JOB + "/top-level"),
        ("GET", _JOB + "/children"),
        ("GET", _JOB + "/travelers"),
        ("GET", _JOB + "/purchased-requirements"),
        ("GET", "/v1/quality/orders/{po_id}/lines/{line_id}/version"),
        ("GET", "/v1/quality/travelers/{traveler_id}/current"),
        ("GET", "/v1/quality/po-lines"),
        ("GET", "/v1/purchase-orders/closed-line-ids"),
        ("GET", "/v1/crystal-ball/stock"),
        ("GET", "/v1/metrology/asset-options"),
        ("GET", "/v1/metrology/inspection-methods"),
        ("POST", "/v1/metrology/asset-evidence"),
        ("GET", "/v1/metrology/same-asset"),
        ("GET", _CERT),
        ("GET", _CERT + "/{entity_id}"),
        ("GET", "/v1/material-classes"),
        ("PUT", "/v1/inspection-certificate-links"),
        ("GET", "/v1/employees/choices"),
        ("GET", _TIME),
        ("GET", _TIME + "/{entity_id}"),
        ("POST", _TIME + "/{entity_id}/checked"),
        ("DELETE", _TIME + "/{entity_id}"),
        ("GET", "/v1/settings/document-root"),
        ("GET", "/v1/documents/jobs"),
        ("GET", "/v1/documents/folder"),
        ("PUT", "/v1/documents/folder"),
        ("PUT", "/v1/documents/move"),
        ("GET", "/v1/settings/todo"),
    )},
}

_VIEW_STATE = "server_route_view"


def can_open_screen(role: accounts.AccessRole, screen: str) -> bool:
    """Screen access for the sidebar and documents, which cannot be redacted like JSON responses."""
    return role.allows(screen) and (role.sees_prices or screen in PRICE_FREE_SCREENS)


def modules_for(role: accounts.AccessRole | None, employee_id: str | None) -> list[str]:
    """The screens this account can open on the server, for the client's sidebar.

    Without the prices permission only the price-free screens open. Time Tracker also needs a linked
    employee, unless the account sees everyone's time."""
    if role is None:
        return []
    return sorted(
        module for module in SERVER_MODULES
        if can_open_screen(role, module)
        and (module != TIME or employee_id or role.allows(ALL_EMPLOYEES))
    )


def own_employee(request: Request) -> str | None:
    """The employee whose time this request may read and change, or None for everyone's.

    Desktop mode and accounts with the everyone's-time permission see everyone's time. Any other
    server account sees only the employee linked to it (``auth_admin --employee``), as the desktop
    locks Time Tracker to the signed-in employee.
    """
    session = getattr(request.state, "user_session", None)
    if session is None or (session.role is not None and session.role.allows(ALL_EMPLOYEES)):
        return None
    if not session.account.employee_id:
        raise HTTPException(
            403, "Link this account to an employee on the server PC before using Time Tracker.",
        )
    return session.account.employee_id


def signed_in_name(request: Request) -> str | None:
    """Who a server request comes from: the linked employee's name, else the username; None on the desktop.

    Records that name a person, such as a closed Finance month, use this instead of a name the PC sends.
    """
    session = getattr(request.state, "user_session", None)
    if session is None:
        return None
    return accounts.employee_name(session.account.employee_id) or session.account.username


def _api_routes(routes: list[BaseRoute]) -> Iterator[APIRoute]:
    """The API routes, including those of routers added with include_router, which FastAPI keeps nested."""
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        elif (nested := getattr(route, "original_router", None)) is not None:
            yield from _api_routes(nested.routes)


def install(app: FastAPI, self_managed: list[BaseRoute]) -> None:
    """Keep the server's own routes plus the listed shared routes, and remember each one's screens and view."""
    own = {id(route) for route in self_managed}
    own_keys = {(method, route.path) for route in _api_routes(self_managed) for method in route.methods}
    listed: dict[tuple[str, str], APIRoute] = {}
    rules: dict[int, frozenset[str]] = {}
    kept: list[BaseRoute] = []
    for route in app.router.routes:
        if id(route) in own:
            kept.append(route)
            continue
        if not isinstance(route, APIRoute):
            continue
        keys = {(method, route.path) for method in route.methods}
        screens = {SERVER_ROUTES[key] for key in keys if key in SERVER_ROUTES}
        if not screens:
            continue
        if len(screens) > 1 or not keys <= SERVER_ROUTES.keys():
            raise ValueError(f"List every method of {route.path} for the server with the same screens.")
        if keys & own_keys or keys & listed.keys():
            raise ValueError(f"{route.path} is already answered by another server route.")
        listed.update(dict.fromkeys(keys, route))
        rules[id(route)] = screens.pop()
        kept.append(route)
    unknown = SERVER_ROUTES.keys() - listed.keys()
    if unknown:
        raise ValueError(f"Server route list names routes that do not exist: {sorted(unknown)}")
    reachable = {key for key, screens in SERVER_ROUTES.items() if screens & PRICE_FREE_SCREENS}
    if reachable - NO_PRICE_VIEWS.keys():
        raise ValueError(
            "Say what a role without prices may see of these server routes in NO_PRICE_VIEWS: "
            f"{sorted(reachable - NO_PRICE_VIEWS.keys())}"
        )
    if NO_PRICE_VIEWS.keys() - reachable:
        raise ValueError(
            "NO_PRICE_VIEWS lists routes no price-free screen calls: "
            f"{sorted(NO_PRICE_VIEWS.keys() - reachable)}"
        )
    views: dict[int, dict[str, object]] = {}
    for key, view in NO_PRICE_VIEWS.items():
        if view:
            _check_view(listed[key], view)
        views[id(listed[key])] = view
    app.router.routes[:] = kept
    app.state.server_route_rules = rules
    app.state.server_route_views = views
    app.add_middleware(NoPriceViews)


def _unwrap(annotation: object) -> object:
    """The type inside Annotated[...] and Optional[...]."""
    while True:
        origin = get_origin(annotation)
        if origin is Annotated:
            annotation = get_args(annotation)[0]
        elif origin is Union or origin is UnionType:
            options = [option for option in get_args(annotation) if option is not type(None)]
            if len(options) != 1:
                return annotation
            annotation = options[0]
        else:
            return annotation


def _check_view(route: APIRoute, view: dict[str, object]) -> None:
    """Each field path must name fields of the route's response model, so a typo cannot hide nothing."""
    for path in view:
        names = path.split(".")
        if not all(name.removesuffix("[]") for name in names) or names[-1].endswith("[]"):
            raise ValueError(f"No-price view of {route.path} has a malformed field path: {path}")
        annotation = route.response_model
        for depth, name in enumerate(names):
            model = _unwrap(annotation)
            if not (isinstance(model, type) and issubclass(model, BaseModel)):
                if depth == 0:
                    raise ValueError(f"No-price view of {route.path} needs a response model to check {path}.")
                break  # Free-form data below here; NoPriceViews still refuses an answer that lacks the field.
            field = model.model_fields.get(name.removesuffix("[]"))
            if field is None:
                raise ValueError(f"No-price view of {route.path} names an unknown field: {path}")
            annotation = field.annotation
            if name.endswith("[]"):
                annotation = _unwrap(annotation)
                if get_origin(annotation) is not list:
                    raise ValueError(f"No-price view of {route.path} treats a non-list as a list: {path}")
                annotation = get_args(annotation)[0]


async def gate(request: Request) -> None:
    """Server-wide dependency, run after sign-in: role check, automatic audit and no-price view.

    It is async on purpose: the commit hook set here must reach the endpoint, and FastAPI runs sync
    dependencies in a copied context that is thrown away.
    """
    commit_hooks.set_commit_hook(None)
    route = request.scope.get("route")
    screens = getattr(request.app.state, "server_route_rules", {}).get(id(route))
    if screens is None:
        return
    role = auth.require_role(request)
    if not any(role.allows(screen) for screen in screens):
        raise HTTPException(403, "Your business role cannot use this screen on the server.")
    if not role.sees_prices:
        # Fail closed: a route nobody has checked for prices is refused, not answered whole.
        view = getattr(request.app.state, "server_route_views", {}).get(id(route))
        if view is None:
            raise HTTPException(403, NEEDS_PRICES)
        if view:
            setattr(request.state, _VIEW_STATE, view)
    commit_hooks.set_commit_hook(
        audit.business_before_commit(request, role, f"{request.method} {route.path}", [request.url.path]),
    )


class _ViewMismatch(Exception):
    """The answer lacks a field its no-price view hides."""


def _blank(value: object, names: list[str], blank: object) -> None:
    if value is None:
        return
    key = names[0].removesuffix("[]")
    if not isinstance(value, dict) or key not in value:
        raise _ViewMismatch(key)
    if len(names) == 1:
        value[key] = copy.deepcopy(blank)
    elif names[0].endswith("[]"):
        if value[key] is not None and not isinstance(value[key], list):
            raise _ViewMismatch(key)
        for item in value[key] or ():
            _blank(item, names[1:], blank)
    else:
        _blank(value[key], names[1:], blank)


def blanked(body: bytes, view: dict[str, object]) -> bytes:
    """The JSON answer with each field in the view replaced; raises ValueError if one is missing."""
    data = json.loads(body)
    try:
        for path, blank in view.items():
            _blank(data, path.split("."), blank)
    except _ViewMismatch as error:
        raise ValueError(f"The answer has no {error} field.") from error
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


class NoPriceViews:
    """Blanks the answer to an account without prices as the gate's view says, before it leaves the server.

    An answer that cannot be blanked becomes a 500 error rather than being sent whole.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Set before the route runs, so the gate's request.state writes land in this same dict.
        state = scope.setdefault("state", {})
        start: Message | None = None
        body = bytearray()

        async def send_blanked(message: Message) -> None:
            nonlocal start
            if message["type"] == "http.response.start":
                if state.get(_VIEW_STATE) is None or not 200 <= message["status"] < 300:
                    await send(message)
                else:
                    start = message
                return
            if start is None or message["type"] != "http.response.body":
                await send(message)
                return
            body.extend(message.get("body", b""))
            if message.get("more_body", False):
                return
            if not body:
                await send(start)
                await send(message)
                return
            headers = [(name, value) for name, value in start["headers"] if name.lower() != b"content-length"]
            try:
                content = blanked(bytes(body), state[_VIEW_STATE])
            except ValueError:
                logger.exception(
                    "Could not blank %s %s for a role without prices; sent an error instead",
                    scope["method"], scope["path"],
                )
                content = b'{"detail":"The server could not prepare this answer for your role."}'
                start = {**start, "status": 500}
                headers = [(name, value) for name, value in headers if name.lower() != b"content-type"]
                headers.append((b"content-type", b"application/json"))
            headers.append((b"content-length", str(len(content)).encode("ascii")))
            await send({**start, "headers": headers})
            await send({"type": "http.response.body", "body": content})

        await self.app(scope, receive, send_blanked)
