"""SQLite persistence for Quote Builder in the shared Open ERP database."""

from __future__ import annotations

import math
import json
import sqlite3
from datetime import datetime, timezone
from uuid import uuid4

from part_builder.persistence import ensure_schema as ensure_part_schema
from employee_registry.persistence import ensure_schema as ensure_employee_schema
from qms_common.customer_links import current_customer_names, customer_name_aliases, ensure_customer_link
from qms_common.database import (
    DatabaseError,
    StaleRecordError,
    begin_write,
    initialize_database,
    open_connection,
    record_schema_version,
    run_script,
    schema_setup,
    table_columns,
)

from .quote_model import (
    DEFAULT_ROUNDING_INCREMENT, BuildCostSnapshot, QuantityTier, Quote, QuoteLineItem, ServiceOperationSnapshot,
)

DEFAULT_CLOSING_MESSAGES = (
    "Thanks for giving us the chance to make something great.",
    "Your next project starts with a conversation.",
    "Good parts. Good people. Let's get to work.",
    "We look forward to bringing your next project to life.",
    "Questions welcome. Great projects start there.",
    "A little teamwork goes a long way.",
    "Let's turn your plans into parts.",
    "Thanks for considering us for your next project.",
    "We're ready when you are. Let's make it happen.",
    "Your ideas, our craftsmanship. A great place to start.",
    "Looking forward to making something together.",
    "Have a question? We'd be happy to help.",
    "Here's to a smooth start and a great finished part.",
    "Big ideas or small batches, we're glad you reached out.",
    "Let's make your next project a good one.",
)


