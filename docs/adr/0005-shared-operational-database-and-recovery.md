# ADR 0005: Shared operational database and recovery snapshots

**Status:** Accepted
**Date:** 2026-09-30

## Context

Part Builder, Quote Builder, PO Intake, Job Traveler, Invoicing, scheduling, and finance will
need to relate records across module boundaries. Separate databases make those relationships
harder to enforce and report on. A single-user SQLite database is appropriate for the current
operating model, but it must not become the only recoverable copy of business data.

The workspace is currently synchronized through Google Drive and used by one person in two
physical locations. It is not intended for concurrent access from multiple computers.

## Decision

- The Open ERP master front end selects one **shared operational SQLite database** at startup.
- Modules own their schemas and write their own tables in that database. Cross-module links use
  stable UUIDs and database foreign keys where possible.
- New users create a fresh database through the picker, which initializes the suite schema;
  users can also select an existing SQLite file, with confirmation before suite tables are added.
- The suite creates a recovery snapshot hourly, on close, and on demand. Each snapshot folder
  contains a SQLite backup made with SQLite's backup API and readable JSON exports for each
  module whose tables exist.
- A recovery snapshot can be restored directly by selecting its SQLite backup file. The JSON
  exports can also rebuild a new database through the master front end's restore action. Restore
  never overwrites an existing database.
- The original policy kept every backup. **Subsequent implementation update:** Database >
  Backup Settings now controls automatic snapshots, tiered retention and optional second-drive
  and offsite copies. Defaults keep all snapshots for 48 hours, daily through 14 days, weekly
  through 8 weeks and monthly thereafter; redundant older snapshots are pruned after a new
  snapshot. Manually named snapshots are kept. This does not replace an independent backup
  or a separate backup of the document folder.
- SQLite remains the single-user backend. Concurrent users or locations will require a hosted
  database such as PostgreSQL, not a SQLite file shared over Google Drive.

## Consequences

- Part builds and quotes are stored relationally; a quote can reference its source part build
  while retaining a cost snapshot for historical pricing.
- The selected database remains inspectable using standard SQLite tools. Module recovery exports
  are readable JSON documents with table rows and UUID links.
- Metrology uses the selected suite database when embedded in the master front end. Its standalone
  launcher retains the existing picker behavior for compatibility.
- The selected database path and recent list are local per-user preferences under the user's
  application-data directory; moving between locations may require browsing to the synced database
  path again.
- Recovery snapshots beside the database are useful for file restoration but do not replace an
  independent backup outside the synced folder.
- Module schemas must be versioned and migrated without dropping unrelated module data.
