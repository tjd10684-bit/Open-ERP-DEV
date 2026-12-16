from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from uuid import UUID

from . import db
from .models import InspectionTool


def _print_tools(tools: list[InspectionTool], as_json: bool) -> None:
    if as_json:
        print(json.dumps([tool.to_dict() for tool in tools], indent=2, sort_keys=True))
        return

    if not tools:
        print("No inspection tools found.")
        return

    for tool in tools:
        serial = tool.serial_number or "no serial"
        due = tool.next_calibration_due_on.isoformat() if tool.next_calibration_due_on else "not set"
        print(f"{tool.id}  {tool.name} ({tool.category})  {serial}  calibration due: {due}  [{tool.status}]")


def _print_tool(tool: InspectionTool, as_json: bool) -> None:
    if as_json:
        print(json.dumps(tool.to_dict(), indent=2, sort_keys=True))
        return
    for name, value in tool.to_dict().items():
        print(f"{name.replace('_', ' ').title()}: {value if value is not None else '-'}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="inspection-tools", description="Manage a SQLite inspection-tool inventory.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser("init-db", help="Create the inspection-tool table and indexes")
    init_parser.set_defaults(handler=_handle_init_db)

    gui_parser = subparsers.add_parser("gui", help="Open the desktop inventory interface")
    gui_parser.set_defaults(handler=_handle_gui)

    list_parser = subparsers.add_parser("list", help="List inspection tools")
    list_parser.add_argument("--json", action="store_true", help="Print results as JSON")
    list_parser.set_defaults(handler=_handle_list)

    add_parser = subparsers.add_parser("add", help="Add an inspection tool")
    add_parser.add_argument("--name", required=True)
    add_parser.add_argument("--category", required=True)
    add_parser.add_argument("--manufacturer")
    add_parser.add_argument("--model")
    add_parser.add_argument("--serial-number")
    add_parser.add_argument("--asset-tag")
    add_parser.add_argument("--description")
    add_parser.add_argument("--calibration-interval-days", type=int)
    add_parser.add_argument("--last-calibrated-on", type=date.fromisoformat)
    add_parser.add_argument("--next-calibration-due-on", type=date.fromisoformat)
    add_parser.add_argument("--status", choices=("serviceable", "maintenance", "retired"), default="serviceable")
    add_parser.add_argument("--range-min", type=float)
    add_parser.add_argument("--range-max", type=float)
    add_parser.add_argument("--range-unit", choices=("mm", "in"))
    add_parser.add_argument("--json", action="store_true", help="Print the result as JSON")
    add_parser.set_defaults(handler=_handle_add)

    show_parser = subparsers.add_parser("show", help="Show an inspection tool by ID")
    show_parser.add_argument("id", type=UUID)
    show_parser.add_argument("--json", action="store_true", help="Print the result as JSON")
    show_parser.set_defaults(handler=_handle_show)

    return parser


def _handle_init_db(_args) -> int:
    path = db.get_database_path(allow_suite_default=False)
    if not isinstance(path, Path) or path.exists():
        with db.open_connection(allow_suite_default=False) as connection:
            db.initialize_schema(connection)
    else:
        path = db.create_database_file(path)
    print(f"Inspection-tool database schema is ready: {path}")
    return 0


def _handle_gui(_args) -> int:
    from .app import main as run_gui

    run_gui()
    return 0


def _handle_list(args) -> int:
    with db.open_connection(allow_suite_default=False) as connection:
        tools = db.list_tools(connection)
    _print_tools(tools, args.json)
    return 0


def _handle_add(args) -> int:
    if args.range_min is not None and args.range_unit is None:
        print("inspection-tools: --range-unit is required when a size range is provided.", file=sys.stderr)
        return 1

    values = {
        "name": args.name,
        "category": args.category,
        "manufacturer": args.manufacturer,
        "model": args.model,
        "serial_number": args.serial_number,
        "asset_tag": args.asset_tag,
        "description": args.description,
        "calibration_interval_days": args.calibration_interval_days,
        "last_calibrated_on": args.last_calibrated_on,
        "next_calibration_due_on": args.next_calibration_due_on,
        "status": args.status,
        "range_min": args.range_min,
        "range_max": args.range_max,
        "range_unit": args.range_unit if args.range_min is not None else None,
    }
    with db.open_connection(allow_suite_default=False) as connection:
        tool = db.add_tool(connection, values)
    _print_tool(tool, args.json)
    return 0


def _handle_show(args) -> int:
    with db.open_connection(allow_suite_default=False) as connection:
        tool = db.get_tool(connection, args.id)
    if tool is None:
        print(f"No inspection tool found with ID {args.id}.", file=sys.stderr)
        return 1
    _print_tool(tool, args.json)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except (RuntimeError, OSError, ValueError) as error:
        print(f"inspection-tools: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
