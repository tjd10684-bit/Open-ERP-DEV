"""Move a desktop (SQLite) Open ERP workspace to the server, or export an owner's copy.

Run ``check`` first: it does the whole move, checks it, then undoes it, so nothing is kept. ``move``
repeats every check and keeps the result. The SQLite file is only read, never changed.

Run check and move as the API account with the API stopped, before creating server accounts.
After copying the documents, use copy-sales for any Sales files beside the copied SQLite file.
Only after verifying the live server and its documents, run retire on the original desktop PC.
With the API stopped, owner-export makes an unencrypted copy on private storage without switching workspaces.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
from argparse import ArgumentParser
from pathlib import Path
from shutil import copytree

from customer_registry.sales_documents import SALES_CUSTOMER, SALES_FOLDER, sales_folder_tag
from qms_common.database import DatabaseError, get_database_target, initialize_database, open_connection
from qms_common.database_targets import PostgreSQLTarget
from qms_common.document_store import DocumentStoreError, file_sha256
from qms_common.workspace_move import MoveReport, SchemaStep, check_workspace_documents, move_workspace, retire_workspace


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

    from .access import ensure_schema as access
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
            f"  Moved SQLite SHA-256: {report.source_sha256}",
            "Next: keep the SQLite file as a backup, start the API, create the first server account,",
            "then check the records and documents on the server. Do not retire a training copy.",
        ]
    else:
        lines.append(f"Next: when the desktops have closed Open ERP, run: move {report.source}")
    return "\n".join(lines)


def _sales_tree(folder: Path) -> dict[Path, str]:
    """Relative names, empty directories and hashes of every regular file, including the hidden tags."""
    if not folder.is_dir() or folder.resolve() != folder:
        raise DocumentStoreError(f"Expected a Sales folder, not a missing or redirected path: {folder}")
    customers: set[str] = set()
    entries: dict[Path, str] = {}

    def visit(directory: Path) -> None:
        for child in directory.iterdir():
            key = child.relative_to(folder)
            if child.is_symlink() or child.resolve() != child:
                raise DocumentStoreError(f"Sales contains a redirected path: {key}")
            if child.is_dir():
                if directory == folder:
                    tag = sales_folder_tag(child)
                    if tag is None or tag.record_type != SALES_CUSTOMER:
                        raise DocumentStoreError(f"Missing or incorrect Sales customer tag in {key}.")
                    if tag.record_id in customers:
                        raise DocumentStoreError(f"Duplicate Sales customer tag in {key}.")
                    customers.add(tag.record_id)
                entries[key] = ""
                visit(child)
            elif child.is_file():
                entries[key] = file_sha256(child)
            else:
                raise DocumentStoreError(f"Not a regular Sales document: {key}")

    visit(folder)
    return entries


def copy_sales(database: Path, root: Path) -> str:
    """Verify an offline Sales transfer before making the new directory visible. Never merge trees."""
    database, root = database.expanduser().resolve(), root.expanduser().resolve()
    identity = check_workspace_documents(database, root)
    source, destination = database.parent / SALES_FOLDER, root / SALES_FOLDER
    if source in destination.parents or destination in source.parents:
        raise DocumentStoreError("The old and new Sales folders cannot be inside each other.")
    expected = _sales_tree(source)
    count = sum(bool(digest) for digest in expected.values())
    if any(path != destination and path.name.casefold() == SALES_FOLDER.casefold() for path in root.iterdir()):
        raise DocumentStoreError("Another folder differs from Sales only in capitalization. Check it before copying.")
    if os.path.lexists(destination):
        if _sales_tree(destination) != expected:
            raise DocumentStoreError("The destination Sales folder differs. Nothing was merged or overwritten.")
        return f"Already in place. Verified {count} Sales files including customer tags at {destination}."

    with tempfile.TemporaryDirectory(prefix=".open-erp-copy-", dir=root) as temp:
        staged = Path(temp) / SALES_FOLDER
        copytree(source, staged, symlinks=True)
        if _sales_tree(staged) != expected or _sales_tree(source) != expected:
            raise DocumentStoreError("Sales files changed or did not copy correctly. Check the source and try again.")
        if check_workspace_documents(database, root) != identity:
            raise DocumentStoreError("The workspace or document folder changed during the copy.")
        if os.path.lexists(destination):
            raise DocumentStoreError("The destination Sales folder appeared during the copy. Check it before retrying.")
        staged.rename(destination)
    return f"Copied and verified {count} Sales files including customer tags at {destination}. Originals kept."


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for action, text in (
        ("check", "Rehearse the move and check everything, then undo it."),
        ("move", "Move the workspace, checking everything again, and keep it."),
    ):
        command = actions.add_parser(action, help=text)
        command.add_argument("file", type=Path, help="The Open ERP .sqlite3 file copied from the desktops.")
    sales = actions.add_parser("copy-sales", help="Verify and copy legacy Sales documents without replacing files.")
    sales.add_argument("file", type=Path, help="Closed SQLite copy with the original Sales folder beside it.")
    sales.add_argument("--document-folder", type=Path, required=True, help="Matching destination document root.")
    export = actions.add_parser("owner-export", help="Copy current documents and rebuild a single-user workspace.")
    export.add_argument("folder", type=Path, help="New absolute folder on protected storage, outside the documents.")
    export.add_argument("--confirm", choices=["EXPORT"], required=True, help=(
        "Confirm the API is stopped and the owner authorizes an unencrypted copy including employee and finance data."
    ))
    retire = actions.add_parser("retire", help="Archive the old desktop workspace after verifying the live server.")
    retire.add_argument("file", type=Path, help="The original SQLite file on the desktop, not the server copy.")
    retire.add_argument("--document-folder", type=Path, required=True, help="Original folder containing the database.")
    retire.add_argument("--moved-sha256", required=True, help="SQLite SHA-256 printed by the completed move.")
    retire.add_argument("--confirm", choices=["RETIRE"], required=True, help="Confirm the server copy was verified.")
    args = parser.parse_args()
    if args.action == "owner-export":
        from .owner_export import export_workspace

        try:
            with open_connection(server_target()) as source:
                result = export_workspace(source, args.folder)
        except (OSError, RuntimeError, sqlite3.Error, ValueError) as error:
            parser.exit(1, f"Owner export failed: {error}\n")
        print(f"Copied {result.documents} current documents and indexed {result.part_numbers} part numbers.")
        print(f"Private, unencrypted copy: {args.folder / 'START HERE.html'}")
        if result.gaps:
            parser.exit(3, f"INCOMPLETE: {result.gaps} problems. Review {args.folder / 'INCOMPLETE.txt'}.\n")
        return
    if args.action == "copy-sales":
        try:
            print(copy_sales(args.file, args.document_folder))
        except (OSError, RuntimeError, sqlite3.Error) as error:
            raise SystemExit(f"Sales transfer failed. {error}") from error
        return
    if args.action == "retire":
        try:
            archive = retire_workspace(args.file, args.document_folder, moved_sha256=args.moved_sha256)
        except (OSError, RuntimeError, sqlite3.Error) as error:
            raise SystemExit(f"Retirement failed. {error}") from error
        print(f"Desktop workspace retired. Keep the archive at {archive}.")
        print("Let every PC finish syncing, make the old folder read-only and use Private Server.")
        return
    try:
        report = run(args.file, commit=args.action == "move")
    except (OSError, RuntimeError, sqlite3.Error) as error:
        raise SystemExit(f"Nothing was moved. {error}") from error
    print(describe(report))


if __name__ == "__main__":
    main()
