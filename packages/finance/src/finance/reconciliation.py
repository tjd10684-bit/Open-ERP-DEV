"""Bank evidence and allocations; source purchases and invoices remain authoritative."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections import Counter, defaultdict
from calendar import monthrange
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4

from expense_tracker.expense_model import BUSINESS_FUNDS, OWNER_FUNDS, Purchase, ZERO, iso_date
from expense_tracker.persistence import ExpenseStore, _load, applied_credit, save_purchase
from invoicing.persistence import OWNER_ACCOUNT
from qms_common.database import open_connection, run_script, schema_setup, begin_write, table_columns
from qms_common.database_adapter import PostgreSQLConnection
from ledger.persistence import accounting_period_range_closed, is_accounting_period_closed

from .bank_statement_pdf import StatementEvidence, read_pnc_statement

TABLES = (
    "finance_bank_accounts", "finance_bank_periods", "finance_bank_imports",
    "finance_bank_transactions", "finance_bank_allocations", "finance_bank_events", "finance_bank_rules",
    "finance_bank_payee_rules",
)
# Rule tables are optional in recovery exports; older snapshots predate them.
OPTIONAL_TABLES = ("finance_bank_rules", "finance_bank_payee_rules")
PAYEE_KINDS = ("Supplier", "Customer")
CLASSIFICATIONS = (
    "Unresolved", "Owner Contribution", "Owner Draw", "Transfer", "Loan Principal",
    "Other Income", "Refund Pending Allocation", "Account Verification",
)
PNC_POSTED_HEADERS = ["Date", "Description", "Withdrawals", "Deposits", "Category"]


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()


def amount(value: str | Decimal) -> Decimal:
    text = re.sub(r"[$,\s]", "", str(value))
    try:
        result = Decimal(text)
    except InvalidOperation as error:
        raise ValueError(f"Invalid bank amount: {value!r}") from error
    if not result.is_finite() or abs(result) > Decimal("1e12") or result != result.quantize(Decimal(".01")):
        raise ValueError("Bank amounts must be finite cents, at most 1 trillion.")
    return result.quantize(Decimal(".01"))


@dataclass(frozen=True)
class BankRow:
    date: str
    description: str
    amount: Decimal
    balance: Decimal | None
    key: str
    balance_kind: str = "transaction"


@dataclass(frozen=True)
class ImportPreview:
    sha256: str
    rows: tuple[BankRow, ...]
    pending: tuple[dict, ...]
    warnings: tuple[str, ...]
    evidence: StatementEvidence | None = None


def parse_statement(path: Path) -> ImportPreview:
    raw = Path(path).read_bytes()
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    headers = ["Transaction Date", "Transaction Description", "Amount", "Balance"]
    if reader.fieldnames != headers:
        raise ValueError("Expected CSV columns: " + ", ".join(headers))
    rows, pending, warnings = [], [], []
    occurrences: Counter = Counter()
    for line, row in enumerate(reader, 2):
        if None in row or any(v is None for v in row.values()):
            raise ValueError(f"CSV line {line}: incorrect number of fields.")
        try:
            value = amount(row["Amount"])
            description = row["Transaction Description"].strip()
            if not description:
                raise ValueError("Description is required.")
            if row["Transaction Date"].startswith("PENDING - "):
                datetime.strptime(row["Transaction Date"][10:], "%m/%d/%Y")
                if row["Balance"] != "PENDING":
                    raise ValueError("Pending rows must have PENDING balance.")
                pending.append(row)
                continue
            date = iso_date(row["Transaction Date"])
            balance = amount(row["Balance"])
            identity = (date, description, str(value), str(balance))
            occurrences[identity] += 1
            if occurrences[identity] > 1:
                warnings.append(f"Line {line}: indistinguishable repeated transaction; verify with bank.")
            rows.append(BankRow(date, description, value, balance,
                                digest([*identity, occurrences[identity]])))
        except ValueError as error:
            raise ValueError(f"CSV line {line}: {error}") from error
    if not rows:
        raise ValueError("No posted transactions in this CSV.")
    # This bank exports newest first, including its same-day posting sequence.
    if any(a.date < b.date for a, b in zip(rows, rows[1:])):
        raise ValueError("Expected newest-first posted transactions.")
    for newer, older in zip(rows, rows[1:]):
        if older.balance + newer.amount != newer.balance:
            raise ValueError(f"Running balances do not reconcile near {newer.date}.")
    return ImportPreview(hashlib.sha256(raw).hexdigest(), tuple(rows), tuple(pending), tuple(warnings))


def parse_statement_pair(csv_path: Path, pdf_path: Path) -> ImportPreview:
    return _parse_pnc_csv(csv_path, read_pnc_statement(pdf_path))


def parse_interim_statement(csv_path: Path) -> ImportPreview:
    return _parse_pnc_csv(csv_path, None)


def _parse_pnc_csv(csv_path: Path, evidence: StatementEvidence | None) -> ImportPreview:
    raw = Path(csv_path).read_bytes()
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    posted = reader.fieldnames == PNC_POSTED_HEADERS
    if not posted and reader.fieldnames != ["Transaction Date", "Transaction Description", "Amount"]:
        raise ValueError("Expected CSV columns: " + ", ".join(PNC_POSTED_HEADERS)
                         + " or Transaction Date, Transaction Description, Amount")
    rows, pending, warnings = [], [], []
    identities: Counter[tuple[str, str, str]] = Counter()
    activity: Counter[tuple[str, Decimal]] = Counter()
    for line, item in enumerate(reader, 2):
        if None in item or any(value is None for value in item.values()):
            raise ValueError(f"CSV line {line}: incorrect number of fields.")
        try:
            if posted:
                withdrawal, deposit = item["Withdrawals"].strip(), item["Deposits"].strip()
                if bool(withdrawal) == bool(deposit):
                    raise ValueError("Exactly one of Withdrawals or Deposits must contain an amount.")
                value = amount(withdrawal or deposit)
                if withdrawal and value >= 0:
                    raise ValueError("Withdrawals must be negative.")
                if deposit and value <= 0:
                    raise ValueError("Deposits must be positive.")
            else:
                value = amount(item["Amount"])
            description = item["Description" if posted else "Transaction Description"].strip()
            if not description:
                raise ValueError("Description is required.")
            date_text = item["Date" if posted else "Transaction Date"]
            if date_text.startswith("PENDING - "):
                datetime.strptime(date_text[10:], "%m/%d/%Y")
                pending.append({"Transaction Date": date_text, "Transaction Description": description,
                                "Amount": str(value)})
                continue
            when = datetime.strptime(date_text, "%m/%d/%Y").date().isoformat() if posted else iso_date(date_text)
            if evidence:
                if not evidence.starts <= when <= evidence.ends:
                    raise ValueError("Posted date is outside the PDF statement period.")
                if when not in evidence.daily:
                    raise ValueError("No statement daily balance for this transaction.")
            identity = (when, description, str(value))
            identities[identity] += 1
            occurrence = identities[identity]
            if occurrence == 2:
                warnings.append(f"Line {line}: indistinguishable repeated transaction; verify with bank.")
            activity[(when, value)] += 1
            # The first occurrence keeps the original key so earlier imports still match.
            key = digest(["daily", *identity] + ([occurrence] if occurrence > 1 else []))
            rows.append(BankRow(when, description, value, evidence.daily[when] if evidence else None,
                                key, "daily" if evidence else "unverified"))
        except ValueError as error:
            raise ValueError(f"CSV line {line}: {error}") from error
    if not rows:
        raise ValueError("No posted transactions in this CSV.")
    if evidence and activity != evidence.activity:
        def listed(items: Counter[tuple[str, Decimal]]) -> str:
            return "; ".join(f"{when} {'deposit' if value > 0 else 'withdrawal'} ${abs(value):,.2f}"
                             for when, value in sorted(items.elements())) or "none"
        raise ValueError(
            "CSV posted dates and amounts do not match the PDF statement activity.\n"
            f"In the PDF but missing from the CSV: {listed(evidence.activity - activity)}\n"
            f"In the CSV but not in the PDF: {listed(activity - evidence.activity)}"
        )
    if any(a.date < b.date for a, b in zip(rows, rows[1:])):
        raise ValueError("Expected newest-first posted transactions.")
    return ImportPreview(hashlib.sha256(raw).hexdigest(), tuple(rows), tuple(pending), tuple(warnings), evidence)


def is_interim(period) -> bool:
    """Blank statement balances mean unknown, never zero."""
    return period["opening"] == "" and period["closing"] == ""


def balance_summary(report) -> str:
    if report.get("calendar"):
        return f"Calendar-month posted activity {report['activity']}; statement balances checked separately"
    p = report["period"]
    if report["difference"] is None:
        return f"Balance verification pending | Posted activity {report['activity']} | Opening/closing unknown"
    return (f"Opening {p['opening']} + activity {report['activity']} - closing {p['closing']} "
            f"= difference {report['difference']}")


def _check_period_overlap(c, account_id, starts, ends, identity):
    if c.execute(
        "SELECT 1 FROM finance_bank_periods WHERE account_id=? AND id<>? AND starts<=? AND ends>=?",
        (account_id, identity, ends, starts),
    ).fetchone():
        raise ValueError("Statement periods cannot overlap within an account.")


def _new_period(c, account_id, starts, ends, opening, closing):
    """Insert a period inside an import transaction; blank balances make it in-progress."""
    starts, ends = iso_date(starts), iso_date(ends)
    if starts > ends:
        raise ValueError("Statement start must not follow end.")
    if accounting_period_range_closed(c, starts, ends):
        raise ValueError("This accounting period is closed.")
    if opening != "" or closing != "":
        opening, closing = amount(opening), amount(closing)
    identity = str(uuid4())
    _check_period_overlap(c, account_id, starts, ends, identity)
    c.execute("INSERT INTO finance_bank_periods VALUES (?,?,?,?,?,?,?,?)",
              (identity, account_id, starts, ends, str(opening), str(closing), "", ""))
    event(c, "Statement saved", [identity, starts, ends, str(opening), str(closing), ""])
    return identity


def _interim_overlap(rows, existing, *, verified: bool) -> set[str]:
    incoming, saved = defaultdict(list), defaultdict(list)
    for row in rows:
        incoming[(row.date, row.amount)].append(row)
    for row in existing:
        saved[(row["date"], amount(row["amount"]))].append(row)
    skipped = set()
    for key, group in incoming.items():
        prior = saved[key]
        if not prior:
            continue
        prior_descriptions = Counter(row["description"] for row in prior)
        descriptions = Counter(row.description for row in group)
        if not verified:
            for old in prior:
                comparable = [row for row in group if row.description == old["description"]
                              and row.balance_kind == old["balance_kind"] == "transaction"]
                if comparable and old["balance"] not in {str(row.balance) for row in comparable}:
                    raise ValueError("Overlapping export has a changed balance; no rows imported.")
        if len(prior) == len(group) and (verified or prior_descriptions == descriptions):
            skipped.update(row.key for row in group)
            continue
        if len(prior) > len(group) or prior_descriptions - descriptions:
            raise ValueError(
                f"Ambiguous overlapping transactions on {key[0]} for {key[1]}. "
                "Use a complete month-to-date CSV from the same bank export menu, or review existing entries. "
                "No rows imported."
            )
        seen = Counter()
        for row in group:
            seen[row.description] += 1
            if seen[row.description] <= prior_descriptions[row.description]:
                skipped.add(row.key)
    return skipped


@schema_setup
def ensure_schema(c) -> None:
    from expense_tracker.persistence import ensure_schema as expense_schema
    from invoicing.persistence import ensure_schema as invoice_schema
    from ledger.persistence import ensure_schema as ledger_schema, ensure_tables as ledger_tables

    expense_schema(c)
    invoice_schema(c)
    ledger_tables(c)
    name_collation = "" if isinstance(c, PostgreSQLConnection) else " COLLATE NOCASE"
    run_script(c, f"""
        CREATE TABLE IF NOT EXISTS finance_bank_accounts (
            id TEXT PRIMARY KEY, name TEXT NOT NULL{name_collation} UNIQUE,
            kind TEXT NOT NULL CHECK(kind IN ('Checking','Credit Card'))
        );
        CREATE TABLE IF NOT EXISTS finance_bank_periods (
            id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES finance_bank_accounts(id),
            starts TEXT NOT NULL, ends TEXT NOT NULL, opening TEXT NOT NULL, closing TEXT NOT NULL,
            reviewed_hash TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
            UNIQUE(account_id,starts,ends)
        );
        CREATE TABLE IF NOT EXISTS finance_bank_imports (
            id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES finance_bank_accounts(id),
            sha256 TEXT NOT NULL, filename TEXT NOT NULL, pending_json TEXT NOT NULL,
            warnings_json TEXT NOT NULL, imported_at TEXT NOT NULL, UNIQUE(account_id,sha256)
        );
        CREATE TABLE IF NOT EXISTS finance_bank_transactions (
            id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES finance_bank_accounts(id),
            import_id TEXT NOT NULL REFERENCES finance_bank_imports(id),
            fingerprint TEXT NOT NULL, date TEXT NOT NULL, description TEXT NOT NULL,
            amount TEXT NOT NULL, balance TEXT NOT NULL, classification TEXT NOT NULL DEFAULT 'Unresolved',
            notes TEXT NOT NULL DEFAULT '', evidence TEXT NOT NULL DEFAULT '',
            UNIQUE(account_id,fingerprint)
        );
        CREATE TABLE IF NOT EXISTS finance_bank_allocations (
            transaction_id TEXT NOT NULL REFERENCES finance_bank_transactions(id),
            source TEXT NOT NULL CHECK(source IN ('Expense','Invoice')), source_id TEXT NOT NULL,
            amount TEXT NOT NULL, source_hash TEXT NOT NULL,
            PRIMARY KEY(transaction_id,source,source_id)
        );
        CREATE TABLE IF NOT EXISTS finance_bank_events (
            id TEXT PRIMARY KEY, recorded_at TEXT NOT NULL, action TEXT NOT NULL, details TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS finance_bank_rules (
            id TEXT PRIMARY KEY,
            match_text TEXT NOT NULL{name_collation} UNIQUE,
            account_id TEXT NOT NULL REFERENCES gl_accounts(id) ON DELETE RESTRICT,
            active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS finance_bank_rules_active_idx
            ON finance_bank_rules(active,match_text);
        -- party is an expense supplier id for Supplier rules and an invoice customer name for Customer rules.
        CREATE TABLE IF NOT EXISTS finance_bank_payee_rules (
            id TEXT PRIMARY KEY,
            match_text TEXT NOT NULL{name_collation} UNIQUE,
            party_kind TEXT NOT NULL CHECK(party_kind IN ('Supplier','Customer')),
            party TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
    """)
    if isinstance(c, PostgreSQLConnection):
        for table, index in (
            ("finance_bank_accounts", "finance_bank_accounts_name_ci_idx"),
            ("finance_bank_rules", "finance_bank_rules_match_ci_idx"),
            ("finance_bank_payee_rules", "finance_bank_payee_rules_match_ci_idx"),
        ):
            column = "name" if table == "finance_bank_accounts" else "match_text"
            c.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {index} ON {table} (LOWER({column}))")
    if "evidence_json" not in table_columns(c, "finance_bank_imports"):
        c.execute("ALTER TABLE finance_bank_imports ADD COLUMN evidence_json TEXT NOT NULL DEFAULT ''")
    if "csv_link" not in table_columns(c, "finance_bank_imports"):
        c.execute("ALTER TABLE finance_bank_imports ADD COLUMN csv_link TEXT NOT NULL DEFAULT ''")
    if "pdf_link" not in table_columns(c, "finance_bank_imports"):
        c.execute("ALTER TABLE finance_bank_imports ADD COLUMN pdf_link TEXT NOT NULL DEFAULT ''")
    if "balance_kind" not in table_columns(c, "finance_bank_transactions"):
        c.execute("ALTER TABLE finance_bank_transactions ADD COLUMN balance_kind TEXT NOT NULL DEFAULT 'transaction'")
    ledger_schema(c)


@contextmanager
def connection(*, write=False):
    from .persistence import ensure_schema as finance_schema
    with open_connection() as c:
        finance_schema(c, seed=False)
        ensure_schema(c)
        c.commit()
        if write:
            begin_write(c)
        else:
            c.execute("BEGIN")
        yield c


def event(c, action, details):
    c.execute("INSERT INTO finance_bank_events VALUES (?,?,?,?)",
              (str(uuid4()), datetime.now(timezone.utc).isoformat(), action, json.dumps(details, sort_keys=True)))


def source_record(c, kind, identity):
    if kind == "Expense":
        row = c.execute("SELECT * FROM expense_purchases WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise ValueError("Matched expense was deleted.")
        purchase = _load(c, row)
        value = purchase.total - applied_credit(c, identity)
        if purchase.kind == "Supplier Credit":
            value = -value
        header = dict(row)
        if purchase.kind == "Expense":
            header.pop("kind", None)
        # Default columns added later stay out of the fingerprint so existing matches remain current.
        if header.get("paid_from") == BUSINESS_FUNDS:
            header.pop("paid_from")
        header.pop("is_bill", None)
        header.pop("due_date", None)
        payload = [header, [dict(r) for r in c.execute(
            "SELECT * FROM expense_lines WHERE purchase_id=? ORDER BY position", (identity,)
        )]]
        applications = [dict(r) for r in c.execute(
            "SELECT * FROM expense_credit_allocations WHERE credit_id=? OR purchase_id=?"
            " ORDER BY credit_id,purchase_id,purpose", (identity, identity))]
        if applications:
            payload.append(applications)
        supplier = c.execute("SELECT name FROM expense_suppliers WHERE id=?", (purchase.supplier_id,)).fetchone()
        description = ("SUPPLIER CREDIT | " if purchase.kind == "Supplier Credit" else "") + (
            supplier["name"] if supplier else purchase.supplier_id) + " | " + "; ".join(
            line.description or line.supplier_part for line in purchase.lines
        )
        return value, digest(payload), purchase.expense_date, purchase.reference, description
    if kind != "Invoice":
        raise ValueError("Choose Expense or Invoice.")
    row = c.execute("SELECT * FROM invoices WHERE id=?", (identity,)).fetchone()
    if row is None:
        raise ValueError("Matched invoice was deleted.")
    lines = [dict(r) for r in c.execute(
        "SELECT * FROM invoice_line_items WHERE invoice_id=? ORDER BY position", (identity,)
    )]
    value = sum((amount(str(r["extended_price"])) for r in lines), ZERO)
    return value, digest([dict(row), lines]), row["date"], row["invoice_number"], row["customer"]


def transaction(c, identity):
    row = c.execute("SELECT * FROM finance_bank_transactions WHERE id=?", (identity,)).fetchone()
    if row is None:
        raise ValueError("Bank transaction no longer exists.")
    return dict(row)


def allocation_effect(c, source, source_id, value, bank_value):
    if source == "Invoice":
        return value
    credit = c.execute("SELECT kind FROM expense_purchases WHERE id=?", (source_id,)).fetchone()
    sign = -1 if credit and credit["kind"] == "Supplier Credit" else 1
    return value * sign * (-1 if bank_value > 0 else 1)


def party_key(kind, value):
    """Comparable payee identity: supplier ids exactly, customer names case- and space-insensitively."""
    return (kind, value) if kind == "Supplier" else (kind, " ".join((value or "").split()).casefold())


def source_party(c, kind, identity):
    if kind == "Expense":
        row = c.execute("SELECT supplier_id FROM expense_purchases WHERE id=?", (identity,)).fetchone()
        return party_key("Supplier", row["supplier_id"]) if row else None
    row = c.execute("SELECT customer FROM invoices WHERE id=?", (identity,)).fetchone()
    return party_key("Customer", row["customer"]) if row else None


def active_payee_rules(c):
    return [(row["match_text"].casefold(), party_key(row["party_kind"], row["party"])) for row in c.execute(
        "SELECT match_text,party_kind,party FROM finance_bank_payee_rules WHERE active=1"
    )]


def payee_hint(rules, description):
    """The one payee all matching rules agree on; no hint when nothing matches or rules disagree."""
    text = (description or "").casefold()
    parties = {party for match_text, party in rules if match_text in text}
    return next(iter(parties)) if len(parties) == 1 else None


def owner_paid(c, kind, identity):
    """Expenses paid from owner funds and invoices paid into the owner's account have no bank side."""
    if kind == "Invoice":
        row = c.execute("SELECT paid_date,payment_method FROM invoices WHERE id=?", (identity,)).fetchone()
        return bool(row) and bool(row["paid_date"]) and row["payment_method"] == OWNER_ACCOUNT
    row = c.execute("SELECT paid_from FROM expense_purchases WHERE id=?", (identity,)).fetchone()
    return bool(row) and row["paid_from"] == OWNER_FUNDS


def token(c, identity):
    row = transaction(c, identity)
    allocations = [dict(r) for r in c.execute(
        "SELECT * FROM finance_bank_allocations WHERE transaction_id=? ORDER BY source,source_id", (identity,)
    )]
    return digest([row, allocations])


def guard(c, identity, expected):
    if token(c, identity) != expected:
        raise ValueError("This bank entry changed since preview. Refresh and try again.")
    row = transaction(c, identity)
    if is_accounting_period_closed(c, row["date"]):
        raise ValueError(f"Accounting period {row['date'][:7]} is closed.")


def allocate(c, identity, allocations):
    row = transaction(c, identity)
    debit = amount(row["amount"]) < 0
    total = ZERO
    seen = set()
    prepared = []
    for kind, source_id, value, expected_hash in allocations:
        value = amount(value)
        if value <= 0 or (kind, source_id) in seen:
            raise ValueError("Allocations must be positive, with each source selected once.")
        seen.add((kind, source_id))
        if kind not in ("Expense", "Invoice") or (debit and kind != "Expense"):
            raise ValueError("Debits match expenses, optionally offset by supplier credits. "
                             "Deposits match invoices or supplier refunds, less recorded fee expenses.")
        capacity, current_hash, *_ = source_record(c, kind, source_id)
        if current_hash != expected_hash:
            raise ValueError("Source changed since preview. Refresh candidates.")
        if kind == "Expense" and owner_paid(c, kind, source_id):
            raise ValueError("This expense was paid from owner personal funds, so it has no bank payment. "
                             "Set Paid from to Business account in Expense Tracker to match it.")
        if kind == "Invoice" and owner_paid(c, kind, source_id):
            raise ValueError("This invoice was paid into the owner's personal account, so it has no bank "
                             "deposit. Change its payment method in Invoice Builder to match it.")
        used = sum((amount(r[0]) for r in c.execute(
            "SELECT amount FROM finance_bank_allocations WHERE source=? AND source_id=? AND transaction_id<>?",
            (kind, source_id, identity),
        )), ZERO)
        if value + used > abs(capacity):
            raise ValueError("Allocation exceeds the source's remaining amount, including other accounts.")
        total += allocation_effect(c, kind, source_id, value, amount(row["amount"]))
        prepared.append((identity, kind, source_id, str(value), current_hash))
    if total < 0 or total > abs(amount(row["amount"])):
        raise ValueError("Net allocations must be between zero and the bank amount after credits/fees.")
    c.execute("DELETE FROM finance_bank_allocations WHERE transaction_id=?", (identity,))
    c.executemany("INSERT INTO finance_bank_allocations VALUES (?,?,?,?,?)", prepared)
    c.execute("UPDATE finance_bank_transactions SET classification='Unresolved' WHERE id=?", (identity,))


def _validate_invoice_payment(c, row, allocations):
    if not any(a["source"] == "Invoice" for a in allocations) or sum((
        allocation_effect(c, a["source"], a["source_id"], amount(a["amount"]), amount(row["amount"]))
        for a in allocations
    ), ZERO) != amount(row["amount"]):
        raise ValueError("Fully match the bank credit before recording payment.")
    for allocation in allocations:
        total, fingerprint, *_ = source_record(c, allocation["source"], allocation["source_id"])
        if fingerprint != allocation["source_hash"]:
            raise ValueError("Invoice match is stale; refresh and reconfirm.")
        if allocation["source"] == "Expense":
            continue
        if total != amount(allocation["amount"]):
            raise ValueError("Only a full invoice paid by this bank credit can be marked paid.")
        invoice = c.execute("SELECT paid_date FROM invoices WHERE id=?", (allocation["source_id"],)).fetchone()
        if invoice["paid_date"]:
            raise ValueError("Invoice is already marked paid. No payment dates were changed.")


class ReconciliationStore:
    @staticmethod
    def accounts():
        with connection() as c:
            return [dict(r) for r in c.execute("SELECT * FROM finance_bank_accounts ORDER BY name")]

    @staticmethod
    def bank_rules():
        with connection() as c:
            rules = []
            for row in c.execute(
                """SELECT r.*,a.account_number,a.name AS account_name,a.account_type
                   FROM finance_bank_rules r JOIN gl_accounts a ON a.id=r.account_id
                   ORDER BY LOWER(r.match_text),r.id"""
            ):
                record = {
                    key: row[key]
                    for key in ("id", "match_text", "account_id", "active", "created_at", "updated_at")
                }
                rules.append({
                    **record, "account_number": row["account_number"], "account_name": row["account_name"],
                    "account_type": row["account_type"], "token": digest(record),
                })
            return rules

    @staticmethod
    def save_bank_rule(identity, match_text, account_id, active, expected=None):
        match_text = match_text.strip()
        if len(match_text) < 3:
            raise ValueError("Bank rule text must contain at least three characters.")
        if type(active) is not bool:
            raise ValueError("Bank rule active state must be true or false.")
        identity = identity or str(uuid4())
        now = datetime.now(timezone.utc).isoformat()
        with connection(write=True) as c:
            old = c.execute("SELECT * FROM finance_bank_rules WHERE id=?", (identity,)).fetchone()
            if old and (expected is None or digest(dict(old)) != expected):
                raise ValueError("Bank rule changed since it was opened. Refresh and try again.")
            if not old and expected is not None:
                raise ValueError("Bank rule no longer exists.")
            if c.execute(
                "SELECT 1 FROM finance_bank_rules WHERE LOWER(match_text)=LOWER(?) AND id<>?",
                (match_text, identity),
            ).fetchone():
                raise ValueError("A bank rule already uses that matching text.")
            account = c.execute(
                "SELECT active,is_group,account_type FROM gl_accounts WHERE id=?", (account_id,)
            ).fetchone()
            if account is None or not account["active"] or account["is_group"] or account["account_type"] not in (
                "Income", "Expense",
            ):
                raise ValueError("Choose an active posting account of type Income or Expense.")
            c.execute(
                """INSERT INTO finance_bank_rules
                   (id,match_text,account_id,active,created_at,updated_at)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET match_text=excluded.match_text,
                       account_id=excluded.account_id,active=excluded.active,updated_at=excluded.updated_at""",
                (identity, match_text, account_id, int(active), old["created_at"] if old else now, now),
            )
            event(c, "Bank rule saved", [identity, match_text, account_id, active])
        return identity

    @staticmethod
    def delete_bank_rule(identity, expected):
        with connection(write=True) as c:
            row = c.execute("SELECT * FROM finance_bank_rules WHERE id=?", (identity,)).fetchone()
            if row is None or digest(dict(row)) != expected:
                raise ValueError("Bank rule changed since it was opened. Refresh and try again.")
            if c.execute(
                "SELECT 1 FROM gl_journal_lines WHERE source_kind='BankRule' AND source_id=? LIMIT 1",
                (identity,),
            ).fetchone():
                raise ValueError("This rule is linked to posted entries; deactivate it instead of deleting it.")
            c.execute("DELETE FROM finance_bank_rules WHERE id=?", (identity,))
            event(c, "Bank rule deleted", [identity, row["match_text"]])

    @staticmethod
    def payee_choices():
        """Active suppliers (id, name) and customer names already used on invoices."""
        with connection() as c:
            suppliers = [(row["id"], row["name"]) for row in c.execute(
                "SELECT id,name FROM expense_suppliers WHERE active=1 ORDER BY LOWER(name)"
            )]
            customers = [row[0] for row in c.execute(
                "SELECT name FROM (SELECT DISTINCT trim(customer) AS name FROM invoices "
                "WHERE trim(customer)<>'') AS names ORDER BY LOWER(name),name"
            )]
            return suppliers, customers

    @staticmethod
    def payee_rules():
        with connection() as c:
            suppliers = dict(c.execute("SELECT id,name FROM expense_suppliers"))
            rules = []
            for row in c.execute(
                "SELECT * FROM finance_bank_payee_rules ORDER BY LOWER(match_text),id"
            ):
                record = dict(row)
                name = suppliers.get(row["party"], "Missing supplier") if row["party_kind"] == "Supplier" \
                    else row["party"]
                rules.append({**record, "party_name": name, "token": digest(record)})
            return rules

    @staticmethod
    def save_payee_rule(identity, match_text, party_kind, party, active, expected=None):
        match_text = match_text.strip()
        party = " ".join((party or "").split()) if party_kind == "Customer" else party
        if len(match_text) < 3:
            raise ValueError("Bank rule text must contain at least three characters.")
        if party_kind not in PAYEE_KINDS or not party:
            raise ValueError("Choose a supplier or customer for the payee hint.")
        if type(active) is not bool:
            raise ValueError("Bank rule active state must be true or false.")
        identity = identity or str(uuid4())
        now = datetime.now(timezone.utc).isoformat()
        with connection(write=True) as c:
            old = c.execute("SELECT * FROM finance_bank_payee_rules WHERE id=?", (identity,)).fetchone()
            if old and (expected is None or digest(dict(old)) != expected):
                raise ValueError("Payee hint changed since it was opened. Refresh and try again.")
            if not old and expected is not None:
                raise ValueError("Payee hint no longer exists.")
            if c.execute(
                "SELECT 1 FROM finance_bank_payee_rules WHERE LOWER(match_text)=LOWER(?) AND id<>?",
                (match_text, identity),
            ).fetchone():
                raise ValueError("A payee hint already uses that matching text.")
            if party_kind == "Supplier" and not c.execute(
                "SELECT 1 FROM expense_suppliers WHERE id=?", (party,)
            ).fetchone():
                raise ValueError("Choose an existing supplier.")
            c.execute(
                """INSERT INTO finance_bank_payee_rules
                   (id,match_text,party_kind,party,active,created_at,updated_at) VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET match_text=excluded.match_text,party_kind=excluded.party_kind,
                       party=excluded.party,active=excluded.active,updated_at=excluded.updated_at""",
                (identity, match_text, party_kind, party, int(active), old["created_at"] if old else now, now),
            )
            event(c, "Payee hint saved", [identity, match_text, party_kind, party, active])
        return identity

    @staticmethod
    def delete_payee_rule(identity, expected):
        with connection(write=True) as c:
            row = c.execute("SELECT * FROM finance_bank_payee_rules WHERE id=?", (identity,)).fetchone()
            if row is None or digest(dict(row)) != expected:
                raise ValueError("Payee hint changed since it was opened. Refresh and try again.")
            c.execute("DELETE FROM finance_bank_payee_rules WHERE id=?", (identity,))
            event(c, "Payee hint deleted", [identity, row["match_text"]])

    @staticmethod
    def add_account(name, kind):
        if not name.strip() or kind not in ("Checking", "Credit Card"):
            raise ValueError("Account needs a name and Checking or Credit Card type.")
        identity = str(uuid4())
        with connection(write=True) as c:
            c.execute("INSERT INTO finance_bank_accounts VALUES (?,?,?)", (identity, name.strip(), kind))
            event(c, "Account created", [identity, name, kind])
        return identity

    @staticmethod
    def rename_account(identity, name, expected):
        name = name.strip()
        if not name:
            raise ValueError("Account name is required.")
        with connection(write=True) as c:
            old = c.execute("SELECT * FROM finance_bank_accounts WHERE id=?", (identity,)).fetchone()
            if old is None or digest(dict(old)) != expected:
                raise ValueError("Account changed since preview. Refresh and try again.")
            if c.execute("SELECT 1 FROM finance_bank_accounts WHERE LOWER(name)=LOWER(?) AND id<>?",
                         (name, identity)).fetchone():
                raise ValueError("Another bank account already uses that name.")
            c.execute("UPDATE finance_bank_accounts SET name=? WHERE id=?", (name, identity))
            event(c, "Account renamed", [identity, old["name"], name])

    @staticmethod
    def periods(account_id):
        with connection() as c:
            return [dict(r) for r in c.execute(
                "SELECT * FROM finance_bank_periods WHERE account_id=? ORDER BY starts DESC", (account_id,)
            )]

    @staticmethod
    def save_period(account_id, starts, ends, opening, closing, notes="", identity=None, expected=None, *, interim=False):
        starts, ends = iso_date(starts), iso_date(ends)
        if interim:
            if opening or closing:
                raise ValueError("In-progress periods leave both statement balances unknown.")
        else:
            opening, closing = amount(opening), amount(closing)
        if starts > ends:
            raise ValueError("Statement start must not follow end.")
        identity = identity or str(uuid4())
        with connection(write=True) as c:
            if accounting_period_range_closed(c, starts, ends):
                raise ValueError("This accounting period is closed.")
            old = c.execute("SELECT * FROM finance_bank_periods WHERE id=?", (identity,)).fetchone()
            if old and (expected is None or digest(dict(old)) != expected):
                raise ValueError("Statement changed since preview. Refresh.")
            if old and old["account_id"] != account_id:
                raise ValueError("Cannot move a statement to another account.")
            if old and is_interim(old) != interim:
                raise ValueError("Add the complete CSV and statement PDF in Bank Files to verify an interim "
                                 "period. Completed statements cannot be changed to in-progress periods.")
            if old and interim and c.execute(
                "SELECT 1 FROM finance_bank_transactions WHERE account_id=? AND date BETWEEN ? AND ? "
                "AND (date<? OR date>?)", (account_id, old["starts"], old["ends"], starts, ends),
            ).fetchone():
                raise ValueError("The new dates would leave imported in-progress transactions outside the period.")
            _check_period_overlap(c, account_id, starts, ends, identity)
            c.execute("""INSERT INTO finance_bank_periods VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET starts=excluded.starts,ends=excluded.ends,
                opening=excluded.opening,closing=excluded.closing,notes=excluded.notes""",
                      (identity, account_id, starts, ends, str(opening), str(closing), "", notes))
            event(c, "Statement saved", [identity, starts, ends, str(opening), str(closing), notes])
        return identity

    @staticmethod
    def import_csv(account_id, preview, filename, *, period_id=None, csv_link="", pdf_link="",
                   complete_interim=False, expected_period=None, create_period=None):
        with connection(write=True) as c:
            if any(is_accounting_period_closed(c, row.date) for row in preview.rows):
                raise ValueError("The import contains activity dated in a closed accounting period.")
            if create_period is not None:
                if period_id:
                    raise ValueError("Choose an existing statement period or a new one, not both.")
                period_id = _new_period(c, account_id, *create_period)
            period = c.execute("SELECT * FROM finance_bank_periods WHERE id=? AND account_id=?",
                               (period_id, account_id)).fetchone() if period_id else None
            if period_id and period is None:
                raise ValueError("Select a statement period for this bank account.")
            if expected_period is not None and (period is None or digest(dict(period)) != expected_period):
                raise ValueError("Statement period changed since preview. Refresh and try again.")
            interim = period is not None and is_interim(period)
            evidence = preview.evidence
            if complete_interim and (not interim or evidence is None):
                raise ValueError("Select an in-progress period and its verified CSV/statement PDF pair.")
            if interim and evidence and not complete_interim:
                raise ValueError("Add the complete CSV and statement PDF in Bank Files to complete the "
                                 "in-progress month.")
            if any(row.balance is None for row in preview.rows) and not interim:
                raise ValueError("CSV-only imports without balances require an in-progress period.")
            if interim and not complete_interim and any(
                not period["starts"] <= row.date <= period["ends"] for row in preview.rows
            ):
                raise ValueError("The CSV contains posted transactions outside the in-progress period. "
                                 "Select a CSV for these dates; no rows imported.")
            prior = c.execute("SELECT * FROM finance_bank_imports WHERE account_id=? AND sha256=?",
                              (account_id, preview.sha256)).fetchone()
            if prior and evidence:
                previous_pdf = json.loads(prior["evidence_json"] or "{}").get("sha256")
                if (previous_pdf or not complete_interim) and previous_pdf != evidence.sha256:
                    raise ValueError("This CSV was already imported with different statement evidence.")
            if prior and not complete_interim:
                new_csv = prior["csv_link"] or csv_link
                new_pdf = prior["pdf_link"] or pdf_link
                if (new_csv, new_pdf) != (prior["csv_link"], prior["pdf_link"]):
                    c.execute("UPDATE finance_bank_imports SET csv_link=?,pdf_link=? WHERE id=?",
                              (new_csv, new_pdf, prior["id"]))
                    event(c, "Bank import files attached", [prior["id"], new_csv, new_pdf])
                return 0
            skipped = set()
            existing = []
            if interim:
                starts = min(period["starts"], evidence.starts) if evidence else period["starts"]
                ends = max(period["ends"], evidence.ends) if evidence else period["ends"]
                existing = c.execute(
                    "SELECT * FROM finance_bank_transactions WHERE account_id=? AND date BETWEEN ? AND ?",
                    (account_id, starts, ends),
                ).fetchall()
                skipped = _interim_overlap(preview.rows, existing, verified=evidence is not None)
            if evidence:
                account = c.execute("SELECT kind FROM finance_bank_accounts WHERE id=?", (account_id,)).fetchone()
                if account is None or account["kind"] != "Checking":
                    raise ValueError("PNC checking statements must be imported into a Checking account.")
                periods = [period] if complete_interim else c.execute(
                    "SELECT * FROM finance_bank_periods WHERE account_id=? AND starts<=? AND ends>=? "
                    "AND (? IS NULL OR id=?)",
                    (account_id, evidence.starts, evidence.ends, period_id, period_id),
                ).fetchall()
                if complete_interim:
                    _check_period_overlap(c, account_id, evidence.starts, evidence.ends, period_id)
                elif len(periods) != 1 or amount(periods[0]["opening"]) != evidence.opening:
                    raise ValueError("Select an account with a statement period covering the PDF and matching its opening balance.")
                if not complete_interim and periods[0]["starts"] != evidence.starts:
                    raise ValueError("The saved period must start on the PDF statement start date.")
                if not complete_interim and amount(periods[0]["closing"]) != evidence.closing:
                    raise ValueError("The saved period closing balance must match the PDF statement.")
                existing = existing if complete_interim else c.execute(
                    """SELECT date,amount,balance,balance_kind FROM finance_bank_transactions
                    WHERE account_id=? AND date BETWEEN ? AND ?""",
                    (account_id, evidence.starts, evidence.ends),
                ).fetchall()
                existing_activity = Counter((r["date"], amount(r["amount"])) for r in existing)
                # PNC exports vary in wording; only a complete statement overlap is safe to skip.
                if complete_interim or existing_activity & evidence.activity:
                    conflict = bool(existing_activity - evidence.activity) if complete_interim else (
                        existing_activity != evidence.activity)
                    if conflict:
                        differences = [
                            f"{when} {'deposit' if value > 0 else 'withdrawal'} ${abs(value):,.2f}: "
                            f"Open ERP already has {existing_activity[(when, value)]} transaction(s), "
                            f"but the PDF lists {evidence.activity[(when, value)]}."
                            for when, value in sorted(existing_activity.keys() | evidence.activity.keys())
                            if existing_activity[(when, value)] != evidence.activity[(when, value)]
                        ]
                        raise ValueError(
                            "The PDF statement overlaps existing bank activity, but the full statement's "
                            "dates, amounts or counts differ.\n" + "\n".join(differences)
                            + "\nReview existing transactions before importing; no rows imported."
                        )
                    if any(r["balance_kind"] == "daily" and r["balance"] != str(evidence.daily[r["date"]])
                           for r in existing):
                        raise ValueError("The daily balance differs from existing evidence; no rows imported.")
                    if not complete_interim:
                        skipped.update(row.key for row in preview.rows)
            identity = prior["id"] if prior else str(uuid4())
            evidence_json = json.dumps({
                "filename": evidence.filename, "sha256": evidence.sha256, "starts": evidence.starts,
                "ends": evidence.ends, "opening": str(evidence.opening), "closing": str(evidence.closing),
                "balance_kind": "daily",
            }) if evidence else ""
            if prior:
                c.execute("UPDATE finance_bank_imports SET evidence_json=?,csv_link=?,pdf_link=? WHERE id=?",
                          (evidence_json, prior["csv_link"] or csv_link, prior["pdf_link"] or pdf_link, identity))
            else:
                c.execute("""INSERT INTO finance_bank_imports
                      (id,account_id,sha256,filename,pending_json,warnings_json,imported_at,evidence_json,csv_link,pdf_link)
                      VALUES (?,?,?,?,?,?,?,?,?,?)""",
                      (identity, account_id, preview.sha256, Path(filename).name,
                       json.dumps(preview.pending), json.dumps(preview.warnings),
                       datetime.now(timezone.utc).isoformat(), evidence_json, csv_link, pdf_link))
            count = 0
            repeats = Counter((row.date, row.description, str(row.amount)) for row in preview.rows)
            for row in preview.rows:
                if row.key in skipped:
                    continue
                conflicts = c.execute(
                    """SELECT fingerprint,balance,balance_kind FROM finance_bank_transactions
                    WHERE account_id=? AND date=? AND description=? AND amount=? AND import_id<>?""",
                    (account_id, row.date, row.description, str(row.amount), identity),
                ).fetchall()
                if not interim and conflicts and (
                    evidence or any(r["balance_kind"] == "daily" for r in conflicts)
                ):
                    if len(conflicts) != repeats[(row.date, row.description, str(row.amount))]:
                        raise ValueError("Ambiguous existing transactions require manual review; no rows imported.")
                    if evidence and any(item["balance_kind"] == "daily" and item["balance"] != str(row.balance)
                                        for item in conflicts):
                        raise ValueError("The daily balance differs from existing evidence; no rows imported.")
                    continue
                if not interim and any(r["balance"] != str(row.balance) for r in conflicts) and not any(
                    r["fingerprint"] == row.key for r in conflicts
                ):
                    raise ValueError("Overlapping export has a changed balance or ambiguous repeated charge. "
                                     "Inspect bank evidence before importing; no rows imported.")
                count += c.execute("""INSERT INTO finance_bank_transactions
                    (id,account_id,import_id,fingerprint,date,description,amount,balance,balance_kind)
                    VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(account_id,fingerprint) DO NOTHING""",
                                   (str(uuid4()), account_id, identity, row.key, row.date,
                                    row.description, str(row.amount), "" if row.balance is None else str(row.balance),
                                    row.balance_kind)).rowcount
            if complete_interim:
                for row in existing:
                    if row["balance_kind"] == "unverified":
                        c.execute("UPDATE finance_bank_transactions SET balance=?,balance_kind='daily' WHERE id=?",
                                  (str(evidence.daily[row["date"]]), row["id"]))
                c.execute("UPDATE finance_bank_periods SET starts=?,ends=?,opening=?,closing=?,reviewed_hash='' WHERE id=?",
                          (evidence.starts, evidence.ends, str(evidence.opening), str(evidence.closing), period_id))
                event(c, "In-progress period verified with statement", [period_id, identity, evidence.sha256])
            event(c, "CSV imported", [identity, count, str(filename), preview.sha256])
            return count

    @staticmethod
    def attach_import_files(identity, expected, *, csv_link=None, pdf_link=None):
        with connection(write=True) as c:
            row = c.execute("SELECT * FROM finance_bank_imports WHERE id=?", (identity,)).fetchone()
            if row is None or digest(dict(row)) != expected:
                raise ValueError("The bank import changed. Refresh and try again.")
            if ((csv_link is not None and row["csv_link"] and csv_link != row["csv_link"])
                    or (pdf_link is not None and row["pdf_link"] and pdf_link != row["pdf_link"])):
                raise ValueError("A different bank file link is already attached; it was not replaced.")
            new_csv = row["csv_link"] if csv_link is None else csv_link
            new_pdf = row["pdf_link"] if pdf_link is None else pdf_link
            if (new_csv, new_pdf) != (row["csv_link"], row["pdf_link"]):
                c.execute("UPDATE finance_bank_imports SET csv_link=?,pdf_link=? WHERE id=?",
                          (new_csv, new_pdf, identity))
                event(c, "Bank import files attached", [identity, new_csv, new_pdf])

    @staticmethod
    def candidates(identity, *, include_fees=False):
        with connection() as c:
            row = transaction(c, identity)
            kind = "Expense" if amount(row["amount"]) < 0 else "Invoice"
            hint = payee_hint(active_payee_rules(c), row["description"])
            results = []
            for source in (["Invoice", "Expense"] if kind == "Invoice" else ["Expense"]):
                table = "expense_purchases" if source == "Expense" else "invoices"
                for source_id, in c.execute(f"SELECT id FROM {table}").fetchall():
                    if owner_paid(c, source, source_id):
                        continue
                    total, fingerprint, source_date, reference, description = source_record(c, source, source_id)
                    if kind == "Invoice" and source == "Expense" and total >= 0 and not include_fees:
                        continue
                    used = sum((amount(r[0]) for r in c.execute(
                        "SELECT amount FROM finance_bank_allocations WHERE source=? AND source_id=? AND transaction_id<>?",
                        (source, source_id, identity),
                    )), ZERO)
                    remaining = abs(total) - used
                    if remaining > 0:
                        results.append(dict(source=source, id=source_id, date=source_date, reference=reference,
                                            description=description, total=total, remaining=remaining, hash=fingerprint,
                                            payee_match=hint is not None and source_party(c, source, source_id) == hint))
            return sorted(results, key=lambda r: (
                r["remaining"] != abs(amount(row["amount"])), not r["payee_match"],
                abs((date.fromisoformat(r["date"]) - date.fromisoformat(row["date"])).days), r["id"],
            ))

    @staticmethod
    def match(identity, allocations, expected):
        with connection(write=True) as c:
            guard(c, identity, expected)
            allocate(c, identity, allocations)
            event(c, "Matches replaced", [identity, allocations])

    @staticmethod
    def classify(identity, classification, notes, evidence, expected):
        if classification not in CLASSIFICATIONS:
            raise ValueError("Choose a supported classification.")
        if classification != "Unresolved" and not notes.strip():
            raise ValueError("Explain non-sales classifications and their evidence.")
        with connection(write=True) as c:
            guard(c, identity, expected)
            row = transaction(c, identity)
            value = amount(row["amount"])
            if classification in ("Other Income", "Owner Contribution", "Refund Pending Allocation") and value <= 0:
                raise ValueError("This classification requires a credit.")
            if classification == "Owner Draw" and value >= 0:
                raise ValueError("Owner Draw requires a debit.")
            c.execute("DELETE FROM finance_bank_allocations WHERE transaction_id=?", (identity,))
            c.execute("UPDATE finance_bank_transactions SET classification=?,notes=?,evidence=? WHERE id=?",
                      (classification, notes.strip(), evidence.strip(), identity))
            event(c, "Classification saved", [identity, classification, notes, evidence])

    @staticmethod
    def annotate(identity, notes, evidence, expected):
        with connection(write=True) as c:
            guard(c, identity, expected)
            c.execute("UPDATE finance_bank_transactions SET notes=?,evidence=? WHERE id=?",
                      (notes.strip(), evidence.strip(), identity))
            event(c, "Evidence saved", [identity, notes, evidence])

    @staticmethod
    def create_expense(identity, purchase: Purchase, expected, duplicate_hashes=None, *, supplier_name=None):
        purchase.validate()
        with connection(write=True) as c:
            guard(c, identity, expected)
            row = transaction(c, identity)
            if purchase.kind != "Expense" or amount(row["amount"]) >= 0 or purchase.total != -amount(row["amount"]):
                raise ValueError("New expense total must equal the selected bank debit.")
            if c.execute("SELECT 1 FROM expense_purchases WHERE id=?", (purchase.entity_id,)).fetchone():
                raise ValueError("Create action requires a new expense identity.")
            if row["classification"] != "Unresolved" or c.execute(
                "SELECT 1 FROM finance_bank_allocations WHERE transaction_id=?", (identity,)
            ).fetchone():
                raise ValueError("Clear existing classifications/matches before creating an expense.")
            duplicates = {}
            for existing in c.execute("SELECT * FROM expense_purchases"):
                if _load(c, existing).total == purchase.total:
                    duplicates[existing["id"]] = source_record(c, "Expense", existing["id"])[1]
            if duplicates and duplicates != duplicate_hashes:
                raise ValueError("An expense with this total exists. Review and explicitly confirm duplicates before creating another.")
            created = replace(purchase, supplier_id=ExpenseStore.resolve_supplier(supplier_name, connection=c)) \
                if supplier_name is not None else purchase
            save_purchase(c, created)
            value, fingerprint, *_ = source_record(c, "Expense", purchase.entity_id)
            allocate(c, identity, [("Expense", purchase.entity_id, str(value), fingerprint)])
            event(c, "Expense created and matched", [identity, purchase.entity_id])
        purchase.supplier_id = created.supplier_id
        return purchase.entity_id

    @staticmethod
    def mark_owner_paid(identity, expected_hash):
        with connection(write=True) as c:
            if source_record(c, "Expense", identity)[1] != expected_hash:
                raise ValueError("This expense changed since the board loaded. Refresh and try again.")
            purchase = _load(c, c.execute("SELECT * FROM expense_purchases WHERE id=?", (identity,)).fetchone())
            if purchase.kind != "Expense":
                raise ValueError("Only expenses can be paid from owner personal funds.")
            save_purchase(c, replace(purchase, paid_from=OWNER_FUNDS))
            event(c, "Expense marked paid from owner personal funds", [identity])

    @staticmethod
    def mark_paid_to_owner(identity, expected_hash):
        with connection(write=True) as c:
            if source_record(c, "Invoice", identity)[1] != expected_hash:
                raise ValueError("This invoice changed since the board loaded. Refresh and try again.")
            if c.execute("SELECT 1 FROM finance_bank_allocations WHERE source='Invoice' AND source_id=?",
                         (identity,)).fetchone():
                raise ValueError("This invoice is matched to a bank deposit. Remove that match first.")
            if not c.execute("SELECT paid_date FROM invoices WHERE id=?", (identity,)).fetchone()["paid_date"]:
                raise ValueError("This invoice has no paid date. Record its payment in Invoice Builder "
                                 "or Master Schedule first.")
            c.execute("UPDATE invoices SET payment_method=?,updated_at=? WHERE id=?",
                      (OWNER_ACCOUNT, datetime.now(timezone.utc).isoformat(), identity))
            event(c, "Invoice marked paid into owner personal account", [identity])

    @staticmethod
    def invoice_payment_eligible(identity):
        with connection() as c:
            row = transaction(c, identity)
            allocations = [dict(r) for r in c.execute(
                "SELECT * FROM finance_bank_allocations WHERE transaction_id=?", (identity,)
            )]
            try:
                _validate_invoice_payment(c, row, allocations)
            except ValueError:
                return False
            return True

    @staticmethod
    def record_invoice_payment(identity, expected):
        with connection(write=True) as c:
            guard(c, identity, expected)
            row = transaction(c, identity)
            allocations = [dict(r) for r in c.execute(
                "SELECT * FROM finance_bank_allocations WHERE transaction_id=?", (identity,)
            )]
            _validate_invoice_payment(c, row, allocations)
            for a in allocations:
                if a["source"] != "Invoice":
                    continue
                c.execute("UPDATE invoices SET paid_date=?,updated_at=? WHERE id=?",
                          (row["date"], datetime.now(timezone.utc).isoformat(), a["source_id"]))
                _, fingerprint, *_ = source_record(c, "Invoice", a["source_id"])
                c.execute("UPDATE finance_bank_allocations SET source_hash=? WHERE transaction_id=? AND source_id=?",
                          (fingerprint, identity, a["source_id"]))
            event(c, "Explicit invoice payment recorded", [identity, row["date"], allocations])

    @staticmethod
    def report(period_id):
        with connection() as c:
            return period_report(c, period_id)

    @staticmethod
    def review(period_id, expected):
        with connection(write=True) as c:
            period = c.execute("SELECT starts,ends FROM finance_bank_periods WHERE id=?", (period_id,)).fetchone()
            if period is None:
                raise ValueError("Select an existing statement.")
            if accounting_period_range_closed(c, period["starts"], period["ends"]):
                raise ValueError("This accounting period is closed.")
            report = period_report(c, period_id)
            if report["hash"] != expected:
                raise ValueError("Review changed since preview. Refresh.")
            if report["difference"] is None:
                raise ValueError("Balance verification pending. Complete the in-progress month with its statement first.")
            if report["difference"]:
                raise ValueError("Cannot mark reviewed while statement balances differ.")
            c.execute("UPDATE finance_bank_periods SET reviewed_hash=? WHERE id=?", (expected, period_id))
            event(c, "Reviewed with visible exceptions", [period_id, report["warnings"]])

    @staticmethod
    def open_items():
        with connection() as c:
            results, covered = [], set()
            for period_id, in c.execute("SELECT id FROM finance_bank_periods").fetchall():
                report = period_report(c, period_id)
                for e in report["entries"]:
                    covered.add(e["id"])
                    if e["status"] in ("Unresolved", "Refund Pending Allocation", "Changed source", "Partial match"):
                        results.append(e)
            for row in c.execute("SELECT * FROM finance_bank_transactions ORDER BY date"):
                if row["id"] not in covered:
                    results.append(dict(row, status="Outside statement periods"))
            names = dict(c.execute("SELECT id,name FROM finance_bank_accounts"))
            for entry in results:
                entry["account_name"] = names[entry["account_id"]]
            return sorted(results, key=lambda e: (e["date"], e["id"]))


def period_report(c, identity, *, calendar_period=None):
    row = calendar_period if calendar_period is not None else c.execute(
        "SELECT * FROM finance_bank_periods WHERE id=?", (identity,)).fetchone()
    if row is None:
        raise ValueError("Select an existing statement.")
    period = dict(row)
    account = dict(c.execute("SELECT * FROM finance_bank_accounts WHERE id=?", (row["account_id"],)).fetchone())
    warnings, entries, state = [], [], []
    for found in c.execute(
        "SELECT * FROM finance_bank_transactions WHERE account_id=? AND date BETWEEN ? AND ? ORDER BY date,balance,id",
        (row["account_id"], row["starts"], row["ends"]),
    ).fetchall():
        item = dict(found)
        value = amount(item["amount"])
        allocations = [dict(a) for a in c.execute(
            "SELECT * FROM finance_bank_allocations WHERE transaction_id=? ORDER BY source,source_id", (item["id"],)
        )]
        stale = False
        source_states = []
        for a in allocations:
            try:
                total, current, *_ = source_record(c, a["source"], a["source_id"])
                used = sum((amount(r[0]) for r in c.execute(
                    "SELECT amount FROM finance_bank_allocations WHERE source=? AND source_id=?",
                    (a["source"], a["source_id"]),
                )), ZERO)
                stale |= current != a["source_hash"] or used > abs(total)
                source_states.append([current, str(used)])
            except ValueError as error:
                stale = True
                source_states.append(str(error))
        allocated = sum((
            allocation_effect(c, a["source"], a["source_id"], amount(a["amount"]), value)
            for a in allocations
        ), ZERO)
        status = "Changed source" if stale else (
            "Matched" if allocations and allocated == abs(value) else "Partial match" if allocations
            else item["classification"]
        )
        if status in ("Unresolved", "Refund Pending Allocation", "Changed source", "Partial match"):
            warnings.append(f"{item['date']} {value}: {status} - {item['description']}")
        item.update(status=status, allocations=allocations, token=token(c, item["id"]))
        entries.append(item)
        state.append([item, source_states])
    activity = sum((amount(e["amount"]) for e in entries), ZERO)
    difference = None if is_interim(row) else amount(row["opening"]) + activity - amount(row["closing"])
    if difference is None:
        warnings.insert(0, "Balance verification pending: in-progress CSV activity is not a verified statement.")
    if difference:
        warnings.append(f"Opening + activity - closing differs by {difference}.")
    prior = c.execute(
        "SELECT * FROM finance_bank_periods WHERE account_id=? AND ends<? ORDER BY ends DESC LIMIT 1",
        (row["account_id"], row["starts"]),
    ).fetchone()
    if prior and (is_interim(prior) or is_interim(row)):
        warnings.append("Balance continuity is pending until both periods have statement balances.")
    elif prior and amount(prior["closing"]) != amount(row["opening"]):
        warnings.append("Opening does not equal the prior statement closing; recheck continuity.")
    imports = [dict(r) for r in c.execute(
        "SELECT * FROM finance_bank_imports WHERE account_id=? ORDER BY imported_at,id", (row["account_id"],)
    )]
    for imported in imports:
        warnings.extend(json.loads(imported["warnings_json"]))
        if imported["evidence_json"]:
            evidence = json.loads(imported["evidence_json"])
            if evidence["starts"] <= row["starts"] <= evidence["ends"] < row["ends"]:
                warnings.append(
                    f"Statement PDF covers through {evidence['ends']}, before this period ends; "
                    "later dates require separate bank evidence."
                )
    dates = [e["date"] for e in entries]
    if not entries:
        warnings.append("No posted activity imported; completeness is not established.")
    if imports and json.loads(imports[-1]["pending_json"]):
        warnings.append("Imports contain pending activity excluded from posted totals; obtain final statements.")
    current_hash = digest([
        {k: v for k, v in period.items() if k != "reviewed_hash"}, state,
        dict(prior) if prior else None, imports,
    ])
    changed = bool(row["reviewed_hash"] and row["reviewed_hash"] != current_hash)
    if changed:
        warnings.append("Changed since review: statement, sources, imports or prior period require recheck.")
    return dict(period=period, account=account, entries=entries, warnings=warnings, hash=current_hash,
                difference=difference, activity=activity, changed=changed,
                latest=max(dates) if dates else "", imports=imports)


def month_report(c, account_id, year, month):
    starts = date(year, month, 1).isoformat()
    ends = date(year, month, monthrange(year, month)[1]).isoformat()
    report = period_report(c, "", calendar_period={
        "id": "", "account_id": account_id, "starts": starts, "ends": ends,
        "opening": "", "closing": "", "notes": "", "reviewed_hash": "",
    })
    report["calendar"] = True
    report["statements"] = [
        period_report(c, row["id"]) for row in c.execute(
            "SELECT id FROM finance_bank_periods WHERE account_id=? AND starts<=? AND ends>=? ORDER BY starts",
            (account_id, ends, starts),
        ).fetchall()
    ]
    report["warnings"] = [
        f"{e['date']} {e['amount']}: {e['status']} - {e['description']}"
        for e in report["entries"]
        if e["status"] in ("Unresolved", "Refund Pending Allocation", "Changed source", "Partial match")
    ]
    if not report["statements"]:
        report["warnings"].append("No bank statement covers this month yet.")
    for statement in report["statements"]:
        p = statement["period"]
        report["warnings"].extend(
            f"Statement {p['starts']} through {p['ends']}: {warning}" for warning in statement["warnings"]
        )
    return report


def related_imports(report):
    period = report["period"]
    import_ids = {entry["import_id"] for entry in report["entries"]}
    related = []
    for imported in report["imports"]:
        evidence = json.loads(imported.get("evidence_json") or "{}")
        if imported["id"] in import_ids or (
            evidence and evidence["starts"] <= period["ends"] and evidence["ends"] >= period["starts"]
        ):
            related.append(imported)
    return related


def other_income(c):
    return [dict(r) for r in c.execute(
        "SELECT * FROM finance_bank_transactions WHERE classification='Other Income' ORDER BY date,id"
    )]


def cash_snapshot(c):
    """Include only current confirmed allocations; never infer off-bank payment from notes."""
    from .finance_model import CashEntry
    entries, warnings = [], []
    accounts = [dict(r) for r in c.execute("SELECT * FROM finance_bank_accounts ORDER BY name")]
    warnings.append(("", "PROVISIONAL cash-management basis, not approved taxable profit. "
                     "Only imported accounts and confirmed posted matches are included, plus expenses marked "
                     "Paid from owner personal funds on their expense dates and invoices paid into the owner's "
                     "personal account on their paid dates. Other off-bank costs, unpaid bills "
                     "and unimported cash are excluded. Review COGS, assets, meals and business use."))
    if not accounts:
        warnings.append(("", "No bank accounts imported; no cash coverage established."))
    for account in accounts:
        periods = [dict(r) for r in c.execute(
            "SELECT * FROM finance_bank_periods WHERE account_id=? ORDER BY starts", (account["id"],)
        )]
        warnings.append(("", f"Account {account['name']}: " + (
            "; ".join(f"{p['starts']} through {p['ends']}" for p in periods)
            if periods else "no statement periods"
        ) + ". Completeness across all business accounts is not established."))
        for p in periods:
            report = period_report(c, p["id"])
            if not p["reviewed_hash"] or report["changed"] or report["difference"]:
                warnings.append((p["starts"], f"{account['name']} {p['starts']} through {p['ends']}: "
                                 "unreviewed/changed or unbalanced period; cash totals provisional."))
        imports = c.execute(
            "SELECT * FROM finance_bank_imports WHERE account_id=? ORDER BY imported_at,id", (account["id"],)
        ).fetchall()
        if imports and json.loads(imports[-1]["pending_json"]):
            for pending in json.loads(imports[-1]["pending_json"]):
                when = datetime.strptime(pending["Transaction Date"][10:], "%m/%d/%Y").date().isoformat()
                warnings.append((when, f"Pending excluded: {pending['Transaction Description']} {pending['Amount']}."))
    allocated_sources = set()
    for bank in c.execute("SELECT * FROM finance_bank_transactions ORDER BY date,id").fetchall():
        value = amount(bank["amount"])
        allocations = c.execute(
            "SELECT * FROM finance_bank_allocations WHERE transaction_id=? ORDER BY source,source_id", (bank["id"],)
        ).fetchall()
        if bank["classification"] == "Other Income" and not allocations:
            entries.append(CashEntry("Bank Other Income", bank["id"], bank["id"], bank["date"],
                                     "Bank other income", bank["id"], bank["description"], value))
            continue
        net = ZERO
        for a in allocations:
            try:
                total, fingerprint, source_date, reference, description = source_record(c, a["source"], a["source_id"])
                used = sum((amount(r[0]) for r in c.execute(
                    "SELECT amount FROM finance_bank_allocations WHERE source=? AND source_id=?",
                    (a["source"], a["source_id"]),
                )), ZERO)
            except ValueError as error:
                warnings.append((bank["date"], f"Excluded deleted/invalid source: {error}"))
                continue
            allocated_sources.add((a["source"], a["source_id"]))
            if fingerprint != a["source_hash"] or used > abs(total):
                warnings.append((bank["date"], f"Excluded stale/overallocated match: {reference} / {bank['description']}."))
                continue
            cost = a["source"] == "Expense"
            paid = amount(a["amount"])
            net += allocation_effect(c, a["source"], a["source_id"], paid, value)
            if cost and total < 0:
                paid = -paid
            if cost:
                supplier = c.execute(
                    "SELECT s.name FROM expense_purchases p JOIN expense_suppliers s ON s.id=p.supplier_id WHERE p.id=?",
                    (a["source_id"],),
                ).fetchone()[0]
                party = supplier
            else:
                party = c.execute("SELECT customer FROM invoices WHERE id=?", (a["source_id"],)).fetchone()[0]
            entries.append(CashEntry(
                a["source"], a["source_id"], bank["id"], bank["date"], party, reference,
                f"{description} | Source date {source_date}; bank {bank['id']}; allocated payment, "
                "not deduction approval", paid, cost,
            ))
        if allocations and net != abs(value):
            warnings.append((bank["date"], f"Partial/excluded bank allocation: {bank['description']} "
                             f"{value}; confirmed net allocation {net}."))
        if not allocations and bank["classification"] in ("Unresolved", "Refund Pending Allocation"):
            warnings.append((bank["date"], f"Excluded {bank['classification']}: {bank['description']} {value}."))
    for p in c.execute("SELECT id,expense_date,reference,kind,paid_from FROM expense_purchases"):
        if ("Expense", p["id"]) not in allocated_sources:
            if p["kind"] == "Supplier Credit":
                warnings.append((p["expense_date"], f"Supplier credit {p['reference'] or p['id']}: "
                                 "no confirmed bank refund; noncash applications do not create cash entries."))
                continue
            value, _fingerprint, source_date, reference, description = source_record(c, "Expense", p["id"])
            if not value:
                continue
            if p["paid_from"] == OWNER_FUNDS:
                party = c.execute(
                    "SELECT s.name FROM expense_purchases p JOIN expense_suppliers s ON s.id=p.supplier_id WHERE p.id=?",
                    (p["id"],),
                ).fetchone()[0]
                entries.append(CashEntry(
                    "Expense", p["id"], "", source_date, party, reference,
                    f"{description} | Paid from owner personal funds on the expense date (owner contribution); "
                    "no bank payment, not deduction approval", value, True,
                ))
                continue
            warnings.append((p["expense_date"], f"No confirmed bank payment: expense {p['reference'] or p['id']} "
                             "(may be personal-funded, pending, unpaid or outside coverage); excluded. If the owner "
                             "paid personally, set Paid from to Owner personal funds."))
    for invoice in c.execute("SELECT id,paid_date,customer FROM invoices WHERE paid_date<>'' AND payment_method=?",
                             (OWNER_ACCOUNT,)):
        if ("Invoice", invoice["id"]) in allocated_sources:
            continue
        value, _fingerprint, _source_date, reference, description = source_record(c, "Invoice", invoice["id"])
        if value:
            entries.append(CashEntry(
                "Invoice", invoice["id"], "", invoice["paid_date"], invoice["customer"], reference,
                f"{description} | Paid into owner personal account on the paid date (owner draw); "
                "no bank deposit", value,
            ))
    return entries, warnings


def export_review(path, report):
    from .reporting import export_table
    p = report["period"]
    rows = [
        ["ACCOUNT", "", report["account"]["name"], "", report["account"]["kind"], p["account_id"]],
        ["CALENDAR_MONTH" if report.get("calendar") else "STATEMENT",
         p["starts"], p["ends"], p["opening"], p["closing"], p["notes"]],
        ["REVIEW_STATE", "", "Calendar view; see statement checks" if report.get("calendar") else
         "Changed since review" if report["changed"] else
         "Reviewed" if p["reviewed_hash"] else "In progress", "", "", report["hash"]],
        ["CONTROL", "", "", str(report["activity"]),
         "See statement checks" if report.get("calendar") else
         "Balance verification pending" if report["difference"] is None else str(report["difference"]),
         balance_summary(report) + "; reviewed is not tax approval or proof of completeness."],
    ]
    for statement in report.get("statements", []):
        period = statement["period"]
        rows.append(["STATEMENT_CHECK", period["starts"], period["ends"], period["opening"], period["closing"],
                     balance_summary(statement)])
    for e in report["entries"]:
        rows.append(["BANK", e["date"], e["description"], e["amount"], e["status"],
                     f"ID {e['id']}; {e['notes']}; evidence {e['evidence']}"])
        for a in e["allocations"]:
            rows.append(["MATCH_DETAIL_NOT_ADDITIONAL_MONEY", "", a["source"], a["amount"],
                         a["source_id"], a["source_hash"]])
    for i in report["imports"]:
        rows.append(["IMPORT", "", i["filename"], "", i["sha256"], i["pending_json"]])
        if i.get("evidence_json"):
            evidence = json.loads(i["evidence_json"])
            rows.append(["STATEMENT_PDF", evidence["starts"], evidence["filename"], "",
                         evidence["sha256"], "Daily balance evidence; " + evidence["ends"]])
    for warning in report["warnings"]:
        rows.append(["WARNING", "", "", "", "", warning])
    totals = {}
    for e in report["entries"]:
        key = e["status"]
        totals[key] = totals.get(key, ZERO) + amount(e["amount"])
    for key, value in sorted(totals.items()):
        rows.append(["SUMMARY_NOT_ADDITIONAL_MONEY", "", key, str(value), "", "Bank movement, not P&L category deductions."])
    export_table(path, ["Record Type", "Date / Start", "Description / End", "Amount / Opening",
                        "Status / Closing", "Evidence / Notes"], rows)
