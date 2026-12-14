# Open ERP API

The application API every Open ERP client uses to reach shop data (see
[ADR 0025](../../docs/adr/0025-application-api-for-every-client.md)). Screens, phones and Edgar
call the API, and only the API reads or writes the database.

- **Single-user:** the desktop app starts the API on this PC with
  `erp_api.local.LocalApiServer`. It listens only on `127.0.0.1`, on a free port, with a new
  random token each time.
- **Multi-user (planned):** the same API runs on the shop server over PostgreSQL, and clients
  connect to it through Tailscale.

Clients use `erp_api.client.ApiClient`, which needs only the Python standard library. The same
client works in both modes; only the base URL and token change.

## Endpoints (version 1, pilot)

Every request needs `Authorization: Bearer <token>`. Requests with any `Host` other than
`127.0.0.1` or `localhost` are refused. Money is sent as decimal strings, for example `"168.00"`.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health` | Confirms the API is running and reports `api_version`. |
| GET | `/v1/invoices/status` | Invoice payment status. Optional query: `as_of=YYYY-MM-DD`, `number=<invoice number>`, `open_only=true`. |
| GET | `/v1/master-schedule/rows` | Complete Master Schedule row snapshot, including closed lines and component jobs. |
| PUT | `/v1/master-schedule/rows/{line_id}/comment` | Saves a schedule-line comment. |
| GET | `/v1/customers` | Contact Registry list. Optional query: `customers_only`, `suppliers_only`, `active_only` (`true`/`false`). |
| GET | `/v1/customers/{id}` | One contact with its people; 404 when it does not exist. |
| POST | `/v1/customers` | Creates a contact; returns it with its new ID and `updated_at`. |
| PUT | `/v1/customers/{id}` | Saves a contact. 409 `stale` when someone else changed it since `updated_at`; resend with `overwrite=true` to replace their changes. 400 `invalid` for validation errors. |
| DELETE | `/v1/customers/{id}` | Deletes a contact; 409 `in_use` with per-table `usage` counts when records still link to it. |

Each invoice status lists the total, due date, paid date, `outstanding`, `days_overdue` and
`aging` (`Paid`, `Not Due`, `1-30 Days`, `31-60 Days`, `61-90 Days`, `90+ Days` or
`Due Date Unknown`). The rules live in `invoicing.status`, so Finance and the API give the
same answer.

The API turns off the interactive `/docs` page and the OpenAPI schema.

Screens can be run against the local API for the development pilot by setting
`OPEN_ERP_API=1` before launching Open ERP (`OPEN_ERP_MASTER_SCHEDULE_API=1`, the pilot's
earlier name, still works). It is off by default; without the variable, every screen continues
to use the local database directly.

For a source checkout in PowerShell:

```powershell
$env:OPEN_ERP_API = "1"
.\.venv\Scripts\python.exe -m master_front_end
```

Screens moved to the API so far:

- **Master Schedule:** the schedule-row snapshot and Edit Comment saves. Other Master Schedule
  queries and edits still use their existing local paths.
- **Contact Registry:** list, open, save (including the "changed by someone else" prompt) and
  delete (including the in-use refusal), through `erp_api.client.RemoteCustomerStore`. Contact
  document folders are still resolved on this PC, and other modules' customer pickers still
  read the local database until those modules move.

`ApiError` is a `qms_common.database.DatabaseError`, so screens report an unreachable or
failing API with the same messages they use for database errors.

### PostgreSQL Schedule preview

With the local PostgreSQL pilot already running and its training schedule tables provisioned,
open just the read-only Schedule tab. Use the existing read-only database role and credential
stored in the OS vault. For the local training pilot:

```powershell
.\.venv\Scripts\python.exe -m erp_api.schedule_preview --port 55432 --database open_erp_schedule_stage --username schedule_reader --credential-id postgresql:local-dev-schedule-reader --part ACBF347513
```

The preview loads its rows over the loopback API, starts with closed lines visible, and does not
open a SQLite database. It does not expose edit actions or the other Master Schedule tabs.
Closing it stops its API, not PostgreSQL. The normal desktop launcher still uses SQLite.

## Install

```powershell
pip install -e .\packages\erp-api
```
