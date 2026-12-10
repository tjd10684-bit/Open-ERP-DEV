"""Persistence and posting invariants for the general ledger."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from calendar import monthrange
from datetime import date, datetime, timezone
from hashlib import sha256
from uuid import uuid4

from qms_common.database import (
    begin_write,
    initialize_database,
    open_connection,
    record_schema_version,
    run_script,
    schema_setup,
    table_exists,
)

TABLES = (
    "gl_accounts",
    "gl_account_mappings",
    "gl_journal_entries",
    "gl_journal_lines",
    "gl_opening_balance_records",
)

_BASE_ACCOUNTS = (
    (1000, "Cash and cash equivalents", "Asset", "Debit", 1, "cash_group"),
    (2000, "Liabilities", "Liability", "Credit", 1, "liability_group"),
    (1090, "Unverified receipts clearing", "Asset", "Debit", 0, "unverified_receipts"),
    (1095, "Bank verification clearing", "Asset", "Debit", 0, "bank_verification"),
    (1098, "Owner-held funds clearing", "Asset", "Debit", 0, "owner_account_clearing"),
    (1500, "Equipment - capitalization review", "Asset", "Debit", 0, "equipment_review"),
    (3000, "Equity", "Equity", "Credit", 1, "equity_group"),
    (3010, "Owner contributions", "Equity", "Credit", 0, "owner_contributions"),
    (3020, "Owner draws", "Equity", "Debit", 0, "owner_draws"),
    (3100, "Opening balance equity", "Equity", "Credit", 0, "opening_equity"),
    (4000, "Income", "Income", "Credit", 1, "income_group"),
    (4010, "Sales income", "Income", "Credit", 0, "sales_income"),
    (4090, "Other income", "Income", "Credit", 0, "other_income"),
    (5000, "Cost of goods sold", "Expense", "Debit", 1, "cogs_group"),
    (5010, "Direct materials - provisional", "Expense", "Debit", 0, "cogs_materials"),
    (5020, "Outside processing - provisional", "Expense", "Debit", 0, "cogs_outside"),
    (5030, "Contract labor - provisional", "Expense", "Debit", 0, "cogs_contract_labor"),
    (6000, "Operating expenses", "Expense", "Debit", 1, "expense_group"),
    (6010, "Other operating expense", "Expense", "Debit", 0, "other_expense"),
)


@dataclass(frozen=True)
class JournalLine:
    account_id: str
    debit_cents: int = 0
    credit_cents: int = 0
    description: str = ""
    source_kind: str | None = None
    source_id: str | None = None

    def validate(self) -> None:
        for label, amount in (("debit", self.debit_cents), ("credit", self.credit_cents)):
            if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
                raise ValueError(f"Journal {label} must be a non-negative integer number of cents.")
        if (self.debit_cents > 0) == (self.credit_cents > 0):
            raise ValueError("Each journal line must have either a debit or a credit.")
        if not self.account_id:
            raise ValueError("Choose an account for every journal line.")


@schema_setup
def ensure_schema(connection: sqlite3.Connection) -> None:
    initialize_database(connection)
    run_script(connection, """
        CREATE TABLE IF NOT EXISTS gl_accounts (
            id TEXT PRIMARY KEY,
            account_number INTEGER NOT NULL UNIQUE CHECK(account_number > 0),
            name TEXT NOT NULL COLLATE NOCASE UNIQUE,
            account_type TEXT NOT NULL CHECK(account_type IN ('Asset','Liability','Equity','Income','Expense')),
            normal_balance TEXT NOT NULL CHECK(normal_balance IN ('Debit','Credit')),
            is_group INTEGER NOT NULL DEFAULT 0 CHECK(is_group IN (0,1)),
            parent_account_id TEXT REFERENCES gl_accounts(id) ON DELETE SET NULL,
            system_role TEXT UNIQUE,
            active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1))
        );
        CREATE TABLE IF NOT EXISTS gl_account_mappings (
            source_kind TEXT NOT NULL,
            source_id TEXT NOT NULL,
            account_id TEXT NOT NULL REFERENCES gl_accounts(id) ON DELETE RESTRICT,
            mapping_status TEXT NOT NULL DEFAULT 'approved'
                CHECK(mapping_status IN ('approved','provisional')),
            PRIMARY KEY(source_kind, source_id)
        );
        CREATE TABLE IF NOT EXISTS gl_journal_entries (
            id TEXT PRIMARY KEY,
            entry_date TEXT NOT NULL,
            memo TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('DRAFT','POSTED')),
            origin_kind TEXT,
            origin_id TEXT,
            source_hash TEXT,
            reversal_of_entry_id TEXT REFERENCES gl_journal_entries(id) ON DELETE RESTRICT,
            created_at TEXT NOT NULL,
            posted_at TEXT,
            CHECK((origin_kind IS NULL) = (origin_id IS NULL)),
            CHECK((origin_kind IS NULL) = (source_hash IS NULL)),
            UNIQUE(origin_kind, origin_id, source_hash)
        );
        CREATE INDEX IF NOT EXISTS gl_journal_entries_date_idx
            ON gl_journal_entries(entry_date, status);
        CREATE TABLE IF NOT EXISTS gl_accounting_periods (
            starts TEXT PRIMARY KEY,
            ends TEXT NOT NULL,
            closed_at TEXT NOT NULL,
            closed_by TEXT NOT NULL,
            snapshot_hash TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS gl_period_events (
            id TEXT PRIMARY KEY,
            starts TEXT NOT NULL,
            ends TEXT NOT NULL,
            action TEXT NOT NULL CHECK(action IN ('Closed','Reopened')),
            actor TEXT NOT NULL,
            reason TEXT NOT NULL,
            snapshot_hash TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS gl_period_events_starts_idx
            ON gl_period_events(starts,recorded_at);
        CREATE TRIGGER IF NOT EXISTS gl_closed_period_entry_insert
        BEFORE INSERT ON gl_journal_entries
        WHEN EXISTS (
            SELECT 1 FROM gl_accounting_periods
            WHERE starts<=NEW.entry_date AND ends>=NEW.entry_date
        )
        BEGIN
            SELECT RAISE(ABORT, 'This accounting period is closed.');
        END;
        CREATE TRIGGER IF NOT EXISTS gl_closed_period_entry_update
        BEFORE UPDATE OF entry_date,status ON gl_journal_entries
        WHEN EXISTS (
            SELECT 1 FROM gl_accounting_periods
            WHERE (starts<=OLD.entry_date AND ends>=OLD.entry_date)
               OR (starts<=NEW.entry_date AND ends>=NEW.entry_date)
        )
        BEGIN
            SELECT RAISE(ABORT, 'This accounting period is closed.');
        END;
        CREATE UNIQUE INDEX IF NOT EXISTS gl_journal_entries_reversal_idx
            ON gl_journal_entries(reversal_of_entry_id)
            WHERE reversal_of_entry_id IS NOT NULL;
        CREATE TABLE IF NOT EXISTS gl_journal_lines (
            id TEXT PRIMARY KEY,
            entry_id TEXT NOT NULL REFERENCES gl_journal_entries(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK(position >= 0),
            account_id TEXT NOT NULL REFERENCES gl_accounts(id) ON DELETE RESTRICT,
            description TEXT NOT NULL DEFAULT '',
            debit_cents INTEGER NOT NULL DEFAULT 0 CHECK(typeof(debit_cents)='integer' AND debit_cents >= 0),
            credit_cents INTEGER NOT NULL DEFAULT 0 CHECK(typeof(credit_cents)='integer' AND credit_cents >= 0),
            source_kind TEXT,
            source_id TEXT,
            CHECK((debit_cents > 0 AND credit_cents = 0) OR
                  (credit_cents > 0 AND debit_cents = 0)),
            UNIQUE(entry_id, position)
        );
        CREATE TABLE IF NOT EXISTS gl_opening_balance_records (
            starts TEXT NOT NULL,
            account_id TEXT NOT NULL REFERENCES gl_accounts(id) ON DELETE RESTRICT,
            balance_cents INTEGER NOT NULL
                CHECK(typeof(balance_cents)='integer' AND balance_cents >= 0),
            entry_id TEXT REFERENCES gl_journal_entries(id) ON DELETE RESTRICT,
            confirmed_by TEXT NOT NULL,
            confirmed_at TEXT NOT NULL,
            input_hash TEXT NOT NULL,
            PRIMARY KEY(starts,account_id)
        );
        CREATE INDEX IF NOT EXISTS gl_journal_lines_account_idx
            ON gl_journal_lines(account_id, entry_id);
        CREATE TRIGGER IF NOT EXISTS gl_posted_entry_balanced
        BEFORE UPDATE OF status ON gl_journal_entries
        WHEN OLD.status='DRAFT' AND NEW.status='POSTED'
        BEGIN
            SELECT CASE WHEN
                (SELECT COUNT(*) FROM gl_journal_lines WHERE entry_id=NEW.id) < 2 OR
                (SELECT COALESCE(SUM(debit_cents),0) FROM gl_journal_lines WHERE entry_id=NEW.id) <= 0 OR
                (SELECT COALESCE(SUM(debit_cents),0) FROM gl_journal_lines WHERE entry_id=NEW.id) !=
                (SELECT COALESCE(SUM(credit_cents),0) FROM gl_journal_lines WHERE entry_id=NEW.id)
            THEN RAISE(ABORT, 'A posted journal entry must contain at least two balanced lines.') END;
        END;
        CREATE TRIGGER IF NOT EXISTS gl_posted_entry_immutable
        BEFORE UPDATE ON gl_journal_entries
        WHEN OLD.status='POSTED'
        BEGIN
            SELECT RAISE(ABORT, 'Posted journal entries are immutable; create a reversing entry.');
        END;
        CREATE TRIGGER IF NOT EXISTS gl_posted_entry_no_delete
        BEFORE DELETE ON gl_journal_entries
        WHEN OLD.status='POSTED'
        BEGIN
            SELECT RAISE(ABORT, 'Posted journal entries cannot be deleted; create a reversing entry.');
        END;
        CREATE TRIGGER IF NOT EXISTS gl_posted_lines_no_insert
        BEFORE INSERT ON gl_journal_lines
        WHEN (SELECT status FROM gl_journal_entries WHERE id=NEW.entry_id)='POSTED'
        BEGIN
            SELECT RAISE(ABORT, 'Lines cannot be added to a posted journal entry.');
        END;
        CREATE TRIGGER IF NOT EXISTS gl_posted_lines_no_update
        BEFORE UPDATE ON gl_journal_lines
        WHEN (SELECT status FROM gl_journal_entries WHERE id=OLD.entry_id)='POSTED'
        BEGIN
            SELECT RAISE(ABORT, 'Posted journal lines are immutable; create a reversing entry.');
        END;
        CREATE TRIGGER IF NOT EXISTS gl_posted_lines_no_delete
        BEFORE DELETE ON gl_journal_lines
        WHEN (SELECT status FROM gl_journal_entries WHERE id=OLD.entry_id)='POSTED'
        BEGIN
            SELECT RAISE(ABORT, 'Posted journal lines cannot be deleted; create a reversing entry.');
        END;
        CREATE TRIGGER IF NOT EXISTS gl_lines_postable_accounts
        BEFORE INSERT ON gl_journal_lines
        WHEN NOT EXISTS (
            SELECT 1 FROM gl_accounts
            WHERE id=NEW.account_id AND active=1 AND is_group=0
        )
        BEGIN
            SELECT RAISE(ABORT, 'Journal lines require an active posting account.');
        END;
    """)
    _migrate_account_mappings(connection)
    _seed_accounts(connection)
    _ensure_period_lock_triggers(connection)
    record_schema_version(connection, "ledger", 4)


def _ensure_period_lock_triggers(connection: sqlite3.Connection) -> None:
    if not table_exists(connection, "finance_bank_transactions"):
        return
    run_script(connection, """
            CREATE TRIGGER IF NOT EXISTS gl_closed_bank_transaction_insert
            BEFORE INSERT ON finance_bank_transactions
            WHEN EXISTS (
                SELECT 1 FROM gl_accounting_periods
                WHERE starts<=NEW.date AND ends>=NEW.date
            )
            BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
            CREATE TRIGGER IF NOT EXISTS gl_closed_bank_transaction_update
            BEFORE UPDATE ON finance_bank_transactions
            WHEN EXISTS (
                SELECT 1 FROM gl_accounting_periods
                WHERE (starts<=OLD.date AND ends>=OLD.date)
                   OR (starts<=NEW.date AND ends>=NEW.date)
            )
            BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
            CREATE TRIGGER IF NOT EXISTS gl_closed_bank_transaction_delete
            BEFORE DELETE ON finance_bank_transactions
            WHEN EXISTS (
                SELECT 1 FROM gl_accounting_periods
                WHERE starts<=OLD.date AND ends>=OLD.date
            )
            BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
        """)
    if table_exists(connection, "finance_bank_allocations") and table_exists(
        connection, "finance_bank_transactions"
    ):
        run_script(connection, """
            CREATE TRIGGER IF NOT EXISTS gl_closed_bank_allocation_insert
            BEFORE INSERT ON finance_bank_allocations
            WHEN EXISTS (
                SELECT 1 FROM finance_bank_transactions t
                JOIN gl_accounting_periods p ON p.starts<=t.date AND p.ends>=t.date
                WHERE t.id=NEW.transaction_id
            )
            BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
            CREATE TRIGGER IF NOT EXISTS gl_closed_bank_allocation_update
            BEFORE UPDATE ON finance_bank_allocations
            WHEN EXISTS (
                SELECT 1 FROM finance_bank_transactions t
                JOIN gl_accounting_periods p ON p.starts<=t.date AND p.ends>=t.date
                WHERE t.id=OLD.transaction_id OR t.id=NEW.transaction_id
            )
            BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
            CREATE TRIGGER IF NOT EXISTS gl_closed_bank_allocation_delete
            BEFORE DELETE ON finance_bank_allocations
            WHEN EXISTS (
                SELECT 1 FROM finance_bank_transactions t
                JOIN gl_accounting_periods p ON p.starts<=t.date AND p.ends>=t.date
                WHERE t.id=OLD.transaction_id
            )
            BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
        """)
    if table_exists(connection, "finance_bank_periods"):
        run_script(connection, """
            CREATE TRIGGER IF NOT EXISTS gl_closed_statement_insert
            BEFORE INSERT ON finance_bank_periods
            WHEN EXISTS (
                SELECT 1 FROM gl_accounting_periods
                WHERE starts<=NEW.ends AND ends>=NEW.starts
            )
            BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
            CREATE TRIGGER IF NOT EXISTS gl_closed_statement_update
            BEFORE UPDATE ON finance_bank_periods
            WHEN EXISTS (
                SELECT 1 FROM gl_accounting_periods
                WHERE (starts<=OLD.ends AND ends>=OLD.starts)
                   OR (starts<=NEW.ends AND ends>=NEW.starts)
            )
            BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
            CREATE TRIGGER IF NOT EXISTS gl_closed_statement_delete
            BEFORE DELETE ON finance_bank_periods
            WHEN EXISTS (
                SELECT 1 FROM gl_accounting_periods
                WHERE starts<=OLD.ends AND ends>=OLD.starts
            )
            BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
        """)
    if table_exists(connection, "expense_purchases"):
        run_script(connection, """
            CREATE TRIGGER IF NOT EXISTS gl_closed_expense_insert
            BEFORE INSERT ON expense_purchases
            WHEN EXISTS (
                SELECT 1 FROM gl_accounting_periods
                WHERE starts<=NEW.expense_date AND ends>=NEW.expense_date
            )
            BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
            CREATE TRIGGER IF NOT EXISTS gl_closed_expense_update
            BEFORE UPDATE OF supplier_id,expense_date,reference,notes,tax,shipping,receipt,kind,paid_from
            ON expense_purchases
            WHEN EXISTS (
                SELECT 1 FROM gl_accounting_periods
                WHERE (starts<=OLD.expense_date AND ends>=OLD.expense_date)
                   OR (starts<=NEW.expense_date AND ends>=NEW.expense_date)
            ) OR EXISTS (
                SELECT 1 FROM gl_journal_entries e
                WHERE e.origin_kind='owner_expense' AND e.origin_id=OLD.id
                  AND e.status='POSTED'
                  AND EXISTS (SELECT 1 FROM gl_accounting_periods p
                              WHERE p.starts<=e.entry_date AND p.ends>=e.entry_date)
            ) OR EXISTS (
                SELECT 1 FROM finance_bank_allocations a
                JOIN finance_bank_transactions t ON t.id=a.transaction_id
                JOIN gl_accounting_periods p ON p.starts<=t.date AND p.ends>=t.date
                WHERE a.source='Expense' AND a.source_id=OLD.id
            )
            BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
            CREATE TRIGGER IF NOT EXISTS gl_closed_expense_delete
            BEFORE DELETE ON expense_purchases
            WHEN EXISTS (
                SELECT 1 FROM gl_accounting_periods
                WHERE starts<=OLD.expense_date AND ends>=OLD.expense_date
            ) OR EXISTS (
                SELECT 1 FROM gl_journal_entries e
                WHERE e.origin_kind='owner_expense' AND e.origin_id=OLD.id
                  AND e.status='POSTED'
                  AND EXISTS (SELECT 1 FROM gl_accounting_periods p
                              WHERE p.starts<=e.entry_date AND p.ends>=e.entry_date)
            ) OR EXISTS (
                SELECT 1 FROM finance_bank_allocations a
                JOIN finance_bank_transactions t ON t.id=a.transaction_id
                JOIN gl_accounting_periods p ON p.starts<=t.date AND p.ends>=t.date
                WHERE a.source='Expense' AND a.source_id=OLD.id
            )
            BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
        """)
        if table_exists(connection, "finance_bank_allocations") and table_exists(
            connection, "finance_bank_transactions"
        ):
            run_script(connection, """
                CREATE TRIGGER IF NOT EXISTS gl_closed_expense_line_insert
                BEFORE INSERT ON expense_lines
                WHEN EXISTS (
                    SELECT 1 FROM expense_purchases p
                    JOIN finance_bank_allocations a ON a.source='Expense' AND a.source_id=p.id
                    JOIN finance_bank_transactions t ON t.id=a.transaction_id
                    JOIN gl_accounting_periods g ON g.starts<=t.date AND g.ends>=t.date
                    WHERE p.id=NEW.purchase_id
                ) OR EXISTS (
                    SELECT 1 FROM gl_journal_entries e
                    WHERE e.origin_kind='owner_expense' AND e.origin_id=NEW.purchase_id
                      AND e.status='POSTED'
                      AND EXISTS (SELECT 1 FROM gl_accounting_periods g
                                  WHERE g.starts<=e.entry_date AND g.ends>=e.entry_date)
                )
                BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
                CREATE TRIGGER IF NOT EXISTS gl_closed_expense_line_update
                BEFORE UPDATE ON expense_lines
                WHEN EXISTS (
                    SELECT 1 FROM expense_purchases p
                    JOIN finance_bank_allocations a ON a.source='Expense' AND a.source_id=p.id
                    JOIN finance_bank_transactions t ON t.id=a.transaction_id
                    JOIN gl_accounting_periods g ON g.starts<=t.date AND g.ends>=t.date
                    WHERE p.id=OLD.purchase_id OR p.id=NEW.purchase_id
                ) OR EXISTS (
                    SELECT 1 FROM gl_journal_entries e
                    WHERE e.origin_kind='owner_expense' AND e.origin_id IN (OLD.purchase_id,NEW.purchase_id)
                      AND e.status='POSTED'
                      AND EXISTS (SELECT 1 FROM gl_accounting_periods g
                                  WHERE g.starts<=e.entry_date AND g.ends>=e.entry_date)
                )
                BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
                CREATE TRIGGER IF NOT EXISTS gl_closed_expense_line_delete
                BEFORE DELETE ON expense_lines
                WHEN EXISTS (
                    SELECT 1 FROM expense_purchases p
                    JOIN finance_bank_allocations a ON a.source='Expense' AND a.source_id=p.id
                    JOIN finance_bank_transactions t ON t.id=a.transaction_id
                    JOIN gl_accounting_periods g ON g.starts<=t.date AND g.ends>=t.date
                    WHERE p.id=OLD.purchase_id
                ) OR EXISTS (
                    SELECT 1 FROM gl_journal_entries e
                    WHERE e.origin_kind='owner_expense' AND e.origin_id=OLD.purchase_id
                      AND e.status='POSTED'
                      AND EXISTS (SELECT 1 FROM gl_accounting_periods g
                                  WHERE g.starts<=e.entry_date AND g.ends>=e.entry_date)
                )
                BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
            """)
    if table_exists(connection, "invoices"):
        run_script(connection, """
            CREATE TRIGGER IF NOT EXISTS gl_closed_invoice_insert
            BEFORE INSERT ON invoices
            WHEN NEW.paid_date<>'' AND EXISTS (
                SELECT 1 FROM gl_accounting_periods
                WHERE starts<=NEW.paid_date AND ends>=NEW.paid_date
            )
            BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
            CREATE TRIGGER IF NOT EXISTS gl_closed_invoice_update
            BEFORE UPDATE ON invoices
            WHEN EXISTS (
                SELECT 1 FROM gl_accounting_periods
                WHERE (OLD.paid_date<>'' AND starts<=OLD.paid_date AND ends>=OLD.paid_date)
                   OR (NEW.paid_date<>'' AND starts<=NEW.paid_date AND ends>=NEW.paid_date)
            ) OR EXISTS (
                SELECT 1 FROM gl_journal_entries e
                WHERE e.origin_id=OLD.id AND e.status='POSTED'
                  AND e.origin_kind IN ('owner_account_receipt','historical_invoice_receipt')
                  AND EXISTS (SELECT 1 FROM gl_accounting_periods p
                              WHERE p.starts<=e.entry_date AND p.ends>=e.entry_date)
            ) OR EXISTS (
                SELECT 1 FROM finance_bank_allocations a
                JOIN finance_bank_transactions t ON t.id=a.transaction_id
                JOIN gl_accounting_periods p ON p.starts<=t.date AND p.ends>=t.date
                WHERE a.source='Invoice' AND a.source_id=OLD.id
            )
            BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
            CREATE TRIGGER IF NOT EXISTS gl_closed_invoice_delete
            BEFORE DELETE ON invoices
            WHEN (OLD.paid_date<>'' AND EXISTS (
                SELECT 1 FROM gl_accounting_periods
                WHERE starts<=OLD.paid_date AND ends>=OLD.paid_date
            )) OR EXISTS (
                SELECT 1 FROM gl_journal_entries e
                WHERE e.origin_id=OLD.id AND e.status='POSTED'
                  AND e.origin_kind IN ('owner_account_receipt','historical_invoice_receipt')
                  AND EXISTS (SELECT 1 FROM gl_accounting_periods p
                              WHERE p.starts<=e.entry_date AND p.ends>=e.entry_date)
            ) OR EXISTS (
                SELECT 1 FROM finance_bank_allocations a
                JOIN finance_bank_transactions t ON t.id=a.transaction_id
                JOIN gl_accounting_periods p ON p.starts<=t.date AND p.ends>=t.date
                WHERE a.source='Invoice' AND a.source_id=OLD.id
            )
            BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
        """)
        if table_exists(connection, "invoice_line_items") and table_exists(
            connection, "finance_bank_allocations"
        ):
            run_script(connection, """
                CREATE TRIGGER IF NOT EXISTS gl_closed_invoice_line_insert
                BEFORE INSERT ON invoice_line_items
                WHEN EXISTS (
                    SELECT 1 FROM invoices i
                    LEFT JOIN finance_bank_allocations a ON a.source='Invoice' AND a.source_id=i.id
                    LEFT JOIN finance_bank_transactions t ON t.id=a.transaction_id
                    LEFT JOIN gl_accounting_periods p ON p.starts<=t.date AND p.ends>=t.date
                    WHERE i.id=NEW.invoice_id AND (
                        (i.paid_date<>'' AND EXISTS (SELECT 1 FROM gl_accounting_periods g
                            WHERE g.starts<=i.paid_date AND g.ends>=i.paid_date))
                        OR p.starts IS NOT NULL
                    )
                )
                BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
                CREATE TRIGGER IF NOT EXISTS gl_closed_invoice_line_update
                BEFORE UPDATE ON invoice_line_items
                WHEN EXISTS (
                    SELECT 1 FROM invoices i
                    LEFT JOIN finance_bank_allocations a ON a.source='Invoice' AND a.source_id=i.id
                    LEFT JOIN finance_bank_transactions t ON t.id=a.transaction_id
                    LEFT JOIN gl_accounting_periods p ON p.starts<=t.date AND p.ends>=t.date
                    WHERE (i.id=OLD.invoice_id OR i.id=NEW.invoice_id) AND (
                        (i.paid_date<>'' AND EXISTS (SELECT 1 FROM gl_accounting_periods g
                            WHERE g.starts<=i.paid_date AND g.ends>=i.paid_date))
                        OR p.starts IS NOT NULL
                    )
                )
                BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
                CREATE TRIGGER IF NOT EXISTS gl_closed_invoice_line_delete
                BEFORE DELETE ON invoice_line_items
                WHEN EXISTS (
                    SELECT 1 FROM invoices i
                    LEFT JOIN finance_bank_allocations a ON a.source='Invoice' AND a.source_id=i.id
                    LEFT JOIN finance_bank_transactions t ON t.id=a.transaction_id
                    LEFT JOIN gl_accounting_periods p ON p.starts<=t.date AND p.ends>=t.date
                    WHERE i.id=OLD.invoice_id AND (
                        (i.paid_date<>'' AND EXISTS (SELECT 1 FROM gl_accounting_periods g
                            WHERE g.starts<=i.paid_date AND g.ends>=i.paid_date))
                        OR p.starts IS NOT NULL
                    )
                )
                BEGIN SELECT RAISE(ABORT, 'This accounting period is closed.'); END;
            """)


def accounting_period_bounds(year: int, month: int) -> tuple[str, str]:
    if isinstance(year, bool) or not isinstance(year, int) or not 1 <= year <= 9999:
        raise ValueError("Accounting period year must be a four-digit year.")
    if isinstance(month, bool) or not isinstance(month, int) or not 1 <= month <= 12:
        raise ValueError("Accounting period month must be between 1 and 12.")
    return date(year, month, 1).isoformat(), date(year, month, monthrange(year, month)[1]).isoformat()


def accounting_period_lock(connection: sqlite3.Connection, starts: str):
    return connection.execute(
        "SELECT * FROM gl_accounting_periods WHERE starts=?", (starts,)
    ).fetchone()


def is_accounting_period_closed(connection: sqlite3.Connection, value: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM gl_accounting_periods WHERE starts<=? AND ends>=? LIMIT 1", (value, value)
    ).fetchone() is not None


def accounting_period_range_closed(connection: sqlite3.Connection, starts: str, ends: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM gl_accounting_periods WHERE starts<=? AND ends>=? LIMIT 1", (ends, starts)
    ).fetchone() is not None


def close_accounting_period(
    connection: sqlite3.Connection, starts: str, ends: str, actor: str, snapshot_hash: str,
) -> None:
    if not actor.strip() or not snapshot_hash:
        raise ValueError("A closing user and verified close snapshot are required.")
    date.fromisoformat(starts)
    date.fromisoformat(ends)
    if starts[8:10] != "01" or accounting_period_bounds(
        int(starts[:4]), int(starts[5:7])
    ) != (starts, ends):
        raise ValueError("Accounting periods must cover one complete calendar month.")
    if accounting_period_lock(connection, starts):
        raise ValueError(f"Accounting period {starts[:7]} is already closed.")
    recorded_at = datetime.now(timezone.utc).isoformat()
    connection.execute(
        "INSERT INTO gl_accounting_periods VALUES (?,?,?,?,?)",
        (starts, ends, recorded_at, actor.strip(), snapshot_hash),
    )
    connection.execute(
        "INSERT INTO gl_period_events VALUES (?,?,?,?,?,?,?,?)",
        (str(uuid4()), starts, ends, "Closed", actor.strip(), "", snapshot_hash, recorded_at),
    )


def reopen_accounting_period(
    connection: sqlite3.Connection, starts: str, actor: str, reason: str, expected: str,
) -> None:
    row = accounting_period_lock(connection, starts)
    if row is None:
        raise ValueError("This accounting period is no longer closed.")
    current_hash = sha256(json.dumps(dict(row), sort_keys=True).encode("utf-8")).hexdigest()
    if current_hash != expected:
        raise ValueError("Accounting period changed since it was opened. Refresh and try again.")
    if not actor.strip() or len(reason.strip()) < 5:
        raise ValueError("Reopening requires a user and a reason of at least five characters.")
    connection.execute("DELETE FROM gl_accounting_periods WHERE starts=?", (starts,))
    connection.execute(
        "INSERT INTO gl_period_events VALUES (?,?,?,?,?,?,?,?)",
        (str(uuid4()), row["starts"], row["ends"], "Reopened", actor.strip(), reason.strip(),
         row["snapshot_hash"], datetime.now(timezone.utc).isoformat()),
    )


def accounting_period_events(connection: sqlite3.Connection, starts: str) -> list[dict]:
    return [dict(row) for row in connection.execute(
        "SELECT * FROM gl_period_events WHERE starts=? ORDER BY recorded_at,id", (starts,)
    )]


def _migrate_account_mappings(connection: sqlite3.Connection) -> None:
    for index in connection.execute("PRAGMA index_list('gl_account_mappings')").fetchall():
        if not index["unique"]:
            continue
        columns = [
            row["name"] for row in connection.execute(
                f"PRAGMA index_info('{index['name']}')"
            ).fetchall()
        ]
        if columns != ["account_id"]:
            continue
        connection.execute(
            """CREATE TABLE gl_account_mappings_rebuilt (
                source_kind TEXT NOT NULL,
                source_id TEXT NOT NULL,
                account_id TEXT NOT NULL REFERENCES gl_accounts(id) ON DELETE RESTRICT,
                mapping_status TEXT NOT NULL DEFAULT 'approved'
                    CHECK(mapping_status IN ('approved','provisional')),
                PRIMARY KEY(source_kind, source_id)
            )"""
        )
        connection.execute(
            "INSERT INTO gl_account_mappings_rebuilt "
            "SELECT source_kind,source_id,account_id,mapping_status FROM gl_account_mappings"
        )
        connection.execute("DROP TABLE gl_account_mappings")
        connection.execute(
            "ALTER TABLE gl_account_mappings_rebuilt RENAME TO gl_account_mappings"
        )
        break


def _seed_accounts(connection: sqlite3.Connection) -> None:
    for number, name, account_type, normal_balance, is_group, role in _BASE_ACCOUNTS:
        connection.execute(
            """INSERT OR IGNORE INTO gl_accounts
            (id,account_number,name,account_type,normal_balance,is_group,system_role)
            VALUES (?,?,?,?,?,?,?)""",
            (str(uuid4()), number, name, account_type, normal_balance, is_group, role),
        )
    for role, parent_role in (
        ("unverified_receipts", "cash_group"),
        ("bank_verification", "cash_group"),
        ("owner_account_clearing", "cash_group"),
        ("owner_contributions", "equity_group"),
        ("owner_draws", "equity_group"),
        ("opening_equity", "equity_group"),
        ("sales_income", "income_group"),
        ("other_income", "income_group"),
        ("cogs_materials", "cogs_group"),
        ("cogs_outside", "cogs_group"),
        ("cogs_contract_labor", "cogs_group"),
        ("other_expense", "expense_group"),
    ):
        connection.execute(
            """UPDATE gl_accounts SET parent_account_id=(
                   SELECT id FROM gl_accounts WHERE system_role=?
               ) WHERE system_role=? AND parent_account_id IS NULL""",
            (parent_role, role),
        )
    if table_exists(connection, "finance_bank_accounts"):
        for bank in connection.execute("SELECT id,name,kind FROM finance_bank_accounts ORDER BY name,id"):
            if connection.execute(
                "SELECT 1 FROM gl_account_mappings WHERE source_kind='bank_account' AND source_id=?",
                (bank["id"],),
            ).fetchone():
                continue
            account_type = "Liability" if bank["kind"] == "Credit Card" else "Asset"
            normal = "Credit" if account_type == "Liability" else "Debit"
            number = (
                _next_number(connection, 2010, 2090)
                if account_type == "Liability" else _next_number(connection, 1010, 1080)
            )
            account_id = str(uuid4())
            connection.execute(
                """INSERT INTO gl_accounts
                (id,account_number,name,account_type,normal_balance,parent_account_id)
                VALUES (?,?,?,?,?,?)""",
                (account_id, number, bank["name"], account_type, normal,
                 connection.execute(
                     "SELECT id FROM gl_accounts WHERE system_role=?",
                     ("liability_group" if account_type == "Liability" else "cash_group",),
                 ).fetchone()["id"]),
            )
            connection.execute(
                "INSERT INTO gl_account_mappings(source_kind,source_id,account_id,mapping_status) "
                "VALUES ('bank_account',?,?,'approved')",
                (bank["id"], account_id),
            )
    if table_exists(connection, "expense_categories"):
        categories = connection.execute(
            "SELECT id,name FROM expense_categories ORDER BY name COLLATE NOCASE,id"
        ).fetchall()
        for category in categories:
            if category["name"] == "UNRESOLVED BANK ADJUSTMENT":
                continue
            if connection.execute(
                "SELECT 1 FROM gl_account_mappings WHERE source_kind='expense_category' AND source_id=?",
                (category["id"],),
            ).fetchone():
                continue
            account_id = str(uuid4())
            category_name = category["name"].strip().upper()
            provisional_roles = {
                "MATERIALS": "cogs_materials",
                "OUTSIDE": "cogs_outside",
                "CONTRACT LABOR": "cogs_contract_labor",
            }
            provisional_role = provisional_roles.get(category_name)
            if provisional_role:
                account_id = connection.execute(
                    "SELECT id FROM gl_accounts WHERE system_role=?", (provisional_role,)
                ).fetchone()["id"]
                mapping_status = "provisional"
            else:
                account_id = str(uuid4())
                number = _next_number(connection, 6020, 6990)
                parent = connection.execute(
                    "SELECT id FROM gl_accounts WHERE system_role='expense_group'"
                ).fetchone()["id"]
                account_name = f"Expense - {category['name']}"
                if connection.execute(
                    "SELECT 1 FROM gl_accounts WHERE name=? COLLATE NOCASE", (account_name,)
                ).fetchone():
                    account_name = f"{account_name} ({number})"
                connection.execute(
                    """INSERT INTO gl_accounts
                    (id,account_number,name,account_type,normal_balance,parent_account_id)
                    VALUES (?,?,?,'Expense','Debit',?)""",
                    (account_id, number, account_name, parent),
                )
                mapping_status = "approved"
            connection.execute(
                "INSERT INTO gl_account_mappings(source_kind,source_id,account_id,mapping_status) "
                "VALUES ('expense_category',?,?,?)",
                (category["id"], account_id, mapping_status),
            )


def ensure_source_mappings(connection: sqlite3.Connection) -> None:
    """Create accounts for newly added source categories and bank accounts."""
    _seed_accounts(connection)


def _next_number(connection: sqlite3.Connection, first: int, last: int) -> int:
    used = {
        row[0] for row in connection.execute(
            "SELECT account_number FROM gl_accounts WHERE account_number BETWEEN ? AND ?", (first, last)
        )
    }
    for number in range(first, last + 1, 10):
        if number not in used:
            return number
    raise ValueError(f"No unused account numbers remain in {first}-{last}.")


def post_journal_entry(
    connection: sqlite3.Connection,
    entry_date: str,
    memo: str,
    lines: list[JournalLine],
    *,
    origin_kind: str | None = None,
    origin_id: str | None = None,
    source_hash: str | None = None,
    reversal_of_entry_id: str | None = None,
) -> str:
    """Create and post one balanced entry in the caller's current transaction."""
    try:
        parsed_date = date.fromisoformat(entry_date)
    except (TypeError, ValueError) as error:
        raise ValueError("Journal date must be a valid ISO date (YYYY-MM-DD).") from error
    if parsed_date.isoformat() != entry_date:
        raise ValueError("Journal date must use YYYY-MM-DD format.")
    if is_accounting_period_closed(connection, entry_date):
        raise ValueError(f"Accounting period {entry_date[:7]} is closed.")
    if not memo.strip():
        raise ValueError("Journal memo is required.")
    if not lines or any(not isinstance(line, JournalLine) for line in lines):
        raise ValueError("A journal entry needs valid journal lines.")
    for line in lines:
        line.validate()
    if sum(line.debit_cents for line in lines) != sum(line.credit_cents for line in lines):
        raise ValueError("Journal entry debits must equal credits.")
    if origin_kind is not None and (not origin_id or not source_hash):
        raise ValueError("Generated entries require a source id and source hash.")
    if origin_kind is None and (origin_id is not None or source_hash is not None):
        raise ValueError("Manual entries cannot contain partial source references.")
    if origin_kind and connection.execute(
        "SELECT id,source_hash FROM gl_journal_entries WHERE origin_kind=? AND origin_id=? "
        "ORDER BY created_at DESC LIMIT 1", (origin_kind, origin_id),
    ).fetchone():
        existing = connection.execute(
            "SELECT id,source_hash FROM gl_journal_entries WHERE origin_kind=? AND origin_id=? "
            "AND source_hash=? AND status='POSTED'",
            (origin_kind, origin_id, source_hash),
        ).fetchone()
        if existing:
            return existing["id"]
        raise ValueError("This source already has a posted entry with different data; review and reverse it first.")
    for line in lines:
        account = connection.execute(
            "SELECT active,is_group FROM gl_accounts WHERE id=?", (line.account_id,)
        ).fetchone()
        if account is None or not account["active"] or account["is_group"]:
            raise ValueError("Journal lines require an existing active posting account.")
    entry_id = str(uuid4())
    now = datetime.now(timezone.utc).isoformat()
    connection.execute(
        """INSERT INTO gl_journal_entries
        (id,entry_date,memo,status,origin_kind,origin_id,source_hash,reversal_of_entry_id,created_at)
        VALUES (?,?,?,'DRAFT',?,?,?,?,?)""",
        (entry_id, entry_date, memo.strip(), origin_kind, origin_id, source_hash,
         reversal_of_entry_id, now),
    )
    connection.executemany(
        """INSERT INTO gl_journal_lines
        (id,entry_id,position,account_id,description,debit_cents,credit_cents,source_kind,source_id)
        VALUES (?,?,?,?,?,?,?,?,?)""",
        [(str(uuid4()), entry_id, position, line.account_id, line.description,
          line.debit_cents, line.credit_cents, line.source_kind, line.source_id)
         for position, line in enumerate(lines)],
    )
    connection.execute(
        "UPDATE gl_journal_entries SET status='POSTED',posted_at=? WHERE id=?", (now, entry_id)
    )
    return entry_id


def reverse_journal_entry(
    connection: sqlite3.Connection,
    entry_id: str,
    reversal_date: str,
    memo: str,
) -> str:
    original = connection.execute(
        "SELECT * FROM gl_journal_entries WHERE id=? AND status='POSTED'", (entry_id,)
    ).fetchone()
    if original is None:
        raise ValueError("Only a posted journal entry can be reversed.")
    if connection.execute(
        "SELECT 1 FROM gl_journal_entries WHERE reversal_of_entry_id=?", (entry_id,)
    ).fetchone():
        raise ValueError("This journal entry has already been reversed.")
    try:
        if date.fromisoformat(reversal_date) < date.fromisoformat(original["entry_date"]):
            raise ValueError("A reversal date cannot be before its original entry.")
    except ValueError as error:
        if str(error).startswith("A reversal date"):
            raise
        raise ValueError("Reversal date must be a valid ISO date (YYYY-MM-DD).") from error
    lines = [
        JournalLine(
            account_id=row["account_id"],
            debit_cents=row["credit_cents"],
            credit_cents=row["debit_cents"],
            description=f"Reversal: {row['description'] or original['memo']}",
            source_kind="journal_entry",
            source_id=entry_id,
        )
        for row in connection.execute(
            "SELECT * FROM gl_journal_lines WHERE entry_id=? ORDER BY position", (entry_id,)
        )
    ]
    return post_journal_entry(
        connection,
        reversal_date,
        memo,
        lines,
        origin_kind="reversal",
        origin_id=entry_id,
        source_hash=sha256(f"reversal:{entry_id}".encode("utf-8")).hexdigest(),
        reversal_of_entry_id=entry_id,
    )


class JournalStore:
    @staticmethod
    def accounts() -> list[dict]:
        with open_connection() as connection:
            ensure_schema(connection)
            ensure_source_mappings(connection)
            return [dict(row) for row in connection.execute(
                "SELECT * FROM gl_accounts ORDER BY account_number"
            )]

    @staticmethod
    def post(
        entry_date: str,
        memo: str,
        lines: list[JournalLine],
        *,
        origin_kind: str | None = None,
        origin_id: str | None = None,
        source_hash: str | None = None,
    ) -> str:
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            return post_journal_entry(
                connection, entry_date, memo, lines,
                origin_kind=origin_kind, origin_id=origin_id, source_hash=source_hash,
            )

    @staticmethod
    def reverse(entry_id: str, reversal_date: str, memo: str) -> str:
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            begin_write(connection)
            return reverse_journal_entry(connection, entry_id, reversal_date, memo)
