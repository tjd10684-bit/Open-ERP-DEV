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

Each invoice status lists the total, due date, paid date, `outstanding`, `days_overdue` and
`aging` (`Paid`, `Not Due`, `1-30 Days`, `31-60 Days`, `61-90 Days`, `90+ Days` or
`Due Date Unknown`). The rules live in `invoicing.status`, so Finance and the API give the
same answer.

The API turns off the interactive `/docs` page and the OpenAPI schema.

## Install

```powershell
pip install -e .\packages\erp-api
```
