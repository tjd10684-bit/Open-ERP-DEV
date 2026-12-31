# ADR 0031: Server Health with a replaceable monitoring provider

**Status:** Accepted; implemented for the private server and the Qt client.
**Date:** 2026-12-31
**Builds on:** ADR 0025 (one API for every client), ADR 0028 (Linux server)

## Context

Checking whether last night's backup worked, how much disk is left, when the certificate expires
or which PCs are still signed in took SSH. Setup administrators need that in Open ERP, in words
as well as colours. CPU, memory and alert rules are a solved problem in free, self-hosted
monitoring tools; Open ERP should not grow its own collector. Shops differ: a small shop keeps
everything on one server, and a larger one may already run a monitoring server. The shop also
wants as few outside services as possible, for future CMMC compliance.

## Decision

1. **One admin-only snapshot.** `GET /v1/monitoring/health` (setup administrators, feature
   `server-monitoring`) returns nine tiles: Open ERP service, database, backups, load, network,
   alerts, disk space, certificates and connected devices, plus the firing alerts. Each tile says
   ok, attention, problem, not set up, unavailable or info, with plain-language text. One
   failed check becomes "unavailable" without stopping the others.
2. **Open ERP's own checks** cover what the API can read itself: its version, the database,
   backup results (as in [Backup Status](../linux-server-install.md#optional-backup-status-and-retry)),
   disk space, the certificates as a desktop checks them, and signed-in PCs.
3. **A replaceable provider for load, network and alerts.** `OPEN_ERP_MONITORING` names it: `none` (the
   default), `prometheus`, or a shop's own package under the `open_erp.monitoring_providers`
   entry-point group. A provider returns CPU and memory percentages and firing alerts, and
   optionally (from 0.5.1) the CPU temperature, network traffic and errors, and boot time; it
   never receives business data. Prometheus is first: free, no subscription, and on the server
   on `127.0.0.1` only, with a remote Prometheus (`OPEN_ERP_PROMETHEUS_URL`,
   `OPEN_ERP_PROMETHEUS_INSTANCE`) for larger shops.
4. **Alerts show only in Open ERP.** No email, chat or paging service.
5. **Connected devices.** Sessions record the PC name, address, app release and last contact
   (at most once a minute). A PC silent for 5 minutes is "not responding". Setup administrators
   can sign one out from the **Connected devices** drawer (a tab in 0.5.0), as in Server Accounts.
6. **A window, not a web page.** **IT & Systems > Server Health...** in the Qt client
   (`master_qt.monitoring.ServerHealthDialog`) checks quietly every 5 minutes for a sidebar dot
   and never opens by itself. A browser page would be another door to protect.

## Choices to revisit

- Trends over time and a GPU/local AI tile are left for later, to keep monitoring light.
- Cockpit for the machine itself is still optional and separate; it shares Prometheus's
  default port 9090.
- The window cannot warn while the server is unreachable or nobody is signed in.

## Consequences

- A shop without Prometheus still gets six useful checks.
- A shop can swap the provider without changing Open ERP or its desktops.
- Older desktops ignore the new session fields; older servers leave the window saying to update.
