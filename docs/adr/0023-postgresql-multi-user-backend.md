# ADR 0023: PostgreSQL multi-user backend via a bilingual data-access layer

**Status:** Proposed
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
password once; the app tests the connection and saves it as a connection entry in
`databases.json` alongside file entries, then opens straight to it like a recent file.
One-time server setup (install PostgreSQL, create the database and a restricted login, allow
the shop network) is a separate admin task done once by whoever runs the server.

**Backend-aware features.** `qms_common.database.database_backend()` is the single place that
reports which engine is active (`"sqlite"` or `"postgresql"`). Features that differ by backend
branch on it. Backup Settings is the first: on SQLite it shows the retention/mirror controls
(ADR 0005 snapshots); on PostgreSQL it explains that backups are server-managed
(`pg_dump` / WAL archiving) and directs the user to IT or the server.

## Consequences

- A database-abstraction layer behind `qms_common.database` is required so the same module
  code runs on both engines. This is the main implementation cost.
- SQLite-specific idioms must be made backend-neutral in the shared layer: `PRAGMA`
  statements, `sqlite_master` / `information_schema`, `sqlite3.connect` / file URIs, and
  file-copy backups. Parameter placeholders (`?` vs `%s`) and auto-increment differ and are
  handled in the layer.
- **Concurrency is a product decision, not a translation.** Multi-user means two people can
  save the same record at once; the app must choose conflict behavior (last-write-wins, a
  prompt, optimistic locking). No adapter can decide this automatically.
- Backups move to the server for PostgreSQL (scheduled, point-in-time, scriptable offsite).
  The SQLite snapshot/mirror mechanism (ADR 0005) remains the single-user story.
- The single-writer warning in the picker is removed only after concurrency is handled.
- SQLite remains fully supported for single-user installs; PostgreSQL is additive, not a
  replacement.
