"""Small DB-API compatibility layer for the PostgreSQL driver."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator, Sequence
from typing import Any

from . import commit_hooks


class HybridRow:
    """A row that behaves like ``sqlite3.Row``: integer and named access, iteration over values,
    ``keys()`` and ``dict(row)``, so shared code reads PostgreSQL and SQLite rows the same way."""

    __slots__ = ("_names", "_values", "_by_name")

    def __init__(self, names: Sequence[str], values: Sequence[Any]) -> None:
        self._names = tuple(names)
        self._values = tuple(values)
        self._by_name = dict(zip(self._names, self._values))

    def __getitem__(self, key: str | int) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return self._by_name[key]

    def __iter__(self) -> Iterator[Any]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def keys(self) -> list[str]:
        return list(self._names)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, HybridRow):
            return NotImplemented
        return self._names == other._names and self._values == other._values

    def __hash__(self) -> int:
        return hash((self._names, self._values))

    def __repr__(self) -> str:
        return f"HybridRow({self._by_name!r})"


def _raise_mapped_driver_error(error: Exception) -> None:
    if error.__class__.__module__.startswith("psycopg"):
        raise sqlite_error(error) from error
    raise error


def hybrid_row_factory(cursor):
    if cursor.description is None:
        return lambda values: values
    names = tuple(column.name for column in cursor.description)

    def make_row(values):
        return HybridRow(names, values)

    return make_row


_TABLE_DDL = re.compile(r"(?:\s+|--[^\n]*(?:\n|$)|/\*.*?\*/)*(?:CREATE|ALTER)\s+TABLE\b", re.IGNORECASE | re.DOTALL)


def qmark_to_pyformat(statement: str, *, widen_real: bool = False) -> str:
    """Translate DB-API ``?`` placeholders outside SQL literals and comments.

    With ``widen_real``, the SQLite ``REAL`` column type becomes ``DOUBLE PRECISION``: PostgreSQL's
    ``REAL`` is only 4 bytes and would round prices that SQLite stores exactly (ADR 0023).
    """
    output: list[str] = []
    index = 0
    length = len(statement)
    state = "normal"
    dollar_tag = ""

    while index < length:
        char = statement[index]
        next_char = statement[index + 1] if index + 1 < length else ""

        if char == "%":
            output.extend(("%", "%"))
            index += 1
            continue

        if state == "normal":
            if char == "'":
                state = "single"
                output.append(char)
            elif char == '"':
                state = "double"
                output.append(char)
            elif char == "-" and next_char == "-":
                state = "line_comment"
                output.extend((char, next_char))
                index += 1
            elif char == "/" and next_char == "*":
                state = "block_comment"
                output.extend((char, next_char))
                index += 1
            elif char == "$":
                end = statement.find("$", index + 1)
                tag = statement[index:end + 1] if end >= 0 else ""
                if tag and (tag == "$$" or re.fullmatch(r"\$[A-Za-z_][A-Za-z0-9_]*\$", tag)):
                    state = "dollar"
                    dollar_tag = tag
                    output.append(tag)
                    index = end
                else:
                    output.append(char)
            elif char == "?" and next_char not in ("|", "&"):
                output.append("%s")
            elif char.isalpha() or char == "_":
                end = index + 1
                while end < length and (statement[end].isalnum() or statement[end] in "_$"):
                    end += 1
                word = statement[index:end]
                output.append("DOUBLE PRECISION" if widen_real and word.upper() == "REAL" else word)
                index = end - 1
            else:
                output.append(char)
        elif state == "single":
            output.append(char)
            if char == "'" and next_char == "'":
                output.append(next_char)
                index += 1
            elif char == "'":
                state = "normal"
        elif state == "double":
            output.append(char)
            if char == '"' and next_char == '"':
                output.append(next_char)
                index += 1
            elif char == '"':
                state = "normal"
        elif state == "line_comment":
            output.append(char)
            if char in "\r\n":
                state = "normal"
        elif state == "block_comment":
            if char == "*" and next_char == "/":
                output.extend((char, next_char))
                index += 1
                state = "normal"
            else:
                output.append(char)
        else:
            if statement.startswith(dollar_tag, index):
                output.append(dollar_tag)
                index += len(dollar_tag) - 1
                state = "normal"
            else:
                output.append(char)

        index += 1

    return "".join(output)


def sqlite_error(error: Exception) -> sqlite3.Error:
    """Map psycopg exceptions into the existing application's SQLite catch contract."""
    sqlstate = getattr(error, "sqlstate", None)
    message = str(error)
    if error.__class__.__name__ == "OperationalError":
        return sqlite3.OperationalError(message)
    if sqlstate and sqlstate.startswith("23"):
        return sqlite3.IntegrityError(message)
    if sqlstate and sqlstate.startswith("22"):
        return sqlite3.DataError(message)
    if sqlstate and (sqlstate.startswith("08") or sqlstate.startswith("40")):
        return sqlite3.OperationalError(message)
    return sqlite3.DatabaseError(message)


