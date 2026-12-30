"""Shared SQLite database selection, schema, connection, backup, and export helpers."""

from __future__ import annotations

import functools
import json
import logging
import os
import sqlite3
import threading
from contextlib import AbstractContextManager, closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable, Iterator
from urllib.parse import quote
from uuid import UUID, uuid4

from . import commit_hooks
from .database_adapter import PostgreSQLConnection, connect_postgresql
from .database_targets import PostgreSQLCredentialStore, PostgreSQLTarget

class DatabaseError(RuntimeError):
    """An Open ERP database operation failed."""


class RetiredWorkspace(DatabaseError):
    """The old desktop copy must not be opened or recreated after cutover."""


class StaleRecordError(ValueError):
    """A record changed after the current editor loaded it."""


logger = logging.getLogger(__name__)

# Shared names for the connection type and its error, so modules can annotate and catch without
# importing a driver directly. PostgreSQL exceptions are adapted to the same catch contract.
Connection = sqlite3.Connection | PostgreSQLConnection
DatabaseDriverError = sqlite3.Error


# suite_metadata keys identifying this database's document root (see document_store).
DOCUMENT_ROOT_ID_KEY = "document_root_id"
DOCUMENT_ROOT_NAME_KEY = "document_root_name"
# suite_metadata key holding the latest save stamp (see sync_guard).
SAVE_STAMP_KEY = "save_stamp"
WORKSPACE_ID_KEY = "workspace_id"
RETIRED_SUFFIX = ".open-erp-retired"


def retirement_marker(path: Path) -> Path:
    return path.with_name(path.name + RETIRED_SUFFIX + ".json")


def require_active_workspace(path: Path) -> None:
    """A small marker can reach a synced PC before the database rename does."""
    if not path.name:
        return
    if not path.name.casefold().endswith((RETIRED_SUFFIX, RETIRED_SUFFIX + ".json")):
        try:
            retirement_marker(path).lstat()
        except FileNotFoundError:
            return
        except OSError as error:
            raise DatabaseError(f"Cannot check whether this workspace was retired: {error}") from error
    raise RetiredWorkspace(
        "This desktop workspace was retired after the move to the server. "
        "Choose Private Server instead. Do not restore or create a database here."
    )


def get_config_dir() -> Path:
    """Per-user preferences folder (database list, document folder locations, theme, logs)."""
    app_data = os.environ.get("APPDATA")
    path = Path(app_data) / "Open ERP" if app_data else Path.home() / ".config" / "open-erp"
    path.mkdir(parents=True, exist_ok=True)
    return path


