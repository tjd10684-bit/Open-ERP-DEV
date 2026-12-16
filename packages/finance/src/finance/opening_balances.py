"""Verified starting balances for the general ledger."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from uuid import uuid4

from ledger.persistence import (
    JournalLine,
    ensure_source_mappings,
    is_accounting_period_closed,
    post_journal_entry,
)

from .reconciliation import connection

OPENING_DATE = "2026-01-01"
OPENING_ORIGIN = "OpeningBalances"


@dataclass(frozen=True)
class OpeningBalancePreview:
    starts: str
    balances: dict[str, int]
    rows: tuple[dict, ...]
    lines: tuple[JournalLine, ...]
    debits_cents: int
    credits_cents: int
    signature: str


def opening_balance_accounts() -> list[dict]:
    with connection(write=True) as c:
        ensure_source_mappings(c)
        return [
            dict(row) for row in c.execute(
                """SELECT id,account_number,name,account_type,normal_balance
                   FROM gl_accounts
                   WHERE active=1 AND is_group=0 AND account_type IN ('Asset','Liability')
                   ORDER BY account_number,id"""
            )
        ]


def confirmed_opening_balances() -> list[dict]:
    with connection() as c:
        return [
            dict(row) for row in c.execute(
                """SELECT r.*,a.account_number,a.name,a.account_type
                   FROM gl_opening_balance_records r
                   JOIN gl_accounts a ON a.id=r.account_id
                   WHERE r.starts=?
                   ORDER BY a.account_number,a.id""",
                (OPENING_DATE,),
            )
        ]


def add_opening_balance_account(name: str, account_type: str) -> str:
    name = name.strip()
    if not name or len(name) > 80:
        raise ValueError("Account name must contain 1 to 80 characters.")
    if account_type not in ("Asset", "Liability"):
        raise ValueError("Opening balance accounts must be Assets or Liabilities.")
    with connection(write=True) as c:
        ensure_source_mappings(c)
        if c.execute("SELECT 1 FROM gl_accounts WHERE LOWER(name)=LOWER(?)", (name,)).fetchone():
            raise ValueError("An account already uses that name.")
        first, last = (1100, 1490) if account_type == "Asset" else (2100, 2990)
        used = {
            row[0] for row in c.execute(
                "SELECT account_number FROM gl_accounts WHERE account_number BETWEEN ? AND ?",
                (first, last),
            )
        }
        account_number = next((number for number in range(first, last + 1, 10) if number not in used), None)
        if account_number is None:
            raise ValueError(f"No unused {account_type.lower()} account numbers remain.")
        parent = c.execute(
            "SELECT id FROM gl_accounts WHERE system_role=?",
            ("liability_group",) if account_type == "Liability" else ("cash_group",),
        ).fetchone()
        identity = str(uuid4())
        c.execute(
            """INSERT INTO gl_accounts
               (id,account_number,name,account_type,normal_balance,is_group,parent_account_id)
               VALUES (?,?,?,?,?,0,?)""",
            (
                identity, account_number, name, account_type,
                "Debit" if account_type == "Asset" else "Credit",
                parent["id"] if account_type == "Liability" and parent else None,
            ),
        )
        return identity


def _preview(c, balances: dict[str, int]) -> OpeningBalancePreview:
    if not isinstance(balances, dict) or not balances:
        raise ValueError("Enter a verified balance, including 0.00 if an account is confirmed to be zero.")
    ensure_source_mappings(c)
    if is_accounting_period_closed(c, OPENING_DATE):
        raise ValueError(f"Accounting period {OPENING_DATE[:7]} is closed.")

    accounts = [
        dict(row) for row in c.execute(
            """SELECT id,account_number,name,account_type,normal_balance
               FROM gl_accounts
               WHERE active=1 AND is_group=0 AND account_type IN ('Asset','Liability')
               ORDER BY account_number,id"""
        )
    ]
    account_by_id = {row["id"]: row for row in accounts}
    normalized = {}
    for account_id, cents in balances.items():
        if account_id not in account_by_id:
            raise ValueError("Opening balances can only be entered for active Asset or Liability accounts.")
        if isinstance(cents, bool) or not isinstance(cents, int) or cents < 0:
            raise ValueError("Opening balances must be non-negative integer cents.")
        normalized[account_id] = cents

    rows = []
    lines = []
    for account_id, cents in sorted(
        normalized.items(), key=lambda item: (account_by_id[item[0]]["account_number"], item[0])
    ):
        account = account_by_id[account_id]
        debit = cents if account["normal_balance"] == "Debit" else 0
        credit = cents if account["normal_balance"] == "Credit" else 0
        rows.append({
            **account, "balance_cents": cents, "debit_cents": debit, "credit_cents": credit,
        })
        if cents:
            lines.append(JournalLine(
                account_id, debit_cents=debit, credit_cents=credit,
                description=f"Verified opening balance at {OPENING_DATE}",
            ))

    debit_total = sum(line.debit_cents for line in lines)
    credit_total = sum(line.credit_cents for line in lines)
    difference = debit_total - credit_total
    equity = c.execute(
        "SELECT id FROM gl_accounts WHERE system_role='opening_equity' AND active=1 AND is_group=0"
    ).fetchone()
    if difference and equity is None:
        raise ValueError("The Opening balance equity account is unavailable.")
    if difference > 0:
        lines.append(JournalLine(
            equity["id"], credit_cents=difference,
            description="Balancing amount for verified opening balances",
        ))
        credit_total += difference
    elif difference < 0:
        lines.append(JournalLine(
            equity["id"], debit_cents=-difference,
            description="Balancing amount for verified opening balances",
        ))
        debit_total -= difference

    signature_payload = {
        "starts": OPENING_DATE,
        "accounts": accounts,
        "balances": sorted(normalized.items()),
    }
    signature = sha256(
        json.dumps(signature_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return OpeningBalancePreview(
        OPENING_DATE, normalized, tuple(rows), tuple(lines), debit_total, credit_total, signature,
    )


def preview_opening_balances(balances: dict[str, int]) -> OpeningBalancePreview:
    with connection(write=True) as c:
        if c.execute(
            "SELECT 1 FROM gl_opening_balance_records WHERE starts=? LIMIT 1", (OPENING_DATE,)
        ).fetchone():
            raise ValueError("Opening balances were already confirmed; use a reversing or adjusting journal.")
        return _preview(c, balances)


def confirm_opening_balances(
    balances: dict[str, int], actor: str, expected_signature: str,
) -> str | None:
    actor = actor.strip()
    if not actor:
        raise ValueError("Enter the name of the owner or accountant confirming these balances.")
    with connection(write=True) as c:
        if c.execute(
            "SELECT 1 FROM gl_opening_balance_records WHERE starts=? LIMIT 1", (OPENING_DATE,)
        ).fetchone():
            raise ValueError("Opening balances were already confirmed; use a reversing or adjusting journal.")
        preview = _preview(c, balances)
        if preview.signature != expected_signature:
            raise ValueError("Opening balances or accounts changed since preview. Refresh and review again.")
        if c.execute(
            "SELECT 1 FROM gl_journal_entries WHERE origin_kind=? AND origin_id=? LIMIT 1",
            (OPENING_ORIGIN, OPENING_DATE),
        ).fetchone():
            raise ValueError("An opening-balance journal already exists; review it before continuing.")

        entry_id = None
        if preview.lines:
            entry_id = post_journal_entry(
                c, OPENING_DATE, f"Verified opening balances as of {OPENING_DATE}",
                list(preview.lines), origin_kind=OPENING_ORIGIN, origin_id=OPENING_DATE,
                source_hash=preview.signature,
            )
        confirmed_at = datetime.now(timezone.utc).isoformat()
        c.executemany(
            """INSERT INTO gl_opening_balance_records
               (starts,account_id,balance_cents,entry_id,confirmed_by,confirmed_at,input_hash)
               VALUES (?,?,?,?,?,?,?)""",
            [
                (OPENING_DATE, account_id, cents, entry_id, actor, confirmed_at, preview.signature)
                for account_id, cents in preview.balances.items()
            ],
        )
        return entry_id
