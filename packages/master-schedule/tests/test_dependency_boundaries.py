import subprocess
import sys

import pytest

from master_schedule import persistence
from qms_common import database
from qms_common.database import DatabaseError


@pytest.mark.parametrize("module,blocked", [
    ("master_schedule.board_schema", ["master_schedule.persistence", "master_schedule.capacity",
                                      "master_schedule.board_store"]),
    ("master_schedule.persistence", ["master_schedule.board_store", "master_schedule.capacity"]),
    ("master_schedule.capacity", ["master_schedule.board_store"]),
])
def test_board_layers_import_without_their_callers(module, blocked):
    code = f"""
import importlib
import importlib.abc
import sys
class BlockCaller(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {blocked!r}:
            raise AssertionError("Reverse dependency: " + fullname)
sys.meta_path.insert(0, BlockCaller())
importlib.import_module({module!r})
"""
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_board_connection_commits_and_rolls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    path = database.create_database_file(tmp_path / "board.sqlite3")
    monkeypatch.setattr(database, "_database_path", path)
    with persistence.board_connection(write=True) as connection:
        connection.execute("INSERT INTO shop_board_stages VALUES ('Hand work', 100)")
    with pytest.raises(ValueError, match="cancel"):
        with persistence.board_connection(write=True) as connection:
            connection.execute("DELETE FROM shop_board_stages WHERE name='Hand work'")
            raise ValueError("cancel")
    with persistence.board_connection() as connection:
        assert connection.execute("SELECT 1 FROM shop_board_stages WHERE name='Hand work'").fetchone()
    with pytest.raises(DatabaseError, match="UNIQUE constraint failed"):
        with persistence.board_connection(write=True) as connection:
            connection.execute("INSERT INTO shop_board_stages VALUES ('Hand work', 100)")
