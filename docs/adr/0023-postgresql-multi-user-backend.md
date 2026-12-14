# ADR 0023: PostgreSQL multi-user backend via a bilingual data-access layer

**Status:** Accepted, implementation in progress. Direct desktop-to-PostgreSQL connection
superseded by ADR 0025 (clients go through the Open ERP API); the bilingual data-access layer
still applies, behind the API.
**Date:** 2026-10-31

## Context

Open ERP is a single-user SQLite application (ADR 0005). The next milestone is multi-user
operation from a dedicated, always-on server machine. Two questions shaped the design:

1. **How much capacity is needed?** PostgreSQL supports hundreds of concurrent direct
   connections (default `max_connections` is 100 and routinely raised; thousands behind a
   pooler). For a shop of roughly 2-25 concurrent users, PostgreSQL capacity is not the
   limiting factor. The real constraints are the app's data-access code and its current
   single-writer assumption, not the database engine's connection count.

2. **How should modules talk to two different databases?** An early idea was a runtime
   "translation layer" that rewrites SQLite SQL into PostgreSQL on the fly. That approach is
   a trap: modules speak SQLite's dialect (PRAGMAs, `sqlite_master`, `sqlite3.connect`,
   file-based `backup()`), and a translator would have to intercept every query forever,
   hiding bugs until they corrupt data.

## Decision

**Desktop-to-PostgreSQL.** Each client connects directly to the PostgreSQL server over the
network. We do not build a custom application server (clients talking to an Open ERP service
that alone talks to the database); that would mean building and securing a network API,
sessions, and concurrency by hand, which is disproportionate for this team size.

**A bilingual data-access layer, not a translator.** The app learns to speak both SQLite and
PostgreSQL natively and picks the language from the active backend. Modules keep calling the
same shared helpers - chiefly `qms_common.database.open_connection()` - and the layer behind
those helpers returns the right kind of connection. The work is bounded to making the small
set of SQLite-specific idioms backend-neutral in one shared place, not rewriting every module
and not translating queries at runtime.

**Finding the database at first run.** The picker gains "Connect to a server database..."
beside Browse/Create. The user enters host, port (default 5432), database name, username and
password once; the app tests the connection and saves the non-secret connection settings as a
connection entry in `databases.json` alongside file entries, then opens straight to it like a
recent file. Passwords must be stored in the operating-system credential vault, never in the
JSON registry, logs or error messages. If a secure vault is unavailable, the app must ask for
the password again rather than persist it in plaintext.
One-time server setup (install PostgreSQL, create the database and a restricted login, allow
the shop network) is a separate admin task done once by whoever runs the server.

**Backend-aware features.** `qms_common.database.database_backend()` is the single place that
reports which engine is active (`"sqlite"` or `"postgresql"`). Features that differ by backend
branch on it. Backup Settings is the first: on SQLite it shows the retention/mirror controls
(ADR 0005 snapshots); on PostgreSQL it explains that backups are server-managed
(`pg_dump` / WAL archiving) and directs the user to IT or the server.

**Concurrent edits.** A save based on a stale copy must be rejected on both backends rather
than silently overwriting another user's changes. Editors must be able to explain the conflict
and let the user reload/reconcile. Backend transactions must also preserve read-check-write
invariants such as invoice quantities and asset-tag allocation; atomic transactions alone are
not sufficient under PostgreSQL's default isolation level.

**Numeric compatibility.** PostgreSQL floating-point columns use `DOUBLE PRECISION` where
SQLite currently uses `REAL`, preserving the existing binary64 storage and Python-float behavior.
New schema DDL widens SQLite `REAL` declarations to `DOUBLE PRECISION`; database
initialization also converts existing PostgreSQL `real` columns to `DOUBLE PRECISION` through
their text representation so stored decimal values are preserved. An exact `NUMERIC`/`Decimal`
money model is a separate, explicit migration rather than an implicit backend-dependent change.

**Files and backups.** Customer documents use the configured shared Document Folder, not a path
derived from the server database. Drafts for PostgreSQL are private local per-user files; SQLite
drafts retain their existing database-adjacent location. PostgreSQL uses server-managed backups.
PO deletion additionally requires a successful on-demand `pg_dump` archive on the host
performing the delete. Other destructive actions must not claim they took a snapshot until
they have been migrated. See the [backup setup and restore guide](../postgresql-server.md#4-set-up-server-side-backups).

## Consequences

- A database-abstraction layer behind `qms_common.database` is required so the same module
  code runs on both engines. This is the main implementation cost.
- SQLite-specific idioms must be made backend-neutral in the shared layer: `PRAGMA`
  statements, `sqlite_master` / `information_schema`, `sqlite3.connect` / file URIs, and
  file-copy backups. Parameter placeholders (`?` vs `%s`) and auto-increment differ and are
  handled in the layer.
- **Concurrency is a product decision, not a translation.** Stale edits are rejected on both
  backends. Multi-row business invariants additionally need explicit locking or serializable
  transactions with retry behavior on PostgreSQL.
- Backups move to the server for PostgreSQL (scheduled archives, scriptable offsite copies, and
  optional point-in-time recovery). The SQLite snapshot/mirror mechanism (ADR 0005) remains
  the single-user story.
- PostgreSQL customer documents use the shared document root; unsaved drafts remain local to
  each user.
- Server passwords never enter `databases.json`; they are held in the OS credential vault or
  requested again if secure persistence is unavailable.
- The single-writer warning in the picker is removed only after concurrency is handled.
- SQLite remains fully supported for single-user installs; PostgreSQL is additive, not a
  replacement.
