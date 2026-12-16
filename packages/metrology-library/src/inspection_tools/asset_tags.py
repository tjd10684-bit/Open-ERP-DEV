"""Asset tags shaped PREFIX-TYPE-SEQUENCE, for example ``TJD-CAL-0007``.

The prefix and the per-category type codes are administrator-managed settings in the shared
database, so every PC follows the same rules and each company chooses its own prefix. The
sequence is one persistent counter across every prefix and type; a number is never reused. The
type code only makes a label easier to read during an inventory.

A tag is assigned once and then stored as plain text. Changing the prefix, a category's code or
the category itself later affects only new tags, so labels already on equipment stay valid.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone

from qms_common.database import Connection, begin_write, schema_setup, table_exists
from qms_common.database_adapter import PostgreSQLConnection

from . import db
from .models import InspectionTool

TAG_SETTINGS_TABLE = "metrology_tag_settings"
TYPE_CODE_TABLE = "metrology_type_codes"
TAG_ALIAS_TABLE = "metrology_tag_aliases"
TAG_TABLES = (TAG_SETTINGS_TABLE, TYPE_CODE_TABLE, TAG_ALIAS_TABLE)
DEFAULT_PREFIX = "TAG"
SEQUENCE_WIDTH = 4
UNKNOWN_TYPE = "???"

DEFAULT_TYPE_CODES = {
    "ID Micrometer": "IDM",
    "OD Micrometer": "ODM",
    "Depth Micrometer": "DPM",
    "Caliper": "CAL",
    "Indicator (Dial/Test)": "IND",
    "Height Gauge": "HGT",
    "Gauge Block": "GBK",
    "Pin Gauge / Gauge Pin Set": "PIN",
    "Thread Gauge": "THD",
    "Bore Gauge": "BOR",
    "Protractor / Angle Gauge": "ANG",
    "Surface Plate": "SPL",
    "Torque Wrench": "TRQ",
    "Scale / Rule": "RUL",
    "Other": "OTH",
}
_DEFAULT_CODES = {name.casefold(): code for name, code in DEFAULT_TYPE_CODES.items()}
_PREFIX_PATTERN = re.compile(r"^[A-Z0-9]{1,8}$")
_CODE_PATTERN = re.compile(r"^[A-Z0-9]{2,4}$")
_TRAILING_NUMBER = re.compile(r"-(\d+)$")
# Tags made before type codes existed: PREFIX-NNNN, or PREFIX-WORD-NNNN.
_EXISTING_TAG = re.compile(r"^[A-Za-z0-9]{1,8}-(?:[A-Za-z0-9]{2,4}-)?(\d{1,6})$")


@dataclass(frozen=True)
class TagSettings:
    prefix: str
    next_sequence: int


@dataclass(frozen=True)
class TypeCode:
    category: str
    code: str
    stored: bool


def normalize_prefix(text: str) -> str:
    prefix = text.strip().upper()
    if not prefix:
        raise ValueError("The asset tag prefix cannot be blank.")
    if not _PREFIX_PATTERN.match(prefix):
        raise ValueError("The asset tag prefix may contain only letters and numbers, up to 8 characters.")
    return prefix


def normalize_code(text: str) -> str:
    code = text.strip().upper()
    if not _CODE_PATTERN.match(code):
        raise ValueError("A type code must be 2 to 4 letters or numbers.")
    return code


def format_tag(prefix: str, code: str, sequence: int) -> str:
    return f"{prefix}-{code}-{sequence:0{SEQUENCE_WIDTH}d}"


@schema_setup
def ensure_schema(connection: Connection) -> None:
    connection.execute(f"""
        CREATE TABLE IF NOT EXISTS {TAG_SETTINGS_TABLE} (
            id INTEGER PRIMARY KEY CHECK(id = 1),
            prefix TEXT NOT NULL,
            next_sequence INTEGER NOT NULL CHECK(next_sequence >= 1)
        )
    """)
    connection.execute(f"""
        CREATE TABLE IF NOT EXISTS {TYPE_CODE_TABLE} (
            category TEXT PRIMARY KEY,
            code TEXT NOT NULL UNIQUE
        )
    """)
    connection.execute(f"""
        CREATE TABLE IF NOT EXISTS {TAG_ALIAS_TABLE} (
            tag TEXT PRIMARY KEY,
            tool_id TEXT NOT NULL REFERENCES inspection_tools(id)
        )
    """)
    connection.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS metrology_type_category_ci_idx "
        f"ON {TYPE_CODE_TABLE}(LOWER(category))"
    )
    connection.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS metrology_type_code_ci_idx "
        f"ON {TYPE_CODE_TABLE}(LOWER(code))"
    )
    connection.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS metrology_alias_tag_ci_idx "
        f"ON {TAG_ALIAS_TABLE}(LOWER(tag))"
    )
    connection.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS inspection_tools_asset_tag_ci_idx "
        "ON inspection_tools(LOWER(asset_tag)) WHERE asset_tag IS NOT NULL AND asset_tag <> ''"
    )
    if not isinstance(connection, PostgreSQLConnection):
        connection.execute(f"""
            CREATE TRIGGER IF NOT EXISTS metrology_tag_alias_unique_insert
            BEFORE INSERT ON {TAG_ALIAS_TABLE}
            WHEN EXISTS (SELECT 1 FROM inspection_tools WHERE LOWER(asset_tag)=LOWER(NEW.tag)
                         AND id <> NEW.tool_id)
            BEGIN SELECT RAISE(ABORT, 'Asset tag alias belongs to another tool'); END
        """)
        connection.execute(f"""
            CREATE TRIGGER IF NOT EXISTS metrology_tag_alias_unique_update
            BEFORE UPDATE OF tag, tool_id ON {TAG_ALIAS_TABLE}
            WHEN EXISTS (SELECT 1 FROM inspection_tools WHERE LOWER(asset_tag)=LOWER(NEW.tag)
                         AND id <> NEW.tool_id)
            BEGIN SELECT RAISE(ABORT, 'Asset tag alias belongs to another tool'); END
        """)
        connection.execute(f"""
            CREATE TRIGGER IF NOT EXISTS metrology_current_tag_unique_insert
            BEFORE INSERT ON inspection_tools
            WHEN EXISTS (SELECT 1 FROM {TAG_ALIAS_TABLE} WHERE LOWER(tag)=LOWER(NEW.asset_tag)
                         AND tool_id <> NEW.id)
            BEGIN SELECT RAISE(ABORT, 'Asset tag is reserved for another tool'); END
        """)
        connection.execute(f"""
            CREATE TRIGGER IF NOT EXISTS metrology_current_tag_unique_update
            BEFORE UPDATE OF asset_tag ON inspection_tools
            WHEN EXISTS (SELECT 1 FROM {TAG_ALIAS_TABLE} WHERE LOWER(tag)=LOWER(NEW.asset_tag)
                         AND tool_id <> NEW.id)
            BEGIN SELECT RAISE(ABORT, 'Asset tag is reserved for another tool'); END
        """)
    if connection.execute(f"SELECT 1 FROM {TAG_SETTINGS_TABLE}").fetchone() is None:
        connection.execute(
            f"INSERT INTO {TAG_SETTINGS_TABLE}(id, prefix, next_sequence) VALUES (1, ?, ?)",
            (DEFAULT_PREFIX, _first_unused_after_existing_tags(connection)),
        )


def _first_unused_after_existing_tags(connection: Connection) -> int:
    if not table_exists(connection, "inspection_tools"):
        return 1
    highest = 0
    for (tag,) in connection.execute("SELECT asset_tag FROM inspection_tools WHERE asset_tag IS NOT NULL"):
        match = _EXISTING_TAG.match(tag)
        if match:
            highest = max(highest, int(match.group(1)))
    return highest + 1


def _lock_for_writing(connection: Connection) -> None:
    """Take the write lock now unless the caller's open transaction already holds it."""
    if not connection.in_transaction:
        begin_write(connection)


