"""Atomic purchase persistence in the selected Open ERP database."""

from __future__ import annotations

import sqlite3
from contextlib import nullcontext
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from customer_registry.persistence import CustomerStore
from qms_common.database import (
    initialize_database,
    open_connection,
    run_script,
    schema_setup,
    begin_write,
    table_columns,
    table_exists,
)
from qms_common.database_adapter import PostgreSQLConnection

from .expense_model import (
    BUSINESS_FUNDS, CHARGE_CATEGORIES, DEFAULT_CATEGORIES, DEFAULT_SUPPLIERS, OWNER_FUNDS, CreditAllocation,
    ExpenseLine, Purchase, ZERO, iso_date,
)

REFERENCE_TABLES = {"suppliers": "expense_suppliers", "categories": "expense_categories"}


@schema_setup
def ensure_schema(connection: sqlite3.Connection) -> None:
    initialize_database(connection)
    name_collation = "" if isinstance(connection, PostgreSQLConnection) else " COLLATE NOCASE"
    run_script(connection, f"""
        CREATE TABLE IF NOT EXISTS expense_suppliers (
            id TEXT PRIMARY KEY, name TEXT NOT NULL{name_collation} UNIQUE,
            description TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS expense_categories (
            id TEXT PRIMARY KEY, name TEXT NOT NULL{name_collation} UNIQUE,
            description TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS expense_purchases (
            id TEXT PRIMARY KEY,
            supplier_id TEXT NOT NULL REFERENCES expense_suppliers(id),
            expense_date TEXT NOT NULL, reference TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '', tax TEXT, shipping TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS expense_purchases_date_idx
            ON expense_purchases(expense_date, supplier_id);
        CREATE TABLE IF NOT EXISTS expense_lines (
            id TEXT PRIMARY KEY,
            purchase_id TEXT NOT NULL REFERENCES expense_purchases(id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            category_id TEXT NOT NULL REFERENCES expense_categories(id),
            supplier_part TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '',
            pricing_mode TEXT NOT NULL CHECK(pricing_mode IN ('Per Unit', 'Flat Amount')),
            quantity TEXT, price TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS expense_lines_purchase_idx ON expense_lines(purchase_id, position);
    """)
    if isinstance(connection, PostgreSQLConnection):
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS expense_suppliers_name_ci_idx "
            "ON expense_suppliers (LOWER(name))"
        )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS expense_categories_name_ci_idx "
            "ON expense_categories (LOWER(name))"
        )
    purchase_columns = table_columns(connection, "expense_purchases")
    if "receipt" not in purchase_columns:
        connection.execute("ALTER TABLE expense_purchases ADD COLUMN receipt TEXT NOT NULL DEFAULT ''")
    if "kind" not in purchase_columns:
        connection.execute("ALTER TABLE expense_purchases ADD COLUMN kind TEXT NOT NULL DEFAULT 'Expense'"
                           " CHECK(kind IN ('Expense','Supplier Credit'))")
    if "paid_from" not in purchase_columns:
        connection.execute(f"ALTER TABLE expense_purchases ADD COLUMN paid_from TEXT NOT NULL "
                           f"DEFAULT '{BUSINESS_FUNDS}' CHECK(paid_from IN ('{BUSINESS_FUNDS}','{OWNER_FUNDS}'))")
    if "is_bill" not in purchase_columns:
        connection.execute("ALTER TABLE expense_purchases ADD COLUMN is_bill INTEGER NOT NULL DEFAULT 0 "
                           "CHECK(is_bill IN (0,1))")
    if "due_date" not in purchase_columns:
        connection.execute("ALTER TABLE expense_purchases ADD COLUMN due_date TEXT NOT NULL DEFAULT ''")
    run_script(connection, """
        CREATE TABLE IF NOT EXISTS expense_credit_allocations (
            credit_id TEXT NOT NULL REFERENCES expense_purchases(id),
            purchase_id TEXT NOT NULL REFERENCES expense_purchases(id),
            amount TEXT NOT NULL,
            purpose TEXT NOT NULL CHECK(purpose IN ('Related Purchase','Applied to Purchase')),
            applied_date TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(credit_id,purchase_id,purpose)
        );
        CREATE INDEX IF NOT EXISTS expense_credit_purchase_idx ON expense_credit_allocations(purchase_id);
    """)
    migrated = connection.execute(
        "SELECT version FROM schema_migrations WHERE module = 'expense_tracker'"
    ).fetchone()
    if migrated is None:
        for name in DEFAULT_SUPPLIERS:
            connection.execute(
                "INSERT INTO expense_suppliers(id, name) VALUES (?, ?) ON CONFLICT DO NOTHING", (str(uuid4()), name)
            )
        for name, description in DEFAULT_CATEGORIES:
            connection.execute(
                "INSERT INTO expense_categories(id, name, description) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                (str(uuid4()), name, description),
            )
        connection.execute(
            "INSERT INTO schema_migrations(module, version, applied_at) VALUES ('expense_tracker', 1, ?)",
            (datetime.now(timezone.utc).isoformat(),),
        )


