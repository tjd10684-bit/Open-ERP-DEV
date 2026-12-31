# ADR 0030: Standard roles the shop can edit

**Status:** Accepted; implemented for desktop sign-in and the private server.
**Date:** 2026-12-31
**Builds on:** ADR 0024 (private server accounts), ADR 0025 (one API for every client)
**Replaces:** the fixed Admin, Office and Shop Floor server roles

## Context

Desktop sign-in had three seeded roles that a shop could edit. Server accounts had the same three
names, fixed in code. A shop could not add a Quality or Accounting role for the server, give a
person two jobs, or keep prices from a role other than Shop Floor.

There is no industry list of role names. Role-based access control (NIST RBAC) only says that
permissions go to roles, people get roles, and a person gets what their roles allow. ERP systems
ship starting roles named after jobs, and each shop adjusts them.

## Decision

1. **One role list.** Roles live in the business database (`access_roles`,
   `access_role_permissions`). Desktop sign-in and server accounts use the same list.
2. **11 templates.** Admin, Office, Shop Floor, Estimating & Sales, Production Supervisor,
   Quality, Accounting, Engineering / Programming, Shipping & Receiving, Human Resources and
   Auditor (view only) are seeded once (`erp_api.access.ROLE_TEMPLATES`). The shop may change,
   rename or delete them, add its own, and add a template back later (**From Template...**).
3. **Several roles per person.** A person gets everything any of their roles allows.
4. **Permissions beyond screens.** Each role lists its screens plus:
   - **Prices, costs and contact details** (`see_prices`)
   - **Make changes** (`make_changes`)
   - **Everyone's time** (`all_employees`)
   - **Full Master Schedule** (`master_schedule_full`)
   - **Users & Permissions** (`access_admin`)
5. **The server enforces them and fails closed.** A role without Prices reaches only the routes
   that have a checked no-price view (`NO_PRICE_VIEWS`) on the shared API. Generated documents
   require an available screen even when not filed. Stored files additionally require a
   price-free area, including when gathering packet sources. Traveler packets made without Prices
   go in a separate `SHOP FLOOR` subfolder because ordinary packets may contain priced orders.
   Without Make changes, every write is refused
   (`VIEW_ONLY`). Without Everyone's time, Time Tracker shows only the person's own time.
6. **Owners edit the server's roles.** An owner-level administrator (setup administrator with a
   role that has Users & Permissions) uses **Server Accounts > Edit Roles...** and confirms with
   their own password (`PUT /v1/auth/roles`). A role someone still holds can't be deleted, and
   the owner must keep Users & Permissions. People whose roles changed are signed out.
7. **One editor.** Qt's local Users & Permissions and the server's Edit Roles use the same
   `master_qt.roles_editor.RolesEditor`.
8. **API contract 2.** Accounts carry `roles` and `permissions` instead of one `role`. The server
   refuses older desktops with "update the app", and Qt asks for a server update when the server
   is older.

## Upgrades

- **Desktop sign-in (access schema 1 to 2):** each person keeps their role. Every role gets Make
  changes; roles with the full Master Schedule get Prices; roles with Users & Permissions get
  Everyone's time. Templates whose id and name are still free are added once; a deleted template
  is not added back.
- **Server accounts (`erp_auth` schema 4 to 5):** each account's single role becomes a
  reference to the shared role with the same id, and any template an account held is put back
  in the role list if it is missing.

## Choices to revisit

- Office keeps own-time only, as before. Accounting, Production Supervisor, Human Resources and
  Auditor see everyone's time.
- Shipping & Receiving has Prices because contact details sit behind the same permission.
- View-only is enforced on the server; desktop sign-in on a single PC is a convenience guard.
- Per-person Allow/Deny overrides still apply only to desktop sign-in.
- Schedule comments and invoice quantities still follow Full Master Schedule alone.
- The frozen Tk Users & Permissions dialog gives one role per person and replaces that person's
  roles when saved.

## Consequences

- A small shop can start from familiar job roles and fit them to how people actually work.
- A new screen is not added to existing roles automatically; an administrator ticks it.
- Changing a role signs out the people who hold it on the server, so they get the new access at
  once.
- Every desktop and the server must be updated together for contract 2.