@schema_setup
def ensure_schema(connection: sqlite3.Connection) -> None:
    initialize_database(connection)
    ensure_part_schema(connection)
    ensure_employee_schema(connection)
    run_script(
        connection,
        """
        CREATE TABLE IF NOT EXISTS quotes (
            id TEXT PRIMARY KEY,
            customer TEXT NOT NULL DEFAULT '',
            customer_code TEXT NOT NULL DEFAULT '',
            quote_number TEXT NOT NULL DEFAULT '',
            date_requested TEXT NOT NULL DEFAULT '',
            requested_by TEXT NOT NULL DEFAULT '',
            part_number TEXT NOT NULL DEFAULT '',
            revision TEXT NOT NULL DEFAULT '',
            part_build_id TEXT REFERENCES part_builds(id) ON DELETE RESTRICT,
            part_build_path TEXT NOT NULL DEFAULT '',
            part_cost_snapshot REAL NOT NULL DEFAULT 0,
            value_add_cost_snapshot REAL,
            non_value_add_cost_snapshot REAL NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS quotes_lookup_idx
            ON quotes (quote_number, customer, part_number, updated_at);

        CREATE TABLE IF NOT EXISTS quote_quantity_tiers (
            id TEXT PRIMARY KEY,
            quote_id TEXT NOT NULL REFERENCES quotes(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position >= 0),
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            markup_percent REAL NOT NULL DEFAULT 0,
            UNIQUE (quote_id, position)
        );
        CREATE INDEX IF NOT EXISTS quote_quantity_tiers_parent_idx
            ON quote_quantity_tiers (quote_id, position);

        CREATE TABLE IF NOT EXISTS quote_service_operations (
            id TEXT PRIMARY KEY,
            quote_id TEXT NOT NULL REFERENCES quotes(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position >= 0),
            op_type TEXT NOT NULL DEFAULT '',
            min_charge REAL NOT NULL DEFAULT 0,
            min_cost REAL NOT NULL DEFAULT 0,
            markup REAL NOT NULL DEFAULT 1,
            UNIQUE (quote_id, position)
        );
        CREATE INDEX IF NOT EXISTS quote_service_operations_parent_idx
            ON quote_service_operations (quote_id, position);

        CREATE TABLE IF NOT EXISTS quote_line_items (
            id TEXT PRIMARY KEY,
            quote_id TEXT NOT NULL REFERENCES quotes(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position >= 0),
            part_number TEXT NOT NULL DEFAULT '',
            revision TEXT NOT NULL DEFAULT '',
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            markup_percent_applied REAL NOT NULL DEFAULT 0,
            price_each REAL NOT NULL DEFAULT 0,
            extended_price REAL NOT NULL DEFAULT 0,
            UNIQUE (quote_id, position)
        );
        CREATE INDEX IF NOT EXISTS quote_line_items_parent_idx
            ON quote_line_items (quote_id, position);

        CREATE TABLE IF NOT EXISTS quote_follow_ups (
            quote_id TEXT PRIMARY KEY REFERENCES quotes(id) ON DELETE CASCADE,
            sent_date TEXT NOT NULL DEFAULT '',
            follow_up_date TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'Open'
                CHECK (status IN ('Open', 'Won', 'Lost', 'No response')),
            updated_at TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS quote_builder_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            rounding_increment REAL NOT NULL DEFAULT 0.5 CHECK (rounding_increment > 0)
        );
        CREATE TABLE IF NOT EXISTS historical_quote_lines (
            id TEXT PRIMARY KEY,
            customer TEXT NOT NULL,
            part_number TEXT NOT NULL,
            revision TEXT NOT NULL DEFAULT '',
            quoted_on TEXT NOT NULL,
            quote_number TEXT NOT NULL DEFAULT '',
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            price_each REAL NOT NULL CHECK (price_each >= 0),
            extended_price REAL NOT NULL CHECK (extended_price >= 0),
            notes TEXT NOT NULL DEFAULT '',
            source_file TEXT NOT NULL,
            source_sha256 TEXT NOT NULL,
            source_sheet TEXT NOT NULL,
            source_row INTEGER NOT NULL CHECK (source_row > 0),
            source_tier INTEGER NOT NULL CHECK (source_tier > 0),
            source_total REAL,
            imported_at TEXT NOT NULL,
            UNIQUE (source_file, source_sheet, source_row, source_tier)
        );
        CREATE INDEX IF NOT EXISTS historical_quote_part_idx
            ON historical_quote_lines (LOWER(part_number), quoted_on);
        """
    )
    existing_quote_columns = table_columns(connection, "quotes")
    if "assembly_pricing_json" not in existing_quote_columns:
        connection.execute("ALTER TABLE quotes ADD COLUMN assembly_pricing_json TEXT NOT NULL DEFAULT '{}'")
    if "value_add_cost_snapshot" not in existing_quote_columns:
        connection.execute("ALTER TABLE quotes ADD COLUMN value_add_cost_snapshot REAL")
    if "non_value_add_cost_snapshot" not in existing_quote_columns:
        connection.execute(
            "ALTER TABLE quotes ADD COLUMN non_value_add_cost_snapshot REAL NOT NULL DEFAULT 0"
        )
    if "salesperson_id" not in existing_quote_columns:
        connection.execute(
            "ALTER TABLE quotes ADD COLUMN salesperson_id TEXT REFERENCES employees(id) ON DELETE RESTRICT"
        )
    if "lead_time_weeks" not in existing_quote_columns:
        connection.execute(
            "ALTER TABLE quotes ADD COLUMN lead_time_weeks INTEGER NOT NULL DEFAULT 4 "
            "CHECK (lead_time_weeks > 0)"
        )
    line_columns = table_columns(connection, "quote_line_items")
    for name, definition in (
        ("calculated_price_each", "REAL"), ("price_overridden", "INTEGER NOT NULL DEFAULT 0"),
        ("no_quote_reason", "TEXT NOT NULL DEFAULT ''"),
        ("assembly_pricing_json", "TEXT NOT NULL DEFAULT '{}'"),
    ):
        if name not in line_columns:
            connection.execute(f"ALTER TABLE quote_line_items ADD COLUMN {name} {definition}")
    setting_columns = table_columns(connection, "quote_builder_settings")
    for name in ("sales_name", "sales_address", "sales_phone", "sales_email"):
        if name not in setting_columns:
            connection.execute(f"ALTER TABLE quote_builder_settings ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
    if "default_salesperson_id" not in setting_columns:
        connection.execute(
            "ALTER TABLE quote_builder_settings ADD COLUMN default_salesperson_id TEXT "
            "REFERENCES employees(id) ON DELETE RESTRICT"
        )
    if "closing_messages" not in setting_columns:
        connection.execute("ALTER TABLE quote_builder_settings ADD COLUMN closing_messages TEXT")
    ensure_customer_link(connection, "quotes")
    ensure_customer_link(connection, "historical_quote_lines")
    record_schema_version(connection, "quote_builder", 14)


class QuoteSettingsStore:
    """Installation-wide Quote Builder preferences, e.g. the Price Each rounding increment.

    Mirrors ``OperationRates``' singleton-row settings pattern (a single ``id = 1`` row) so every
    quote on this installation rounds consistently, without needing to store the increment on
    each quote. Customers who want finer or coarser rounding precision change it once here.
    """

    @staticmethod
    def get_closing_messages() -> tuple[str, ...]:
        with open_connection() as connection:
            ensure_schema(connection)
            row = connection.execute(
                "SELECT closing_messages FROM quote_builder_settings WHERE id = 1"
            ).fetchone()
        # NULL means a legacy/unconfigured list; an explicitly empty string disables it.
        if row is None or row["closing_messages"] is None:
            return DEFAULT_CLOSING_MESSAGES
        return tuple(line.strip() for line in row["closing_messages"].splitlines() if line.strip())

    @staticmethod
    def save_settings(rounding_increment: float, closing_messages: str) -> None:
        if not math.isfinite(rounding_increment) or rounding_increment < 0.01:
            raise ValueError("Rounding Increment must be a finite amount of at least $0.01.")
        messages = "\n".join(line.strip() for line in closing_messages.splitlines() if line.strip())
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            connection.execute(
                """INSERT INTO quote_builder_settings (id, rounding_increment, closing_messages)
                   VALUES (1, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET rounding_increment=excluded.rounding_increment,
                       closing_messages=excluded.closing_messages""",
                (rounding_increment, messages),
            )

    @staticmethod
    def get_default_salesperson_id() -> str:
        with open_connection() as connection:
            ensure_schema(connection)
            row = connection.execute(
                """SELECT e.id FROM quote_builder_settings s JOIN employees e ON e.id=s.default_salesperson_id
                   WHERE s.id=1 AND e.active=1"""
            ).fetchone()
        return row["id"] if row else ""

    @staticmethod
    def get_sales_contact() -> dict[str, str]:
        with open_connection() as connection:
            ensure_schema(connection)
            row = connection.execute(
                "SELECT sales_name, sales_address, sales_phone, sales_email "
                "FROM quote_builder_settings WHERE id = 1"
            ).fetchone()
        return dict(row) if row else dict.fromkeys(
            ("sales_name", "sales_address", "sales_phone", "sales_email"), ""
        )

    @staticmethod
    def save_sales_contact(*, sales_name: str, sales_address: str, sales_phone: str, sales_email: str) -> None:
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            connection.execute(
                """INSERT INTO quote_builder_settings (id, sales_name, sales_address, sales_phone, sales_email)
                   VALUES (1, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET sales_name=excluded.sales_name,
                       sales_address=excluded.sales_address, sales_phone=excluded.sales_phone,
                       sales_email=excluded.sales_email""",
                tuple(value.strip() for value in (sales_name, sales_address, sales_phone, sales_email)),
            )

    @staticmethod
    def get_rounding_increment() -> float:
        with open_connection() as connection:
            ensure_schema(connection)
            row = connection.execute(
                "SELECT rounding_increment FROM quote_builder_settings WHERE id = 1"
            ).fetchone()
        if row is None:
            return DEFAULT_ROUNDING_INCREMENT
        return float(row["rounding_increment"])

    @staticmethod
    def save_rounding_increment(rounding_increment: float) -> None:
        if rounding_increment < 0.01:
            raise ValueError("rounding_increment must be at least 0.01.")
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            connection.execute(
                """
                INSERT INTO quote_builder_settings (id, rounding_increment)
                VALUES (1, ?)
                ON CONFLICT(id) DO UPDATE SET rounding_increment = excluded.rounding_increment
                """,
                (rounding_increment,),
            )


class QuoteStore:
    @staticmethod
    def list_summaries() -> list[dict[str, str]]:
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                """
                SELECT id, quote_number, customer, customer_id, part_number, revision, updated_at
                FROM quotes
                ORDER BY LOWER(quote_number), LOWER(customer), updated_at DESC
                """
            ).fetchall()
            names = current_customer_names(connection)
        summaries = []
        for row in rows:
            summary = dict(row)
            summary["customer"] = names.get(summary.pop("customer_id") or "", summary["customer"])
            summaries.append(summary)
        return summaries

    @staticmethod
    def find_line_item(customer: str, part_number: str, revision: str, quantity: int) -> dict[str, object] | None:
        """Find a saved quote line matching ``customer``/``part_number``/``revision``/``quantity``
        (case-insensitive on text fields), used by Invoicing to source a Price Each instead of
        letting a price be typed in. If more than one line matches (e.g. a part re-quoted later
        at a different price), the most recently saved quote wins.

        Returns a dict with ``quote_number``, ``price_each``, and ``extended_price``, or ``None``
        if no saved quote line matches.
        """
        with open_connection() as connection:
            ensure_schema(connection)
            names = customer_name_aliases(connection, customer) or [""]
            row = connection.execute(
                f"""
                SELECT q.quote_number AS quote_number, li.price_each AS price_each,
                       li.extended_price AS extended_price
                FROM quote_line_items li
                JOIN quotes q ON q.id = li.quote_id
                WHERE LOWER(q.customer) IN ({", ".join("LOWER(?)" for _ in names)})
                  AND LOWER(li.part_number) = LOWER(?)
                  AND LOWER(li.revision) = LOWER(?)
                  AND li.quantity = ?
                  AND li.price_each > 0
                ORDER BY q.updated_at DESC
                LIMIT 1
                """,
                (*names, part_number.strip(), revision.strip(), quantity),
            ).fetchone()
        return dict(row) if row is not None else None

    @staticmethod
    def find_latest_for_part(customer: str, part_number: str, revision: str) -> Quote | None:
        """Most recently saved quote whose staged part is ``part_number``/``revision`` for
        ``customer`` (case-insensitive), or ``None``. Used by Invoicing to price a quantity that
        was never quoted from the same cost snapshot the customer was originally quoted on.
        """
        with open_connection() as connection:
            ensure_schema(connection)
            names = customer_name_aliases(connection, customer) or [""]
            row = connection.execute(
                f"""
                SELECT id FROM quotes
                WHERE LOWER(customer) IN ({", ".join("LOWER(?)" for _ in names)})
                  AND LOWER(part_number) = LOWER(?)
                  AND LOWER(revision) = LOWER(?)
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (*names, part_number.strip(), revision.strip()),
            ).fetchone()
        return QuoteStore.load(row["id"]) if row is not None else None

    @staticmethod
    def load(entity_id: str) -> Quote | None:
        with open_connection() as connection:
            ensure_schema(connection)
            record = connection.execute("SELECT * FROM quotes WHERE id = ?", (entity_id,)).fetchone()
            if record is None:
                return None
            tier_rows = connection.execute(
                """
                SELECT id, quantity, markup_percent
                FROM quote_quantity_tiers WHERE quote_id = ? ORDER BY position
                """,
                (entity_id,),
            ).fetchall()
            service_operation_rows = connection.execute(
                """
                SELECT id, op_type, min_charge, min_cost, markup
                FROM quote_service_operations WHERE quote_id = ? ORDER BY position
                """,
                (entity_id,),
            ).fetchall()
            line_item_rows = connection.execute(
                """
                SELECT id, part_number, revision, quantity, markup_percent_applied,
                       price_each, extended_price, calculated_price_each, price_overridden, no_quote_reason,
                       assembly_pricing_json
                FROM quote_line_items WHERE quote_id = ? ORDER BY position
                """,
                (entity_id,),
            ).fetchall()
        assembly = json.loads(record["assembly_pricing_json"])
        return Quote(
            entity_id=record["id"],
            customer=record["customer"],
            customer_code=record["customer_code"],
            quote_number=record["quote_number"],
            date_requested=record["date_requested"],
            requested_by=record["requested_by"],
            salesperson_id=record["salesperson_id"] or "",
            lead_time_weeks=record["lead_time_weeks"],
            updated_at=record["updated_at"],
            part_number=record["part_number"],
            revision=record["revision"],
            part_build_id=record["part_build_id"] or "",
            part_build_path=record["part_build_path"],
            part_cost_snapshot=record["part_cost_snapshot"],
            value_add_cost_snapshot=record["value_add_cost_snapshot"],
            non_value_add_cost_snapshot=record["non_value_add_cost_snapshot"],
            assembly_pricing_policy=assembly.get("policy", "component_quantities"),
            assembly_costs=[BuildCostSnapshot.from_dict(item) for item in assembly.get("builds", [])],
            quantity_tiers=[
                QuantityTier(
                    entity_id=row["id"],
                    quantity=row["quantity"],
                    markup_percent=row["markup_percent"],
                )
                for row in tier_rows
            ],
            service_operations=[
                ServiceOperationSnapshot(
                    entity_id=row["id"],
                    op_type=row["op_type"],
                    min_charge=row["min_charge"],
                    min_cost=row["min_cost"],
                    markup=row["markup"],
                )
                for row in service_operation_rows
            ],
            line_items=[
                QuoteLineItem(
                    entity_id=row["id"],
                    part_number=row["part_number"],
                    revision=row["revision"],
                    quantity=row["quantity"],
                    markup_percent_applied=row["markup_percent_applied"],
                    price_each=row["price_each"],
                    extended_price=row["extended_price"],
                    calculated_price_each=row["calculated_price_each"],
                    price_overridden=bool(row["price_overridden"]),
                    no_quote_reason=row["no_quote_reason"] or "",
                    assembly_pricing_snapshot=json.loads(row["assembly_pricing_json"]),
                )
                for row in line_item_rows
            ],
        )

    @staticmethod
    def save(
        quote: Quote, as_new: bool = False, *, reject_stale: bool = False,
        reject_duplicate_identity: bool = False,
    ) -> str:
        if type(quote.lead_time_weeks) is not int or quote.lead_time_weeks <= 0:
            raise ValueError("Lead time must be a whole number of weeks greater than zero.")
        entity_id = str(uuid4()) if as_new else quote.entity_id
        tier_ids = [
            str(uuid4()) if as_new else tier.entity_id
            for tier in quote.quantity_tiers
        ]
        service_operation_ids = [
            str(uuid4()) if as_new else service_operation.entity_id
            for service_operation in quote.service_operations
        ]
        line_item_ids = [
            str(uuid4()) if as_new else line_item.entity_id
            for line_item in quote.line_items
        ]
        now = datetime.now(timezone.utc).isoformat()
        try:
            with open_connection() as connection:
                ensure_schema(connection)
                connection.commit()
                begin_write(connection)
                previous = connection.execute(
                    "SELECT created_at, salesperson_id, updated_at, customer, quote_number "
                    "FROM quotes WHERE id = ?", (entity_id,)
                ).fetchone()
                if reject_stale and previous is not None and quote.updated_at != previous["updated_at"]:
                    raise StaleRecordError(
                        "This quote changed after you opened it. Reload it and reapply your changes."
                    )
                identity_changed = (
                    as_new or previous is None
                    or (quote.customer.strip(), quote.quote_number.strip())
                    != (previous["customer"], previous["quote_number"])
                )
                if reject_duplicate_identity and identity_changed:
                    duplicate = connection.execute(
                        """
                        SELECT 1 FROM quotes WHERE LOWER(TRIM(customer))=LOWER(?)
                          AND LOWER(TRIM(quote_number))=LOWER(?) AND id<>? LIMIT 1
                        """,
                        (quote.customer.strip(), quote.quote_number.strip(), entity_id),
                    ).fetchone()
                    if duplicate is not None:
                        raise ValueError(
                            "This customer already has a quote with that number. "
                            "Open the existing quote and use Save; no duplicate was saved."
                        )
                if quote.salesperson_id:
                    employee = connection.execute(
                        "SELECT active FROM employees WHERE id=?", (quote.salesperson_id,)
                    ).fetchone()
                    if employee is None:
                        raise ValueError("The selected salesperson no longer exists.")
                    if not employee["active"] and (
                        previous is None or previous["salesperson_id"] != quote.salesperson_id
                    ):
                        raise ValueError("Select an active employee for a new salesperson assignment.")
                created_at = previous["created_at"] if previous else now
                connection.execute(
                    """
                    INSERT INTO quotes (
                        id, customer, customer_code, quote_number, date_requested, requested_by,
                        part_number, revision, part_build_id, part_build_path,
                        part_cost_snapshot, value_add_cost_snapshot, non_value_add_cost_snapshot,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        customer = excluded.customer,
                        customer_code = excluded.customer_code,
                        quote_number = excluded.quote_number,
                        date_requested = excluded.date_requested,
                        requested_by = excluded.requested_by,
                        part_number = excluded.part_number,
                        revision = excluded.revision,
                        part_build_id = excluded.part_build_id,
                        part_build_path = excluded.part_build_path,
                        part_cost_snapshot = excluded.part_cost_snapshot,
                        value_add_cost_snapshot = excluded.value_add_cost_snapshot,
                        non_value_add_cost_snapshot = excluded.non_value_add_cost_snapshot,
                        updated_at = excluded.updated_at
                    """,
                    (
                        entity_id,
                        quote.customer.strip(),
                        quote.customer_code.strip(),
                        quote.quote_number.strip(),
                        quote.date_requested.strip(),
                        quote.requested_by.strip(),
                        quote.part_number.strip(),
                        quote.revision.strip(),
                        quote.part_build_id or None,
                        quote.part_build_path,
                        quote.part_cost_snapshot,
                        quote.value_add_cost_snapshot,
                        quote.non_value_add_cost_snapshot,
                        created_at,
                        now,
                    ),
                )
                connection.execute(
                    "UPDATE quotes SET salesperson_id=?, lead_time_weeks=?, assembly_pricing_json=? WHERE id=?",
                    (quote.salesperson_id or None, quote.lead_time_weeks,
                     json.dumps(quote.assembly_pricing_snapshot()), entity_id),
                )
                connection.execute(
                    """INSERT INTO quote_builder_settings (id, default_salesperson_id) VALUES (1, ?)
                       ON CONFLICT(id) DO UPDATE SET default_salesperson_id=excluded.default_salesperson_id""",
                    (quote.salesperson_id or None,),
                )
                connection.execute("DELETE FROM quote_quantity_tiers WHERE quote_id = ?", (entity_id,))
                connection.executemany(
                    """
                    INSERT INTO quote_quantity_tiers (id, quote_id, position, quantity, markup_percent)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    [
                        (tier_ids[position], entity_id, position, tier.quantity, tier.markup_percent)
                        for position, tier in enumerate(quote.quantity_tiers)
                    ],
                )
                connection.execute(
                    "DELETE FROM quote_service_operations WHERE quote_id = ?", (entity_id,)
                )
                connection.executemany(
                    """
                    INSERT INTO quote_service_operations
                        (id, quote_id, position, op_type, min_charge, min_cost, markup)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            service_operation_ids[position],
                            entity_id,
                            position,
                            service_operation.op_type,
                            service_operation.min_charge,
                            service_operation.min_cost,
                            service_operation.markup,
                        )
                        for position, service_operation in enumerate(quote.service_operations)
                    ],
                )
                connection.execute("DELETE FROM quote_line_items WHERE quote_id = ?", (entity_id,))
                connection.executemany(
                    """
                    INSERT INTO quote_line_items
                        (id, quote_id, position, part_number, revision, quantity,
                         markup_percent_applied, price_each, extended_price, calculated_price_each, price_overridden,
                         no_quote_reason, assembly_pricing_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            line_item_ids[position],
                            entity_id,
                            position,
                            line_item.part_number,
                            line_item.revision,
                            line_item.quantity,
                            line_item.markup_percent_applied,
                            line_item.price_each,
                            line_item.extended_price,
                            line_item.calculated_price_each,
                            int(line_item.price_overridden),
                            line_item.no_quote_reason,
                            json.dumps(line_item.assembly_pricing_snapshot),
                        )
                        for position, line_item in enumerate(quote.line_items)
                    ],
                )
        except DatabaseError as error:
            raise DatabaseError(f"Could not save quote: {error}") from error
        except sqlite3.Error as error:
            raise DatabaseError(f"Could not save quote: {error}") from error
        quote.entity_id = entity_id
        quote.updated_at = now
        if as_new:
            for tier, tier_id in zip(quote.quantity_tiers, tier_ids):
                tier.entity_id = tier_id
            for service_operation, service_operation_id in zip(
                quote.service_operations, service_operation_ids
            ):
                service_operation.entity_id = service_operation_id
            for line_item, line_item_id in zip(quote.line_items, line_item_ids):
                line_item.entity_id = line_item_id
        return entity_id