def _load(connection: sqlite3.Connection, row: sqlite3.Row) -> Purchase:
    purchase = _purchase(row, connection.execute(
        "SELECT * FROM expense_lines WHERE purchase_id = ? ORDER BY position", (row["id"],)
    ).fetchall())
    purchase.credit_allocations = _allocations(connection, row["id"])
    return purchase


def _allocations(connection, identity) -> list[CreditAllocation]:
    return [CreditAllocation(row["purchase_id"], Decimal(row["amount"]), row["purpose"], row["applied_date"])
            for row in connection.execute(
                "SELECT * FROM expense_credit_allocations WHERE credit_id=? ORDER BY purchase_id,purpose",
                (identity,))]


def _load_many(connection: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[Purchase]:
    """Load purchases with one line query in total rather than one per purchase."""
    if not rows:
        return []
    lines: dict[str, list[sqlite3.Row]] = {row["id"]: [] for row in rows}
    if len(rows) <= 500:
        found = connection.execute(
            f"SELECT * FROM expense_lines WHERE purchase_id IN ({','.join('?' * len(rows))})"
            " ORDER BY purchase_id, position",
            [row["id"] for row in rows],
        )
    else:
        found = connection.execute("SELECT * FROM expense_lines ORDER BY purchase_id, position")
    for line in found:
        if line["purchase_id"] in lines:
            lines[line["purchase_id"]].append(line)
    purchases = [_purchase(row, lines[row["id"]]) for row in rows]
    by_id = {p.entity_id: p for p in purchases}
    for allocation in connection.execute("SELECT * FROM expense_credit_allocations ORDER BY purchase_id,purpose"):
        if allocation["credit_id"] in by_id:
            by_id[allocation["credit_id"]].credit_allocations.append(CreditAllocation(
                allocation["purchase_id"], Decimal(allocation["amount"]),
                allocation["purpose"], allocation["applied_date"]))
    return purchases


def _purchase(row: sqlite3.Row, lines: list[sqlite3.Row]) -> Purchase:
    return Purchase(
        entity_id=row["id"], supplier_id=row["supplier_id"], expense_date=row["expense_date"],
        reference=row["reference"], notes=row["notes"], receipt=row["receipt"] or "",
        kind=row["kind"], paid_from=row["paid_from"], is_bill=bool(row["is_bill"]), due_date=row["due_date"],
        tax=Decimal(row["tax"]) if row["tax"] is not None else None,
        shipping=Decimal(row["shipping"]) if row["shipping"] is not None else None,
        lines=[
            ExpenseLine(
                entity_id=line["id"], category_id=line["category_id"],
                supplier_part=line["supplier_part"], description=line["description"],
                pricing_mode=line["pricing_mode"],
                quantity=Decimal(line["quantity"]) if line["quantity"] is not None else None,
                price=Decimal(line["price"]),
            )
            for line in lines
        ],
    )


class ExpenseStore:
    @staticmethod
    def supplier_choices(*, connection: sqlite3.Connection | None = None) -> list[dict]:
        """Entry/search choices; registry IDs must be resolved to expense payees by name on use."""
        choices = {row["name"].strip().casefold(): row for row in ExpenseStore.references(
            "suppliers", connection=connection,
        )}
        for contact in CustomerStore.list_summaries(
            suppliers_only=True, active_only=True, connection=connection,
        ):
            name = contact["name"].strip()
            if not name:
                continue
            key = name.casefold()
            if key not in choices:
                choices[key] = dict(id=contact["id"], name=name, description="", active=True)
            choice = choices[key]
            choice["description"] = " - ".join(
                part for part in (choice["description"], contact["customer_code"]) if part
            )
        return sorted(
            (row for row in choices.values() if row["active"]), key=lambda row: row["name"].casefold(),
        )

    @staticmethod
    def resolve_supplier(name: str, *, connection: sqlite3.Connection | None = None) -> str:
        """Resolve a current choice to an accounting payee, joining the caller's transaction."""
        with nullcontext(connection) if connection is not None else open_connection() as c:
            if connection is None:
                begin_write(c)
            choice = next((row for row in ExpenseStore.supplier_choices(connection=c)
                           if row["name"].casefold() == name.strip().casefold()), None)
            if choice is None:
                raise ValueError("Choose an active supplier / payee from the list.")
            existing = c.execute(
                "SELECT id FROM expense_suppliers WHERE LOWER(name) = LOWER(?)", (choice["name"],),
            ).fetchone()
            if existing is not None:
                return existing["id"]
            identity = str(uuid4())
            c.execute("INSERT INTO expense_suppliers(id, name) VALUES (?, ?)", (identity, choice["name"]))
            return identity

    @staticmethod
    def credit_status(identity: str) -> dict[str, Decimal]:
        with open_connection() as connection:
            ensure_schema(connection)
            row = connection.execute("SELECT * FROM expense_purchases WHERE id=?", (identity,)).fetchone()
            if row is None or row["kind"] != "Supplier Credit":
                raise ValueError("Select a saved supplier credit.")
            purchase = _load(connection, row)
            applied = applied_credit(connection, identity)
            refunded = bank_used(connection, identity)
            return dict(total=purchase.total, applied=applied, bank_matched=refunded,
                        remaining=purchase.total - applied - refunded)

    @staticmethod
    def references(
        kind: str, *, active_only: bool = False, connection: sqlite3.Connection | None = None
    ) -> list[dict]:
        table = REFERENCE_TABLES[kind]
        with nullcontext(connection) if connection is not None else open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                f"SELECT * FROM {table}" + (" WHERE active = 1" if active_only else "")
                + " ORDER BY LOWER(name)"
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def save_reference(
        kind: str, name: str, description: str = "", *, entity_id: str | None = None, active: bool = True,
    ) -> str:
        table = REFERENCE_TABLES[kind]
        name = name.strip()
        if not name:
            raise ValueError("Name is required.")
        identity = entity_id or str(uuid4())
        with open_connection() as connection:
            ensure_schema(connection)
            old = connection.execute(f"SELECT name FROM {table} WHERE id = ?", (identity,)).fetchone()
            if kind == "categories" and old and old["name"] in CHARGE_CATEGORIES:
                if name != old["name"] or not active:
                    raise ValueError("Tax and Shipping categories cannot be renamed or made inactive.")
            duplicate = connection.execute(
                f"SELECT id FROM {table} WHERE LOWER(name) = LOWER(?) AND id <> ?", (name, identity)
            ).fetchone()
            if duplicate:
                raise ValueError("That name already exists.")
            connection.execute(
                f"""INSERT INTO {table}(id, name, description, active) VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET name=excluded.name,
                    description=excluded.description, active=excluded.active""",
                (identity, name, description.strip(), int(active)),
            )
        return identity

    @staticmethod
    def load(entity_id: str) -> Purchase | None:
        with open_connection() as connection:
            ensure_schema(connection)
            row = connection.execute("SELECT * FROM expense_purchases WHERE id = ?", (entity_id,)).fetchone()
            return _load(connection, row) if row else None

    @staticmethod
    def all_purchases(*, connection: sqlite3.Connection | None = None) -> list[Purchase]:
        with nullcontext(connection) if connection is not None else open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                "SELECT * FROM expense_purchases ORDER BY expense_date DESC, created_at DESC, id"
            ).fetchall()
            return _load_many(connection, rows)

    @staticmethod
    def duplicate_references(purchase: Purchase) -> list[Purchase]:
        if not purchase.reference.strip():
            return []
        with open_connection() as connection:
            ensure_schema(connection)
            rows = connection.execute(
                "SELECT * FROM expense_purchases WHERE supplier_id = ? AND id <> ?"
                " ORDER BY expense_date DESC, created_at DESC, id",
                (purchase.supplier_id, purchase.entity_id),
            ).fetchall()
            rows = [row for row in rows if row["reference"].casefold() == purchase.reference.strip().casefold()]
            return _load_many(connection, rows)

    @staticmethod
    def save(purchase: Purchase) -> str:
        purchase.validate()
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            save_purchase(connection, purchase)
        return purchase.entity_id


