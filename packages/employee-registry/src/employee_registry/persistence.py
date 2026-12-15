"""Employee identities and profile details in the selected suite database."""

from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from qms_common.database import (
    DatabaseError,
    StaleRecordError,
    begin_write,
    initialize_database,
    open_connection,
    record_schema_version,
    schema_setup,
    table_columns,
)


@dataclass
class Employee:
    name: str = ""
    cell_phone: str = ""
    email: str = ""
    active: bool = True
    entity_id: str = field(default_factory=lambda: str(uuid4()))
    employee_number: str = ""
    job_title: str = ""
    department: str = ""
    employment_type: str = ""
    hire_date: str = ""
    end_date: str = ""
    mailing_address: str = ""
    work_phone: str = ""
    work_cell_phone: str = ""
    work_email: str = ""
    emergency_contact_name: str = ""
    emergency_contact_relationship: str = ""
    emergency_contact_phone: str = ""
    pay_rate: str = ""
    pay_basis: str = "Hourly"
    notes: str = ""
    # When this copy was saved; a save is refused if someone else saved the employee since.
    updated_at: str = field(default="", compare=False, repr=False)


EMPLOYMENT_TYPES = ("", "Full-time", "Part-time", "Contractor", "Temporary", "Intern", "Other")
PAY_BASES = ("Hourly", "Annual salary")
PROFILE_FIELDS = tuple(name for name in Employee.__dataclass_fields__ if name not in (
    "entity_id", "name", "cell_phone", "email", "active", "updated_at",
))


def _employee(row: sqlite3.Row) -> Employee:
    values = dict(row)
    values["entity_id"] = values.pop("id")
    values["active"] = bool(values["active"])
    return Employee(**values)


@schema_setup
def ensure_schema(connection: sqlite3.Connection) -> None:
    initialize_database(connection)
    connection.execute(
        """CREATE TABLE IF NOT EXISTS employees (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL CHECK (length(trim(name)) > 0),
            cell_phone TEXT NOT NULL DEFAULT '',
            email TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1))
        )"""
    )
    columns = table_columns(connection, "employees")
    for name in (*PROFILE_FIELDS, "updated_at"):
        if name not in columns:
            default = "Hourly" if name == "pay_basis" else ""
            connection.execute(f"ALTER TABLE employees ADD COLUMN {name} TEXT NOT NULL DEFAULT '{default}'")
    connection.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS employees_number_idx ON employees "
        "(LOWER(employee_number)) WHERE employee_number<>''"
    )
    record_schema_version(connection, "employee_registry", 3)


class EmployeeStore:
    @staticmethod
    def list_employees(*, include_inactive: bool = False) -> list[Employee]:
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                "SELECT * FROM employees WHERE active=1 OR ?=1 ORDER BY LOWER(name), id",
                (int(include_inactive),),
            ).fetchall()
        return [_employee(row) for row in rows]

    @staticmethod
    def load(entity_id: str) -> Employee | None:
        with open_connection() as connection:
            ensure_schema(connection)
            row = connection.execute("SELECT * FROM employees WHERE id=?", (entity_id,)).fetchone()
        return _employee(row) if row else None

    @staticmethod
    def save(employee: Employee, *, overwrite: bool = False) -> str:
        """Insert or update ``employee``. A copy whose ``updated_at`` no longer matches the saved
        row raises ``StaleRecordError`` unless ``overwrite`` (the user chose to replace it)."""
        if not employee.name.strip():
            raise ValueError("Employee name is required.")
        if employee.employment_type not in EMPLOYMENT_TYPES:
            raise ValueError("Choose a listed employment type.")
        if employee.pay_basis not in PAY_BASES:
            raise ValueError("Choose Hourly or Annual salary for the pay basis.")
        dates = {}
        for key, label in (("hire_date", "Hire date"), ("end_date", "End date")):
            value = getattr(employee, key).strip()
            if value:
                try:
                    parsed = date.fromisoformat(value)
                except ValueError as error:
                    raise ValueError(f"{label} must be a valid date in YYYY-MM-DD format.") from error
                if parsed.isoformat() != value:
                    raise ValueError(f"{label} must use YYYY-MM-DD format.")
                dates[key] = parsed
        if len(dates) == 2 and dates["end_date"] < dates["hire_date"]:
            raise ValueError("End date cannot be before hire date.")
        pay_rate = employee.pay_rate.strip()
        if pay_rate:
            try:
                amount = Decimal(pay_rate)
            except InvalidOperation as error:
                raise ValueError("Pay rate must be a nonnegative amount with at most two decimal places.") from error
            if not amount.is_finite() or amount < 0 or amount > Decimal("999999999.99"):
                raise ValueError("Pay rate must be between 0 and 999,999,999.99.")
            if amount != amount.quantize(Decimal("0.01")):
                raise ValueError("Pay rate must have at most two decimal places.")
        data = asdict(employee)
        data["id"] = data.pop("entity_id")
        data = {key: value.strip() if isinstance(value, str) else value for key, value in data.items()}
        data["active"] = int(employee.active)
        data["updated_at"] = datetime.now(timezone.utc).isoformat()
        try:
            with open_connection() as connection:
                ensure_schema(connection)
                connection.commit()
                begin_write(connection)
                previous = connection.execute(
                    "SELECT updated_at FROM employees WHERE id=?", (employee.entity_id,)
                ).fetchone()
                if (previous is not None and not overwrite and employee.updated_at
                        and previous["updated_at"] != employee.updated_at):
                    raise StaleRecordError(
                        f"{employee.name.strip()} was changed by someone else after you opened this employee."
                    )
                if employee.employee_number.strip():
                    duplicate = connection.execute(
                        "SELECT id FROM employees WHERE LOWER(employee_number)=LOWER(?) AND id<>?",
                        (employee.employee_number.strip(), employee.entity_id),
                    ).fetchone()
                    if duplicate:
                        raise ValueError("That employee number is already assigned to another employee.")
                connection.execute(
                    f"INSERT INTO employees ({', '.join(data)}) VALUES ({', '.join('?' for _ in data)}) "
                    "ON CONFLICT(id) DO UPDATE SET "
                    + ", ".join(f"{key}=excluded.{key}" for key in data if key != "id"),
                    tuple(data.values()),
                )
        except sqlite3.Error as error:
            raise DatabaseError(f"Could not save employee: {error}") from error
        employee.updated_at = data["updated_at"]
        return employee.entity_id
