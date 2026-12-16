"""Read-only reports over posted general-ledger entries."""

from __future__ import annotations

import sqlite3


def trial_balance(connection: sqlite3.Connection, as_of: str) -> list[dict]:
    rows = connection.execute(
        """SELECT a.id,a.account_number,a.name,a.account_type,a.normal_balance,
                  COALESCE(SUM(CASE WHEN e.id IS NOT NULL THEN l.debit_cents ELSE 0 END),0) AS debits,
                  COALESCE(SUM(CASE WHEN e.id IS NOT NULL THEN l.credit_cents ELSE 0 END),0) AS credits
           FROM gl_accounts a
           LEFT JOIN gl_journal_lines l ON l.account_id=a.id
           LEFT JOIN gl_journal_entries e ON e.id=l.entry_id AND e.status='POSTED' AND e.entry_date<=?
           WHERE a.is_group=0
           GROUP BY a.id
           ORDER BY a.account_number""",
        (as_of,),
    ).fetchall()
    result = []
    for row in rows:
        debits, credits = int(row["debits"]), int(row["credits"])
        result.append({
            "account_id": row["id"],
            "account_number": row["account_number"],
            "name": row["name"],
            "account_type": row["account_type"],
            "debits_cents": debits,
            "credits_cents": credits,
            "balance_cents": debits - credits if row["normal_balance"] == "Debit" else credits - debits,
        })
    return result


def income_statement(connection: sqlite3.Connection, starts: str, ends: str) -> list[dict]:
    return _period_balances(connection, starts, ends, ("Income", "Expense"))


def _period_balances(connection: sqlite3.Connection, starts: str, ends: str, account_types: tuple[str, ...]) -> list[dict]:
    placeholders = ",".join("?" for _ in account_types)
    rows = connection.execute(
        f"""SELECT a.id,a.account_number,a.name,a.account_type,a.normal_balance,
                   COALESCE(SUM(CASE WHEN e.id IS NOT NULL THEN l.debit_cents ELSE 0 END),0) AS debits,
                   COALESCE(SUM(CASE WHEN e.id IS NOT NULL THEN l.credit_cents ELSE 0 END),0) AS credits
            FROM gl_accounts a
            LEFT JOIN gl_journal_lines l ON l.account_id=a.id
            LEFT JOIN gl_journal_entries e ON e.id=l.entry_id AND e.status='POSTED'
                AND e.entry_date BETWEEN ? AND ?
            WHERE a.is_group=0 AND a.account_type IN ({placeholders})
            GROUP BY a.id ORDER BY a.account_number""",
        (starts, ends, *account_types),
    ).fetchall()
    result = []
    for row in rows:
        debits, credits = int(row["debits"]), int(row["credits"])
        result.append({
            "account_id": row["id"],
            "account_number": row["account_number"],
            "name": row["name"],
            "account_type": row["account_type"],
            "debits_cents": debits,
            "credits_cents": credits,
            "balance_cents": debits - credits if row["normal_balance"] == "Debit" else credits - debits,
        })
    return result


def balance_sheet(connection: sqlite3.Connection, as_of: str) -> list[dict]:
    rows = trial_balance(connection, as_of)
    balance_sheet_rows = [
        row for row in rows if row["account_type"] in ("Asset", "Liability", "Equity")
    ]
    year_start = f"{as_of[:4]}-01-01"
    earnings = income_statement(connection, year_start, as_of)
    net_income_cents = sum(
        row["balance_cents"] if row["account_type"] == "Income" else -row["balance_cents"]
        for row in earnings
    )
    if net_income_cents:
        balance_sheet_rows.append({
            "account_id": None,
            "account_number": 3999,
            "name": "Current-year earnings",
            "account_type": "Equity",
            "debits_cents": max(-net_income_cents, 0),
            "credits_cents": max(net_income_cents, 0),
            "balance_cents": net_income_cents,
        })
    return balance_sheet_rows


def cash_flow(connection: sqlite3.Connection, starts: str, ends: str) -> list[dict]:
    cash_accounts = {
        row["account_id"] for row in connection.execute(
            """SELECT m.account_id FROM gl_account_mappings m
               JOIN gl_accounts a ON a.id=m.account_id
               WHERE m.source_kind='bank_account' AND a.account_type='Asset'"""
        )
    }
    if not cash_accounts:
        return []
    entries = connection.execute(
        """SELECT e.id FROM gl_journal_entries e
           WHERE e.status='POSTED' AND e.entry_date BETWEEN ? AND ?
             AND EXISTS (SELECT 1 FROM gl_journal_lines l WHERE l.entry_id=e.id)
           ORDER BY e.entry_date,e.created_at,e.id""",
        (starts, ends),
    ).fetchall()
    totals: dict[tuple[str, str, str], int] = {}
    for entry in entries:
        lines = connection.execute(
            """SELECT l.account_id,l.debit_cents,l.credit_cents,a.name,a.account_type,
                      a.account_number,a.system_role
               FROM gl_journal_lines l JOIN gl_accounts a ON a.id=l.account_id
               WHERE l.entry_id=? ORDER BY l.position""",
            (entry["id"],),
        ).fetchall()
        if not any(line["account_id"] in cash_accounts for line in lines):
            continue
        for line in lines:
            if line["account_id"] in cash_accounts:
                continue
            signed = line["debit_cents"] - line["credit_cents"]
            if not signed:
                continue
            role = line["system_role"]
            if role in ("owner_contributions", "owner_draws") or line["account_type"] in (
                "Liability", "Equity",
            ):
                activity = "Financing Activities"
            elif line["account_type"] in ("Income", "Expense"):
                activity = "Operating Activities"
            elif line["system_role"] == "equipment_review":
                activity = "Investing Activities"
            else:
                activity = "Unclassified Cash Activity"
            key = activity, line["account_id"], line["name"]
            totals[key] = totals.get(key, 0) - signed
    return [
        {"activity": activity, "account_id": account_id, "account": name, "amount_cents": amount}
        for (activity, account_id, name), amount in sorted(totals.items())
        if amount
    ]


def general_ledger(
    connection: sqlite3.Connection,
    account_id: str,
    starts: str,
    ends: str,
) -> list[dict]:
    account = connection.execute(
        "SELECT normal_balance FROM gl_accounts WHERE id=?", (account_id,)
    ).fetchone()
    if account is None:
        raise ValueError("The selected ledger account no longer exists.")
    opening = connection.execute(
        """SELECT COALESCE(SUM(l.debit_cents),0) AS debits,
                  COALESCE(SUM(l.credit_cents),0) AS credits
           FROM gl_journal_lines l JOIN gl_journal_entries e ON e.id=l.entry_id
           WHERE l.account_id=? AND e.status='POSTED' AND e.entry_date<?""",
        (account_id, starts),
    ).fetchone()
    running = int(opening["debits"]) - int(opening["credits"])
    if account["normal_balance"] == "Credit":
        running = -running
    rows = connection.execute(
        """SELECT e.entry_date,e.id AS entry_id,e.memo,l.description,l.debit_cents,l.credit_cents
           FROM gl_journal_lines l JOIN gl_journal_entries e ON e.id=l.entry_id
           WHERE l.account_id=? AND e.status='POSTED' AND e.entry_date BETWEEN ? AND ?
           ORDER BY e.entry_date,e.created_at,e.id,l.position""",
        (account_id, starts, ends),
    ).fetchall()
    result = []
    for row in rows:
        change = row["debit_cents"] - row["credit_cents"]
        if account["normal_balance"] == "Credit":
            change = -change
        running += change
        result.append({**dict(row), "running_balance_cents": running})
    return result
