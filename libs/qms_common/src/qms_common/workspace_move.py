"""Move a SQLite workspace into a PostgreSQL database, checking everything before it is kept.

The move copies every record as it is: IDs, timestamps, version counters and the workspace ID,
so links, history and document folders keep working. The SQLite file is never changed. A private
copy is brought up to this version's tables and read instead. Everything written to PostgreSQL
happens in one transaction, so a rehearsal or a failed check leaves the database as it was.

Only an empty database, or a new Open ERP setup with no records or server accounts yet, is
accepted, so a move can never overwrite work.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from .database import (
    RETIRED_SUFFIX,
    WORKSPACE_ID_KEY,
    Connection,
    DatabaseError,
    begin_write,
    connect_existing,
    create_database_file,
    has_suite_schema,
    open_connection,
    require_active_workspace,
    retirement_marker,
    table_columns,
    table_names,
)
from .database_adapter import PostgreSQLConnection
from .document_store import (
    RETIRED_ROOT_MARKER, ROOT_MARKER_NAME, file_sha256, is_document_root, read_root_setting,
    rename_no_overwrite, write_marker_once,
)
from .sync_guard import SaveStamp, check_stale, database_stamp, in_use_path, open_elsewhere

SchemaStep = Callable[..., None]

# Left by earlier versions with no setup function of their own; recovery keeps them as well.
LEGACY_TABLES = {
    "historical_import_batches": (
        "CREATE TABLE historical_import_batches "
        "(id TEXT PRIMARY KEY, imported_at TEXT NOT NULL, audit_json TEXT NOT NULL)"
    ),
}
LEGACY_COLUMNS = {("material_plans", "customer_id"): "TEXT"}
_BATCH_ROWS = 500


class MoveRefused(DatabaseError):
    """The move cannot go ahead. Nothing was kept."""


@dataclass
class MoveReport:
    source: Path
    saved: SaveStamp | None
    workspace_id: str = ""
    table_rows: dict[str, int] = field(default_factory=dict)
    legacy: list[str] = field(default_factory=list)
    counters: list[str] = field(default_factory=list)
    committed: bool = False
    seconds: float = 0.0
    source_sha256: str = ""

    @property
    def rows(self) -> int:
        return sum(self.table_rows.values())


def move_workspace(
    source: str | Path,
    target: PostgreSQLConnection,
    schema_steps: Sequence[SchemaStep],
    *,
    commit: bool,
    progress: Callable[[str], None] | None = None,
) -> MoveReport:
    """Copy ``source`` into ``target`` and check it; keep the result only when ``commit`` is true.

    ``schema_steps`` are the setup functions that create every Open ERP table, in order.
    Raises ``MoveRefused`` (and rolls back) when any check fails.
    """
    if not isinstance(target, PostgreSQLConnection):
        raise TypeError("The move target must be a PostgreSQL connection.")
    started = time.monotonic()
    say = progress or (lambda _message: None)
    source = Path(source).expanduser().resolve()
    say(f"Checking {source.name}")
    report = MoveReport(source, _check_source(source))
    with tempfile.TemporaryDirectory(prefix="open-erp-move-") as folder:
        copy = Path(folder) / "copy.sqlite3"
        say("Bringing a private copy up to this version's tables (the file itself is not changed)")
        # A fingerprint of the main file alone cannot identify uncheckpointed WAL contents.
        _require_closed(source)
        report.source_sha256 = file_sha256(source)
        _private_copy(source, copy)
        _require_closed(source)
        if file_sha256(source) != report.source_sha256:
            raise MoveRefused("The SQLite file changed while it was being copied. Close Open ERP and try again.")
        _run_steps(copy, schema_steps)
        _check_links(copy)
        seeded = seeded_tables(Path(folder) / "new.sqlite3", schema_steps)
        reader = connect_existing(copy, mode="ro")
        try:
            report.workspace_id = _workspace_id(reader)
            try:
                lock_workspace(target)
                say("Checking the PostgreSQL database")
                check_target_is_fresh(target, seeded)
                say("Creating Open ERP's tables")
                for step in schema_steps:
                    step(target)
                _copy(reader, target, report, say)
                say("Final setup, as the server does when it starts")
                for step in schema_steps:
                    step(target)
                if _workspace_id(target) != report.workspace_id:
                    raise MoveRefused("The workspace ID changed during the move.")
                if commit:
                    target.commit()
                    report.committed = True
                else:
                    target.rollback()
            except BaseException as error:
                with suppress(Exception):
                    target.rollback()
                if isinstance(error, sqlite3.Error):
                    raise MoveRefused(f"PostgreSQL refused the move: {error}") from error
                raise
        finally:
            reader.close()
    report.seconds = time.monotonic() - started
    return report


def _require_closed(source: Path) -> None:
    files = [source.with_name(source.name + suffix) for suffix in ("-wal", "-shm", "-journal")]
    for path in [in_use_path(source), *files]:
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        raise MoveRefused(
            f"Cannot proceed while {path.name} exists. "
            "Close Open ERP on every PC and wait for sync. Do not delete SQLite journal files."
        )


def check_workspace_documents(source: Path, root: Path) -> tuple[str, str]:
    """Check the closed database against the chosen root, returning the workspace and root IDs."""
    _require_closed(source)
    _check_source(source)
    with closing(connect_existing(source, mode="ro")) as connection:
        setting = read_root_setting(connection)
        workspace_id = _workspace_id(connection)
    if not workspace_id or setting is None or not is_document_root(root, setting.root_id):
        raise MoveRefused("The document folder marker does not match this workspace.")
    return workspace_id, setting.root_id


def retire_workspace(source: Path, root: Path, *, moved_sha256: str) -> Path:
    """Archive the original desktop copy only after a separately verified server move.

    Never discover the root by ID: the live server folder has the same ID as this one.
    The original SQLite file and its marker are renamed, not rewritten or deleted.
    """
    source, root = source.expanduser().resolve(), root.expanduser().resolve()
    require_active_workspace(source)
    if root not in source.parents:
        raise MoveRefused("Choose the original document folder containing the desktop database.")
    archive = source.with_name(source.name + RETIRED_SUFFIX)
    marker = retirement_marker(source)
    retired_root = root / RETIRED_ROOT_MARKER
    if os.path.lexists(archive) or os.path.lexists(retired_root):
        raise MoveRefused("A retirement archive already exists. Nothing was overwritten.")
    workspace_id, root_id = check_workspace_documents(source, root)
    digest = file_sha256(source)
    if digest != moved_sha256.lower():
        raise MoveRefused("This database does not match the completed move. Check for newer work before retiring it.")

    # Block new opens before renaming either file. Never replace a file brought back by sync.
    write_marker_once(marker, {"workspace_id": workspace_id, "root_id": root_id, "sha256": digest})
    archived = False
    try:
        _require_closed(source)
        rename_no_overwrite(source, archive)
        archived = True
        _require_closed(source)
        if file_sha256(archive) != digest or not is_document_root(root, root_id) or os.path.lexists(source):
            raise MoveRefused("The database or document folder changed during retirement.")
        rename_no_overwrite(root / ROOT_MARKER_NAME, retired_root)
    except (OSError, DatabaseError) as error:
        if archived and os.path.lexists(retired_root):
            raise MoveRefused(
                f"Retirement interrupted: {error}. Both locations remain blocked. Check {archive} and {retired_root}."
            ) from error
        try:
            if archived:
                rename_no_overwrite(archive, source)
            marker.unlink()
        except OSError as undo_error:
            raise MoveRefused(
                f"Retirement interrupted: {error}. The workspace remains blocked. "
                f"Check {source} and {archive} before continuing: {undo_error}"
            ) from undo_error
        raise
    return archive


def copy_order(tables: Iterable[str], links: Iterable[tuple[str, str]]) -> list[str]:
    """Tables ordered so each comes after every table it links to (``links`` are child, parent)."""
    remaining = set(tables)
    parents: dict[str, set[str]] = defaultdict(set)
    for child, parent in links:
        if child != parent:
            parents[child].add(parent)
    order: list[str] = []
    while remaining:
        ready = sorted(table for table in remaining if not parents[table] & remaining)
        if not ready:
            raise MoveRefused("These tables link to each other in a loop: " + ", ".join(sorted(remaining)))
        order.extend(ready)
        remaining.difference_update(ready)
    return order


def parents_first(
    rows: Sequence[Sequence[object]], columns: Sequence[str], self_links: Iterable[tuple[Sequence[str], Sequence[str]]],
) -> list[Sequence[object]]:
    """Order rows of a table that links to itself so each row comes after the row it points to.

    ``self_links`` are (child columns, parent columns) pairs. A row pointing at a row that is not
    in the table is left in place; PostgreSQL then reports the broken link.
    """
    positions = {name: index for index, name in enumerate(columns)}
    links = [([positions[name] for name in child], [positions[name] for name in parent]) for child, parent in self_links]

    def key(row: Sequence[object], indexes: list[int]) -> tuple[object, ...] | None:
        values = tuple(row[index] for index in indexes)
        return None if any(value is None for value in values) else values

    present = [{key(row, parent) for row in rows} for _child, parent in links]
    placed: list[set[tuple[object, ...] | None]] = [set() for _ in links]
    ordered: list[Sequence[object]] = []
    pending = list(rows)
    while pending:
        ready, waiting = [], []
        for row in pending:
            references = [key(row, child) for child, _parent in links]
            if all(reference is None or reference in placed[number] or reference not in present[number]
                   for number, reference in enumerate(references)):
                ready.append(row)
            else:
                waiting.append(row)
        if not ready:
            ready, waiting = waiting, []
        for row in ready:
            for number, (_child, parent) in enumerate(links):
                placed[number].add(key(row, parent))
        ordered.extend(ready)
        pending = waiting
    return ordered


def seeded_tables(path: Path, schema_steps: Sequence[SchemaStep]) -> set[str]:
    """Tables a brand-new Open ERP setup fills by itself (default roles, chart of accounts...)."""
    create_database_file(path)
    _run_steps(path, schema_steps)
    connection = connect_existing(path, mode="ro")
    try:
        return {table for table in table_names(connection) if _row_count(connection, table)}
    finally:
        connection.close()


def check_target_is_fresh(connection, seeded: set[str]) -> None:
    """Refuse a database holding anything but what a new Open ERP setup puts there itself."""
    tables = table_names(connection)
    if not tables:
        return
    if not has_suite_schema(connection):
        raise MoveRefused(
            f"The PostgreSQL database already holds {len(tables)} {'table' if len(tables) == 1 else 'tables'} "
            "that Open ERP did not create. Move into a new, empty database."
        )
    used = {table: count for table in sorted(tables - seeded) if (count := _row_count(connection, table))}
    if used:
        listed = ", ".join(f"{table} ({count} {'row' if count == 1 else 'rows'})" for table, count in list(used.items())[:6])
        more = f" and {len(used) - 6} more tables" if len(used) > 6 else ""
        raise MoveRefused(
            f"The PostgreSQL database already holds Open ERP records or server accounts: {listed}{more}. "
            "The move only goes into an empty database, so it never overwrites work. Move into a new "
            "database, before anyone signs in to the server."
        )


def _check_source(source: Path) -> SaveStamp | None:
    if not source.is_file():
        raise MoveRefused(f"There is no file at {source}.")
    try:
        connection = connect_existing(source, mode="ro", timeout=5)
    except (sqlite3.Error, DatabaseError) as error:
        raise MoveRefused(f"Could not open {source.name}: {error}") from error
    try:
        if not has_suite_schema(connection):
            raise MoveRefused(f"{source.name} is not an Open ERP database.")
        if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise MoveRefused(f"{source.name} is damaged. Move a recovery backup instead.")
    except sqlite3.Error as error:
        raise MoveRefused(f"{source.name} is not a readable Open ERP database: {error}") from error
    finally:
        connection.close()
    stale = check_stale(source)
    if stale is not None:
        raise MoveRefused(
            f"This copy of {source.name} is older than work saved on {stale.newer.machine or 'another computer'} "
            f"at {stale.newer.saved_text}. Let Google Drive finish syncing, or copy the newest file, then try again."
        )
    elsewhere = open_elsewhere(source)
    if elsewhere is not None:
        raise MoveRefused(
            f"{source.name} is open in Open ERP on {elsewhere.machine} (since {elsewhere.since_text}), so work "
            f"could still be added after the move. Close Open ERP there first. If it is already closed, "
            f"delete {in_use_path(source).name} next to the file."
        )
    return database_stamp(source)


def _private_copy(source: Path, copy: Path) -> None:
    original = connect_existing(source, mode="ro", timeout=5)
    try:
        duplicate = sqlite3.connect(copy)
        try:
            original.backup(duplicate)
        finally:
            duplicate.close()
    finally:
        original.close()


def _run_steps(path: Path, schema_steps: Sequence[SchemaStep]) -> None:
    try:
        with open_connection(path) as connection:
            for step in schema_steps:
                step(connection)
    except (sqlite3.Error, DatabaseError) as error:
        raise MoveRefused(f"Could not bring the copy up to this version's tables: {error}") from error


def _check_links(path: Path) -> None:
    connection = connect_existing(path, mode="ro")
    try:
        broken = Counter(row[0] for row in connection.execute("PRAGMA foreign_key_check"))
    finally:
        connection.close()
    if broken:
        raise MoveRefused(
            "Some records point at records that no longer exist: "
            + ", ".join(f"{table} ({count})" for table, count in sorted(broken.items()))
            + ". Restore a recovery backup without broken links first."
        )


def _workspace_id(connection) -> str:
    row = connection.execute("SELECT value FROM suite_metadata WHERE key = ?", (WORKSPACE_ID_KEY,)).fetchone()
    return str(row[0]) if row else ""


def lock_workspace(target: PostgreSQLConnection) -> None:
    # The same locks schema setup and every Open ERP write take, held until commit or rollback.
    target.execute(
        "SELECT pg_advisory_xact_lock(hashtext('open_erp.schema_setup'), "
        "hashtext(current_database() || ':' || current_schema()))"
    )
    begin_write(target)


def _copy(reader: sqlite3.Connection, target: PostgreSQLConnection, report: MoveReport, say) -> None:
    source_columns = {table: _sqlite_columns(reader, table) for table in table_names(reader)}
    existing = table_names(target)
    for table, statement in LEGACY_TABLES.items():
        if table in source_columns and table not in existing:
            target.execute(statement)
            report.legacy.append(f"table {table}")
    for (table, column), kind in LEGACY_COLUMNS.items():
        if column in source_columns.get(table, ()) and column not in table_columns(target, table):
            target.execute(f"ALTER TABLE {_quote(table)} ADD COLUMN {_quote(column)} {kind}")
            report.legacy.append(f"column {table}.{column}")
    target_columns = {table: table_columns(target, table) for table in table_names(target)}
    unknown = sorted(table for table in source_columns if table not in target_columns) + sorted(
        f"{table}.{column}" for table, columns in source_columns.items() if table in target_columns
        for column in columns if column not in target_columns[table]
    )
    if unknown:
        raise MoveRefused(
            "The file has tables or columns this version of Open ERP does not know: "
            + ", ".join(unknown[:8]) + ("..." if len(unknown) > 8 else "")
            + ". Update Open ERP on the server to the version the desktops use, then try again."
        )

    links = _links(target)
    order = copy_order(source_columns, ((child, parent) for child, _c, parent, _p in links))
    guarded = _tables_with_triggers(target)
    say(f"Copying {len(order)} tables")
    target.execute("TRUNCATE " + ", ".join(_quote(table) for table in order))
    # Rows go in parents first, so links checked at commit (a release's blanket order) can be
    # checked straight away. Pending checks would also stop the record guards switching back on.
    target.execute("SET CONSTRAINTS ALL IMMEDIATE")
    for table in order:
        columns = source_columns[table]
        names = ", ".join(_quote(column) for column in columns)
        rows = reader.execute(f"SELECT {names} FROM {_quote(table)}").fetchall()
        report.table_rows[table] = len(rows)
        if not rows:
            continue
        self_links = [(child, parent) for owner, child, referenced, parent in links if owner == referenced == table]
        if self_links:
            rows = parents_first(rows, columns, self_links)
        insert = f"INSERT INTO {_quote(table)} ({names}) VALUES ({', '.join('?' for _ in columns)})"
        # Guards such as "no lines on a posted journal entry" protect new work, not a faithful copy.
        # Link checks stay on.
        if table in guarded:
            target.execute(f"ALTER TABLE {_quote(table)} DISABLE TRIGGER USER")
        try:
            for start in range(0, len(rows), _BATCH_ROWS):
                target.executemany(insert, rows[start:start + _BATCH_ROWS])
        except sqlite3.Error as error:
            raise MoveRefused(f"PostgreSQL refused the {table} records: {error}") from error
        if table in guarded:
            target.execute(f"ALTER TABLE {_quote(table)} ENABLE TRIGGER USER")

    say("Checking every copied value")
    check_copied_values(reader, target, source_columns)
    paused = target.execute(
        "SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
        "WHERE NOT t.tgisinternal AND t.tgenabled = 'D' AND c.relnamespace = current_schema()::regnamespace"
    ).fetchone()[0]
    if paused:
        raise MoveRefused(f"{paused} record guards did not switch back on.")
    _reset_counters(target, report)


def check_copied_values(source: Connection, target: Connection, columns: dict[str, list[str]]) -> None:
    """Compare in either direction, including duplicates, without relying on physical row order."""
    changed = []
    for table, fields in columns.items():
        names = ", ".join(_quote(column) for column in fields)
        query = f"SELECT {names} FROM {_quote(table)}"
        original = Counter(map(_comparable, source.execute(query)))
        copied = Counter(map(_comparable, target.execute(query)))
        if copied != original:
            count = max((original - copied).total(), (copied - original).total())
            changed.append(f"{table} ({count})")
    if changed:
        raise MoveRefused("Some records changed on the way: " + ", ".join(changed) + ".")


def _reset_counters(target: PostgreSQLConnection, report: MoveReport) -> None:
    """Point every auto-numbered column past the highest copied ID."""
    counters = target.execute(
        "SELECT table_name, column_name, pg_get_serial_sequence(quote_ident(table_name), column_name) "
        "FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND pg_get_serial_sequence(quote_ident(table_name), column_name) IS NOT NULL "
        "ORDER BY table_name, column_name"
    ).fetchall()
    for table, column, sequence in counters:
        highest = target.execute(f"SELECT max({_quote(column)}) FROM {_quote(table)}").fetchone()[0]
        if highest is None or highest < 1:
            target.execute("SELECT setval(CAST(? AS regclass), 1, false)", (sequence,))
        else:
            target.execute("SELECT setval(CAST(? AS regclass), ?)", (sequence, highest))
            report.counters.append(f"{table}.{column} (next {highest + 1})")


def _links(target: PostgreSQLConnection) -> list[tuple[str, list[str], str, list[str]]]:
    rows = target.execute(
        "SELECT child.relname, "
        "ARRAY(SELECT a.attname::text FROM unnest(k.conkey) WITH ORDINALITY u(n, i) "
        "JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = u.n ORDER BY u.i), "
        "parent.relname, "
        "ARRAY(SELECT a.attname::text FROM unnest(k.confkey) WITH ORDINALITY u(n, i) "
        "JOIN pg_attribute a ON a.attrelid = k.confrelid AND a.attnum = u.n ORDER BY u.i) "
        "FROM pg_constraint k JOIN pg_class child ON child.oid = k.conrelid "
        "JOIN pg_class parent ON parent.oid = k.confrelid "
        "WHERE k.contype = 'f' AND k.connamespace = current_schema()::regnamespace"
    ).fetchall()
    return [(str(row[0]), list(row[1]), str(row[2]), list(row[3])) for row in rows]


def _tables_with_triggers(target: PostgreSQLConnection) -> set[str]:
    return {
        str(row[0]) for row in target.execute(
            "SELECT DISTINCT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "WHERE NOT t.tgisinternal AND c.relnamespace = current_schema()::regnamespace"
        ).fetchall()
    }


def _sqlite_columns(connection: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in connection.execute(f"PRAGMA table_info({_quote(table)})")]


def _row_count(connection, table: str) -> int:
    return int(connection.execute(f"SELECT count(*) FROM {_quote(table)}").fetchone()[0])


def _comparable(row: Iterable[object]) -> tuple[object, ...]:
    values = []
    for value in row:
        if isinstance(value, Decimal):
            value = float(value)
        elif isinstance(value, memoryview):
            value = bytes(value)
        values.append(value)
    return tuple(values)


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'