class DatabaseRegistry:
    """Per-user recent database list, stored separately from the chosen database."""

    def __init__(self, settings_path: Path | None = None) -> None:
        self.settings_path = Path(settings_path) if settings_path else get_config_dir() / "databases.json"

    def load(self) -> dict[str, object]:
        if not self.settings_path.exists():
            return {"default": None, "databases": []}
        try:
            # utf-8-sig tolerates a BOM written by external editors (e.g. PowerShell).
            settings = json.loads(self.settings_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as error:
            raise DatabaseError(f"Could not read saved database list: {error}") from error
        if not isinstance(settings, dict):
            raise DatabaseError("Saved database preferences must contain a JSON object.")
        default = settings.get("default")
        databases = settings.get("databases", [])
        if default is not None and not isinstance(default, str):
            raise DatabaseError("Saved database preferences contain an invalid default path.")
        if not isinstance(databases, list) or not all(isinstance(item, str) for item in databases):
            raise DatabaseError("Saved database preferences contain an invalid database list.")
        result: dict[str, object] = {"default": default, "databases": databases}
        if "workspace_ids" in settings:
            workspace_ids = settings["workspace_ids"]
            if not isinstance(workspace_ids, dict) or not all(
                isinstance(path, str) and isinstance(identity, str)
                for path, identity in workspace_ids.items()
            ):
                raise DatabaseError("Saved workspace preferences contain invalid identities.")
            try:
                result["workspace_ids"] = {
                    path: str(UUID(identity)) for path, identity in workspace_ids.items()
                }
            except ValueError as error:
                raise DatabaseError("Saved workspace preferences contain an invalid identity.") from error
        if "servers" in settings:
            servers = settings["servers"]
            if not isinstance(servers, list) or not all(isinstance(item, dict) for item in servers):
                raise DatabaseError("Saved database preferences contain an invalid server list.")
            try:
                for server in servers:
                    if "password" in server or "dsn" in server:
                        raise ValueError("server passwords and DSNs must not be stored in JSON")
                    credential_id = server.get("credential_id")
                    if not isinstance(credential_id, str) or not credential_id.startswith("postgresql:"):
                        raise ValueError("server entry has an invalid credential reference")
                    PostgreSQLTarget.from_dict(server)
            except (KeyError, TypeError, ValueError) as error:
                raise DatabaseError(f"Saved database preferences contain an invalid server: {error}") from error
            result["servers"] = servers
        return result

    def remember(
        self,
        path: str | Path,
        *,
        workspace_id: str | None = None,
        replace_paths: tuple[str | Path, ...] = (),
    ) -> None:
        database_path = str(Path(path).expanduser().resolve())
        replaced_paths = {
            str(Path(replaced).expanduser().resolve()) for replaced in replace_paths
        }
        settings = self.load()
        databases = settings["databases"]
        assert isinstance(databases, list)
        databases = [
            item for item in databases
            if Path(item) != Path(database_path)
            and str(Path(item).expanduser().resolve()) not in replaced_paths
        ]
        databases.insert(0, database_path)
        updated: dict[str, object] = {"default": database_path, "databases": databases[:20]}
        workspace_ids = settings.get("workspace_ids", {})
        assert isinstance(workspace_ids, dict)
        for replaced in replaced_paths:
            workspace_ids.pop(replaced, None)
        if workspace_id is not None:
            try:
                workspace_ids[database_path] = str(UUID(workspace_id))
            except ValueError as error:
                raise DatabaseError("The saved workspace identity is invalid.") from error
        retained = {path: identity for path, identity in workspace_ids.items() if path in databases[:20]}
        if retained:
            updated["workspace_ids"] = retained
        if "servers" in settings:
            updated["servers"] = settings["servers"]
        self._save(updated)

    def matching_workspace_ids(self, path: str | Path, workspace_id: str) -> list[str]:
        current = Path(path).expanduser().resolve()
        settings = self.load()
        workspace_ids = settings.get("workspace_ids", {})
        assert isinstance(workspace_ids, dict)
        return [
            saved_path for saved_path, saved_id in workspace_ids.items()
            if saved_id == workspace_id and Path(saved_path).expanduser().resolve() != current
        ]

    def forget(self, path: str | Path) -> None:
        database_path = str(Path(path).expanduser().resolve())
        settings = self.load()
        databases = settings["databases"]
        assert isinstance(databases, list)
        databases = [item for item in databases if Path(item) != Path(database_path)]
        default = settings["default"]
        if default == database_path:
            servers = settings.get("servers", [])
            assert isinstance(servers, list)
            default = databases[0] if databases else (
                servers[0].get("credential_id") if servers else None
            )
        updated = {"default": default, "databases": databases}
        workspace_ids = settings.get("workspace_ids", {})
        assert isinstance(workspace_ids, dict)
        retained = {path: identity for path, identity in workspace_ids.items() if path in databases}
        if retained:
            updated["workspace_ids"] = retained
        if "servers" in settings:
            updated["servers"] = settings["servers"]
        self._save(updated)

    def remember_server(self, target: PostgreSQLTarget) -> None:
        settings = self.load()
        servers = settings.get("servers", [])
        assert isinstance(servers, list)
        entry = target.to_dict()
        servers = [item for item in servers if item.get("credential_id") != target.id]
        servers.insert(0, entry)
        settings["default"] = target.id
        settings["servers"] = servers[:20]
        self._save(settings)

    def forget_server(self, target: PostgreSQLTarget) -> None:
        settings = self.load()
        servers = settings.get("servers", [])
        assert isinstance(servers, list)
        servers = [item for item in servers if item.get("credential_id") != target.id]
        default = settings["default"]
        if default == target.id:
            databases = settings["databases"]
            assert isinstance(databases, list)
            default = databases[0] if databases else (
                servers[0].get("credential_id") if servers else None
            )
        settings["default"] = default
        settings["servers"] = servers
        if target.uses_password:
            PostgreSQLCredentialStore().delete(target.credential_id)
        self._save(settings)

    def _save(self, settings: dict[str, object]) -> None:
        try:
            self.settings_path.parent.mkdir(parents=True, exist_ok=True)
            self.settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
        except OSError as error:
            raise DatabaseError(f"Could not save database preferences: {error}") from error


DatabaseTarget = Path | PostgreSQLTarget
_database_path: DatabaseTarget | None = None


def configure_database(path: str | Path | PostgreSQLTarget | None) -> DatabaseTarget | None:
    """Set the suite-wide SQLite file or PostgreSQL target for this process."""
    global _database_path
    if isinstance(path, PostgreSQLTarget):
        _database_path = path
    else:
        _database_path = Path(path).expanduser().resolve() if path is not None else None
    reset_schema_cache()
    return _database_path


def get_database_target() -> DatabaseTarget:
    if _database_path is not None:
        return _database_path
    configured = os.environ.get("OPEN_ERP_DATABASE_PATH")
    if configured and configured.strip():
        return Path(configured).expanduser().resolve()
    settings = DatabaseRegistry().load()
    default = settings["default"]
    if isinstance(default, str):
        if default.startswith("postgresql:"):
            servers = settings.get("servers", [])
            assert isinstance(servers, list)
            for server in servers:
                if server.get("credential_id") == default:
                    assert isinstance(server, dict)
                    return PostgreSQLTarget.from_dict(server)
            raise DatabaseError("The selected PostgreSQL connection is missing from saved preferences.")
        return Path(default).expanduser().resolve()
    raise DatabaseError("No Open ERP database is selected. Start Open ERP and choose a database.")


def get_database_path() -> Path:
    """Return the selected SQLite file path; PostgreSQL targets have no local file path."""
    target = get_database_target()
    if isinstance(target, PostgreSQLTarget):
        raise DatabaseError("The selected database is PostgreSQL and has no local database file path.")
    return target


def database_backend(path: str | Path | PostgreSQLTarget | None = None) -> str:
    """Which database engine is in use: ``"sqlite"`` or ``"postgresql"``.

    Backend-aware features should use this instead of inferring the engine from a path or
    connection string.
    """
    target = path if path is not None else _database_path
    if target is None:
        try:
            target = get_database_target()
        except DatabaseError:
            return "sqlite"
    return "postgresql" if isinstance(target, PostgreSQLTarget) else "sqlite"


def existing_database_uri(path: str | Path, mode: str = "rw") -> str:
    """SQLite URI that refuses to create a missing file (a plain connect would make an empty one)."""
    text = str(Path(path)).replace("\\", "/")
    if text.startswith("//"):
        text = "//" + text  # UNC share: keep the URI authority empty
    return f"file:{quote(text, safe='/:')}?mode={mode}"


class _HookedSQLiteConnection(sqlite3.Connection):
    """SQLite connection that runs the request's commit hook (see commit_hooks) before saving changes."""

    _committed_changes = 0

    def commit(self) -> None:
        if self.in_transaction and self.total_changes > self._committed_changes:
            commit_hooks.before_commit(self)
        super().commit()
        self._committed_changes = self.total_changes

    def rollback(self) -> None:
        super().rollback()
        self._committed_changes = self.total_changes

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        # The built-in context manager commits in C, which would skip the hook.
        if exc_type is None:
            try:
                self.commit()
            except BaseException:
                self.rollback()
                raise
        else:
            self.rollback()
        return False


def connect_existing(path: str | Path, *, timeout: float = 30, mode: str = "rw") -> sqlite3.Connection:
    require_active_workspace(Path(path))
    try:
        return sqlite3.connect(
            existing_database_uri(path, mode), timeout=timeout, uri=True, factory=_HookedSQLiteConnection,
        )
    except sqlite3.OperationalError as error:
        if not Path(path).is_file():
            raise DatabaseError(f"Open ERP database file does not exist: {path}") from error
        raise


def database_signature(path: str | Path | PostgreSQLTarget | None = None) -> tuple[object, ...] | None:
    """Cheap value that changes whenever any connection commits a write, or None if unknown.

    Reads SQLite's file change counter (header bytes 24-27, bumped on every committed write in
    rollback-journal mode) plus the file's stat. A WAL database does not bump the counter, so
    then the answer is None and callers should simply reload.
    """
    from . import desktop_api

    if path is None and desktop_api.current() is not None:
        return None
    try:
        if isinstance(path, PostgreSQLTarget) or (
            path is None and isinstance(_database_path, PostgreSQLTarget)
        ):
            return None
        database_path = Path(path).expanduser().resolve() if path else get_database_path()
        if Path(f"{database_path}-wal").exists():
            return None
        status = os.stat(database_path)
        with open(database_path, "rb") as handle:
            header = handle.read(28)
    except (OSError, DatabaseError):
        return None
    if len(header) < 28:
        return None
    return (os.path.normcase(str(database_path)), status.st_ino, status.st_size, status.st_mtime_ns, header[24:28])


@contextmanager
def open_connection(
    path: str | Path | PostgreSQLTarget | None = None,
) -> Iterator[sqlite3.Connection | PostgreSQLConnection]:
    target = path if isinstance(path, PostgreSQLTarget) else (
        Path(path).expanduser().resolve() if path is not None else get_database_target()
    )
    if isinstance(target, PostgreSQLTarget):
        password = None
        if target.uses_password:
            password = PostgreSQLCredentialStore().load(target.credential_id)
            if password is None:
                raise DatabaseError(
                    "The PostgreSQL password is not available in the operating-system credential vault. "
                    "Reconnect and enter the password again."
                )
        connection = connect_postgresql(target, password)
        try:
            yield connection
            connection.commit()
        except sqlite3.Error:
            connection.rollback()
            raise
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
        return

    database_path = target
    connection: sqlite3.Connection | None = None
    try:
        connection = connect_existing(database_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        yield connection
        connection.commit()
    except sqlite3.Error as error:
        if connection is not None:
            connection.rollback()
        raise DatabaseError(str(error)) from error
    finally:
        if connection is not None:
            connection.close()


# Backend-neutral introspection and transaction helpers. Modules call these instead of
# querying sqlite_master / PRAGMA table_info or issuing BEGIN IMMEDIATE themselves, so the
# PostgreSQL backend (ADR 0023) only has to implement these four functions.

def table_exists(connection: Connection, name: str) -> bool:
    """Whether a table called ``name`` exists in the connected database."""
    if isinstance(connection, PostgreSQLConnection):
        return connection.execute(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_name = ?",
            (name,),
        ).fetchone() is not None
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def table_names(connection: Connection) -> set[str]:
    """Names of all user tables (the engine's internal tables are excluded)."""
    if isinstance(connection, PostgreSQLConnection):
        return {
            row[0]
            for row in connection.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'"
            )
        }
    return {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }


def table_columns(connection: Connection, table: str) -> set[str]:
    """Column names of ``table``; empty when the table does not exist."""
    if isinstance(connection, PostgreSQLConnection):
        return {
            row[0]
            for row in connection.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = ?",
                (table,),
            )
        }
    quoted = table.replace('"', '""')
    return {row[1] for row in connection.execute(f'PRAGMA table_info("{quoted}")')}


