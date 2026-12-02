# PostgreSQL server setup for Open ERP (multi-user)

> **Status: draft, not available for production.** Connection/credential/driver groundwork
> exists, but the server picker, full schema/SQL support and verified migration are not
> implemented. SQLite remains the supported backend (see
> `docs/adr/0023-postgresql-multi-user-backend.md`). This document describes the planned setup and
> administration guide for whoever runs the always-on server. It will be validated on a
> reference setup with multiple clients and a real restore before the feature ships.

This is for the **server administrator** - the one-time setup of the machine that holds the
shared database. Day-to-day users do not do any of this; they connect from Open ERP's
database picker (see "Connecting a client" at the end).

## What this gives you

- Several people using Open ERP at the same time against one shared database.
- Server-managed, scheduled, point-in-time backups (replacing the single-user file snapshots).
- One place to secure, back up, and restore the business data.

## What you need

- A dedicated, always-on machine on the shop's network (a modest PC is plenty for a small
  team; PostgreSQL is not the bottleneck at this scale).
- A supported 64-bit OS (Windows Server / Windows 10+ / Linux). This guide uses Windows paths
  with notes where Linux differs.
- Administrator access to that machine.
- A fixed IP address or a stable hostname for the server, so clients can always find it.

## 1. Install PostgreSQL

1. Download the current stable PostgreSQL installer for the server's OS from
   <https://www.postgresql.org/download/>.
2. Run it. Accept the default port **5432** unless it is already taken.
3. Set a strong password for the `postgres` superuser and store it somewhere safe. You will
   not use this account day to day - it is only for setup and administration.
4. Let the installer start the service and set it to start automatically on boot.

## 2. Create the Open ERP database and a restricted login

Do **not** let the application connect as the `postgres` superuser. Create a dedicated
database and a login that owns only that database.

Connect with `psql` as `postgres`, then create the restricted login and make it the database
owner. Open ERP runs its schema migrations as this role, so it must own the application
database (or be granted equivalent schema-creation rights):

```sql
CREATE USER open_erp_app WITH PASSWORD 'a-strong-random-password';
CREATE DATABASE open_erp OWNER open_erp_app;
```

`open_erp_app` is the account Open ERP uses. It owns only the `open_erp` database; keep the
`postgres` superuser for administration only. Use a unique random password and store it in a
password manager. The application stores it in the operating-system credential vault, not in
its JSON connection registry.

## 3. Allow the shop's network to connect

By default PostgreSQL only listens on the server itself. To let other PCs connect:

1. In `postgresql.conf`, set `listen_addresses` to the server's network address (or `*` to
   listen on all interfaces).
2. In `pg_hba.conf`, add a line allowing the shop's subnet to reach the `open_erp` database
   with a password, for example:

   ```
   host  open_erp  open_erp_app  192.168.1.0/24  scram-sha-256
   ```

   Adjust the subnet to your network. Require `scram-sha-256` password authentication.
3. Open TCP port **5432** in the server's firewall, restricted to the shop's subnet.
4. Restart PostgreSQL for the changes to take effect.

Only the shop's own network should be able to reach the database. Do not expose port 5432 to
the internet.

## 4. Set up server-side backups

On PostgreSQL, backups are the server's job, not the app's. Open ERP's Backup Settings will
tell users this and point them here.

- Use `pg_dump` for scheduled logical backups, or `pg_basebackup` with WAL archiving for
  point-in-time recovery.
- Schedule the backup (Task Scheduler on Windows, cron on Linux) to run at a cadence that
  matches how much data you can afford to lose - nightly is a common starting point.
- **Keep a copy off the server.** Follow 3-2-1: the live database on the server, a backup on
  different storage, and one copy offsite (another machine, a network share, or cloud
  storage). A scheduled copy of the dump to a cloud-synced folder is a simple offsite tier.
- Test a restore before you rely on it: restore the dump into a scratch database and confirm
  it opens.

## 5. Connecting a client

Each person connects from their own PC; no server access is needed.

1. Open Open ERP. In the database picker, choose **"Connect to a server database..."**.
2. Enter the server's host (or IP), port **5432**, database `open_erp`, and the
   `open_erp_app` username and password.
3. Open ERP tests the connection and remembers it; after that it opens straight to the
   server like a recent database.

## 6. Migrating an existing SQLite database

Moving an existing single-user SQLite database onto the server is a deliberate, verified
step, not something the app does silently:

1. Back up the SQLite database and its documents first.
2. Migrate the data into the PostgreSQL database (the app will provide a guided migration;
   details to be written with the feature).
3. Verify records, relationships and workflows on the server before switching production
   work over.
4. Keep the SQLite backup until the migration is confirmed good.

## 7. Administration notes

- **Upgrades:** apply Open ERP and PostgreSQL upgrades in a compatible order; back up first.
- **Outages:** if clients cannot connect, check that the PostgreSQL service is running, the
  firewall allows 5432 from the subnet, and `pg_hba.conf` still matches the network.
- **Backup/restore drills:** periodically restore a backup to a scratch database to confirm
  the backups are usable.

---

*This guide will be validated end-to-end on a reference setup - multiple clients connected
and an actual restore to another machine - before PostgreSQL support is released.*
