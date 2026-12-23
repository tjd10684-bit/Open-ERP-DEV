"""Move a desktop (SQLite) Open ERP workspace into this server's PostgreSQL database.

Run ``check`` first: it does the whole move, checks it, then undoes it, so nothing is kept. ``move``
repeats every check and keeps the result. The SQLite file is only read, never changed.

Run it as the account that runs the API (the connection saved with ``erp_api.server_database``),
with the API stopped, before anyone signs in to the server.
"""

from __future__ import annotations

import sqlite3
from argparse import ArgumentParser
from pathlib import Path

from qms_common.database import DatabaseError, get_database_target, initialize_database, open_connection
from qms_common.database_targets import PostgreSQLTarget
from qms_common.workspace_move import MoveReport, SchemaStep, move_workspace


def schema_steps() -> list[SchemaStep]:
    """Every Open ERP setup function, in the order the tables depend on each other."""
    from crystal_ball.persistence import ensure_schema as crystal_ball
    from customer_registry.persistence import ensure_schema as customers
    from employee_registry.persistence import ensure_schema as employees
    from expense_tracker.persistence import ensure_schema as expenses
    from finance.persistence import ensure_schema as finance
    from finance.reconciliation import ensure_schema as bank
    from inspection_tools import db as metrology
    from inspection_tools.asset_tags import ensure_schema as tags
    from inspection_tools.reference_data import ensure_schema as lookups
    from invoicing.persistence import ensure_schema as invoicing
    from job_traveler.persistence import ensure_schema as jobs
    from ledger.persistence import ensure_schema as ledger, ensure_source_mappings
    from master_front_end.access import ensure_schema as access
    from master_schedule.board_schema import ensure_board_schema, ensure_capacity_schema
    from master_schedule.persistence import ensure_schema as schedule
    from material_certificates.persistence import ensure_schema as certificates
    from material_planner.persistence import ensure_schema as planner
    from part_builder.persistence import ensure_schema as parts
    from po_builder.persistence import ensure_schema as orders
    from qms_common.company_profile import ensure_schema as company
    from qms_common.document_cleanup import ensure_schema as cleanup
    from qms_common.inflation import ensure_schema as cpi
    from qms_common.machines import ensure_schema as machines
    from qms_common.part_stock import ensure_part_stock_schema
    from qms_common.record_folders import ensure_schema as folders
    from quote_builder.persistence import ensure_schema as quotes
    from time_tracker.persistence import ensure_schema as time_tracker
    from tooling_library.churn_schema import ensure_churn_schema
    from tooling_library.persistence import ensure_schema as tooling

    from .accounts import ensure_auth_schema

    return [
        initialize_database, parts, employees, time_tracker, quotes, orders, jobs, customers, certificates,
        planner, tooling, ensure_churn_schema, invoicing, schedule, ensure_capacity_schema, ensure_board_schema,
        crystal_ball, expenses, finance, bank, ledger, ensure_source_mappings, metrology.initialize_schema,
        lookups, tags, folders, cleanup, company, access, cpi, machines, ensure_part_stock_schema,
        ensure_auth_schema,
    ]


def server_target() -> PostgreSQLTarget:
    target = get_database_target()
    if not isinstance(target, PostgreSQLTarget):
        raise DatabaseError(
            f"This account's Open ERP commands use the SQLite file {target}, not the server's PostgreSQL "
            "database. Save the server connection first, for example:\n"
            "  python -m erp_api.server_database save --peer --database open_erp --username openerp"
        )
    return target


def run(source: Path, *, commit: bool) -> MoveReport:
    target = server_target()
    print(f"Moving into {target.database} on {target.host}:{target.port} as {target.username}.")
    with open_connection(target) as connection:
        return move_workspace(
            source, connection, schema_steps(), commit=commit, progress=lambda step: print(f"  {step}..."),
        )


def describe(report: MoveReport) -> str:
    lines = [
        "Moved. The server now holds this workspace." if report.committed
        else "Rehearsal passed. Nothing was kept; the PostgreSQL database is as it was.",
        f"  From: {report.source}",
    ]
    if report.saved is not None:
        lines.append(f"  Last saved: {report.saved.saved_text} on {report.saved.machine or 'an unknown computer'}")
    filled = sum(1 for count in report.table_rows.values() if count)
    lines += [
        f"  Workspace ID: {report.workspace_id} (kept, so the document folders still match)",
        f"  Records: {report.rows:,} in {filled} tables ({len(report.table_rows)} tables in all), "
        "every value checked after copying",
        f"  Number counters set past the highest copied ID: {len(report.counters)}",
    ]
    if report.legacy:
        lines.append(f"  Kept from older versions: {', '.join(report.legacy)}")
    lines.append(f"  Took {report.seconds:.1f} s")
    if report.committed:
        lines += [
            "Next: keep the SQLite file as a backup, start the API, create the first server account,",
            "then check the records on the server before the shop stops using the desktop copy.",
        ]
    else:
        lines.append(f"Next: when the desktops have closed Open ERP, run: move {report.source}")
    return "\n".join(lines)


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for action, text in (
        ("check", "Rehearse the move and check everything, then undo it."),
        ("move", "Move the workspace, checking everything again, and keep it."),
    ):
        command = actions.add_parser(action, help=text)
        command.add_argument("file", type=Path, help="The Open ERP .sqlite3 file copied from the desktops.")
    args = parser.parse_args()
    try:
        report = run(args.file, commit=args.action == "move")
    except (RuntimeError, sqlite3.Error) as error:
        raise SystemExit(f"Nothing was moved. {error}") from error
    print(describe(report))


if __name__ == "__main__":
    main()
