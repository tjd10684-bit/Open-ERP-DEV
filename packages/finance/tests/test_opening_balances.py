import pytest

from finance.opening_balances import (
    OPENING_DATE,
    add_opening_balance_account,
    confirm_opening_balances,
    confirmed_opening_balances,
    opening_balance_accounts,
    preview_opening_balances,
)
from finance.reconciliation import ReconciliationStore, connection


def _account_id(name):
    return next(row["id"] for row in opening_balance_accounts() if row["name"] == name)


def test_preview_posts_verified_balances_and_records_explicit_zero(selected_database):
    ReconciliationStore.add_account("Synthetic checking", "Checking")
    ReconciliationStore.add_account("Synthetic card", "Credit Card")
    add_opening_balance_account("Synthetic equipment", "Asset")
    add_opening_balance_account("Synthetic loan", "Liability")
    accounts = {row["name"]: row for row in opening_balance_accounts()}
    zero_id = next(row["id"] for row in opening_balance_accounts()
                   if row["name"] == "Equipment - capitalization review")
    balances = {
        accounts["Synthetic checking"]["id"]: 125000,
        accounts["Synthetic card"]["id"]: 30000,
        accounts["Synthetic equipment"]["id"]: 500000,
        accounts["Synthetic loan"]["id"]: 200000,
        zero_id: 0,
    }

    preview = preview_opening_balances(balances)

    assert preview.starts == OPENING_DATE
    assert preview.debits_cents == preview.credits_cents == 625000
    assert any(
        line.account_id == accounts["Synthetic checking"]["id"] and line.debit_cents == 125000
        for line in preview.lines
    )
    assert any(
        line.account_id == accounts["Synthetic card"]["id"] and line.credit_cents == 30000
        for line in preview.lines
    )
    assert any(
        line.account_id == accounts["Synthetic loan"]["id"] and line.credit_cents == 200000
        for line in preview.lines
    )
    assert any(line.description == "Balancing amount for verified opening balances"
               and line.credit_cents == 395000 for line in preview.lines)

    entry_id = confirm_opening_balances(balances, "Synthetic Accountant", preview.signature)

    assert entry_id
    records = confirmed_opening_balances()
    assert {row["account_id"]: row["balance_cents"] for row in records} == balances
    assert all(row["confirmed_by"] == "Synthetic Accountant" for row in records)
    assert all(row["entry_id"] == entry_id for row in records)
    with connection() as c:
        journal = c.execute(
            "SELECT entry_date,status,origin_kind FROM gl_journal_entries WHERE id=?", (entry_id,),
        ).fetchone()
        assert tuple(journal) == (OPENING_DATE, "POSTED", "OpeningBalances")
        assert c.execute(
            "SELECT COUNT(*) FROM gl_journal_lines WHERE entry_id=?", (entry_id,),
        ).fetchone()[0] == 5

    with pytest.raises(ValueError, match="already confirmed"):
        preview_opening_balances(balances)


def test_opening_balance_confirmation_rejects_stale_preview_and_missing_actor(selected_database):
    ReconciliationStore.add_account("Synthetic checking", "Checking")
    cash_id = _account_id("Synthetic checking")
    preview = preview_opening_balances({cash_id: 10000})

    with pytest.raises(ValueError, match="owner or accountant"):
        confirm_opening_balances({cash_id: 10000}, " ", preview.signature)
    with pytest.raises(ValueError, match="changed since preview"):
        confirm_opening_balances({cash_id: 20000}, "Synthetic Accountant", preview.signature)
    with pytest.raises(ValueError, match="Enter a verified balance"):
        preview_opening_balances({})

    assert confirmed_opening_balances() == []


def test_explicit_zero_balances_are_saved_without_posting_a_journal(selected_database):
    ReconciliationStore.add_account("Synthetic checking", "Checking")
    cash_id = _account_id("Synthetic checking")
    preview = preview_opening_balances({cash_id: 0})

    assert preview.lines == ()
    assert confirm_opening_balances({cash_id: 0}, "Synthetic Owner", preview.signature) is None
    records = confirmed_opening_balances()
    assert len(records) == 1
    assert records[0]["balance_cents"] == 0
    assert records[0]["entry_id"] is None
    with connection() as c:
        assert c.execute(
            "SELECT COUNT(*) FROM gl_journal_entries WHERE origin_kind='OpeningBalances'"
        ).fetchone()[0] == 0