def get_settings(connection: Connection) -> TagSettings:
    ensure_schema(connection)
    return _read_settings(connection)


def _read_settings(connection: Connection) -> TagSettings:
    row = connection.execute(f"SELECT prefix, next_sequence FROM {TAG_SETTINGS_TABLE} WHERE id = 1").fetchone()
    if row is None:
        raise RuntimeError("The shared asset tag settings are missing.")
    prefix, sequence = row[0], row[1]
    if (not isinstance(prefix, str) or not _PREFIX_PATTERN.match(prefix)
            or type(sequence) is not int or sequence < 1):
        raise RuntimeError("The shared asset tag settings are invalid.")
    return TagSettings(prefix, sequence)


def set_prefix(connection: Connection, prefix: str, *, expected: str | None = None) -> str:
    """Save the shared prefix; ``expected`` is the prefix the editor was showing, to refuse stale edits."""
    prefix = normalize_prefix(prefix)
    ensure_schema(connection)
    _lock_for_writing(connection)
    current = get_settings(connection)
    if expected is not None and current.prefix != expected:
        raise RuntimeError(
            f'The prefix was changed to "{current.prefix}" by someone else. Reopen the dialog and try again.'
        )
    connection.execute(f"UPDATE {TAG_SETTINGS_TABLE} SET prefix = ? WHERE id = 1", (prefix,))
    return prefix


