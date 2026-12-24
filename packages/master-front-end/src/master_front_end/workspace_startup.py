"""Prepare local workspaces and start their private API."""

from collections.abc import Callable
import logging
from pathlib import Path

from customer_registry.persistence import ensure_schema as ensure_customer_schema
from employee_registry.persistence import ensure_schema as ensure_employee_schema
from erp_api.access import ensure_schema as ensure_access_schema
from expense_tracker.persistence import ensure_schema as ensure_expense_schema
from inspection_tools import db as metrology_db
from inspection_tools.asset_tags import ensure_schema as ensure_tag_schema
from inspection_tools.reference_data import ReferenceData
from invoicing.persistence import ensure_schema as ensure_invoicing_schema
from job_traveler.persistence import ensure_schema as ensure_job_schema
from material_certificates.persistence import ensure_schema as ensure_certificate_schema
from material_planner.persistence import ensure_schema as ensure_material_planner_schema
from part_builder.operation_rates import OperationRates
from po_builder.persistence import ensure_schema as ensure_po_schema
from qms_common.database import initialize_database, open_connection
from qms_common.inflation import ensure_schema as ensure_cpi_schema, refresh_cpi
from quote_builder.persistence import ensure_schema as ensure_quote_schema
from time_tracker.persistence import ensure_schema as ensure_time_schema
from tooling_library.persistence import ensure_schema as ensure_tooling_schema

from .example_dates import refresh_example_dates

logger = logging.getLogger("open_erp")


def prepare_database(database_path: Path) -> None:
    """Create or upgrade every module's tables before the window opens."""
    from erp_api.accounts import ensure_auth_schema

    with open_connection(database_path) as connection:
        metrology_db.initialize_schema(connection)
        metrology_db.has_inventory_schema(connection)
        initialize_database(connection)
    for ensure_schema in (
        ensure_employee_schema, ensure_time_schema, ensure_quote_schema, ensure_po_schema, ensure_job_schema,
        ensure_customer_schema, ensure_invoicing_schema, ensure_expense_schema, ensure_certificate_schema,
        ensure_material_planner_schema, ensure_tooling_schema, ensure_access_schema, ensure_cpi_schema,
        ensure_tag_schema, ensure_auth_schema,
    ):
        with open_connection(database_path) as connection:
            ensure_schema(connection)
    OperationRates().load()
    ReferenceData(database_path).load()
    refresh_example_dates(database_path)
    refresh_cpi(database_path, force=True)


class LocalApiStartupError(RuntimeError):
    """Loopback service unavailable before any preparation request was sent."""


def start_local_api(
    database_path: Path, *, prepare_workspace=None, progress: Callable[[str], None] | None = None,
):
    """Start the loopback API, prepare the workspace, and return (server, client)."""
    from erp_api.client import ApiClient, ApiError
    from erp_api.local import LocalApiServer

    prepare = prepare_database if prepare_workspace is None else prepare_workspace
    try:
        server = LocalApiServer(start_timeout=30, workspace_preparer=lambda: prepare(database_path))
    except (OSError, RuntimeError) as error:
        raise LocalApiStartupError(str(error)) from error
    try:
        client = ApiClient(server.base_url, server.token)
        try:
            health = client.health()
        except ApiError as error:
            if error.status is None and isinstance(error.__cause__, OSError):
                raise LocalApiStartupError(str(error)) from error
            raise
        if not isinstance(health, dict) or health.get("status") != "ok" \
                or health.get("api_version") != "1":
            raise RuntimeError("The local Open ERP API is not ready or is incompatible with this desktop.")
        if progress:
            progress("Preparing database tables")
        client.prepare_workspace(timeout=120)
        if progress:
            progress("Verifying workspace identity")
        identity = client.workspace()
        if identity["backend"] != "sqlite":
            raise RuntimeError("The selected local workspace is not using SQLite.")
    except BaseException:
        server.stop()
        raise
    logger.info("Prepared workspace %s", identity["workspace_id"])
    return server, client
