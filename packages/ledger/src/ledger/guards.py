"""Database guards for posted journals and closed accounting periods."""

from qms_common.database import Connection, table_exists
from qms_common.database_adapter import PostgreSQLConnection


_CLOSED = "This accounting period is closed."


def _guard(c: Connection, name: str, table: str, event: str, predicate: str, message: str) -> None:
    # These are schema definitions, not statements assembled from record or API input.
    if isinstance(c, PostgreSQLConnection):
        returning = "OLD" if event == "DELETE" else "NEW"
        c.execute(f"""
            CREATE OR REPLACE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql
            SET search_path FROM CURRENT AS $$
            BEGIN
                IF {predicate} THEN
                    RAISE EXCEPTION '{message}' USING ERRCODE = '23514';
                END IF;
                RETURN {returning};
            END;
            $$
        """)
        c.execute(f"""
            CREATE OR REPLACE TRIGGER {name} BEFORE {event} ON {table}
            FOR EACH ROW EXECUTE FUNCTION {name}()
        """)
    else:
        c.execute(f"""
            CREATE TRIGGER IF NOT EXISTS {name} BEFORE {event} ON {table}
            WHEN {predicate} BEGIN SELECT RAISE(ABORT, '{message}'); END;
        """)


def _closed(starts: str, ends: str | None = None) -> str:
    return f"EXISTS (SELECT 1 FROM gl_accounting_periods WHERE starts<={ends or starts} AND ends>={starts})"


def ensure_journal_guards(c: Connection) -> None:
    entries, lines = "gl_journal_entries", "gl_journal_lines"
    _guard(c, "gl_closed_period_entry_insert", entries, "INSERT", _closed("NEW.entry_date"), _CLOSED)
    _guard(c, "gl_closed_period_entry_update", entries, "UPDATE OF entry_date,status",
           f"{_closed('OLD.entry_date')} OR {_closed('NEW.entry_date')}", _CLOSED)
    _guard(c, "gl_posted_entry_balanced", entries, "UPDATE OF status", """
           OLD.status='DRAFT' AND NEW.status='POSTED' AND EXISTS (
               SELECT COUNT(*) FROM gl_journal_lines WHERE entry_id=NEW.id
               HAVING COUNT(*) < 2 OR COALESCE(SUM(debit_cents),0) <= 0
                   OR SUM(debit_cents) <> SUM(credit_cents)
           )
           """, "A posted journal entry must contain at least two balanced lines.")
    _guard(c, "gl_posted_entry_immutable", entries, "UPDATE", "OLD.status='POSTED'",
           "Posted journal entries are immutable; create a reversing entry.")
    _guard(c, "gl_posted_entry_no_delete", entries, "DELETE", "OLD.status='POSTED'",
           "Posted journal entries cannot be deleted; create a reversing entry.")
    for event, ref, message in (
        ("INSERT", "NEW", "Lines cannot be added to a posted journal entry."),
        ("UPDATE", "OLD", "Posted journal lines are immutable; create a reversing entry."),
        ("DELETE", "OLD", "Posted journal lines cannot be deleted; create a reversing entry."),
    ):
        _guard(c, f"gl_posted_lines_no_{event.lower()}", lines, event,
               f"(SELECT status FROM gl_journal_entries WHERE id={ref}.entry_id)='POSTED'", message)
    _guard(c, "gl_lines_postable_accounts", lines, "INSERT",
           "NOT EXISTS (SELECT 1 FROM gl_accounts WHERE id=NEW.account_id AND active=1 AND is_group=0)",
           "Journal lines require an active posting account.")


def _closed_posting(identity: str, kinds: str) -> str:
    return f"""EXISTS (
        SELECT 1 FROM gl_journal_entries e
        JOIN gl_accounting_periods p ON p.starts<=e.entry_date AND p.ends>=e.entry_date
        WHERE e.origin_id={identity} AND e.status='POSTED' AND e.origin_kind IN ({kinds})
    )"""


def _closed_allocation(condition: str) -> str:
    return f"""EXISTS (
        SELECT 1 FROM finance_bank_allocations a
        JOIN finance_bank_transactions t ON t.id=a.transaction_id
        JOIN gl_accounting_periods p ON p.starts<=t.date AND p.ends>=t.date
        WHERE {condition}
    )"""


def _period_guards(c: Connection, prefix: str, table: str, insert: str, old: str, *, update: str = "UPDATE") -> None:
    for suffix, event, predicate in (
        ("insert", "INSERT", insert),
        ("update", update, f"({old}) OR ({insert})"),
        ("delete", "DELETE", old),
    ):
        _guard(c, f"gl_closed_{prefix}_{suffix}", table, event, predicate, _CLOSED)


def ensure_period_guards(c: Connection) -> None:
    if not table_exists(c, "finance_bank_transactions"):
        return
    _period_guards(c, "bank_transaction", "finance_bank_transactions", _closed("NEW.date"), _closed("OLD.date"))
    has_allocations = table_exists(c, "finance_bank_allocations")
    if has_allocations:
        def bank_allocation(ref: str) -> str:
            return f"""EXISTS (
                SELECT 1 FROM finance_bank_transactions t
                JOIN gl_accounting_periods p ON p.starts<=t.date AND p.ends>=t.date
                WHERE t.id={ref}.transaction_id
            )"""

        _period_guards(c, "bank_allocation", "finance_bank_allocations", bank_allocation("NEW"), bank_allocation("OLD"))
    if table_exists(c, "finance_bank_periods"):
        _period_guards(c, "statement", "finance_bank_periods",
                       _closed("NEW.starts", "NEW.ends"), _closed("OLD.starts", "OLD.ends"))
    if table_exists(c, "expense_purchases"):
        def expense_links(identity: str) -> str:
            posted = _closed_posting(identity, "'owner_expense'")
            if not has_allocations:
                return posted
            allocated = _closed_allocation(f"a.source='Expense' AND a.source_id={identity}")
            return f"{posted} OR {allocated}"

        _period_guards(c, "expense", "expense_purchases", _closed("NEW.expense_date"),
                       f"{_closed('OLD.expense_date')} OR {expense_links('OLD.id')}",
                       update="UPDATE OF supplier_id,expense_date,reference,notes,tax,shipping,receipt,kind,paid_from")
        if has_allocations and table_exists(c, "expense_lines"):
            _period_guards(c, "expense_line", "expense_lines",
                           expense_links("NEW.purchase_id"), expense_links("OLD.purchase_id"))
    if table_exists(c, "invoices"):
        def invoice_links(identity: str) -> str:
            posted = _closed_posting(identity, "'owner_account_receipt','historical_invoice_receipt'")
            if not has_allocations:
                return posted
            allocated = _closed_allocation(f"a.source='Invoice' AND a.source_id={identity}")
            return f"{posted} OR {allocated}"

        _period_guards(c, "invoice", "invoices", _closed("NEW.paid_date"),
                       f"{_closed('OLD.paid_date')} OR {invoice_links('OLD.id')}")
        if has_allocations and table_exists(c, "invoice_line_items"):
            def invoice_line(ref: str) -> str:
                return f"""EXISTS (
                    SELECT 1 FROM invoices i WHERE i.id={ref}.invoice_id AND (
                        {_closed("i.paid_date")} OR {_closed_allocation("a.source='Invoice' AND a.source_id=i.id")}
                    )
                )"""

            _period_guards(c, "invoice_line", "invoice_line_items", invoice_line("NEW"), invoice_line("OLD"))