def default_code(category: str) -> str:
    """The code a category gets until an administrator picks one."""
    known = _DEFAULT_CODES.get(category.strip().casefold())
    if known:
        return known
    words = re.findall(r"[A-Za-z0-9]+", category)
    if not words:
        return "GEN"
    if len(words) > 1:
        acronym = "".join(word[0] for word in words)[:4].upper()
        if len(acronym) >= 2:
            return acronym
    code = words[0].upper()[:3]
    return code if len(code) >= 2 else code + "X"


def _unique_code(base: str, taken: set[str]) -> str:
    if base not in taken:
        return base
    for suffix in range(2, 100):
        candidate = base[: 4 - len(str(suffix))] + str(suffix)
        if candidate not in taken:
            return candidate
    raise ValueError("No free type code is left for this category; choose one by hand.")


def _stored_codes(connection: Connection) -> dict[str, tuple[str, str]]:
    return {
        category.casefold(): (category, code)
        for category, code in connection.execute(f"SELECT category, code FROM {TYPE_CODE_TABLE}")
    }


def _effective_codes(connection: Connection, categories: Iterable[str]) -> list[TypeCode]:
    stored = _stored_codes(connection)
    taken = {code.upper() for _category, code in stored.values()}
    rows: list[TypeCode] = []
    seen: set[str] = set()
    for category in [*categories, *(name for name, _code in stored.values())]:
        key = category.strip().casefold()
        if not key or key in seen:
            continue
        seen.add(key)
        if key in stored:
            rows.append(TypeCode(category.strip(), stored[key][1].upper(), True))
        else:
            code = _unique_code(default_code(category), taken)
            taken.add(code)
            rows.append(TypeCode(category.strip(), code, False))
    return rows


def list_type_codes(connection: Connection, categories: Iterable[str]) -> list[TypeCode]:
    """Every category with the code new tags will use, then stored codes of categories no longer listed."""
    ensure_schema(connection)
    return _effective_codes(connection, categories)


def type_code_for(connection: Connection, category: str, *, persist: bool = False) -> str:
    category = category.strip()
    if not category:
        raise ValueError("Choose a category before assigning an asset tag.")
    ensure_schema(connection)
    row = connection.execute(
        f"SELECT code FROM {TYPE_CODE_TABLE} WHERE LOWER(category)=LOWER(?)", (category,),
    ).fetchone()
    if row is not None:
        return row[0].upper()
    taken = {code.upper() for _category, code in _stored_codes(connection).values()}
    code = _unique_code(default_code(category), taken)
    if persist:
        connection.execute(f"INSERT INTO {TYPE_CODE_TABLE}(category, code) VALUES (?, ?)", (category, code))
    return code