def save_purchase(connection: sqlite3.Connection, purchase: Purchase) -> None:
    """Write inside an existing transaction; callers install the schema before beginning it."""
    purchase.validate()
    now = datetime.now(timezone.utc).isoformat()
    previous = connection.execute(
        "SELECT * FROM expense_purchases WHERE id = ?", (purchase.entity_id,)
    ).fetchone()
    validate_credit_allocations(connection, purchase, previous)
    supplier = connection.execute(
        "SELECT * FROM expense_suppliers WHERE id = ?", (purchase.supplier_id,)
    ).fetchone()
    if supplier is None or (
        not supplier["active"] and (previous is None or previous["supplier_id"] != purchase.supplier_id)
    ):
        raise ValueError("Choose an active supplier / payee.")
    existing_categories = {
        row["category_id"] for row in connection.execute(
            "SELECT category_id FROM expense_lines WHERE purchase_id = ?", (purchase.entity_id,)
        )
    }
    for line in purchase.lines:
        category = connection.execute(
            "SELECT * FROM expense_categories WHERE id = ?", (line.category_id,)
        ).fetchone()
        if category is None or category["name"] in CHARGE_CATEGORIES:
            raise ValueError("Choose an item category; use the Tax and Shipping fields for charges.")
        if not category["active"] and line.category_id not in existing_categories:
            raise ValueError("Choose an active item category.")
    due_date = iso_date(purchase.due_date, "Bill due date") if purchase.due_date else ""
    updated_at = (
        previous["updated_at"]
        if _only_bill_metadata_changed(connection, purchase, previous, due_date)
        else now
    )
    connection.execute(
        """INSERT INTO expense_purchases
        (id, supplier_id, expense_date, reference, notes, receipt, tax, shipping, created_at, updated_at, kind,
         paid_from, is_bill, due_date)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET supplier_id=excluded.supplier_id,
            expense_date=excluded.expense_date, reference=excluded.reference,
            notes=excluded.notes, receipt=excluded.receipt, tax=excluded.tax,
            shipping=excluded.shipping, updated_at=excluded.updated_at, kind=excluded.kind,
            paid_from=excluded.paid_from, is_bill=excluded.is_bill, due_date=excluded.due_date""",
        (
            purchase.entity_id, purchase.supplier_id, iso_date(purchase.expense_date),
            purchase.reference.strip(), purchase.notes.strip(), purchase.receipt.strip(),
            str(purchase.tax) if purchase.tax is not None else None,
            str(purchase.shipping) if purchase.shipping is not None else None,
            previous["created_at"] if previous else now, updated_at, purchase.kind, purchase.paid_from,
            int(purchase.is_bill), due_date,
        ),
    )
    connection.execute("DELETE FROM expense_credit_allocations WHERE credit_id=?", (purchase.entity_id,))
    connection.executemany("INSERT INTO expense_credit_allocations VALUES (?,?,?,?,?)", [
        (purchase.entity_id, a.purchase_id, str(a.amount), a.purpose, a.applied_date)
        for a in purchase.credit_allocations
    ])
    connection.execute("DELETE FROM expense_lines WHERE purchase_id = ?", (purchase.entity_id,))
    for position, line in enumerate(purchase.lines):
        connection.execute(
            """INSERT INTO expense_lines
            (id, purchase_id, position, category_id, supplier_part, description,
             pricing_mode, quantity, price) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                line.entity_id, purchase.entity_id, position, line.category_id,
                line.supplier_part.strip(), line.description.strip(), line.pricing_mode,
                str(line.quantity) if line.quantity is not None else None, str(line.price),
            ),
        )


def _only_bill_metadata_changed(
    connection: sqlite3.Connection,
    purchase: Purchase,
    previous: sqlite3.Row | None,
    due_date: str,
) -> bool:
    if previous is None or (
        previous["is_bill"] == int(purchase.is_bill) and previous["due_date"] == due_date
    ):
        return False
    header = (
        previous["supplier_id"], previous["expense_date"], previous["reference"], previous["notes"],
        previous["receipt"], previous["tax"], previous["shipping"], previous["kind"], previous["paid_from"],
    )
    updated_header = (
        purchase.supplier_id, iso_date(purchase.expense_date), purchase.reference.strip(), purchase.notes.strip(),
        purchase.receipt.strip(), str(purchase.tax) if purchase.tax is not None else None,
        str(purchase.shipping) if purchase.shipping is not None else None, purchase.kind, purchase.paid_from,
    )
    if header != updated_header:
        return False
    existing_lines = [
        tuple(row[key] for key in (
            "id", "category_id", "supplier_part", "description", "pricing_mode", "quantity", "price",
        ))
        for row in connection.execute(
            "SELECT id,category_id,supplier_part,description,pricing_mode,quantity,price "
            "FROM expense_lines WHERE purchase_id=? ORDER BY position",
            (purchase.entity_id,),
        )
    ]
    updated_lines = [
        (
            line.entity_id, line.category_id, line.supplier_part.strip(), line.description.strip(),
            line.pricing_mode, str(line.quantity) if line.quantity is not None else None, str(line.price),
        )
        for line in purchase.lines
    ]
    if existing_lines != updated_lines:
        return False
    existing_allocations = sorted(
        (row["purchase_id"], row["amount"], row["purpose"], row["applied_date"])
        for row in connection.execute(
            "SELECT purchase_id,amount,purpose,applied_date FROM expense_credit_allocations WHERE credit_id=?",
            (purchase.entity_id,),
        )
    )
    updated_allocations = sorted(
        (item.purchase_id, str(item.amount), item.purpose, item.applied_date)
        for item in purchase.credit_allocations
    )
    return existing_allocations == updated_allocations


def applied_credit(connection, identity: str) -> Decimal:
    return sum((Decimal(row[0]) for row in connection.execute(
        "SELECT amount FROM expense_credit_allocations WHERE (credit_id=? OR purchase_id=?)"
        " AND purpose='Applied to Purchase'", (identity, identity))), ZERO)


def bank_used(connection, identity: str) -> Decimal:
    if not table_exists(connection, "finance_bank_allocations"):
        return ZERO
    return sum((Decimal(row[0]) for row in connection.execute(
        "SELECT amount FROM finance_bank_allocations WHERE source='Expense' AND source_id=?", (identity,))), ZERO)


def validate_credit_allocations(connection, purchase: Purchase, previous) -> None:
    if previous and previous["kind"] != purchase.kind:
        raise ValueError("A saved record cannot change between Expense and Supplier Credit; create a new record.")
    linked = connection.execute(
        "SELECT * FROM expense_credit_allocations WHERE purchase_id=?", (purchase.entity_id,)
    ).fetchall()
    if linked and previous and previous["supplier_id"] != purchase.supplier_id:
        raise ValueError("Remove linked credits before changing this purchase's supplier.")
    if any(Decimal(row["amount"]) > purchase.total for row in linked):
        raise ValueError("Linked credit allocations exceed the purchase total; review the credits first.")
    if any(row["purpose"] == "Applied to Purchase" and row["applied_date"] < purchase.expense_date
           for row in linked):
        raise ValueError("Purchase date cannot be after its credit application date; review the credit first.")
    used = bank_used(connection, purchase.entity_id)
    if used and purchase.paid_from == OWNER_FUNDS:
        raise ValueError("This expense is matched to a bank payment. Remove the bank match in Finance > "
                         "Reconciliation before marking it paid from owner personal funds.")
    if used and previous and previous["supplier_id"] != purchase.supplier_id:
        raise ValueError("Remove bank matches before changing this record's supplier.")
    applied = (sum((a.amount for a in purchase.credit_allocations if a.purpose == "Applied to Purchase"), ZERO)
               if purchase.kind == "Supplier Credit" else applied_credit(connection, purchase.entity_id))
    if applied and used + applied > purchase.total:
        raise ValueError("Applied credits plus bank matches exceed the record total; review settlements first.")
    if purchase.kind == "Supplier Credit" and used > purchase.total:
        raise ValueError("Credit is smaller than its existing bank refunds; review matches first.")
    for allocation in purchase.credit_allocations:
        row = connection.execute("SELECT * FROM expense_purchases WHERE id=?",
                                 (allocation.purchase_id,)).fetchone()
        if row is None or row["kind"] != "Expense" or row["supplier_id"] != purchase.supplier_id:
            raise ValueError("Credit allocations must link to existing expenses from the same supplier.")
        target = _load(connection, row)
        if allocation.amount > target.total:
            raise ValueError("Credit allocation exceeds the linked purchase total.")
        if allocation.purpose == "Applied to Purchase":
            if allocation.applied_date < target.expense_date:
                raise ValueError("A credit cannot be applied before the target purchase date.")
            other = sum((Decimal(r[0]) for r in connection.execute(
                "SELECT amount FROM expense_credit_allocations WHERE purchase_id=? AND credit_id<>?"
                " AND purpose='Applied to Purchase'", (target.entity_id, purchase.entity_id))), ZERO)
            if bank_used(connection, target.entity_id) + other + allocation.amount > target.total:
                raise ValueError("Credit application exceeds this purchase's unpaid/unmatched balance.")
