"""Standalone reconciliation operations used by the desktop and API host."""

from ledger.persistence import JournalStore

from .bank_import_files import attach_import_files, import_with_files, verify_import_files
from .reconciliation import ReconciliationStore, allocation_effect, amount, connection, guard, source_record, transaction
from .reconciliation_board_model import load_board


class LocalReconciliationStore(ReconciliationStore):
    load_board = staticmethod(load_board)
    journal_accounts = staticmethod(JournalStore.accounts)
    import_with_files = staticmethod(import_with_files)
    attach_import_files = staticmethod(attach_import_files)
    verify_import_files = staticmethod(verify_import_files)

    @staticmethod
    def transaction(identity):
        with connection() as c:
            return transaction(c, identity)

    @staticmethod
    def allocated_amount(identity, expected):
        with connection() as c:
            guard(c, identity, expected)
            entry = transaction(c, identity)
            allocations = c.execute(
                "SELECT source,source_id,amount FROM finance_bank_allocations WHERE transaction_id=?", (identity,),
            ).fetchall()
            return sum((
                allocation_effect(c, item["source"], item["source_id"], amount(item["amount"]), amount(entry["amount"]))
                for item in allocations
            ), amount("0"))

    @staticmethod
    def duplicate_expense_hashes(identities: list[str]) -> dict[str, str]:
        with connection() as c:
            return {identity: source_record(c, "Expense", identity)[1] for identity in identities}
