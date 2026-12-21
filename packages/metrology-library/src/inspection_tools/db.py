from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from importlib.resources import files
from pathlib import Path
from typing import Iterator
from uuid import UUID, uuid4

from qms_common import database as shared_database
from qms_common.database import Connection, DatabaseError, begin_write, table_columns, table_exists
from qms_common.database_targets import PostgreSQLTarget

from .models import CalibrationEvent, InspectionTool


_database_path: Path | PostgreSQLTarget | None = None


def configure_database(path: str | Path | PostgreSQLTarget | None) -> None:
    """Select Metrology's database; ``None`` falls back to METROLOGY_DATABASE_PATH or the suite's."""
    global _database_path
    if path is None or isinstance(path, PostgreSQLTarget):
        _database_path = path
    else:
        _database_path = Path(path).expanduser().resolve()


def get_database_path(*, allow_suite_default: bool = True) -> Path | PostgreSQLTarget:
    target = _database_path or os.environ.get("METROLOGY_DATABASE_PATH")
    if target is None or not str(target).strip():
        message = "No Metrology database is selected. Start Metrology_Main.py and choose a database."
        if not allow_suite_default:
            raise RuntimeError(message)
        try:
            target = shared_database.get_database_target()
        except (DatabaseError, OSError, RuntimeError) as error:
            raise RuntimeError(message) from error
    if isinstance(target, PostgreSQLTarget):
        return target
    return Path(target).expanduser().resolve()


@contextmanager
def open_connection(*, allow_suite_default: bool = True) -> Iterator[Connection]:
    with shared_database.open_connection(get_database_path(allow_suite_default=allow_suite_default)) as connection:
        yield connection


def initialize_schema(connection: Connection) -> None:
    if not connection.in_transaction:
        begin_write(connection)
    schema = files("inspection_tools").joinpath("schema.sql").read_text(encoding="utf-8")
    for statement in schema.split(";"):
        if statement.strip():
            connection.execute(statement)
    has_inventory_schema(connection)


def create_database_file(path: str | Path) -> Path:
    database_path = Path(path).expanduser().resolve()
    if database_path.exists():
        raise FileExistsError(f"Database file already exists: {database_path}")
    database_path.parent.mkdir(parents=True, exist_ok=True)
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(database_path)
        initialize_schema(connection)
        connection.commit()
    except sqlite3.Error as error:
        if connection is not None:
            connection.rollback()
        raise DatabaseError(str(error)) from error
    finally:
        if connection is not None:
            connection.close()
    return database_path


def validate_tool_values(values: dict[str, object]) -> None:
    range_min = values.get("range_min")
    range_max = values.get("range_max")
    if (range_min is None) != (range_max is None):
        raise ValueError("Provide both a Range Min and Range Max, or leave both blank.")
    if range_min is not None and range_max is not None and float(range_min) > float(range_max):
        raise ValueError("Range Min must be less than or equal to Range Max.")


def has_inventory_schema(connection: Connection) -> bool:
    if not table_exists(connection, "inspection_tools"):
        return False

    columns = table_columns(connection, "inspection_tools")
    required_columns = {
        "id",
        "name",
        "category",
        "manufacturer",
        "model",
        "serial_number",
        "asset_tag",
        "description",
        "calibration_interval_days",
        "last_calibrated_on",
        "next_calibration_due_on",
        "status",
        "created_at",
        "updated_at",
    }
    missing_columns = required_columns - columns
    if missing_columns:
        missing_list = ", ".join(sorted(missing_columns))
        raise DatabaseError(
            f"The inspection_tools table is incompatible; missing columns: {missing_list}."
        )

    # Older databases created before size-range tracking was added are still
    # compatible; add the missing columns instead of rejecting the file.
    migratable_columns = {
        "range_min": "REAL",
        "range_max": "REAL",
        "range_unit": "TEXT",
    }
    for column, column_type in migratable_columns.items():
        if column not in columns:
            connection.execute(
                f"ALTER TABLE inspection_tools ADD COLUMN {column} {column_type}"
            )

    # Older databases created before calibration history tracking was added
    # are still compatible; add the table instead of rejecting the file.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS calibration_events (
            id TEXT PRIMARY KEY,
            tool_id TEXT NOT NULL REFERENCES inspection_tools (id),
            performed_on TEXT NOT NULL,
            next_due_on TEXT,
            performed_by TEXT,
            certificate_number TEXT,
            offset_notes TEXT,
            notes TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    event_columns = table_columns(connection, "calibration_events")
    if "certificate_path" not in event_columns:
        connection.execute(
            "ALTER TABLE calibration_events ADD COLUMN certificate_path TEXT NOT NULL DEFAULT ''"
        )
    return True


