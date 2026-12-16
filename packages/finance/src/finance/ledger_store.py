"""Ledger operations shared by the standalone screen and the API host."""

from contextlib import contextmanager

from ledger.persistence import JournalStore, ensure_schema, ensure_source_mappings
from ledger.reporting import balance_sheet, cash_flow, general_ledger, income_statement, trial_balance
from qms_common.database import begin_write, open_connection

from . import opening_balances, period_close
from .ledger_sync import post_cash_postings, preview_cash_postings
from .payables import accounts_payable


class LedgerReports:
    def __init__(self, connection):
        self.connection = connection

    def report_accounts(self) -> dict:
        accounts = [dict(row) for row in self.connection.execute(
            "SELECT id,account_number,name FROM gl_accounts WHERE active=1 AND is_group=0 "
            "ORDER BY account_number"
        )]
        unknown = [row["name"] for row in self.connection.execute(
            """SELECT a.name FROM gl_accounts a
               LEFT JOIN gl_opening_balance_records r ON r.account_id=a.id AND r.starts=?
               WHERE a.active=1 AND a.is_group=0 AND a.account_type IN ('Asset','Liability')
                 AND r.account_id IS NULL ORDER BY a.account_number,a.id""",
            (opening_balances.OPENING_DATE,),
        )]
        return {"accounts": accounts, "unknown_openings": unknown}

    def report(self, name: str, start: str, end: str, account_id: str = "") -> list[dict]:
        c = self.connection
        if name == "Trial Balance":
            return trial_balance(c, end)
        if name == "Profit & Loss":
            return income_statement(c, start, end)
        if name == "Balance Sheet":
            return balance_sheet(c, end)
        if name == "Cash Flow":
            return cash_flow(c, start, end)
        if name == "Accounts Payable":
            return accounts_payable(c, end)
        if name == "General Ledger" and account_id:
            return general_ledger(c, account_id, start, end)
        raise ValueError("Choose a valid ledger report and account.")


class LocalLedgerStore:
    @staticmethod
    @contextmanager
    def reports():
        with open_connection() as connection:
            ensure_schema(connection)
            begin_write(connection)
            ensure_source_mappings(connection)
            connection.commit()
            yield LedgerReports(connection)

    accounts = staticmethod(JournalStore.accounts)
    post = staticmethod(JournalStore.post)
    reverse = staticmethod(JournalStore.reverse)
    preview_cash_postings = staticmethod(preview_cash_postings)
    post_cash_postings = staticmethod(post_cash_postings)
    opening_balance_accounts = staticmethod(opening_balances.opening_balance_accounts)
    confirmed_opening_balances = staticmethod(opening_balances.confirmed_opening_balances)
    add_opening_balance_account = staticmethod(opening_balances.add_opening_balance_account)
    preview_opening_balances = staticmethod(opening_balances.preview_opening_balances)
    confirm_opening_balances = staticmethod(opening_balances.confirm_opening_balances)
    period_close_readiness = staticmethod(period_close.period_close_readiness)
    close_period = staticmethod(period_close.close_period)
    reopen_period = staticmethod(period_close.reopen_period)
