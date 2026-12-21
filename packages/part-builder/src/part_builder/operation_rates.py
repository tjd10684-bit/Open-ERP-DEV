from __future__ import annotations

import json
import math
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from qms_common.database import (
    Connection,
    DatabaseError,
    begin_write,
    initialize_database,
    open_connection,
    run_script,
    schema_setup,
    table_columns,
    table_exists,
)

# Neutral starting values for a new database; each shop sets its own in Manage Operation Rates.
# Every Op Type's "Cost $/Hr" is ``shop rate * <that op's Shop Rate Ratio>``, and "Cost $/Min"
# is that divided by 60.
DEFAULT_SHOP_RATE_PER_HOUR = 100.0

# The Op Type whose Service Markup applies to Additional Expenses lines entered as a
# "purchased component" (see ``part_model.ExpenseLine``) - marking up a vendor's package
# invoice to the amount actually charged, the same way the workbook's PURCHASE COMPONENT
# block looks up its markup by Op Type rather than hard-coding it.
PURCHASE_COMPONENT_OP_TYPE = "Purchase Component"
PURCHASE_STOCK_OP_TYPE = "Purchase Stock"
SUB_COMPONENT_OP_TYPE = "Sub Component"

WORK_CENTER_TYPES = ("Material", "Saw", "Lathe", "Mill", "Outsource", "Inspection")


def default_work_center(op_type: str) -> str:
    name = op_type.strip().casefold()
    if name in ("purchase stock", "purchase component"):
        return "Material"
    if name in ("saw", "saw cut"):
        return "Saw"
    if name in ("turn", "lathe"):
        return "Lathe"
    if name == "mill":
        return "Mill"
    if name in ("inspect", "inspection"):
        return "Inspection"
    if name.startswith(("finish -", "finishing -", "outsource -")):
        return "Outsource"
    return ""


def validate_work_center(value: str) -> str:
    if (not isinstance(value, str) or value != value.strip() or len(value) > 40
            or value.casefold() in ("new", "delivered", "not started", "complete", "shipped", "invoiced")
            or any(ord(char) < 32 for char in value)):
        raise ValueError("Work center must be blank or a work-center type of at most 40 characters, not a status.")
    return value


def default_routing_minutes(op_type: str, work_center: str = "") -> float:
    name = op_type.strip().casefold()
    inspection = (work_center.casefold() == "inspection" or default_work_center(op_type) == "Inspection"
                  or name.startswith("inspection -"))
    return 1.0 if inspection and name != "material certs" else 0.0