def list_tools(connection: Connection) -> list[InspectionTool]:
    records = connection.execute(
        """
        SELECT id, name, category, manufacturer, model, serial_number, asset_tag,
               description, calibration_interval_days, last_calibrated_on,
               next_calibration_due_on, status, range_min, range_max, range_unit,
               created_at, updated_at
        FROM inspection_tools
        ORDER BY name, serial_number IS NULL, serial_number
        """
    ).fetchall()
    return [InspectionTool.from_record(dict(record)) for record in records]


def get_tool(connection: Connection, tool_id: UUID) -> InspectionTool | None:
    record = connection.execute(
        """
        SELECT id, name, category, manufacturer, model, serial_number, asset_tag,
               description, calibration_interval_days, last_calibrated_on,
               next_calibration_due_on, status, range_min, range_max, range_unit,
               created_at, updated_at
        FROM inspection_tools
        WHERE id = ?
        """,
        (str(tool_id),),
    ).fetchone()
    return InspectionTool.from_record(dict(record)) if record is not None else None


def find_tool_by_asset_tag(connection: Connection, asset_tag: str) -> InspectionTool | None:
    """Look up a current or previously assigned asset tag."""
    asset_tag = asset_tag.strip()
    if not asset_tag:
        return None
    records = connection.execute(
        """
        SELECT id, name, category, manufacturer, model, serial_number, asset_tag,
               description, calibration_interval_days, last_calibrated_on,
               next_calibration_due_on, status, range_min, range_max, range_unit,
               created_at, updated_at
        FROM inspection_tools
        WHERE LOWER(asset_tag) = LOWER(?)
        """,
        (asset_tag,),
    ).fetchall()
    if table_exists(connection, "metrology_tag_aliases"):
        records += connection.execute(
            "SELECT t.* FROM metrology_tag_aliases a JOIN inspection_tools t ON t.id=a.tool_id "
            "WHERE LOWER(a.tag)=LOWER(?)", (asset_tag,),
        ).fetchall()
    unique = {record["id"]: record for record in records}
    if len(unique) > 1:
        raise DatabaseError(f"Asset tag {asset_tag!r} is ambiguous.")
    return InspectionTool.from_record(dict(next(iter(unique.values())))) if unique else None


def add_tool(connection: Connection, values: dict[str, object]) -> InspectionTool:
    validate_tool_values(values)
    asset_tag = str(values.get("asset_tag") or "").strip()
    if asset_tag:
        if connection.execute(
            "SELECT 1 FROM inspection_tools WHERE LOWER(asset_tag)=LOWER(?)", (asset_tag,),
        ).fetchone():
            raise sqlite3.IntegrityError(f"Asset tag {asset_tag!r} is already assigned.")
        if table_exists(connection, "metrology_tag_aliases") and connection.execute(
            "SELECT 1 FROM metrology_tag_aliases WHERE LOWER(tag)=LOWER(?)", (asset_tag,),
        ).fetchone():
            raise sqlite3.IntegrityError(f"Asset tag {asset_tag!r} is reserved as a previous tag.")
    tool_id = uuid4()
    now = datetime.now(timezone.utc).isoformat()
    stored_values = {
        key: value.isoformat() if hasattr(value, "isoformat") else value
        for key, value in values.items()
    }
    connection.execute(
        """
        INSERT INTO inspection_tools (
            id, name, category, manufacturer, model, serial_number, asset_tag,
            description, calibration_interval_days, last_calibrated_on,
            next_calibration_due_on, status, range_min, range_max, range_unit,
            created_at, updated_at
        )
        VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        )
        """,
        (
            str(tool_id),
            stored_values["name"],
            stored_values["category"],
            stored_values["manufacturer"],
            stored_values["model"],
            stored_values["serial_number"],
            stored_values["asset_tag"],
            stored_values["description"],
            stored_values["calibration_interval_days"],
            stored_values["last_calibrated_on"],
            stored_values["next_calibration_due_on"],
            stored_values["status"],
            stored_values.get("range_min"),
            stored_values.get("range_max"),
            stored_values.get("range_unit"),
            now,
            now,
        ),
    )
    tool = get_tool(connection, tool_id)
    if tool is None:
        raise DatabaseError("The inspection tool was inserted but could not be read back.")
    return tool