def set_type_code(
    connection: Connection, category: str, code: str, *,
    expected: str | None = None, known_categories: Iterable[str] = (),
) -> str:
    """Save one category's code; ``expected`` is the code the editor was showing, to refuse stale edits."""
    category = category.strip()
    if not category:
        raise ValueError("Choose a category.")
    code = normalize_code(code)
    ensure_schema(connection)
    _lock_for_writing(connection)
    rows = _effective_codes(connection, [category, *known_categories])
    current = next(row for row in rows if row.category.casefold() == category.casefold())
    if expected is not None and current.code != expected.upper():
        raise RuntimeError(
            f'The code for "{category}" was changed to {current.code} by someone else. '
            "Reopen the dialog and try again."
        )
    for row in rows:
        if row.category.casefold() != category.casefold() and row.code == code:
            raise ValueError(f'The code {code} is already used by "{row.category}".')
    stored = connection.execute(
        f"SELECT category FROM {TYPE_CODE_TABLE} WHERE LOWER(category)=LOWER(?)", (category,),
    ).fetchone()
    if stored is None:
        connection.execute(
            f"INSERT INTO {TYPE_CODE_TABLE}(category, code) VALUES (?, ?)", (category, code),
        )
    else:
        connection.execute(
            f"UPDATE {TYPE_CODE_TABLE} SET code=? WHERE category=?", (code, stored[0]),
        )
    return code


def _free_sequence(connection: Connection, start: int) -> int:
    """The first number at or after ``start`` that no existing tag already ends with."""
    used = {
        int(match.group(1))
        for (tag,) in connection.execute("SELECT asset_tag FROM inspection_tools WHERE asset_tag IS NOT NULL")
        if (match := _TRAILING_NUMBER.search(tag))
    }
    sequence = start
    while sequence in used:
        sequence += 1
    return sequence


def preview_asset_tag(connection: Connection, category: str) -> str:
    """The tag a tool in ``category`` would get now; nothing is saved or reserved."""
    settings = get_settings(connection)
    code = type_code_for(connection, category) if category.strip() else UNKNOWN_TYPE
    return format_tag(settings.prefix, code, _free_sequence(connection, settings.next_sequence))


def allocate_asset_tag(connection: Connection, category: str) -> str:
    """Take the next tag. Call inside the write transaction that also saves the tool."""
    if not connection.in_transaction:
        raise RuntimeError("Asset tags must be assigned inside a write transaction.")
    settings = get_settings(connection)
    code = type_code_for(connection, category, persist=True)
    sequence = _free_sequence(connection, settings.next_sequence)
    connection.execute(f"UPDATE {TAG_SETTINGS_TABLE} SET next_sequence = ? WHERE id = 1", (sequence + 1,))
    return format_tag(settings.prefix, code, sequence)


def add_tool_with_new_tag(connection: Connection, values: dict[str, object]) -> InspectionTool:
    """Insert a tool and assign its tag in one transaction, so two PCs can never share a number."""
    db.validate_tool_values(values)
    ensure_schema(connection)
    _lock_for_writing(connection)
    tag = allocate_asset_tag(connection, str(values.get("category") or ""))
    return db.add_tool(connection, {**values, "asset_tag": tag})