def begin_write(connection: Connection) -> None:
    """Start a transaction that takes the write lock now, so concurrent writers wait up front
    instead of failing midway (SQLite: ``BEGIN IMMEDIATE``).

    PostgreSQL gets the same one-writer-at-a-time rule from a transaction-scoped advisory lock
    per database and schema, released by the caller's commit or rollback."""
    if isinstance(connection, PostgreSQLConnection):
        connection.execute(
            "SELECT pg_advisory_xact_lock("
            "hashtext('open_erp.write'), "
            "hashtext(current_database() || ':' || current_schema()))"
        )
    else:
        connection.execute("BEGIN IMMEDIATE")


def stamp_after(previous: str | None, now: datetime) -> str:
    """UTC ISO timestamp for a write: ``now``, or one microsecond after ``previous`` if the clock
    has not passed it.

    Saves within one clock tick would otherwise share a stamp, so a stale-save version check or
    a newest-first sort could not tell them apart. Read ``previous`` inside the write transaction."""
    stamp = now.astimezone(timezone.utc)
    if previous:
        try:
            earlier = datetime.fromisoformat(previous)
        except ValueError:
            return stamp.isoformat()
        if earlier.tzinfo is None:
            earlier = earlier.replace(tzinfo=timezone.utc)
        stamp = max(stamp, earlier.astimezone(timezone.utc) + timedelta(microseconds=1))
    return stamp.isoformat()