def update_tool(connection: Connection, tool_id: UUID, values: dict[str, object]) -> InspectionTool:
    """Update a tool's editable details.

    The asset tag and calibration dates are intentionally left untouched here:
    the asset tag is assigned once, and calibration dates should only change
    through :func:`add_calibration_event` so the calibration history stays a
    complete, append-only audit trail.
    """
    validate_tool_values(values)
    now = datetime.now(timezone.utc).isoformat()
    stored_values = {
        key: value.isoformat() if hasattr(value, "isoformat") else value
        for key, value in values.items()
    }
    connection.execute(
        """
        UPDATE inspection_tools
        SET name = ?, category = ?, manufacturer = ?, model = ?, serial_number = ?,
            description = ?, calibration_interval_days = ?, status = ?,
            range_min = ?, range_max = ?, range_unit = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            stored_values["name"],
            stored_values["category"],
            stored_values["manufacturer"],
            stored_values["model"],
            stored_values["serial_number"],
            stored_values["description"],
            stored_values["calibration_interval_days"],
            stored_values["status"],
            stored_values.get("range_min"),
            stored_values.get("range_max"),
            stored_values.get("range_unit"),
            now,
            str(tool_id),
        ),
    )
    tool = get_tool(connection, tool_id)
    if tool is None:
        raise DatabaseError("The inspection tool was updated but could not be read back.")
    return tool


def add_calibration_event(
    connection: Connection, tool_id: UUID, values: dict[str, object]
) -> CalibrationEvent:
    """Record a new calibration/qualification round for a tool.

    Earlier events are never modified or deleted, so the full history remains
    available later (e.g. for an audit of a part made in the past). The
    tool's cached last-calibrated/next-due dates are refreshed to match this
    newest event so list views show current status at a glance.
    """
    certificate_path = str(values.get("certificate_path") or "")
    if certificate_path:
        from qms_common.document_store import to_absolute

        to_absolute(Path.cwd(), certificate_path)
        certificate_path = certificate_path.replace("\\", "/")
    event_id = uuid4()
    now = datetime.now(timezone.utc).isoformat()
    stored_values = {
        key: value.isoformat() if hasattr(value, "isoformat") else value
        for key, value in values.items()
    }
    connection.execute(
        """
        INSERT INTO calibration_events (
            id, tool_id, performed_on, next_due_on, performed_by,
            certificate_number, offset_notes, notes, created_at, certificate_path
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(event_id),
            str(tool_id),
            stored_values["performed_on"],
            stored_values.get("next_due_on"),
            stored_values.get("performed_by"),
            stored_values.get("certificate_number"),
            stored_values.get("offset_notes"),
            stored_values.get("notes"),
            now,
            certificate_path,
        ),
    )
    connection.execute(
        """
        UPDATE inspection_tools
        SET last_calibrated_on = ?, next_calibration_due_on = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            stored_values["performed_on"],
            stored_values.get("next_due_on"),
            now,
            str(tool_id),
        ),
    )
    event = get_calibration_event(connection, event_id)
    if event is None:
        raise DatabaseError("The calibration event was recorded but could not be read back.")
    return event


def get_calibration_event(connection: Connection, event_id: UUID) -> CalibrationEvent | None:
    record = connection.execute(
        """
        SELECT id, tool_id, performed_on, next_due_on, performed_by,
               certificate_number, offset_notes, notes, created_at, certificate_path
        FROM calibration_events
        WHERE id = ?
        """,
        (str(event_id),),
    ).fetchone()
    return CalibrationEvent.from_record(dict(record)) if record is not None else None


def list_calibration_events(connection: Connection, tool_id: UUID) -> list[CalibrationEvent]:
    """Return every calibration event for a tool, most recent first."""
    records = connection.execute(
        """
        SELECT id, tool_id, performed_on, next_due_on, performed_by,
               certificate_number, offset_notes, notes, created_at, certificate_path
        FROM calibration_events
        WHERE tool_id = ?
        ORDER BY performed_on DESC, created_at DESC
        """,
        (str(tool_id),),
    ).fetchall()
    return [CalibrationEvent.from_record(dict(record)) for record in records]


def set_calibration_certificate(
    connection: Connection, event_id: UUID, certificate_path: str
) -> CalibrationEvent:
    """Link a first certificate without editing any historical calibration details."""
    from qms_common.document_store import to_absolute

    if not certificate_path:
        raise ValueError("A certificate path is required.")
    # Validate root-relative syntax, including traversal/absolute paths, without root discovery.
    to_absolute(Path.cwd(), certificate_path)
    cursor = connection.execute(
        "UPDATE calibration_events SET certificate_path = ? WHERE id = ? AND certificate_path = ''",
        (certificate_path.replace("\\", "/"), str(event_id)),
    )
    if cursor.rowcount != 1:
        raise DatabaseError("The calibration event is missing or already has a certificate.")
    event = get_calibration_event(connection, event_id)
    if event is None:
        raise DatabaseError("The calibration certificate could not be read back.")
    return event