def validate_routing_minutes(value: object) -> float:
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        raise ValueError("Default routing minutes must be finite and non-negative.")
    try:
        minutes = float(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("Default routing minutes must be finite and non-negative.") from error
    if not math.isfinite(minutes) or minutes < 0:
        raise ValueError("Default routing minutes must be finite and non-negative.")
    return minutes


def work_center_choices() -> tuple[str, ...]:
    with open_connection() as connection:
        exists = table_exists(connection, "shop_board_stages")
        if exists:
            return tuple(row[0] for row in connection.execute(
                """SELECT name FROM shop_board_stages
                   WHERE name NOT IN ('New','Delivered','Not Started','Complete','Shipped','Invoiced')
                   ORDER BY position"""
            ))
    return WORK_CENTER_TYPES


DEFAULT_OPERATIONS: tuple[dict[str, object], ...] = (
    {"name": "Saw Cut", "value_add": True, "shop_rate_ratio": 0.7, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Turn", "value_add": True, "shop_rate_ratio": 1.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Mill", "value_add": True, "shop_rate_ratio": 1.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Bending", "value_add": True, "shop_rate_ratio": 1.2, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Welding", "value_add": True, "shop_rate_ratio": 1.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Tumble", "value_add": True, "shop_rate_ratio": 0.7, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Hand Work", "value_add": True, "shop_rate_ratio": 1.2, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Stamping", "value_add": True, "shop_rate_ratio": 1.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Purchase Stock", "value_add": False, "shop_rate_ratio": 0.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": PURCHASE_COMPONENT_OP_TYPE, "value_add": False, "shop_rate_ratio": 0.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": SUB_COMPONENT_OP_TYPE, "value_add": False, "shop_rate_ratio": 0.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.0, "is_service": False},
    {"name": "Amortize - Tooling", "value_add": False, "shop_rate_ratio": 0.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Amortize - Fixtures", "value_add": False, "shop_rate_ratio": 0.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Finish - Anodize", "value_add": False, "shop_rate_ratio": 0.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Finish - Black Ox", "value_add": False, "shop_rate_ratio": 0.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Finish - Zinc", "value_add": False, "shop_rate_ratio": 0.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Finish - Black Phosphate", "value_add": False, "shop_rate_ratio": 0.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Finish - Black Zinc Chro", "value_add": False, "shop_rate_ratio": 0.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Finish - Chrome", "value_add": False, "shop_rate_ratio": 0.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Finish - Nickel", "value_add": False, "shop_rate_ratio": 0.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Finish - Other", "value_add": False, "shop_rate_ratio": 0.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Outsource - Waterjet", "value_add": False, "shop_rate_ratio": 0.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Outsource - Welding", "value_add": False, "shop_rate_ratio": 0.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Outsource - Laser", "value_add": False, "shop_rate_ratio": 0.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
    {"name": "Outsource - Other", "value_add": False, "shop_rate_ratio": 0.0, "min_charge": 0.0, "min_cost": 0.0, "markup": 1.1, "is_service": False},
)

_DEFAULT_VALUE_ADD_BY_NAME = {
    str(item["name"]).casefold(): bool(item["value_add"]) for item in DEFAULT_OPERATIONS
}
_DEFAULT_VALUE_ADD_BY_NAME.update(
    {
        "puchase stock": False,
        "finishing - anodize": False,
        "finishing - black ox": False,
        "finishing - zinc": False,
        "finishing - black phosphate": False,
        "finishing - black zinc chro": False,
        "finishing - chrome": False,
        "finishing - nickel": False,
        "finishing - other": False,
    }
)


def default_value_add(name: str) -> bool:
    """Return the workbook-aligned classification for a known Op Type."""
    return _DEFAULT_VALUE_ADD_BY_NAME.get(name.strip().casefold(), True)


@schema_setup
def _ensure_operation_rates_schema(connection: sqlite3.Connection) -> None:
    run_script(
        connection,
        """
        CREATE TABLE IF NOT EXISTS operation_rate_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            shop_rate_per_hour REAL NOT NULL CHECK (shop_rate_per_hour >= 0)
        );
        CREATE TABLE IF NOT EXISTS operation_rates (
            name TEXT PRIMARY KEY,
            shop_rate_ratio REAL NOT NULL,
            min_charge REAL NOT NULL DEFAULT 0,
            min_cost REAL NOT NULL DEFAULT 0,
            markup REAL NOT NULL DEFAULT 1,
            value_add INTEGER NOT NULL DEFAULT 1 CHECK (value_add IN (0, 1)),
            is_service INTEGER NOT NULL DEFAULT 0 CHECK (is_service IN (0, 1))
        );
        """
    )
    existing_columns = table_columns(connection, "operation_rates")
    value_add_added = False
    for column, definition in (
        ("min_charge", "REAL NOT NULL DEFAULT 0"),
        ("markup", "REAL NOT NULL DEFAULT 1"),
        ("value_add", "INTEGER NOT NULL DEFAULT 1"),
        ("min_cost", "REAL NOT NULL DEFAULT 0"),
        ("is_service", "INTEGER NOT NULL DEFAULT 0"),
        ("standard_minutes", "REAL NOT NULL DEFAULT 0"),
        ("standard_line_charge", "REAL NOT NULL DEFAULT 0"),
        ("position", "INTEGER NOT NULL DEFAULT -1"),
        ("work_center", "TEXT NOT NULL DEFAULT ''"),
        ("routing_minutes", "REAL NOT NULL DEFAULT 0 CHECK (routing_minutes >= 0)"),
    ):
        if column not in existing_columns:
            connection.execute(f"ALTER TABLE operation_rates ADD COLUMN {column} {definition}")
            if column == "value_add":
                value_add_added = True
            if column == "work_center":
                for row in connection.execute("SELECT name FROM operation_rates").fetchall():
                    connection.execute("UPDATE operation_rates SET work_center=? WHERE name=?",
                                       (default_work_center(row["name"]), row["name"]))
            if column == "routing_minutes":
                for row in connection.execute("SELECT name,work_center FROM operation_rates").fetchall():
                    connection.execute("UPDATE operation_rates SET routing_minutes=? WHERE name=?",
                                       (default_routing_minutes(row["name"], row["work_center"]), row["name"]))
    if value_add_added:
        for name, is_value_add in _DEFAULT_VALUE_ADD_BY_NAME.items():
            if not is_value_add:
                connection.execute(
                    "UPDATE operation_rates SET value_add = 0 WHERE LOWER(TRIM(name)) = LOWER(?)",
                    (name,),
                )
    next_position = connection.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 FROM operation_rates"
    ).fetchone()[0]
    unordered = connection.execute(
        """SELECT name FROM operation_rates WHERE position < 0
        ORDER BY value_add DESC, is_service, LOWER(name)"""
    ).fetchall()
    connection.executemany(
        "UPDATE operation_rates SET position = ? WHERE name = ?",
        [(next_position + index, row["name"]) for index, row in enumerate(unordered)],
    )


@dataclass
class OperationRate:
    """One Op Type's pricing inputs. Its $/min is *not* stored - see ``OperationRates``.

    ``value_add`` and ``is_service`` together form a 3-way classification shown in Manage
    Operation Rates as a single "Value Add?" choice: **Yes** (``value_add=True``) for in-house
    work that receives the Quote Builder quantity-tier markup; **No** (both ``False``) for a
    flat, quantity-independent non-value-add charge (e.g. Purchase Stock, Purchase Component);
    and **Service** (``is_service=True``, implies ``value_add=False``) for an outside service
    billed with a job-level minimum charge and a per-unit cost floor - see ``min_charge`` and
    ``min_cost`` below. Only Quote Builder applies the Service quantity-dependent pricing;
    ``min_charge`` alone is not otherwise used by Part Builder's quantity-independent model.
    """

    name: str
    shop_rate_ratio: float
    min_charge: float = 0.0
    # The lowest per-unit price this Service will ever charge, once quantity is high enough
    # that ``min_charge`` is no longer the binding constraint (see ``is_service``).
    min_cost: float = 0.0
    markup: float = 1.0
    value_add: bool = True
    is_service: bool = False
    standard_minutes: float = 0.0
    standard_line_charge: float = 0.0
    work_center: str = ""
    routing_minutes: float = 0.0


class OperationRates:
    """Persistent store for the shop rate and each Op Type's cost/classification settings.

    This recreates "Info Tables" -> Table2 in TRAVELER QUOTE 7_1 .xlsx, where a single Shop
    Rate cell (F2) times each operation's Shop Rate Ratio gives that operation's Cost $/Hr
    (and Cost $/Hr / 60 gives Cost $/Min). Each type also records whether its work is value-add
    and its Service Markup. Storing the ratio - not a computed $/min - means updating the shop
    rate once a year (e.g. for economic/cost-of-living changes) instantly re-prices every
    operation, past and future, without re-entering anything per Op Type.

    The suite uses SQLite as the source of truth; recovery snapshots export the rate tables as
    readable JSON. Passing ``data_path`` explicitly uses JSON storage instead (used by tests).
    """

    def __init__(self, data_path: Path | None = None) -> None:
        self.data_path = Path(data_path) if data_path is not None else None
        self._snapshot: tuple[float, list[OperationRate]] | None = None

    @contextmanager
    def snapshot(self):
        """Reuse one rate read during a calculation only; the next refresh reads fresh data."""
        previous = self._snapshot
        if previous is None:
            self._snapshot = self.load()
        try:
            yield self
        finally:
            self._snapshot = previous

    def load(self) -> tuple[float, list[OperationRate]]:
        """Return ``(shop_rate_per_hour, operations)``."""
        if self._snapshot is not None:
            return self._snapshot
        if self.data_path is None:
            return self._load_database()
        return self._load_json()

    @classmethod
    def from_connection(cls, connection: Connection) -> OperationRates:
        """A fixed, read-only view of existing rates; never initializes missing settings."""
        settings = connection.execute(
            "SELECT shop_rate_per_hour FROM operation_rate_settings WHERE id = 1"
        ).fetchone()
        if settings is None:
            raise RuntimeError("Save the shop operation rates before generating a pricing analysis.")
        rows = connection.execute(
            """SELECT name, shop_rate_ratio, min_charge, min_cost, markup, value_add, is_service,
                      standard_minutes, standard_line_charge, work_center, routing_minutes
               FROM operation_rates ORDER BY position, LOWER(name)"""
        ).fetchall()
        rates = cls()
        rates._snapshot = cls._parse_data({
            "shop_rate_per_hour": settings["shop_rate_per_hour"],
            "operations": [dict(row) for row in rows],
        })
        return rates

    def _load_json(self) -> tuple[float, list[OperationRate]]:
        assert self.data_path is not None
        if not self.data_path.exists():
            self._save_json(DEFAULT_SHOP_RATE_PER_HOUR, [
                dict(item) for item in sorted(
                    DEFAULT_OPERATIONS,
                    key=lambda item: (not item["value_add"], item["is_service"], str(item["name"]).casefold()),
                )
            ])
        try:
            data = json.loads(self.data_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError(f"Could not read operation rates: {error}") from error

        return self._parse_data(data)

    @staticmethod
    def _parse_data(data: object) -> tuple[float, list[OperationRate]]:
        if not isinstance(data, dict):
            raise RuntimeError("Operation rates file must contain a JSON object.")

        shop_rate_per_hour = float(data.get("shop_rate_per_hour", DEFAULT_SHOP_RATE_PER_HOUR))
        operations_data = data.get("operations", [])
        if not isinstance(operations_data, list):
            raise RuntimeError('Operation rates file has an invalid "operations" list.')

        operations: list[OperationRate] = []
        for item in operations_data:
            if not isinstance(item, dict) or "name" not in item:
                raise RuntimeError("Operation rates file has an invalid entry.")
            operations.append(
                OperationRate(
                    name=str(item["name"]),
                    shop_rate_ratio=float(item.get("shop_rate_ratio", 0.0)),
                    min_charge=float(item.get("min_charge", 0.0)),
                    min_cost=float(item.get("min_cost", 0.0)),
                    markup=float(item.get("markup", 1.0)),
                    value_add=bool(
                        item.get(
                            "value_add",
                            default_value_add(str(item["name"])),
                        )
                    ),
                    is_service=bool(item.get("is_service", False)),
                    standard_minutes=float(item.get("standard_minutes", 0)),
                    standard_line_charge=float(item.get("standard_line_charge", 0)),
                    work_center=validate_work_center(item.get("work_center", default_work_center(str(item["name"])))),
                    routing_minutes=validate_routing_minutes(item.get(
                        "routing_minutes", default_routing_minutes(
                            str(item["name"]), item.get("work_center", default_work_center(str(item["name"])))
                        ),
                    )),
                )
            )
        return shop_rate_per_hour, operations

    def _load_database(self) -> tuple[float, list[OperationRate]]:
        settings_query = "SELECT shop_rate_per_hour FROM operation_rate_settings WHERE id = 1"
        try:
            with open_connection() as connection:
                initialize_database(connection)
                _ensure_operation_rates_schema(connection)
                connection.commit()
                settings = connection.execute(settings_query).fetchone()
                if settings is None:
                    # Only first-time seeding writes; recheck under the lock so two PCs can't both seed.
                    begin_write(connection)
                    settings = connection.execute(settings_query).fetchone()
                if settings is None:
                    shop_rate = DEFAULT_SHOP_RATE_PER_HOUR
                    operations = [
                        OperationRate(
                            name=str(item["name"]),
                            shop_rate_ratio=float(item["shop_rate_ratio"]),
                            min_charge=float(item["min_charge"]),
                            min_cost=float(item.get("min_cost", 0.0)),
                            markup=float(item["markup"]),
                            value_add=bool(item["value_add"]),
                            is_service=bool(item.get("is_service", False)),
                            work_center=default_work_center(str(item["name"])),
                            routing_minutes=default_routing_minutes(str(item["name"])),
                        )
                        for item in sorted(
                            DEFAULT_OPERATIONS,
                            key=lambda item: (not item["value_add"], item["is_service"],
                                              str(item["name"]).casefold()),
                        )
                    ]
                    connection.execute(
                        "INSERT INTO operation_rate_settings (id, shop_rate_per_hour) VALUES (1, ?)",
                        (shop_rate,),
                    )
                    connection.executemany(
                        """
                        INSERT INTO operation_rates
                            (name, shop_rate_ratio, min_charge, min_cost, markup, value_add, is_service,
                             standard_minutes, standard_line_charge, position, work_center, routing_minutes)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                item.name,
                                item.shop_rate_ratio,
                                item.min_charge,
                                item.min_cost,
                                item.markup,
                                int(item.value_add),
                                int(item.is_service),
                                item.standard_minutes,
                                item.standard_line_charge,
                                index,
                                item.work_center,
                                item.routing_minutes,
                            )
                            for index, item in enumerate(operations)
                        ],
                    )
                else:
                    shop_rate = float(settings["shop_rate_per_hour"])
                    rows = connection.execute(
                        """
                        SELECT name, shop_rate_ratio, min_charge, min_cost, markup, value_add, is_service,
                               standard_minutes, standard_line_charge, work_center, routing_minutes
                        FROM operation_rates ORDER BY position, LOWER(name)
                        """
                    ).fetchall()
                    operations = [
                        OperationRate(
                            name=row["name"],
                            shop_rate_ratio=float(row["shop_rate_ratio"]),
                            min_charge=float(row["min_charge"]),
                            min_cost=float(row["min_cost"]),
                            markup=float(row["markup"]),
                            value_add=bool(row["value_add"]),
                            is_service=bool(row["is_service"]),
                            standard_minutes=float(row["standard_minutes"]),
                            standard_line_charge=float(row["standard_line_charge"]),
                            work_center=validate_work_center(row["work_center"]),
                            routing_minutes=validate_routing_minutes(row["routing_minutes"]),
                        )
                        for row in rows
                    ]
            return shop_rate, operations
        except DatabaseError:
            raise
        except (OSError, sqlite3.Error, RuntimeError) as error:
            raise RuntimeError(f"Could not load operation rates from the Open ERP database: {error}") from error

    def get_shop_rate(self) -> float:
        shop_rate_per_hour, _operations = self.load()
        return shop_rate_per_hour

    def get_names(self) -> list[str]:
        _shop_rate_per_hour, operations = self.load()
        return [operation.name for operation in operations]

    def get_step_names(self) -> list[str]:
        names = self.get_names()
        if not any(name.casefold() == SUB_COMPONENT_OP_TYPE.casefold() for name in names):
            names.append(SUB_COMPONENT_OP_TYPE)
        return names

    def get_rate(self, name: str) -> OperationRate | None:
        _shop_rate_per_hour, operations = self.load()
        for operation in operations:
            if operation.name == name:
                return operation
        return None

    def cost_per_hour(self, name: str) -> float:
        shop_rate_per_hour, operations = self.load()
        for operation in operations:
            if operation.name == name:
                return shop_rate_per_hour * operation.shop_rate_ratio
        return 0.0

    def cost_per_min(self, name: str) -> float:
        return self.cost_per_hour(name) / 60.0

    def save(self, shop_rate_per_hour: float, operations: list[OperationRate]) -> None:
        self._validate_save_input(operations)
        if self.data_path is None:
            self._save_database(shop_rate_per_hour, operations)
            return
        self._save_json(
            shop_rate_per_hour,
            [
                {
                    "name": operation.name,
                    "shop_rate_ratio": operation.shop_rate_ratio,
                    "min_charge": operation.min_charge,
                    "min_cost": operation.min_cost,
                    "markup": operation.markup,
                    "value_add": operation.value_add,
                    "is_service": operation.is_service,
                    "standard_minutes": operation.standard_minutes,
                    "standard_line_charge": operation.standard_line_charge,
                    "work_center": operation.work_center,
                    "routing_minutes": operation.routing_minutes,
                }
                for operation in operations
            ],
        )

    @staticmethod
    def _validate_save_input(operations: list[OperationRate]) -> None:
        for operation in operations:
            validate_work_center(operation.work_center)
            validate_routing_minutes(operation.routing_minutes)
            for value in (operation.standard_minutes, operation.standard_line_charge):
                if not math.isfinite(value) or value < 0:
                    raise ValueError("Standard operation minutes and line charge must be finite and non-negative.")

    def _save_database(self, shop_rate_per_hour: float, operations: list[OperationRate]) -> None:
        try:
            with open_connection() as connection:
                initialize_database(connection)
                _ensure_operation_rates_schema(connection)
                connection.commit()
                begin_write(connection)
                connection.execute(
                    """
                    INSERT INTO operation_rate_settings (id, shop_rate_per_hour) VALUES (1, ?)
                    ON CONFLICT(id) DO UPDATE SET shop_rate_per_hour = excluded.shop_rate_per_hour
                    """,
                    (shop_rate_per_hour,),
                )
                connection.execute("DELETE FROM operation_rates")
                connection.executemany(
                    """
                    INSERT INTO operation_rates
                        (name, shop_rate_ratio, min_charge, min_cost, markup, value_add, is_service,
                         standard_minutes, standard_line_charge, position, work_center, routing_minutes)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            item.name,
                            item.shop_rate_ratio,
                            item.min_charge,
                            item.min_cost,
                            item.markup,
                            int(item.value_add),
                            int(item.is_service),
                            item.standard_minutes,
                            item.standard_line_charge,
                            index,
                            item.work_center,
                            item.routing_minutes,
                        )
                        for index, item in enumerate(operations)
                    ],
                )
        except DatabaseError:
            raise
        except (OSError, sqlite3.Error) as error:
            raise RuntimeError(f"Could not save operation rates: {error}") from error

    def _save_json(self, shop_rate_per_hour: float, operations: list[dict[str, object]]) -> None:
        assert self.data_path is not None
        try:
            self.data_path.parent.mkdir(parents=True, exist_ok=True)
            data = {"shop_rate_per_hour": shop_rate_per_hour, "operations": operations}
            self.data_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        except OSError as error:
            raise RuntimeError(f"Could not save operation rates: {error}") from error
