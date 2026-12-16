"""Calendar-month close checks and auditable close/reopen operations."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import getpass
import json

from ledger.persistence import (
    accounting_period_bounds,
    accounting_period_events,
    accounting_period_lock,
    close_accounting_period,
    reopen_accounting_period,
)

from .ledger_sync import _build_preview
from .reconciliation import (
    connection,
    digest,
    is_interim,
    period_report,
    related_imports,
)

_OPEN_ITEM_STATUSES = {"Unresolved", "Refund Pending Allocation", "Changed source", "Partial match"}


def _readiness(c, year: int, month: int) -> dict:
    starts, ends = accounting_period_bounds(year, month)
    closed = accounting_period_lock(c, starts)
    if closed:
        return {
            "starts": starts,
            "ends": ends,
            "closed": dict(closed),
            "ready": False,
            "blockers": [],
            "snapshot_hash": closed["snapshot_hash"],
            "events": accounting_period_events(c, starts),
        }

    blockers = []
    if date.fromisoformat(ends) >= date.today():
        blockers.append("Only completed calendar months can be closed.")

    accounts = [dict(row) for row in c.execute(
        "SELECT * FROM finance_bank_accounts ORDER BY name,id"
    )]
    statement_snapshots = []
    transaction_snapshots = []
    if not accounts:
        blockers.append("Add bank accounts and verify statements before closing a month.")

    for account in accounts:
        periods = [dict(row) for row in c.execute(
            """SELECT * FROM finance_bank_periods
               WHERE account_id=? AND starts<=? AND ends>=? ORDER BY starts,ends,id""",
            (account["id"], ends, starts),
        )]
        cursor = date.fromisoformat(starts)
        if not periods:
            blockers.append(f"{account['name']}: no verified statement covers {starts} through {ends}.")
        for period in periods:
            report = period_report(c, period["id"])
            statement_start = date.fromisoformat(period["starts"])
            statement_end = date.fromisoformat(period["ends"])
            if statement_start > cursor:
                blockers.append(
                    f"{account['name']}: statement coverage has a gap from {cursor.isoformat()} "
                    f"through {(statement_start - timedelta(days=1)).isoformat()}."
                )
            if statement_end >= cursor:
                cursor = statement_end + timedelta(days=1)
            if is_interim(period):
                blockers.append(f"{account['name']} {period['starts']}–{period['ends']}: balances are unverified.")
            if report["difference"] is None or report["difference"] != 0:
                blockers.append(
                    f"{account['name']} {period['starts']}–{period['ends']}: statement balances do not tie."
                )
            if not period["reviewed_hash"] or report["changed"]:
                blockers.append(
                    f"{account['name']} {period['starts']}–{period['ends']}: statement needs a current review."
                )
            for entry in report["entries"]:
                if entry["status"] in _OPEN_ITEM_STATUSES:
                    blockers.append(
                        f"{account['name']} {entry['date']}: resolve or document {entry['status']} "
                        f"({entry['description']})."
                    )
            for imported in related_imports(report):
                warnings = json.loads(imported.get("warnings_json") or "[]")
                if warnings:
                    blockers.append(
                        f"{account['name']} {period['starts']}–{period['ends']}: review bank-import warnings."
                    )
                evidence = json.loads(imported.get("evidence_json") or "{}")
                if evidence and evidence["starts"] <= period["starts"] <= evidence["ends"] < period["ends"]:
                    blockers.append(
                        f"{account['name']} {period['starts']}–{period['ends']}: statement PDF coverage is incomplete."
                    )
            if any(warning.startswith((
                "Balance continuity is pending",
                "Opening does not equal the prior statement closing",
                "No posted activity imported",
            )) for warning in report["warnings"]):
                blockers.append(
                    f"{account['name']} {period['starts']}–{period['ends']}: statement completeness or continuity "
                    "needs review."
                )
            statement_snapshots.append([dict(period), report["hash"]])

        if cursor <= date.fromisoformat(ends):
            blockers.append(
                f"{account['name']}: statement coverage ends before {ends}."
            )
        # The newest import is the bank's current pending state; older pending rows were superseded by it.
        latest = c.execute(
            "SELECT pending_json FROM finance_bank_imports WHERE account_id=? ORDER BY imported_at DESC,id DESC LIMIT 1",
            (account["id"],),
        ).fetchone()
        for pending in json.loads(latest["pending_json"] if latest else "[]"):
            try:
                when = datetime.strptime(pending["Transaction Date"][10:], "%m/%d/%Y").date().isoformat()
            except (KeyError, TypeError, ValueError):
                when = ""
            if not when or when <= ends:
                blockers.append(
                    f"{account['name']}: pending bank activity dated {when or 'unknown'} remains "
                    f"({pending.get('Transaction Description', '')} {pending.get('Amount', '')}); "
                    "import the posted activity first."
                )
        entries = period_report(c, "", calendar_period={
            "id": "", "account_id": account["id"], "starts": starts, "ends": ends,
            "opening": "", "closing": "", "notes": "", "reviewed_hash": "",
        })["entries"]
        for entry in entries:
            if entry["status"] in _OPEN_ITEM_STATUSES:
                blockers.append(
                    f"{account['name']} {entry['date']}: resolve or document {entry['status']} "
                    f"({entry['description']})."
                )
            transaction_snapshots.append({
                key: entry[key] for key in ("id", "date", "description", "amount", "status", "token")
            })

    preview = _build_preview(c, starts, ends)
    if preview.candidates:
        blockers.append(
            f"Post or review {len(preview.candidates)} cash-basis posting candidate(s) dated in this month."
        )
    if preview.issues:
        blockers.append(
            f"Resolve {len(preview.issues)} cash-basis posting review item(s) dated in this month."
        )
    for issue in preview.issues:
        blockers.append(f"{issue.entry_date} {issue.source_kind}: {issue.message}")

    journal_rows = [dict(row) for row in c.execute(
        """SELECT e.id,e.entry_date,e.memo,l.account_id,l.debit_cents,l.credit_cents
           FROM gl_journal_entries e JOIN gl_journal_lines l ON l.entry_id=e.id
           WHERE e.status='POSTED' AND e.entry_date BETWEEN ? AND ?
           ORDER BY e.entry_date,e.id,l.position""",
        (starts, ends),
    )]
    snapshot_hash = digest({
        "starts": starts,
        "ends": ends,
        "statements": statement_snapshots,
        "bank_transactions": transaction_snapshots,
        "journal": journal_rows,
        "posting_preview": preview.signature(),
    })
    return {
        "starts": starts,
        "ends": ends,
        "closed": None,
        "ready": not blockers,
        "blockers": list(dict.fromkeys(blockers)),
        "snapshot_hash": snapshot_hash,
        "events": accounting_period_events(c, starts),
    }


def period_close_readiness(year: int, month: int) -> dict:
    with connection(write=True) as c:
        return _readiness(c, year, month)


def close_period(
    year: int, month: int, actor: str | None = None, *, expected_snapshot: str | None = None,
) -> dict:
    with connection(write=True) as c:
        readiness = _readiness(c, year, month)
        if readiness["closed"]:
            raise ValueError(f"Accounting period {readiness['starts'][:7]} is already closed.")
        if not readiness["ready"]:
            raise ValueError("This period is not ready to close:\n" + "\n".join(readiness["blockers"]))
        if expected_snapshot is not None and readiness["snapshot_hash"] != expected_snapshot:
            raise ValueError("The period changed since review. Refresh before closing.")
        close_accounting_period(
            c, readiness["starts"], readiness["ends"], actor or getpass.getuser(),
            readiness["snapshot_hash"],
        )
        return _readiness(c, year, month)


def reopen_period(starts: str, actor: str, reason: str, expected: str) -> dict:
    with connection(write=True) as c:
        reopen_accounting_period(c, starts, actor, reason, expected)
        events = accounting_period_events(c, starts)
        return {"starts": starts, "closed": None, "events": events}


def period_events(starts: str) -> list[dict]:
    with connection() as c:
        return accounting_period_events(c, starts)


def period_lock_token(row: dict) -> str:
    return digest(row)
