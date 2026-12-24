"""Finance reporting, planning, bank reconciliation and source-linked ledger integration."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from decimal import Decimal

from expense_tracker.expense_model import ZERO, iso_date, money, number
from expense_tracker.persistence import ExpenseStore, ensure_schema as ensure_expense_schema
from expense_tracker.reporting import expense_rows
from customer_registry.persistence import ensure_schema as ensure_customer_schema
from invoicing.persistence import ensure_schema as ensure_invoice_schema
from master_schedule.persistence import ScheduleStore, ensure_schema as ensure_schedule_schema
from po_builder.persistence import historical_unit_prices
from qms_common.customer_links import current_customer_names
from qms_common.database import (
    DatabaseError,
    StaleRecordError,
    begin_write,
    initialize_database,
    open_connection,
    run_script,
    schema_setup,
    stamp_after,
)
from qms_common.database_adapter import PostgreSQLConnection
from ledger.persistence import TABLES as LEDGER_TABLES

from .finance_model import Adjustment, BudgetItem, FinanceData, OrderRevenue, Revenue, Scenario, TimedRevenue
from .reconciliation import TABLES as BANK_TABLES

TABLES = (
    "finance_scenarios", "finance_budget_items", "finance_adjustments", "finance_tax_mappings",
    *BANK_TABLES, *LEDGER_TABLES,
)


@schema_setup
def ensure_schema(connection: sqlite3.Connection, *, seed: bool = True) -> None:
    initialize_database(connection)
    ensure_expense_schema(connection)
    name_collation = "" if isinstance(connection, PostgreSQLConnection) else " COLLATE NOCASE"
    run_script(connection, f"""
        CREATE TABLE IF NOT EXISTS finance_tax_mappings (
            category_id TEXT PRIMARY KEY REFERENCES expense_categories(id),
            tax_category TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS finance_scenarios (
            id TEXT PRIMARY KEY, name TEXT NOT NULL{name_collation} UNIQUE,
            year INTEGER NOT NULL, start_month INTEGER NOT NULL,
            tax_percent TEXT NOT NULL, monthly_revenue TEXT NOT NULL,
            monthly_purchases TEXT NOT NULL, include_schedule INTEGER NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS finance_budget_items (
            id TEXT PRIMARY KEY,
            scenario_id TEXT NOT NULL REFERENCES finance_scenarios(id) ON DELETE CASCADE,
            position INTEGER NOT NULL, name TEXT NOT NULL,
            category_id TEXT NOT NULL REFERENCES expense_categories(id),
            basis TEXT NOT NULL, amount TEXT NOT NULL, hours_per_week TEXT NOT NULL,
            weeks_per_month TEXT NOT NULL, starts TEXT NOT NULL, ends TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS finance_adjustments (
            id TEXT PRIMARY KEY,
            scenario_id TEXT NOT NULL REFERENCES finance_scenarios(id) ON DELETE CASCADE,
            position INTEGER NOT NULL, name TEXT NOT NULL, month INTEGER NOT NULL,
            kind TEXT NOT NULL, amount TEXT NOT NULL
        );
    """)
    if isinstance(connection, PostgreSQLConnection):
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS finance_scenarios_name_ci_idx "
            "ON finance_scenarios (LOWER(name))"
        )
    migrated = connection.execute("SELECT version FROM schema_migrations WHERE module='finance'").fetchone()
    if migrated is None and seed:
        if not connection.execute("SELECT 1 FROM finance_scenarios").fetchone():
            categories = {row["name"]: row["id"] for row in connection.execute("SELECT id,name FROM expense_categories")}
            scenario = Scenario()
            # Starter budget lines with blank amounts for the shop to fill in.
            definitions = (
                ("Website", "OFFICE", "Annual", "0"),
                ("Email", "OFFICE", "Monthly", "0"),
                ("Software", "OFFICE", "Monthly", "0"),
                ("Rent", "RENTS", "Monthly", "0"),
                ("Salary", "PAYROLL", "Monthly", "0"),
                ("Employee", "PAYROLL", "Hourly", "0"),
            )
            # Match canonical names when present; renamed categories must be selected explicitly.
            for name, category, basis, amount in definitions:
                if category not in categories:
                    raise DatabaseError(f"Cannot prefill Finance budgets: category {category} is missing.")
                scenario.budgets.append(BudgetItem(
                    name=name, category_id=categories[category], basis=basis, amount=Decimal(amount)
                ))
            _save(connection, scenario)
        connection.execute(
            "INSERT INTO schema_migrations(module,version,applied_at) VALUES ('finance',1,?)",
            (datetime.now(timezone.utc).isoformat(),),
        )
    from .reconciliation import ensure_schema as ensure_bank_schema
    ensure_bank_schema(connection)


def _save(connection: sqlite3.Connection, scenario: Scenario) -> str:
    scenario.validate()
    current = connection.execute(
        "SELECT updated_at FROM finance_scenarios WHERE id=?", (scenario.entity_id,),
    ).fetchone()
    duplicate = connection.execute(
        "SELECT 1 FROM finance_scenarios WHERE LOWER(name)=LOWER(?) AND id<>?",
        (scenario.name.strip(), scenario.entity_id),
    ).fetchone()
    if duplicate:
        raise ValueError("A scenario with that name already exists.")
    if (current["updated_at"] if current else "") != scenario.updated_at:
        raise StaleRecordError("This scenario changed on another computer. Refresh before saving.")
    for budget in scenario.budgets:
        if not connection.execute("SELECT 1 FROM expense_categories WHERE id=?", (budget.category_id,)).fetchone():
            raise ValueError(f"Budget {budget.name!r} has an unknown expense category.")
    now = stamp_after(scenario.updated_at or None, datetime.now(timezone.utc))
    connection.execute(
        """INSERT INTO finance_scenarios
        (id,name,year,start_month,tax_percent,monthly_revenue,monthly_purchases,include_schedule,created_at,updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET name=excluded.name,year=excluded.year,
        start_month=excluded.start_month,tax_percent=excluded.tax_percent,
        monthly_revenue=excluded.monthly_revenue,monthly_purchases=excluded.monthly_purchases,
        include_schedule=excluded.include_schedule,updated_at=excluded.updated_at""",
        (scenario.entity_id, scenario.name.strip(), scenario.year, scenario.start_month,
         str(scenario.tax_percent), str(scenario.monthly_revenue), str(scenario.monthly_purchases),
         int(scenario.include_schedule), now, now),
    )
    connection.execute("DELETE FROM finance_budget_items WHERE scenario_id=?", (scenario.entity_id,))
    connection.execute("DELETE FROM finance_adjustments WHERE scenario_id=?", (scenario.entity_id,))
    for position, item in enumerate(scenario.budgets):
        connection.execute(
            "INSERT INTO finance_budget_items VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (item.entity_id, scenario.entity_id, position, item.name.strip(), item.category_id,
             item.basis, str(item.amount), str(item.hours_per_week), str(item.weeks_per_month),
             item.starts, item.ends),
        )
    for position, item in enumerate(scenario.adjustments):
        connection.execute(
            "INSERT INTO finance_adjustments VALUES (?,?,?,?,?,?,?)",
            (item.entity_id, scenario.entity_id, position, item.name.strip(), item.month, item.kind, str(item.amount)),
        )
    return now


class ScenarioStore:
    @staticmethod
    def list_summaries() -> list[dict]:
        with open_connection() as connection:
            ensure_schema(connection)
            return [dict(row) for row in connection.execute(
                "SELECT id,name,year FROM finance_scenarios ORDER BY LOWER(name)"
            )]

    @staticmethod
    def load(entity_id: str) -> Scenario:
        with open_connection() as connection:
            ensure_schema(connection)
            row = connection.execute("SELECT * FROM finance_scenarios WHERE id=?", (entity_id,)).fetchone()
            if row is None:
                raise ValueError("The selected scenario no longer exists.")
            budgets = connection.execute(
                "SELECT * FROM finance_budget_items WHERE scenario_id=? ORDER BY position", (entity_id,)
            ).fetchall()
            adjustments = connection.execute(
                "SELECT * FROM finance_adjustments WHERE scenario_id=? ORDER BY position", (entity_id,)
            ).fetchall()
        return Scenario(
            entity_id=row["id"], updated_at=row["updated_at"], name=row["name"], year=row["year"],
            start_month=row["start_month"],
            tax_percent=Decimal(row["tax_percent"]), monthly_revenue=Decimal(row["monthly_revenue"]),
            monthly_purchases=Decimal(row["monthly_purchases"]), include_schedule=bool(row["include_schedule"]),
            budgets=[BudgetItem(
                entity_id=b["id"], name=b["name"], category_id=b["category_id"], basis=b["basis"],
                amount=Decimal(b["amount"]), hours_per_week=Decimal(b["hours_per_week"]),
                weeks_per_month=Decimal(b["weeks_per_month"]), starts=b["starts"], ends=b["ends"],
            ) for b in budgets],
            adjustments=[Adjustment(
                entity_id=a["id"], name=a["name"], month=a["month"], kind=a["kind"], amount=Decimal(a["amount"]),
            ) for a in adjustments],
        )

    @staticmethod
    def save(scenario: Scenario) -> None:
        scenario.validate()
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            updated_at = _save(connection, scenario)
        scenario.updated_at = updated_at


def load_data() -> FinanceData:
    """Load actual source records and fail visibly on invalid dates or monetary values."""
    from .reconciliation import ensure_schema as ensure_bank_schema, other_income, cash_snapshot
    with open_connection() as connection:
        ensure_invoice_schema(connection)
        ensure_customer_schema(connection)
        ensure_expense_schema(connection)
        ensure_schedule_schema(connection)
        ensure_bank_schema(connection)
        connection.commit()
        # One read transaction, so invoices, expenses and the schedule are the same moment's data
        # even while another PC is saving.
        connection.execute("BEGIN")
        invoice_rows = connection.execute(
            """SELECT i.id,i.invoice_number,i.customer,i.customer_id,i.date,i.paid_date,i.terms,i.customer_po_number,
            l.extended_price,l.purchase_order_line_item_id
            FROM invoices i LEFT JOIN invoice_line_items l ON l.invoice_id=i.id
            ORDER BY i.date,i.id,l.position"""
        ).fetchall()
        # A blanket closeout with nothing left to bill is a real $0 invoice with no lines.
        closeout_ids = {row[0] for row in connection.execute("SELECT DISTINCT invoice_id FROM blanket_closeout_rows")}
        received = {row["id"]: row["date_received"] for row in connection.execute(
            "SELECT id,date_received FROM purchase_orders"
        )}
        customer_names = current_customer_names(connection)
        customer_terms = {row["name"].strip().casefold(): row["default_terms"]
                          for row in connection.execute("SELECT name,default_terms FROM customers")}
        historical_prices = historical_unit_prices(connection)
        historical_years = {
            row["line_id"]: row["reporting_year"]
            for row in connection.execute("SELECT line_id,reporting_year FROM historical_order_line_prices")
        }
        suppliers = ExpenseStore.references("suppliers", connection=connection)
        categories = ExpenseStore.references("categories", connection=connection)
        purchases = ExpenseStore.all_purchases(connection=connection)
        schedule = ScheduleStore.load_rows(include_closed=True, connection=connection)
        bank_income = other_income(connection)
        cash_entries, cash_warnings = cash_snapshot(connection)
    grouped: dict[str, Revenue] = {}
    totals: dict[str, Decimal] = {}
    billed_by_line: dict[str, Decimal] = {}
    try:
        for row in invoice_rows:
            identity = row["id"]
            if identity not in grouped:
                grouped[identity] = Revenue(
                    identity, row["invoice_number"], customer_names.get(row["customer_id"] or "", row["customer"]), iso_date(row["date"], "Invoice date"),
                    iso_date(row["paid_date"], "Paid date") if row["paid_date"] else "",
                    row["terms"], ZERO, row["customer_po_number"],
                )
                totals[identity] = ZERO
            if row["extended_price"] is None:
                if identity in closeout_ids:
                    continue
                raise ValueError(f"Invoice {row['invoice_number']} has no line items.")
            amount = money(str(row["extended_price"]), "Invoice extension")
            totals[identity] += amount
            line_id = row["purchase_order_line_item_id"]
            billed_by_line[line_id] = billed_by_line.get(line_id, ZERO) + amount
        revenues = [
            Revenue(r.entity_id, r.invoice_number, r.customer, r.invoice_date, r.paid_date,
                    r.terms, totals[r.entity_id], r.po_number)
            for r in grouped.values()
        ]
        expenses = expense_rows(purchases, suppliers, categories)
        for expense in expenses:
            iso_date(expense.expense_date, "Expense date")
        orders = []
        historical_orders = []
        for row in schedule:
            if row.line_id in historical_prices:
                historical_orders.append(TimedRevenue(
                    "PO", row.purchase_order_id, row.line_id,
                    iso_date(received[row.purchase_order_id], "Historical PO received date"),
                    row.customer, row.po_number,
                    f"Historical order value: {row.part_number} {row.revision} | "
                    f"Received {received[row.purchase_order_id]}; due {row.due_date}; "
                    "not evidence of invoicing, payment or cash flow",
                    money(historical_prices[row.line_id] * row.quantity),
                    due_date=iso_date(row.due_date, "Historical PO due date") if row.due_date else "",
                    reporting_year=historical_years.get(row.line_id),
                ))
                continue
            remaining = 0 if row.is_closed_out_balance else max(
                row.quantity - row.quantity_invoiced
                - (row.released_quantity if row.order_type == "Blanket" else 0), 0,
            )
            price = None if row.unit_price is None else number(str(row.unit_price), "Order unit price")
            planned = ZERO if not remaining else money(price * remaining) if price is not None else None
            terms = (row.latest_invoice.terms.strip() if row.latest_invoice else "") or (
                customer_terms.get(row.customer.strip().casefold(), "").strip()
            )
            assumed_terms = not terms
            orders.append(OrderRevenue(
                row.purchase_order_id, row.line_id, row.po_number, row.customer,
                (f"{row.part_number} {row.revision}".strip()
                 + (f" | Release from {row.blanket_po_number}" if row.order_type == "Release" else "")),
                received[row.purchase_order_id],
                row.due_date, terms or "NET45", billed_by_line.get(row.line_id, ZERO), planned,
                row.is_blanket_balance, assumed_terms,
                remaining if row.order_type == "Blanket" else None,
            ))
        historical_ids = set(historical_prices)
        return FinanceData(
            revenues, expenses, [row for row in schedule if row.line_id not in historical_ids],
            categories, orders, historical_orders, [
                TimedRevenue(
                    "Bank Other Income", row["id"], row["id"], iso_date(row["date"]),
                    "Bank other income", row["id"], row["description"] + " | " + row["notes"],
                    money(row["amount"]),
                ) for row in bank_income
            ], cash_entries, cash_warnings,
        )
    except ValueError as error:
        raise DatabaseError(f"Finance source data is invalid: {error}") from error
