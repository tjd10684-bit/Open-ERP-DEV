import pytest

from qms_common import database
from qms_common.database import create_database_file

from expense_tracker.persistence import ExpenseStore


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "expenses.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    return path


@pytest.fixture
def references(selected_database):
    suppliers = ExpenseStore.references("suppliers")
    categories = ExpenseStore.references("categories")
    return (
        {row["name"]: row["id"] for row in suppliers},
        {row["name"]: row["id"] for row in categories},
    )