# Schema setup runs on almost every store call. Each setup function runs once per process for a
# given database file and schema state, then is skipped, so reads stay reads. The key includes
# the file identity (catches a restored or replaced file), SQLite's schema cookie (bumped by any
# DDL from any connection) and the recorded module versions, so a schema change anywhere, or an
# older client lowering a version, triggers a fresh check.
_ready_schemas: set[tuple[object, ...]] = set()
_pending_schemas: dict[int, set[tuple[object, ...]]] = {}
_schema_lock = threading.Lock()


def _schema_identity(connection: Connection) -> tuple[object, ...] | None:
    if isinstance(connection, PostgreSQLConnection):
        row = connection.execute(
            "SELECT current_database(), current_schema()"
        ).fetchone()
        if row is None or row[1] is None:
            return None
        signature = connection.execute(
            """
            SELECT md5(COALESCE(string_agg(
                table_name || '.' || column_name || ':' || data_type || ':' || is_nullable,
                ',' ORDER BY table_name, ordinal_position
            ), ''))
            FROM information_schema.columns
            WHERE table_schema = current_schema()
            """
        ).fetchone()[0]
        versions = None
        if table_exists(connection, "schema_migrations"):
            versions = connection.execute(
                "SELECT string_agg(module || '=' || version, ',' ORDER BY module) "
                "FROM schema_migrations"
            ).fetchone()[0]
        return ("postgresql", row[0], row[1], signature, versions)

    row = connection.execute("PRAGMA database_list").fetchone()
    file_name = row[2] if row is not None else ""
    if not file_name:
        return None
    try:
        status = os.stat(file_name)
    except OSError:
        return None
    cookie = connection.execute("PRAGMA schema_version").fetchone()[0]
    try:
        # An older client on another PC rewrites these rows with its own lower versions.
        versions = connection.execute(
            "SELECT group_concat(entry, ',') FROM "
            "(SELECT module || '=' || version AS entry FROM schema_migrations ORDER BY module)"
        ).fetchone()[0]
    except sqlite3.OperationalError:
        versions = None
    return (os.path.normcase(file_name), status.st_dev, status.st_ino, cookie, versions)


