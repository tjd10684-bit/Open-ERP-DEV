"""Build and post cash-basis entries from confirmed finance source records."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from expense_tracker.expense_model import OWNER_FUNDS
from expense_tracker.persistence import ExpenseStore
from expense_tracker.reporting import ExpenseRow, expense_rows
from invoicing.persistence import OWNER_ACCOUNT
from ledger.persistence import (
    JournalLine,
    ensure_schema as ensure_ledger_schema,
    ensure_source_mappings,
    post_journal_entry,
)
from qms_common.database import begin_write, open_connection

from .reconciliation import (
    allocation_effect,
    amount,
    digest,
    owner_paid,
    source_record,
)


@dataclass(frozen=True)
class CashPosting:
    entry_date: str
    memo: str
    lines: tuple[JournalLine, ...]
    origin_kind: str
    origin_id: str
    source_hash: str


@dataclass(frozen=True)
class PostingIssue:
    entry_date: str
    source_kind: str
    source_id: str
    message: str


@dataclass
class PostingPreview:
    candidates: list[CashPosting]
    issues: list[PostingIssue]
    already_posted: int = 0
    posted_count: int = 0

    def signature(self) -> str:
        return digest({
            "candidates": [
                (item.entry_date, item.memo, item.origin_kind, item.origin_id, item.source_hash)
                for item in self.candidates
            ],
            "issues": [
                (item.entry_date, item.source_kind, item.source_id, item.message)
                for item in self.issues
            ],
            "already_posted": self.already_posted,
        })


def _ensure_finance(connection: sqlite3.Connection) -> None:
    from .persistence import ensure_schema as ensure_finance_schema

    ensure_finance_schema(connection)
    ensure_ledger_schema(connection)


def _role(connection: sqlite3.Connection, role: str) -> str:
    row = connection.execute(
        "SELECT id FROM gl_accounts WHERE system_role=? AND active=1 AND is_group=0", (role,)
    ).fetchone()
    if row is None:
        raise ValueError(f"Required ledger account is missing or inactive: {role}.")
    return row["id"]


def _mapped_account(connection: sqlite3.Connection, kind: str, source_id: str) -> str:
    row = connection.execute(
        "SELECT account_id FROM gl_account_mappings WHERE source_kind=? AND source_id=?",
        (kind, source_id),
    ).fetchone()
    if row is None:
        raise ValueError(f"No ledger account mapping exists for {kind} {source_id}.")
    return row["account_id"]


def _cents(value: Decimal) -> int:
    scaled = value * 100
    if scaled != scaled.to_integral_value():
        raise ValueError(f"Cash posting amount is not exact cents: {value}.")
    return int(scaled)


def _expense_lines(
    connection: sqlite3.Connection,
    rows_by_purchase: dict[str, list[ExpenseRow]],
    purchase_id: str,
    *,
    source_kind: str,
) -> list[JournalLine]:
    rows = rows_by_purchase.get(purchase_id, [])
    if not rows:
        raise ValueError("Expense has no detail lines.")
    result = []
    for row in rows:
        if not row.amount:
            continue
        account_id = _mapped_account(connection, "expense_category", row.category_id)
        amount_cents = _cents(abs(row.amount))
        result.append(JournalLine(
            account_id=account_id,
            debit_cents=amount_cents if row.amount > 0 else 0,
            credit_cents=amount_cents if row.amount < 0 else 0,
            description=f"{row.category}: {row.description}",
            source_kind=source_kind,
            source_id=row.line_id,
        ))
    if not result:
        raise ValueError("Expense has no non-zero posting lines.")
    return result


def _candidate(
    connection: sqlite3.Connection,
    preview: PostingPreview,
    *,
    entry_date: str,
    memo: str,
    lines: list[JournalLine],
    origin_kind: str,
    origin_id: str,
    source_payload: object,
) -> None:
    try:
        date.fromisoformat(entry_date)
        if not lines or sum(line.debit_cents for line in lines) != sum(
            line.credit_cents for line in lines
        ):
            raise ValueError("Generated journal entry is not balanced.")
        source_hash = digest({
            "source": source_payload,
            "lines": [
                (line.account_id, line.debit_cents, line.credit_cents, line.source_kind, line.source_id)
                for line in lines
            ],
        })
    except ValueError as error:
        preview.issues.append(PostingIssue(entry_date, origin_kind, origin_id, str(error)))
        return
    existing = connection.execute(
        """SELECT source_hash FROM gl_journal_entries
           WHERE origin_kind=? AND origin_id=? AND status='POSTED'
           ORDER BY created_at DESC LIMIT 1""",
        (origin_kind, origin_id),
    ).fetchone()
    if existing is not None:
        if existing["source_hash"] == source_hash:
            preview.already_posted += 1
        else:
            preview.issues.append(PostingIssue(
                entry_date, origin_kind, origin_id,
                "The source changed after posting; review and reverse the old entry before reposting.",
            ))
        return
    preview.candidates.append(CashPosting(
        entry_date, memo, tuple(lines), origin_kind, origin_id, source_hash,
    ))


def _build_preview(connection: sqlite3.Connection, start_date: str, end_date: str) -> PostingPreview:
    try:
        if date.fromisoformat(start_date).isoformat() != start_date:
            raise ValueError("start")
        if date.fromisoformat(end_date).isoformat() != end_date:
            raise ValueError("end")
    except ValueError as error:
        raise ValueError("Date range must use valid ISO dates (YYYY-MM-DD).") from error
    if start_date > end_date:
        raise ValueError("From date must not be after To date.")
    preview = PostingPreview([], [])
    ensure_source_mappings(connection)
    system = {
        role: _role(connection, role)
        for role in (
            "sales_income", "other_income", "owner_contributions", "owner_draws",
            "unverified_receipts", "bank_verification", "owner_account_clearing",
        )
    }
    categories = ExpenseStore.references("categories", connection=connection)
    suppliers = ExpenseStore.references("suppliers", connection=connection)
    purchases = ExpenseStore.all_purchases(connection=connection)
    expense_detail = expense_rows(purchases, suppliers, categories)
    rows_by_purchase: dict[str, list[ExpenseRow]] = {}
    for row in expense_detail:
        rows_by_purchase.setdefault(row.purchase_id, []).append(row)

    bank_rows = connection.execute(
        """SELECT t.*,a.name AS account_name,a.kind AS account_kind
           FROM finance_bank_transactions t
           JOIN finance_bank_accounts a ON a.id=t.account_id
           WHERE t.date BETWEEN ? AND ? ORDER BY t.date,t.id""",
        (start_date, end_date),
    ).fetchall()
    first_bank = connection.execute(
        "SELECT MIN(date) AS first_date FROM finance_bank_transactions"
    ).fetchone()
    first_bank_date = first_bank["first_date"] or ""
    allocated_invoices: set[str] = set()
    allocated_expenses: set[str] = set()

    for bank in bank_rows:
        try:
            bank_amount = amount(bank["amount"])
            bank_account = _mapped_account(connection, "bank_account", bank["account_id"])
            if not bank_amount:
                raise ValueError("Zero-value bank transactions cannot be posted.")
            if bank["account_kind"] not in ("Checking", "Credit Card"):
                raise ValueError(f"Unsupported bank account type: {bank['account_kind']}.")
            allocation_rows = [dict(row) for row in connection.execute(
                "SELECT * FROM finance_bank_allocations WHERE transaction_id=? ORDER BY source,source_id",
                (bank["id"],),
            )]
            lines: list[JournalLine] = []
            allocation_total = Decimal(0)
            source_hashes = []
            if allocation_rows:
                for allocation in allocation_rows:
                    value = amount(allocation["amount"])
                    total, fingerprint, _source_date, reference, description = source_record(
                        connection, allocation["source"], allocation["source_id"]
                    )
                    used = sum((
                        amount(row[0]) for row in connection.execute(
                            "SELECT amount FROM finance_bank_allocations WHERE source=? AND source_id=?",
                            (allocation["source"], allocation["source_id"]),
                        )
                    ), Decimal(0))
                    if fingerprint != allocation["source_hash"] or used > abs(total):
                        raise ValueError(f"Stale or overallocated source: {reference}.")
                    allocation_total += allocation_effect(
                        connection, allocation["source"], allocation["source_id"], value, bank_amount
                    )
                    source_hashes.append((allocation["source"], allocation["source_id"], fingerprint))
                    if allocation["source"] == "Invoice":
                        if bank_amount <= 0:
                            raise ValueError("Invoice receipts must match positive bank deposits.")
                        lines.append(JournalLine(
                            system["sales_income"], credit_cents=_cents(value),
                            description=f"Invoice receipt: {reference} | {description}",
                            source_kind="Invoice", source_id=allocation["source_id"],
                        ))
                        allocated_invoices.add(allocation["source_id"])
                    elif allocation["source"] == "Expense":
                        if owner_paid(connection, "Expense", allocation["source_id"]):
                            raise ValueError("Owner-paid expenses cannot also be posted from a bank transaction.")
                        if value != abs(total) or used != abs(total):
                            raise ValueError(
                                f"Partial expense payment requires review: {reference}; "
                                "the expense category split is not confirmed."
                            )
                        source_lines = rows_by_purchase.get(allocation["source_id"], [])
                        if sum((row.amount for row in source_lines), Decimal(0)) != total:
                            raise ValueError(
                                f"Expense credits or adjustments require allocation review: {reference}."
                            )
                        lines.extend(_expense_lines(
                            connection, rows_by_purchase, allocation["source_id"], source_kind="Expense",
                        ))
                        allocated_expenses.add(allocation["source_id"])
                    else:
                        raise ValueError(f"Unsupported source type: {allocation['source']}.")
                if allocation_total != abs(bank_amount):
                    raise ValueError(
                        f"Bank allocation is incomplete: transaction {bank['description']} "
                        f"amount {bank_amount}, confirmed allocations {allocation_total}."
                    )
            else:
                classification = bank["classification"]
                signed_cents = _cents(abs(bank_amount))
                if classification == "Owner Contribution" and bank_amount > 0:
                    lines.append(JournalLine(
                        system["owner_contributions"], credit_cents=signed_cents,
                        description=bank["description"], source_kind="Bank", source_id=bank["id"],
                    ))
                elif classification == "Owner Draw" and bank_amount < 0:
                    lines.append(JournalLine(
                        system["owner_draws"], debit_cents=signed_cents,
                        description=bank["description"], source_kind="Bank", source_id=bank["id"],
                    ))
                elif classification == "Other Income" and bank_amount > 0:
                    lines.append(JournalLine(
                        system["other_income"], credit_cents=signed_cents,
                        description=bank["description"], source_kind="Bank", source_id=bank["id"],
                    ))
                elif classification == "Account Verification":
                    lines.append(JournalLine(
                        system["bank_verification"],
                        debit_cents=signed_cents if bank_amount < 0 else 0,
                        credit_cents=signed_cents if bank_amount > 0 else 0,
                        description=bank["description"], source_kind="Bank", source_id=bank["id"],
                    ))
                elif classification == "Unresolved":
                    if bank["account_kind"] != "Checking":
                        raise ValueError(
                            "Account-matching rules only apply to Checking accounts; "
                            "credit-card accounting needs a separate workflow."
                        )
                    matching_rules = [
                        dict(row) for row in connection.execute(
                            """SELECT r.id,r.match_text,r.account_id,a.account_type,a.active,a.is_group
                               FROM finance_bank_rules r JOIN gl_accounts a ON a.id=r.account_id
                               WHERE r.active=1 ORDER BY r.match_text COLLATE NOCASE,r.id"""
                        )
                        if row["match_text"].casefold() in bank["description"].casefold()
                    ]
                    if len(matching_rules) != 1:
                        reason = "no active bank rule matches" if not matching_rules else (
                            "multiple active bank rules match"
                        )
                        raise ValueError(f"Needs review: {reason} this transaction.")
                    rule = matching_rules[0]
                    expected_type = "Expense" if bank_amount < 0 else "Income"
                    if not rule["active"] or rule["is_group"] or rule["account_type"] != expected_type:
                        raise ValueError(
                            f"Bank rule {rule['match_text']!r} must use an active {expected_type} posting account."
                        )
                    lines.append(JournalLine(
                        rule["account_id"],
                        debit_cents=signed_cents if bank_amount < 0 else 0,
                        credit_cents=signed_cents if bank_amount > 0 else 0,
                        description=f"Rule {rule['match_text']}: {bank['description']}",
                        source_kind="BankRule", source_id=rule["id"],
                    ))
                    source_hashes.append((
                        "BankRule", rule["id"],
                        digest((rule["match_text"], rule["account_id"], rule["active"])),
                    ))
                else:
                    raise ValueError(
                        f"Needs review: bank classification is {classification!r}; "
                        "no ledger account is assigned."
                    )
            lines.append(JournalLine(
                bank_account,
                debit_cents=_cents(bank_amount) if bank_amount > 0 else 0,
                credit_cents=_cents(-bank_amount) if bank_amount < 0 else 0,
                description=f"{bank['account_name']}: {bank['description']}",
                source_kind="Bank", source_id=bank["id"],
            ))
            _candidate(
                connection, preview, entry_date=bank["date"],
                memo=f"Bank activity: {bank['description']}",
                lines=lines, origin_kind="bank_transaction", origin_id=bank["id"],
                source_payload={
                    "transaction": {
                        key: bank[key] for key in (
                            "id", "account_id", "date", "description", "amount", "classification",
                        )
                    },
                    "allocations": allocation_rows,
                    "sources": source_hashes,
                },
            )
        except (ValueError, KeyError) as error:
            preview.issues.append(PostingIssue(bank["date"], "Bank", bank["id"], str(error)))

    for purchase in purchases:
        if not start_date <= purchase.expense_date <= end_date or purchase.entity_id in allocated_expenses:
            continue
        if purchase.paid_from != OWNER_FUNDS:
            continue
        if purchase.kind != "Expense":
            preview.issues.append(PostingIssue(
                purchase.expense_date, "Expense", purchase.entity_id,
                "Supplier credit paid from owner funds is unsupported; review the settlement.",
            ))
            continue
        try:
            total, fingerprint, source_date, reference, description = source_record(
                connection, "Expense", purchase.entity_id
            )
            if total <= 0:
                continue
            if connection.execute(
                "SELECT 1 FROM finance_bank_allocations WHERE source='Expense' AND source_id=?",
                (purchase.entity_id,),
            ).fetchone():
                raise ValueError("Owner-paid expense also has a bank allocation.")
            source_lines = rows_by_purchase.get(purchase.entity_id, [])
            if sum((row.amount for row in source_lines), Decimal(0)) != total:
                raise ValueError("Expense credits or adjustments require allocation review.")
            lines = _expense_lines(
                connection, rows_by_purchase, purchase.entity_id, source_kind="Expense",
            )
            lines.append(JournalLine(
                system["owner_contributions"], credit_cents=_cents(total),
                description="Owner-funded payment", source_kind="Expense", source_id=purchase.entity_id,
            ))
            _candidate(
                connection, preview, entry_date=source_date,
                memo=f"Owner-funded expense: {reference or description}",
                lines=lines, origin_kind="owner_expense", origin_id=purchase.entity_id,
                source_payload={"source_hash": fingerprint, "paid_from": purchase.paid_from},
            )
        except (ValueError, KeyError) as error:
            preview.issues.append(PostingIssue(purchase.expense_date, "Expense", purchase.entity_id, str(error)))

    allocated_ids = {
        row["source_id"] for row in connection.execute(
            "SELECT DISTINCT source_id FROM finance_bank_allocations WHERE source='Invoice'"
        )
    } | allocated_invoices
    for invoice in connection.execute(
        "SELECT id,invoice_number,paid_date,payment_method,customer FROM invoices "
        "WHERE paid_date BETWEEN ? AND ? AND paid_date<>'' ORDER BY paid_date,id",
        (start_date, end_date),
    ):
        if invoice["id"] in allocated_ids:
            continue
        try:
            total, fingerprint, _invoice_date, reference, description = source_record(
                connection, "Invoice", invoice["id"]
            )
            if total <= 0:
                raise ValueError("Paid invoice has no positive total.")
            if invoice["payment_method"] == OWNER_ACCOUNT:
                clearing = system["owner_account_clearing"]
                kind = "owner_account_receipt"
                memo = f"Customer receipt held by owner: {reference}"
                offset_description = "Owner-held customer receipt; not a business bank deposit"
            elif first_bank_date and invoice["paid_date"] < first_bank_date:
                clearing = system["unverified_receipts"]
                kind = "historical_invoice_receipt"
                memo = f"Historical customer receipt: {reference}"
                offset_description = "Unverified receipt source; use recorded paid date"
            else:
                preview.issues.append(PostingIssue(
                    invoice["paid_date"], "Invoice", invoice["id"],
                    "Paid invoice has no confirmed bank allocation; held for review.",
                ))
                continue
            lines = [
                JournalLine(
                    clearing, debit_cents=_cents(total), description=offset_description,
                    source_kind="Invoice", source_id=invoice["id"],
                ),
                JournalLine(
                    system["sales_income"], credit_cents=_cents(total),
                    description=f"Recorded customer receipt: {description}",
                    source_kind="Invoice", source_id=invoice["id"],
                ),
            ]
            _candidate(
                connection, preview, entry_date=invoice["paid_date"], memo=memo,
                lines=lines, origin_kind=kind, origin_id=invoice["id"],
                source_payload={
                    "source_hash": fingerprint,
                    "paid_date": invoice["paid_date"],
                    "payment_method": invoice["payment_method"],
                    "note": offset_description,
                },
            )
        except (ValueError, KeyError) as error:
            preview.issues.append(PostingIssue(invoice["paid_date"], "Invoice", invoice["id"], str(error)))

    for purchase in purchases:
        if not start_date <= purchase.expense_date <= end_date or purchase.entity_id in allocated_expenses:
            continue
        if purchase.kind == "Supplier Credit":
            preview.issues.append(PostingIssue(
                purchase.expense_date, "Expense", purchase.entity_id,
                "Supplier credit has no confirmed bank refund; held for review.",
            ))
        elif purchase.paid_from != OWNER_FUNDS:
            preview.issues.append(PostingIssue(
                purchase.expense_date, "Expense", purchase.entity_id,
                "No confirmed bank payment; held for review.",
            ))

    return preview


def preview_cash_postings(
    start_date: str = "2026-01-01", end_date: str | None = None,
) -> PostingPreview:
    end_date = end_date or date.today().isoformat()
    with open_connection() as connection:
        _ensure_finance(connection)
        connection.commit()
        connection.execute("BEGIN")
        return _build_preview(connection, start_date, end_date)


def post_cash_postings(
    start_date: str = "2026-01-01", end_date: str | None = None, *, expected_signature: str | None = None,
) -> PostingPreview:
    """Post only current, balanced source events; unsupported or stale sources remain in review."""
    end_date = end_date or date.today().isoformat()
    with open_connection() as connection:
        _ensure_finance(connection)
        connection.commit()
        begin_write(connection)
        preview = _build_preview(connection, start_date, end_date)
        if expected_signature is not None and preview.signature() != expected_signature:
            raise ValueError("Cash posting preview changed. Refresh the preview before posting.")
        for candidate in preview.candidates:
            try:
                connection.execute("SAVEPOINT gl_posting_candidate")
                post_journal_entry(
                    connection, candidate.entry_date, candidate.memo, list(candidate.lines),
                    origin_kind=candidate.origin_kind, origin_id=candidate.origin_id,
                    source_hash=candidate.source_hash,
                )
                connection.execute("RELEASE gl_posting_candidate")
                preview.posted_count += 1
            except (ValueError, sqlite3.Error) as error:
                connection.execute("ROLLBACK TO gl_posting_candidate")
                connection.execute("RELEASE gl_posting_candidate")
                preview.issues.append(PostingIssue(
                    candidate.entry_date, candidate.origin_kind, candidate.origin_id, str(error),
                ))
        return preview
