# ADR 0028: The shop server runs Linux and signs in to PostgreSQL by peer authentication

**Status:** Accepted
**Date:** 2026-12-23
**Builds on:** ADR 0023 (PostgreSQL for multi-user workspaces), ADR 0025 (one API for every client)

## Context

The shop server hardware has arrived. It will hold the PostgreSQL database and run the Open ERP
API; the desktops stay Windows and use the Qt client over HTTPS. The owner wants low overhead and
open-source software on the server.

Open ERP kept every PostgreSQL password in the operating system's credential vault (`keyring`).
A headless Linux server has no unlocked vault after a restart unless someone types a password,
so the API and scheduled backups could not start unattended. Nothing on the server saved a
PostgreSQL connection either: `remember_server` was only called by tests. The API also loaded
Tk through `erp_api.settings`, so it would not start on a Python without Tk.

## Decision

- **The shop server runs Linux** (Ubuntu Server 24.04 LTS, PostgreSQL 17). Server code stays
  free of desktop toolkits; `tests/test_toolkit_boundaries.py` imports every `erp_api` module
  without Tk.
- **Peer authentication on Linux.** A saved PostgreSQL connection has
  `authentication = "password"` (the default, and what older saved entries mean) or `"peer"`.
  A peer connection uses PostgreSQL's local socket (a host starting with `/`), sends no password,
  and never touches the vault. PostgreSQL trusts the Linux account, which must match the login
  (for example `openerp`). The API, `auth_admin` and `pg_dump` backups run as that account.
- **One command saves the server's connection:** `python -m erp_api.server_database save`
  (`--peer` on Linux) signs in once, refuses a database Open ERP cannot use (no right to create
  tables, or tables from another program), saves it as that account's default and prints the
  connection ID for scheduled backups. `show` lists what is saved.
- Password logins keep using the vault, for Windows hosts and pilots.

## Consequences

- The server restarts and backs up without anyone typing a password, and no PostgreSQL password
  exists on the server to leak. Only the matching Linux account (or root) can sign in.
- Peer sign-in only works on the same machine as PostgreSQL. A separate database host would need
  a password or certificate login.
- Peer sign-in is covered by unit tests only until it runs on the Linux server.
- `docs/postgresql-server.md` is still Windows-first; a Linux-first rewrite with a systemd service
  and backup timer follows.