def reset_schema_cache() -> None:
    """Forget completed schema setup, e.g. after a database file was restored in place."""
    with _schema_lock:
        _ready_schemas.clear()


def schema_setup(function: Callable[..., None]) -> Callable[..., None]:
    """Run a schema setup function atomically, and only until it has succeeded for this database.

    The outermost setup call holds one ``BEGIN IMMEDIATE`` transaction, so a migration applies
    completely or not at all, and two PCs cannot race through the same ALTER TABLE. Nested setup
    calls join it. When the caller already has a transaction open, setup joins that one instead.
    """
    name = f"{function.__module__}.{function.__qualname__}"

    @functools.wraps(function)
    def wrapper(connection: Connection, *args: object, **kwargs: object) -> None:
        key = (name, args, tuple(sorted(kwargs.items())))
        caller_transaction = connection.in_transaction
        identity = _schema_identity(connection)
        if identity is not None and (identity, key) in _ready_schemas:
            if not caller_transaction and connection.in_transaction:
                connection.commit()
            return
        pending = _pending_schemas.get(id(connection))
        if pending is not None:
            function(connection, *args, **kwargs)
            pending.add(key)
            return
        if caller_transaction:
            # The caller owns the transaction and may roll it back, so only a run that changed
            # nothing (the schema was already complete) can be remembered.
            changes = connection.total_changes
            function(connection, *args, **kwargs)
            after = _schema_identity(connection)
            if after is not None and after == identity and connection.total_changes == changes:
                with _schema_lock:
                    _ready_schemas.add((identity, key))
            return
        pending = _pending_schemas[id(connection)] = {key}
        try:
            if isinstance(connection, PostgreSQLConnection):
                connection.execute(
                    "SELECT pg_advisory_xact_lock("
                    "hashtext('open_erp.schema_setup'), "
                    "hashtext(current_database() || ':' || current_schema()))"
                )
            else:
                connection.execute("BEGIN IMMEDIATE")
            function(connection, *args, **kwargs)
            connection.commit()
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            _pending_schemas.pop(id(connection), None)
        identity = _schema_identity(connection)
        if identity is not None:
            with _schema_lock:
                _ready_schemas.update((identity, done) for done in pending)
        if connection.in_transaction:
            connection.commit()

    return wrapper


def run_script(connection: Connection, script: str) -> None:
    """Execute SQL statements one at a time.

    ``executescript()`` commits any open transaction first, which would break atomic migrations.
    """
    statement = ""
    for part in script.split(";"):
        statement += part + ";"
        if sqlite3.complete_statement(statement):
            if _has_sql(statement):
                connection.execute(statement)
            statement = ""
    if _has_sql(statement.removesuffix(";")):
        raise DatabaseError(f"Incomplete SQL statement in schema script: {statement.strip()[:80]}")


def _has_sql(text: str) -> bool:
    code = "\n".join(line.split("--", 1)[0] for line in text.splitlines())
    return bool(code.strip().strip(";").strip())


