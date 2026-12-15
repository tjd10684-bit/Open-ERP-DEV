from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from qms_common.database import begin_write, get_database_target, open_connection, schema_setup
from qms_common.database_targets import PostgreSQLTarget

from .app_paths import get_app_root

DEFAULT_CATEGORIES = (
    "ID Micrometer",
    "OD Micrometer",
    "Depth Micrometer",
    "Caliper",
    "Indicator (Dial/Test)",
    "Height Gauge",
    "Gauge Block",
    "Pin Gauge / Gauge Pin Set",
    "Thread Gauge",
    "Bore Gauge",
    "Protractor / Angle Gauge",
    "Surface Plate",
    "Torque Wrench",
    "Scale / Rule",
    "Other",
)

DEFAULT_MANUFACTURERS = (
    "Mitutoyo",
    "Starrett",
    "Mahr",
    "Brown & Sharpe",
    "Fowler",
    "Tesa (TESA Technology)",
    "Carl Zeiss",
    "Renishaw",
    "Sylvac",
    "Insize",
    "Other",
)

LOOKUP_TABLE = "metrology_lookup_settings"


@schema_setup
def ensure_schema(connection: sqlite3.Connection) -> None:
    connection.execute(f"""
        CREATE TABLE IF NOT EXISTS {LOOKUP_TABLE} (
            id INTEGER PRIMARY KEY CHECK(id = 1),
            categories TEXT NOT NULL,
            manufacturers TEXT NOT NULL
        )
    """)


def validate_lists(data: object) -> dict[str, list[str]]:
    if not isinstance(data, dict):
        raise RuntimeError("Lookup lists must contain categories and manufacturers lists.")
    result = {}
    for key in ("categories", "manufacturers"):
        items = data.get(key)
        if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
            raise RuntimeError(f'Lookup lists have an invalid "{key}" list.')
        result[key] = list(items)
    return result


def _read(connection: sqlite3.Connection) -> dict[str, list[str]] | None:
    row = connection.execute(f"SELECT categories, manufacturers FROM {LOOKUP_TABLE} WHERE id = 1").fetchone()
    if row is None:
        return None
    try:
        return validate_lists(dict(categories=json.loads(row[0]), manufacturers=json.loads(row[1])))
    except (TypeError, UnicodeError, json.JSONDecodeError) as error:
        raise RuntimeError(f"Shared lookup lists contain invalid JSON: {error}") from error


def validate_restored_settings(connection: sqlite3.Connection) -> None:
    _read(connection)


def seed_lists(connection: sqlite3.Connection, data: dict[str, list[str]]) -> None:
    ensure_schema(connection)
    data = validate_lists(data)
    connection.execute(
        f"INSERT INTO {LOOKUP_TABLE}(id, categories, manufacturers) VALUES (1, ?, ?) ON CONFLICT DO NOTHING",
        (json.dumps(data["categories"]), json.dumps(data["manufacturers"])),
    )


class ReferenceData:
    """Shared lists, seeded once from a legacy file and edited with stale-copy checks."""

    def __init__(self, database_path: Path | None = None, *, legacy_path: Path | None = None) -> None:
        if database_path is None:
            database_path = get_database_target()
        self.database_path = database_path if isinstance(database_path, PostgreSQLTarget) else Path(database_path)
        self.legacy_path = Path(legacy_path) if legacy_path is not None else None
        self._loaded: dict[str, list[str]] = {}

    def _initial_lists(self) -> dict[str, list[str]]:
        path = self.legacy_path if self.legacy_path is not None else get_app_root() / "config" / "lookup_lists.json"
        data = dict(categories=list(DEFAULT_CATEGORIES), manufacturers=list(DEFAULT_MANUFACTURERS))
        try:
            legacy = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return data
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise RuntimeError(f"Could not import legacy lookup lists from {path}: {error}") from error
        if not isinstance(legacy, dict):
            raise RuntimeError(f"Legacy lookup lists file must contain a JSON object: {path}")
        return validate_lists({key: legacy.get(key, value) for key, value in data.items()})

    def load(self) -> dict[str, list[str]]:
        with open_connection(self.database_path) as connection:
            ensure_schema(connection)
            data = _read(connection)
            if data is None:
                begin_write(connection)
                data = _read(connection)
                if data is None:
                    data = self._initial_lists()
                    seed_lists(connection, data)
        self._loaded = {key: list(value) for key, value in data.items()}
        return data

    def get_categories(self) -> list[str]:
        return list(self.load()["categories"])

    def get_manufacturers(self) -> list[str]:
        return list(self.load()["manufacturers"])

    def set_categories(self, categories: list[str]) -> None:
        self._save_list("categories", categories)

    def set_manufacturers(self, manufacturers: list[str]) -> None:
        self._save_list("manufacturers", manufacturers)

    def _save_list(self, key: str, items: list[str]) -> None:
        if key not in self._loaded:
            self.load()
        validate_lists({**self._loaded, key: items})
        with open_connection(self.database_path) as connection:
            ensure_schema(connection)
            begin_write(connection)
            current = _read(connection)
            if current is None or current[key] != self._loaded[key]:
                raise RuntimeError(
                    f"The {key} list changed on another computer. Close and reopen Manage Lookup Lists before editing."
                )
            connection.execute(f"UPDATE {LOOKUP_TABLE} SET {key} = ? WHERE id = 1", (json.dumps(items),))
        self._loaded[key] = list(items)
