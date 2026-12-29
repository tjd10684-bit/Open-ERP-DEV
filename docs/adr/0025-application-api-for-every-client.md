# ADR 0025: Every client reaches shop data through the Open ERP API

**Status:** Accepted, pilot in progress (`api-pilot` branch)
**Date:** 2026-12-14
**Supersedes:** the "Desktop-to-PostgreSQL" part of ADR 0023
**Follow-up:** [ADR 0029](./0029-api-serves-document-files.md) tracks which file operations
have moved off the desktop since this pilot, including Quality Builder, Shop Board documents,
PO supporting files, Finance attachments and Document Inbox.

## Context

ADR 0023 planned for each desktop PC to connect straight to PostgreSQL on the shop server.
Since then, Open ERP's clients have grown past one desktop app:

- **Desktop and inspection stations.** Windows, with Mitutoyo software and USB/serial gauges.
- **Phones and browsers.** Planned: QR material-to-job scanning at the saw, and quick status checks.
- **Edgar,** the local AI agent (ADR 0024), which already reads shop data through a private
  loopback API (`master_schedule.agent_api`).

A phone cannot safely hold a database password. Business rules that live in Tk screens would
also have to be rewritten for every new client. Giving every client direct database access would
spread the database login, the stale-save checks and the rules across every device.

## Decision

**One door.** Every client, including the desktop, reads and writes shop data only through the
Open ERP application API (`packages/erp-api`, FastAPI and Uvicorn). Only the API opens the database.

**Two placements, one codebase.** No separate single-user and multi-user products.

| Mode | Where the API runs | Database | Who can reach it |
| --- | --- | --- | --- |
| Single-user | On the user's PC, started by the desktop app (`erp_api.local.LocalApiServer`) | SQLite file (ADR 0005) | That PC only: `127.0.0.1`, a free port, a new random token per launch |
| Multi-user | On the shop server, as a service | PostgreSQL on the same server, listening on localhost only | Shop devices over Tailscale |

ADR 0023's bilingual data-access layer still applies; it now runs behind the API, not on each PC.

**Hardware stays on the client.** Gauges, serial/USB devices, label printers, scanners and the
Mitutoyo software stay with the station app. The station sends results to the API.

**Rules live outside the screens.** Each workflow moved to the API first gets its rules as a
plain module with no Tk (for example `invoicing.status`). Screens, the API and Edgar all call
that module, so they give the same answer.

**API conventions.**

- Every route requires a bearer token, compared with `secrets.compare_digest`.
- Requests whose `Host` header isn't on the allowed list are refused.
- Money is sent as decimal strings, never floats.
- Routes are versioned under `/v1/`.
- The interactive `/docs` page and the OpenAPI schema are turned off.
- Clients use the standard-library `erp_api.client.ApiClient`, so screens never import FastAPI.

## Rollout

1. **Pilot:** invoice reads, saves, pricing and payments; Master Schedule rows, comments,
   manual status, payments, single and bulk line closures, reopening and quote follow-ups
   (Quotes tab and calendar); Contact
   Registry (full read/create/edit/delete with stale-save and in-use checks), Part Builder
   part reads/writes, status changes, deletion, assembly lookups and operation rates; PO Builder purchase
   order workflows and Part Builder/Quote line-price lookups; and Quote Builder quote reads/writes,
   quantity-tier pricing, stale-save checks, historical price lookups, settings and follow-up
   records. Job Builder production PO review, job/traveler previews, part-build relinking and
   transactional traveler saves use the API. Shop Board reads, route review, production progress,
   history and machine capacity also use the API; mutations are revalidated against current server
   state. Printing, inspection sync and shop-floor document files stay local.
   Employee Registry profiles (with stale-save checks), Time Tracker sessions and the Sales
   customer list use the
   API; employee endpoints carry pay and personal details and need per-user permissions before
   multi-user use. Material Certificates list, open, register and versioned metadata saves use
   the API. Registration is the first route that carries file contents: new PDFs are uploaded
   (base64, 50 MB limit) and the server copies them into `200 MATERIAL CERTS`. A PDF already in
   that folder is registered in place after a sha256 check, so the API host and desktops must share
   one document folder. Opening PDFs and printing labels stay local. Quality Builder reads
   part builds, PO lines, jobs/travelers, customers, employees, material certificates and
   Metrology assets/calibration evidence through the API; its inspection workbooks, plans and
   drawings stay on the user's PC. Metrology inventory and calibration, Material Planner plans,
   Tooling Library catalogs and assemblies, Crystal Ball planning, pricing and shelf-stock counts
   (including Job Builder updates and Master Schedule blanket lookups), and Expense Tracker
   entry and overview also use the API. Finance switches all six tabs together, including reviewed
   bank reconciliation and General Ledger writes. Bank originals upload to the API host; report
   generation stays on the desktop. Blanket closeout, shared settings, reminders, backup management,
   assistant queries and document record lookups use the API. Local file operations stay on the
   desktop. Local file selection, employee-number sign-in and Users & Permissions still use
   direct SQLite access. The [workspace and access roadmap](../workspace-and-access-roadmap.md)
   separates workspace selection, identity and permissions. Its private HTTPS setup pilot
   verifies workspace identity and uses account sessions. It exposes role-protected Schedule,
   Calendar, and Board views with server-side field and action checks; other business routes
   stay disabled until they have matching authorization.
   Since 2026-12-26 the API also serves the document folder itself (`/v1/files`,
   [ADR 0029](./0029-api-serves-document-files.md)): the Qt record file lists (Part Builder
   drawings, PO customer documents, job documents and employee files) list, add, open and send
   back files through it in both modes; the other document actions follow in later phases.
   From 0.3.0 the desktop uses the local API by default; `OPEN_ERP_API=0` falls back to the
   existing direct database access. Shared writes take `qms_common.database.begin_write`, which uses a transaction
   advisory lock on PostgreSQL.
2. Merge to `main` with the desktop's use of the API behind a setting that is off by default.
3. Move workflows one at a time. Reads go first, then writes that carry stale-save checks
   (ADR 0023 "Concurrent edits").
4. Multi-user mode: run the API as a service on the shop server over PostgreSQL, with users,
   per-user tokens and TLS through Tailscale. Port 5432 stays closed to the network.

## Consequences

- The database password and the multi-user rules exist in one place: the server.
- New clients (phone/PWA, Edgar, a future non-Tk desktop) need only the API, not the database.
- More work than direct database access: each workflow needs routes, request/response models
  and tests, and the desktop must start and stop the local API.
- New third-party dependencies (FastAPI, Starlette, Pydantic, Uvicorn and theirs) must
  appear in the release notices before the API ships in a build. The PyInstaller build does
  not include the API yet.
- Edgar's existing `agent_api` should move onto this API over time rather than grow separately.