def record_schema_version(connection: Connection, module: str, version: int) -> None:
    """Record a module's schema version, writing only when it actually changes.

    Never lowers it: an older Open ERP stops with a clear message instead of using tables that a newer
    version has already upgraded."""
    row = connection.execute("SELECT version FROM schema_migrations WHERE module = ?", (module,)).fetchone()
    if row is not None and row[0] == version:
        return
    if row is not None and row[0] > version:
        raise DatabaseError(
            f"This database was upgraded by a newer version of Open ERP ({module} version {row[0]}; this "
            f"version supports {version}). Update Open ERP on this PC, or restore the backup taken before the "
            "upgrade."
        )
    connection.execute(
        """
        INSERT INTO schema_migrations (module, version, applied_at) VALUES (?, ?, ?)
        ON CONFLICT(module) DO UPDATE SET version = excluded.version, applied_at = excluded.applied_at
        """,
        (module, version, datetime.now(timezone.utc).isoformat()),
    )


@schema_setup
def initialize_database(connection: Connection) -> None:
    """Install/update the suite metadata schema; module schemas migrate independently."""
    if isinstance(connection, PostgreSQLConnection):
        version_row = None
        if table_exists(connection, "schema_migrations"):
            version_row = connection.execute(
                "SELECT version FROM schema_migrations WHERE module='suite'"
            ).fetchone()
        version = int(version_row[0]) if version_row is not None else 0
        _widen_postgresql_real_columns(connection)
    else:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if version > 1:
        raise DatabaseError(
            f"This database schema version ({version}) is newer than this application supports."
        )
    if version == 1 and has_suite_schema(connection) and table_exists(connection, "schema_migrations"):
        ensure_workspace_id(connection)
        return
    run_script(
        connection,
        """
        CREATE TABLE IF NOT EXISTS suite_metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        INSERT INTO suite_metadata (key, value) VALUES ('database_type', 'open_erp') ON CONFLICT DO NOTHING;
        INSERT INTO suite_metadata (key, value) VALUES ('created_at', CURRENT_TIMESTAMP) ON CONFLICT DO NOTHING;
        CREATE TABLE IF NOT EXISTS schema_migrations (
            module TEXT PRIMARY KEY,
            version INTEGER NOT NULL,
            applied_at TEXT NOT NULL
        );
        """,
    )
    if isinstance(connection, PostgreSQLConnection):
        record_schema_version(connection, "suite", 1)
    elif version != 1:
        connection.execute("PRAGMA user_version = 1")
    ensure_workspace_id(connection)


def ensure_workspace_id(connection: Connection) -> str:
    """Create the stable identity for this database once, then return it."""
    row = connection.execute(
        "SELECT value FROM suite_metadata WHERE key = ?", (WORKSPACE_ID_KEY,),
    ).fetchone()
    if row is None:
        candidate = str(uuid4())
        connection.execute(
            "INSERT INTO suite_metadata (key, value) VALUES (?, ?) ON CONFLICT(key) DO NOTHING",
            (WORKSPACE_ID_KEY, candidate),
        )
        row = connection.execute(
            "SELECT value FROM suite_metadata WHERE key = ?", (WORKSPACE_ID_KEY,),
        ).fetchone()
    if row is None:
        raise DatabaseError("Could not establish the Open ERP workspace identity.")
    try:
        return str(UUID(str(row[0])))
    except ValueError as error:
        raise DatabaseError("The Open ERP workspace identity is invalid.") from error


def assign_new_workspace_id(connection: Connection) -> str:
    """Assign a fresh identity when the user explicitly creates an independent copy."""
    workspace_id = str(uuid4())
    begin_write(connection)
    cursor = connection.execute(
        "UPDATE suite_metadata SET value = ? WHERE key = ?", (workspace_id, WORKSPACE_ID_KEY),
    )
    if cursor.rowcount != 1:
        raise DatabaseError("Could not assign an identity to the Open ERP workspace copy.")
    return workspace_id


def _widen_postgresql_real_columns(connection: PostgreSQLConnection) -> None:
    """Convert 4-byte ``real`` columns made before REAL was mapped to DOUBLE PRECISION.

    Values go through their text form so a stored ``12.345`` stays ``12.345`` rather than
    gaining the float4 binary error (``12.345000267...``).
    """
    columns = connection.execute(
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND data_type = 'real' ORDER BY table_name, column_name"
    ).fetchall()
    for table, column in ((row[0], row[1]) for row in columns):
        quoted_table = '"' + table.replace('"', '""') + '"'
        quoted_column = '"' + column.replace('"', '""') + '"'
        connection.execute(
            f"ALTER TABLE {quoted_table} ALTER COLUMN {quoted_column} "
            f"TYPE DOUBLE PRECISION USING {quoted_column}::text::double precision"
        )