class PostgreSQLCursor:
    def __init__(self, cursor) -> None:
        self._cursor = cursor

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    def fetchone(self):
        try:
            return self._cursor.fetchone()
        except Exception as error:
            _raise_mapped_driver_error(error)

    def fetchall(self):
        try:
            return self._cursor.fetchall()
        except Exception as error:
            _raise_mapped_driver_error(error)

    def fetchmany(self, size: int | None = None):
        try:
            return self._cursor.fetchmany(size) if size is not None else self._cursor.fetchmany()
        except Exception as error:
            _raise_mapped_driver_error(error)

    def __iter__(self):
        try:
            for row in self._cursor:
                yield row
        except Exception as error:
            _raise_mapped_driver_error(error)


class PostgreSQLConnection:
    """Adapt psycopg's execution/row behavior used by current persistence modules."""

    def __init__(self, connection) -> None:
        self._connection = connection
        self._total_changes = 0
        self._committed_changes = 0

    @property
    def total_changes(self) -> int:
        return self._total_changes

    @property
    def in_transaction(self) -> bool:
        return not self._connection.autocommit and self._connection.info.transaction_status != 0

    def execute(self, statement: str, parameters: Sequence[Any] = ()) -> PostgreSQLCursor:
        try:
            cursor = self._connection.execute(
                qmark_to_pyformat(statement, widen_real=_TABLE_DDL.match(statement) is not None), parameters,
            )
            if cursor.rowcount > 0 and re.match(
                r"^(?:INSERT|UPDATE|DELETE|MERGE)\b",
                getattr(cursor, "statusmessage", "") or "",
            ):
                self._total_changes += cursor.rowcount
            return PostgreSQLCursor(cursor)
        except Exception as error:
            _raise_mapped_driver_error(error)

    def executemany(self, statement: str, parameters: Sequence[Sequence[Any]]) -> PostgreSQLCursor:
        try:
            cursor = self._connection.cursor()
            cursor.executemany(qmark_to_pyformat(statement), parameters)
            if cursor.rowcount > 0 and re.match(
                r"^(?:INSERT|UPDATE|DELETE|MERGE)\b",
                getattr(cursor, "statusmessage", "") or "",
            ):
                self._total_changes += cursor.rowcount
            return PostgreSQLCursor(cursor)
        except Exception as error:
            _raise_mapped_driver_error(error)

    def _before_commit(self) -> None:
        if self._total_changes > self._committed_changes:
            commit_hooks.before_commit(self)

    def commit(self) -> None:
        self._before_commit()
        try:
            self._connection.commit()
        except Exception as error:
            _raise_mapped_driver_error(error)
        self._committed_changes = self._total_changes

    def rollback(self) -> None:
        try:
            self._connection.rollback()
        except Exception as error:
            _raise_mapped_driver_error(error)
        self._committed_changes = self._total_changes

    def close(self) -> None:
        try:
            self._connection.close()
        except Exception as error:
            _raise_mapped_driver_error(error)

    def __enter__(self) -> PostgreSQLConnection:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        hook_error = None
        if exc_type is None:
            try:
                self._before_commit()
            except BaseException as error:
                # psycopg's exit commits on success; passing the hook's failure makes it roll back instead.
                hook_error = error
                exc_type, exc_value, traceback = type(error), error, error.__traceback__
        try:
            self._connection.__exit__(exc_type, exc_value, traceback)
        except Exception as error:
            _raise_mapped_driver_error(error)
        if hook_error is not None:
            raise hook_error
        return False


def connect_postgresql(target, password: str | None) -> PostgreSQLConnection:
    """Connect to a PostgreSQL target without ever embedding its password in a DSN.

    Peer targets pass ``None``: PostgreSQL identifies the operating-system account instead.
    """
    try:
        import psycopg
    except ImportError as error:
        raise RuntimeError("PostgreSQL support is not installed.") from error

    credentials = {} if password is None else {"password": password}
    try:
        connection = psycopg.connect(
            host=target.host,
            port=target.port,
            dbname=target.database,
            user=target.username,
            **credentials,
            sslmode=target.sslmode,
            row_factory=hybrid_row_factory,
        )
    except psycopg.Error as error:
        raise sqlite_error(error) from error
    return PostgreSQLConnection(connection)