def retag_legacy_tools(connection: Connection, expected: dict[str, str]) -> dict[str, str]:
    """Replace explicitly reviewed legacy tags, retaining them as aliases in the same transaction."""
    if not expected:
        raise ValueError("No tools were selected for retagging.")
    ensure_schema(connection)
    _lock_for_writing(connection)
    connection.execute("SAVEPOINT metrology_retag")
    try:
        settings = _read_settings(connection)
        planned = {}
        sequences = set()
        for tool_id, old_tag in sorted(expected.items(), key=lambda entry: entry[1]):
            row = connection.execute(
                "SELECT asset_tag, category FROM inspection_tools WHERE id=?", (tool_id,),
            ).fetchone()
            if row is None or row[0] != old_tag:
                raise ValueError(f"Tool {old_tag!r} changed or no longer exists.")
            match = re.fullmatch(r"[A-Za-z0-9]+-(\d+)", old_tag)
            if not match or int(match.group(1)) < 1:
                raise ValueError(f"Asset tag {old_tag!r} is not a numbered legacy tag.")
            sequence = int(match.group(1))
            if sequence in sequences:
                raise ValueError(f"Legacy sequence {sequence} is used more than once.")
            for _other_id, other_tag in connection.execute(
                f"SELECT id, asset_tag FROM inspection_tools WHERE id<>? AND asset_tag IS NOT NULL "
                f"UNION ALL SELECT tool_id, tag FROM {TAG_ALIAS_TABLE} WHERE tool_id<>?", (tool_id, tool_id),
            ):
                other_match = _TRAILING_NUMBER.search(other_tag)
                if other_match and int(other_match.group(1)) == sequence:
                    raise ValueError(f"Legacy sequence {sequence} is already used by another tool.")
            sequences.add(sequence)
            code = type_code_for(connection, row[1], persist=True)
            new_tag = format_tag(settings.prefix, code, sequence)
            if connection.execute(
                "SELECT 1 FROM inspection_tools WHERE LOWER(asset_tag)=LOWER(?) AND id<>?",
                (new_tag, tool_id),
            ).fetchone() or connection.execute(
                f"SELECT 1 FROM {TAG_ALIAS_TABLE} WHERE LOWER(tag)=LOWER(?) AND tool_id<>?",
                (new_tag, tool_id),
            ).fetchone():
                raise ValueError(f"New asset tag {new_tag!r} is already in use.")
            planned[tool_id] = new_tag
        for tool_id, new_tag in planned.items():
            old_tag = expected[tool_id]
            connection.execute(
                f"INSERT INTO {TAG_ALIAS_TABLE}(tag, tool_id) VALUES (?, ?)", (old_tag, tool_id),
            )
            connection.execute("UPDATE inspection_tools SET asset_tag=?, updated_at=? WHERE id=?", (
                new_tag, datetime.now(timezone.utc).isoformat(), tool_id,
            ))
        align_sequence(connection)
        connection.execute("RELEASE SAVEPOINT metrology_retag")
        return planned
    except (sqlite3.Error, ValueError, RuntimeError):
        connection.execute("ROLLBACK TO SAVEPOINT metrology_retag")
        connection.execute("RELEASE SAVEPOINT metrology_retag")
        raise


def align_sequence(connection: Connection) -> None:
    """Never let the counter lag behind a tag that already exists, e.g. after restoring an older snapshot."""
    ensure_schema(connection)
    next_sequence = _first_unused_after_existing_tags(connection)
    connection.execute(
        f"UPDATE {TAG_SETTINGS_TABLE} SET next_sequence = CASE "
        "WHEN next_sequence < ? THEN ? ELSE next_sequence END WHERE id = 1",
        (next_sequence, next_sequence),
    )


def validate_restored_settings(connection: Connection) -> None:
    """Check restored data as it is; unlike normal reads this must not re-seed an empty table."""
    _read_settings(connection)
    for category, code in connection.execute(f"SELECT category, code FROM {TYPE_CODE_TABLE}"):
        if not str(category).strip() or not _CODE_PATTERN.match(str(code).upper()):
            raise RuntimeError(f'The type code for "{category}" is invalid.')
    for tag, tool_id in connection.execute(f"SELECT tag, tool_id FROM {TAG_ALIAS_TABLE}"):
        if not isinstance(tag, str) or not tag.strip():
            raise RuntimeError("An asset tag alias is blank.")
        collision = connection.execute(
            "SELECT id FROM inspection_tools WHERE LOWER(asset_tag)=LOWER(?)", (tag,),
        ).fetchone()
        if collision is not None and collision[0] != tool_id:
            raise RuntimeError(f"Asset tag alias {tag!r} belongs to another tool.")