def has_suite_schema(connection: Connection) -> bool:
    if not table_exists(connection, "suite_metadata"):
        return False
    record = connection.execute(
        "SELECT value FROM suite_metadata WHERE key='database_type'"
    ).fetchone()
    return record is not None and record[0] == "open_erp"


def create_database_file(path: str | Path) -> Path:
    database_path = Path(path).expanduser().resolve()
    require_active_workspace(database_path)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with database_path.open("xb"):
            pass
    except FileExistsError:
        raise FileExistsError(f"Database file already exists: {database_path}") from None
    try:
        connection = sqlite3.connect(database_path)
        try:
            initialize_database(connection)
            connection.commit()
        finally:
            connection.close()
    except (OSError, sqlite3.Error, DatabaseError) as error:
        database_path.unlink(missing_ok=True)
        raise DatabaseError(f"Could not create Open ERP database: {error}") from error
    return database_path


SnapshotPublication = Callable[[str], AbstractContextManager[None]]


def publish_snapshot(staged: Path, destination: Path, publication: SnapshotPublication | None) -> None:
    """Publish a staged backup and withdraw it if the accompanying transaction fails."""
    published = committed = False
    try:
        with publication(destination.name) if publication is not None else nullcontext():
            if destination.exists() or destination.is_symlink():
                raise FileExistsError(f"A snapshot already exists: {destination}")
            staged.rename(destination)
            published = True
        committed = True
    finally:
        if published and not committed:
            try:
                destination.rename(staged)
            except OSError as error:
                logger.exception("Could not withdraw failed snapshot publication: %s", destination)
                raise DatabaseError("Snapshot publication failed; check the host backup folder.") from error


def create_recovery_snapshot(
    path: str | Path | None = None, *, publication: SnapshotPublication | None = None,
) -> Path:
    """Create a consistent database backup and JSON exports beside the selected database.

    After the local snapshot is written, the saved backup policy mirrors it to any
    configured second-drive/offsite folders and prunes expired snapshots from every
    location. Mirror and prune problems are logged, never raised - a backup must not
    fail because an optional copy is offline.
    """
    database_path = Path(path).expanduser().resolve() if path else get_database_path()
    if not database_path.is_file():
        raise DatabaseError(f"Open ERP database file does not exist: {database_path}")
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    snapshot_dir = database_path.parent / f"{database_path.stem}_backups" / timestamp
    try:
        snapshot_dir.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".staging-", dir=snapshot_dir.parent) as staging:
            staged = Path(staging)
            target_path = staged / database_path.name
            with closing(connect_existing(database_path)) as source, closing(sqlite3.connect(target_path)) as target:
                source.backup(target)
                result = target.execute("PRAGMA integrity_check").fetchone()
                if result is None or result[0] != "ok":
                    raise DatabaseError(f"Backup integrity check failed: {result[0] if result else 'no result'}")
                target.commit()
            with open_connection(target_path) as connection:
                export_module_tables(connection, staged)
            publish_snapshot(staged, snapshot_dir, publication)
    except (OSError, sqlite3.Error, DatabaseError) as error:
        raise DatabaseError(f"Could not create recovery snapshot: {error}") from error
    _maintain_backups(database_path, snapshot_dir)
    return snapshot_dir


def _maintain_backups(database_path: Path, snapshot_dir: Path) -> None:
    """Mirror the new snapshot and prune expired ones, per the saved backup policy."""
    try:
        # Imported here because backup_policy imports this module at load time.
        from .backup_policy import get_backup_policy, mirror_snapshot, prune_mirrors, prune_snapshots

        policy = get_backup_policy(database_path)
        if not policy.enabled:
            return
        mirror_snapshot(snapshot_dir, policy)
        prune_snapshots(snapshot_dir.parent, policy)
        prune_mirrors(policy)
    except Exception:  # noqa: BLE001 - maintenance must never break a successful snapshot
        logger.exception("Backup mirror/prune failed for %s", snapshot_dir)


