"""SQLite persistence for Contact Registry using the existing customers tables."""

from __future__ import annotations

import sqlite3
from contextlib import nullcontext
from datetime import datetime, timezone
from uuid import uuid4

from qms_common.customer_links import (
    LINKED_TABLES,
    backfill_customer_links,
    customer_id_for_historical_name,
    customer_link_usage,
    ensure_all_customer_links,
    propagate_customer_rename,
)
from qms_common.database import (
    DatabaseError,
    initialize_database,
    open_connection,
    record_schema_version,
    run_script,
    schema_setup,
    begin_write,
    table_columns,
)

from .customer_model import Contact, Customer

# Added after the first release (schema version 2); existing databases get them on first open.
# contact_name/contact_title are legacy: since version 3 they are moved into customer_contacts.
_ADDED_COLUMNS = ("contact_name", "contact_title", "default_terms")
_TEXT_FIELDS = (
    "name",
    "customer_code",
    "street_address",
    "city",
    "state",
    "zip_code",
    "phone",
    "email",
    "default_terms",
)


def ensure_schema(connection: sqlite3.Connection) -> None:
    _ensure_tables(connection)
    # Not gated: an older client or restored export can bring back legacy contact columns.
    _move_legacy_contacts(connection)


@schema_setup
def _ensure_tables(connection: sqlite3.Connection) -> None:
    initialize_database(connection)
    run_script(
        connection,
        """
        CREATE TABLE IF NOT EXISTS customers (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '',
            customer_code TEXT NOT NULL DEFAULT '',
            street_address TEXT NOT NULL DEFAULT '',
            city TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT '',
            zip_code TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            email TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS customers_lookup_idx ON customers (name, customer_code);
        """
    )
    existing_columns = table_columns(connection, "customers")
    for column in _ADDED_COLUMNS:
        if column not in existing_columns:
            connection.execute(f"ALTER TABLE customers ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
    for column, default in (("is_customer", 1), ("is_supplier", 0), ("inactive", 0)):
        if column not in existing_columns:
            connection.execute(
                f"ALTER TABLE customers ADD COLUMN {column} INTEGER NOT NULL DEFAULT {default}"
            )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS customer_contacts (
            id TEXT PRIMARY KEY,
            customer_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
            position INTEGER NOT NULL DEFAULT 0,
            name TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            role TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            email TEXT NOT NULL DEFAULT '',
            is_primary INTEGER NOT NULL DEFAULT 0,
            invoice_attn INTEGER NOT NULL DEFAULT 0,
            inactive INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS customer_contacts_customer_idx ON customer_contacts (customer_id, position)"
    )
    ensure_all_customer_links(connection)
    record_schema_version(connection, "customer_registry", 5)


def _move_legacy_contacts(connection: sqlite3.Connection) -> None:
    """Turn the version 2 single contact (contact_name/contact_title) into a primary contact row,
    then blank the old columns so it only happens once. Also covers restored older exports."""
    rows = connection.execute(
        "SELECT id, contact_name, contact_title FROM customers WHERE contact_name <> '' OR contact_title <> ''"
    ).fetchall()
    for row in rows:
        has_primary = connection.execute(
            "SELECT 1 FROM customer_contacts WHERE customer_id = ? AND is_primary = 1", (row["id"],)
        ).fetchone()
        position = connection.execute(
            "SELECT COUNT(*) FROM customer_contacts WHERE customer_id = ?", (row["id"],)
        ).fetchone()[0]
        connection.execute(
            """
            INSERT INTO customer_contacts (id, customer_id, position, name, title, is_primary)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (str(uuid4()), row["id"], position, row["contact_name"], row["contact_title"], 0 if has_primary else 1),
        )
        connection.execute(
            "UPDATE customers SET contact_name = '', contact_title = '' WHERE id = ?", (row["id"],)
        )


def _load_contacts(connection: sqlite3.Connection, customer_id: str) -> list[Contact]:
    rows = connection.execute(
        "SELECT * FROM customer_contacts WHERE customer_id = ? ORDER BY position", (customer_id,)
    ).fetchall()
    return [
        Contact(
            entity_id=row["id"],
            name=row["name"],
            title=row["title"],
            role=row["role"],
            phone=row["phone"],
            email=row["email"],
            is_primary=bool(row["is_primary"]),
            invoice_attn=bool(row["invoice_attn"]),
            inactive=bool(row["inactive"]),
        )
        for row in rows
    ]


_TABLE_LABELS = {
    "part_builds": "part build",
    "quotes": "quote",
    "historical_quote_lines": "quote history line",
    "purchase_orders": "purchase order",
    "jobs": "job",
    "job_travelers": "traveler",
    "invoices": "invoice",
    "material_plan_lines": "material plan line",
    "crystal_ball_parts": "Crystal Ball part",
}


class CustomerInUseError(DatabaseError):
    """Raised when deleting a customer that records still link to."""

    def __init__(self, usage: dict[str, int]) -> None:
        self.usage = usage
        details = ", ".join(
            f"{count} {_TABLE_LABELS.get(table, table)}{'' if count == 1 else 's'}"
            for table, count in usage.items()
        )
        super().__init__(
            f"This customer is used by {details}. Mark it Inactive instead of deleting it."
        )


def _row_to_customer(connection: sqlite3.Connection, row: sqlite3.Row) -> Customer:
    return Customer(
        entity_id=row["id"],
        contacts=_load_contacts(connection, row["id"]),
        is_customer=bool(row["is_customer"]),
        is_supplier=bool(row["is_supplier"]),
        inactive=bool(row["inactive"]),
        updated_at=row["updated_at"] or "",
        **{column: row[column] for column in _TEXT_FIELDS},
    )


class StaleCustomerError(ValueError):
    """The saved record changed (e.g. on another PC) after this copy was loaded."""

    def __init__(self, name: str) -> None:
        super().__init__(f"{name or 'This contact'} was changed by someone else after you opened it.")


class CustomerStore:
    @staticmethod
    def list_summaries(
        *, customers_only: bool = False, suppliers_only: bool = False, active_only: bool = False,
        connection: sqlite3.Connection | None = None,
    ) -> list[dict[str, str]]:
        with nullcontext(connection) if connection is not None else open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                """
                SELECT id, name, customer_code, city, state, phone, updated_at,
                    CASE WHEN inactive = 1 THEN 'Inactive' ELSE 'Active' END AS status,
                    CASE
                        WHEN is_customer = 1 AND is_supplier = 1 THEN 'Customer, Supplier'
                        WHEN is_supplier = 1 THEN 'Supplier'
                        WHEN is_customer = 1 THEN 'Customer'
                        ELSE ''
                    END AS relationship
                FROM customers
                WHERE (? = 0 OR is_customer = 1) AND (? = 0 OR is_supplier = 1)
                    AND (? = 0 OR inactive = 0)
                ORDER BY LOWER(name)
                """,
                (int(customers_only), int(suppliers_only), int(active_only)),
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def load(entity_id: str) -> Customer | None:
        with open_connection() as connection:
            ensure_schema(connection)
            row = connection.execute("SELECT * FROM customers WHERE id = ?", (entity_id,)).fetchone()
            return _row_to_customer(connection, row) if row is not None else None

    @staticmethod
    def for_record(table: str, record_id: str, name: str = "") -> Customer | None:
        """The customer a linked record points at by ID, falling back to its stored name.

        Prefer this over ``find_by_name`` whenever the record is saved: a name can be reused
        or renamed, but the record's ``customer_id`` keeps pointing at the right customer."""
        if table not in LINKED_TABLES:
            raise ValueError(f"{table} is not a customer-linked table.")
        if record_id:
            with open_connection() as connection:
                ensure_schema(connection)
                columns = table_columns(connection, table)
                if "customer_id" in columns:
                    row = connection.execute(
                        f"SELECT c.* FROM {table} r JOIN customers c ON c.id = r.customer_id WHERE r.id = ?",
                        (record_id,),
                    ).fetchone()
                    if row is not None:
                        return _row_to_customer(connection, row)
        return CustomerStore.find_by_name(name)

    @staticmethod
    def find_by_name(name: str) -> Customer | None:
        """Case-insensitive lookup by customer name for a record's stored customer text.

        Falls back to the customer that records stored under this name are linked to, so a
        quote or invoice printed before a registry rename still finds its customer."""
        name = name.strip()
        if not name:
            return None
        with open_connection() as connection:
            ensure_schema(connection)
            row = connection.execute(
                "SELECT * FROM customers WHERE LOWER(name) = LOWER(?) "
                "ORDER BY updated_at DESC LIMIT 1",
                (name,),
            ).fetchone()
            if row is None:
                customer_id = customer_id_for_historical_name(connection, name)
                if customer_id is not None:
                    row = connection.execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone()
            return _row_to_customer(connection, row) if row is not None else None

    @staticmethod
    def save(customer: Customer, as_new: bool = False, *, overwrite: bool = False) -> str:
        """Insert or update ``customer``. A copy whose ``updated_at`` no longer matches the saved
        row raises ``StaleCustomerError`` unless ``overwrite`` (the user chose to replace it)."""
        if not customer.is_customer and not customer.is_supplier:
            raise ValueError("Select Customer, Supplier, or both before saving.")
        entity_id = str(uuid4()) if as_new else customer.entity_id
        now = datetime.now(timezone.utc).isoformat()
        try:
            with open_connection() as connection:
                ensure_schema(connection)
                connection.commit()
                begin_write(connection)
                previous = connection.execute(
                    "SELECT created_at, name, updated_at FROM customers WHERE id = ?", (entity_id,)
                ).fetchone()
                if (previous is not None and not as_new and not overwrite and customer.updated_at
                        and previous["updated_at"] != customer.updated_at):
                    raise StaleCustomerError(customer.name.strip())
                created_at = previous["created_at"] if previous else now
                fields = (*_TEXT_FIELDS, "is_customer", "is_supplier", "inactive")
                columns = ", ".join(fields)
                placeholders = ", ".join("?" for _ in range(len(fields) + 3))
                updates = ", ".join(f"{column} = excluded.{column}" for column in fields)
                connection.execute(
                    f"""
                    INSERT INTO customers (id, {columns}, created_at, updated_at)
                    VALUES ({placeholders})
                    ON CONFLICT(id) DO UPDATE SET {updates}, updated_at = excluded.updated_at
                    """,
                    (
                        entity_id,
                        *(getattr(customer, column).strip() for column in _TEXT_FIELDS),
                        int(customer.is_customer),
                        int(customer.is_supplier),
                        int(customer.inactive),
                        created_at,
                        now,
                    ),
                )
                connection.execute("DELETE FROM customer_contacts WHERE customer_id = ?", (entity_id,))
                for position, contact in enumerate(customer.contacts):
                    if as_new:
                        contact.entity_id = str(uuid4())
                    connection.execute(
                        """
                        INSERT INTO customer_contacts (
                            id, customer_id, position, name, title, role, phone, email,
                            is_primary, invoice_attn, inactive
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            contact.entity_id,
                            entity_id,
                            position,
                            contact.name.strip(),
                            contact.title.strip(),
                            contact.role.strip(),
                            contact.phone.strip(),
                            contact.email.strip(),
                            int(contact.is_primary),
                            int(contact.invoice_attn),
                            int(contact.inactive),
                        ),
                    )
                new_name = customer.name.strip()
                if previous is not None and previous["name"] != new_name and customer.is_customer:
                    propagate_customer_rename(connection, entity_id, new_name)
                if customer.is_customer:
                    backfill_customer_links(connection, name=new_name)
        except DatabaseError as error:
            raise DatabaseError(f"Could not save customer: {error}") from error
        except sqlite3.Error as error:
            raise DatabaseError(f"Could not save customer: {error}") from error
        customer.entity_id = entity_id
        customer.updated_at = now
        return entity_id

    @staticmethod
    def usage(entity_id: str) -> dict[str, int]:
        """Records linked to this customer, by table."""
        with open_connection() as connection:
            ensure_schema(connection)
            return customer_link_usage(connection, entity_id)

    @staticmethod
    def delete(entity_id: str) -> None:
        """Delete a contact; refused while any record is linked to it (mark it inactive instead)."""
        try:
            with open_connection() as connection:
                ensure_schema(connection)
                usage = customer_link_usage(connection, entity_id)
                if usage:
                    raise CustomerInUseError(usage)
                connection.execute("DELETE FROM customer_contacts WHERE customer_id = ?", (entity_id,))
                connection.execute("DELETE FROM customers WHERE id = ?", (entity_id,))
        except CustomerInUseError:
            raise
        except DatabaseError as error:
            raise DatabaseError(f"Could not delete customer: {error}") from error
        except sqlite3.Error as error:
            raise DatabaseError(f"Could not delete customer: {error}") from error
