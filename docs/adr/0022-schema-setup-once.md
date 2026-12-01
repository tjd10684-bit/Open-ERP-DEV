# 0022: Schema setup once, reads stay reads

Status: Accepted

## Context

Every store call ran its module's schema setup, and setup functions call the setup of the
modules they read from. Each run rewrote the module's `schema_migrations` row with a new
`applied_at`, and the suite setup re-ran `INSERT OR IGNORE` and `PRAGMA user_version = 1`.
Measured on a copy of the live database, opening Finance committed 58 write transactions to
the file and Master Schedule 64, and about three-quarters of all SQL was setup. Every read
needed the database write lock and changed the file, which is costly when several PCs share it
or it sits in a synced folder.

Setup also used `executescript()`, which commits any open transaction before it runs, so a
failed migration could leave tables or columns added without the version recorded. Two PCs could
race through the same `ALTER TABLE`.

Finally, `sqlite3.connect()` creates a missing file. If the selected database vanished (drive
offline or re-mapped) between the existence check and the connect, setup would turn a new empty
file into what looked like a valid Open ERP database.

## Decision

- Schema setup functions are decorated with `qms_common.database.schema_setup`. The first call
  in a process runs the function in one `BEGIN IMMEDIATE` transaction (nested setup calls join
  it; a caller's open transaction is joined instead). After it commits, the function is skipped
  until something relevant changes. The key is:
  - the database file's path and identity (a restored or replaced file);
  - SQLite's schema cookie (bumped by any DDL from any connection);
  - the `schema_migrations` versions (an older client on another PC lowering them).

  `configure_database()` clears the cache.
- Setup SQL runs through `run_script()`, which executes statements one at a time inside the
  transaction, instead of `executescript()`.
- `record_schema_version()` writes a module's version row only when the version changes.
  `initialize_database()` writes only when the suite tables or `user_version` are missing.
- Data repairs for rows an older client can still write are not gated and run on each call:
  customer legacy contact columns and the board's old column names (`Not Started`, `Shipped`).
  Each is a small SELECT that writes only when it finds something.
- Existing databases are opened with a `file:...?mode=rw` URI (`connect_existing()`), so a
  missing file is an error and is never created. UNC paths are supported.

## Consequences

- Opening a module on an up-to-date database writes nothing. On the live copy, all modules
  opened in 3.8 s instead of 6.0 s; Finance ran 257 SQL statements instead of 831 and Master
  Schedule 123 instead of 730.
- A migration applies completely or not at all.
- New setup code must use `run_script()` and `record_schema_version()`. Data fixes that must
  repeat for every call belong outside the decorated function.
- `packages/master-front-end/tests/test_schema_setup_read_only.py` checks that a fresh process
  opening every module leaves the file unchanged.