def export_module_tables(connection: Connection, destination: Path) -> set[str]:
    """Write the readable recovery files from one snapshot and return the tables included."""
    modules = {
        "suite": ("suite_metadata", "historical_import_batches"),
        "part_builder": (
            "part_builds",
            "part_build_steps",
            "part_build_expenses",
            "operation_rate_settings",
            "operation_rates",
        ),
        "quote_builder": ("quotes", "quote_quantity_tiers", "quote_service_operations",
                          "quote_line_items", "quote_builder_settings", "historical_quote_lines",
                          "quote_follow_ups"),
        "po_builder": ("purchase_orders", "purchase_order_line_items", "purchase_order_line_closures",
                       "historical_order_line_prices", "purchase_order_date_changes",
                       "purchase_order_quantity_changes", "purchase_order_actions"),
        "job_traveler": ("jobs", "job_travelers", "job_traveler_operation_steps",
                         "job_purchased_component_requirements"),
        "customer_registry": ("customers", "customer_contacts"),
        "employee_registry": ("employees",),
        "time_tracker": ("work_sessions",),
        "material_certificates": ("material_classes", "material_certificates", "job_material_certificates",
                                  "inspection_certificate_links"),
        "material_planner": ("material_plans", "material_plan_lines", "material_plan_bar_overrides",
                             "material_planner_part_materials"),
        "tooling_library": ("tooling_items", "tooling_item_suppliers", "tooling_assemblies",
                            "tooling_assembly_components", "tooling_churn_profiles", "tooling_churn_lines",
                            "tooling_types", "tooling_series"),
        "invoicing": ("invoices", "invoice_line_items", "blanket_closeout_rows"),
        "master_schedule": ("master_schedule_line_notes", "shop_board_stages", "shop_board_cards",
                            "shop_board_steps", "shop_board_events", "shop_board_machines",
                            "machine_name_aliases", "shop_board_assignments"),
        "crystal_ball": ("crystal_ball_parts", "crystal_ball_history"),
        "expense_tracker": ("expense_suppliers", "expense_categories", "expense_purchases", "expense_lines",
                            "expense_credit_allocations"),
        "finance": ("finance_scenarios", "finance_budget_items", "finance_adjustments", "finance_tax_mappings",
                    "finance_bank_accounts", "finance_bank_periods", "finance_bank_imports",
                    "finance_bank_transactions", "finance_bank_allocations", "finance_bank_events",
                    "finance_bank_rules", "finance_bank_payee_rules",
                    "gl_accounts", "gl_account_mappings", "gl_journal_entries", "gl_journal_lines",
                    "gl_opening_balance_records",
                    "gl_accounting_periods", "gl_period_events"),
        "metrology_library": ("inspection_tools", "calibration_events", "metrology_lookup_settings",
                              "metrology_tag_settings", "metrology_type_codes", "metrology_tag_aliases"),
        "documents": ("record_folders", "deleted_part_folders", "document_cleanup_reminders"),
        "company_profile": ("company_profile",),
        "inflation": ("cpi_annual", "cpi_update_state"),
        "access": ("access_settings", "access_roles", "access_role_permissions", "access_employee_roles",
                   "access_employee_overrides"),
    }
    available = table_names(connection)
    exported_modules: list[str] = []
    for module, tables in modules.items():
        payload: dict[str, object] = {
            "format": "open-erp-module-export-v1",
            "module": module,
            "exported_at": datetime.now().astimezone().isoformat(),
            "tables": {},
        }
        exported_tables: dict[str, list[dict[str, object]]] = {}
        for table in tables:
            if table not in available:
                continue
            rows = connection.execute(f'SELECT * FROM "{table}"').fetchall()
            exported_tables[table] = [dict(row) for row in rows]
        if exported_tables:
            payload["tables"] = exported_tables
            if module == "master_schedule" and "machine_name_aliases" in exported_tables:
                payload["machine_registry_version"] = 1
            (destination / f"{module}.json").write_text(
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            exported_modules.append(module)
    manifest = {
        "format": "open-erp-recovery-manifest-v1",
        "exported_at": datetime.now().astimezone().isoformat(),
        "modules": exported_modules,
    }
    if "suite_metadata" in available:
        document_root = {
            row["key"]: row["value"]
            for row in connection.execute(
                "SELECT key, value FROM suite_metadata WHERE key IN (?, ?)",
                (DOCUMENT_ROOT_ID_KEY, DOCUMENT_ROOT_NAME_KEY),
            )
        }
        if document_root.get(DOCUMENT_ROOT_ID_KEY):
            manifest["document_root"] = {
                "root_id": document_root[DOCUMENT_ROOT_ID_KEY],
                "name": document_root.get(DOCUMENT_ROOT_NAME_KEY, ""),
            }
        stamp = connection.execute(
            "SELECT value FROM suite_metadata WHERE key=?", (SAVE_STAMP_KEY,)
        ).fetchone()
        if stamp is not None:
            try:
                manifest[SAVE_STAMP_KEY] = json.loads(stamp["value"])
            except ValueError:
                pass
    (destination / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return available.intersection(table for tables in modules.values() for table in tables)
