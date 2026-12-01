# 0021: Customer links

Status: Accepted

## Context

Part builds, quotes, quote history, purchase orders, jobs, travelers, invoices, material plan
lines and Crystal Ball parts stored the customer only as typed text. Lookups (quoted prices,
invoice addresses, terms, Crystal Ball history) matched that text against the Customer Registry by
name, so a registry rename or a spelling difference silently broke them. Walk-in customers are
typed one-off names that should not need registry entries.

## Decision

- Each of those tables keeps its `customer` text and gains a nullable `customer_id` link to
  `customers.id`. The shared helper is `qms_common.customer_links`.
- SQLite triggers fill the link: on insert when no link is given, and when the customer text
  changes. The match is a registry customer (`is_customer = 1`) whose name equals the text,
  ignoring case and surrounding spaces. No match (walk-ins, supplier-only contacts) leaves it NULL.
  Module save code therefore needs no changes, and restored rows that carry a link keep it.
- Saving a registry customer backfills links for records with its name. A rename rewrites the
  `customer` text on working tables, but not on snapshot tables (quotes, quote history, invoices,
  material plan lines). Those keep the name they were issued under, and screens show the current
  name through the link.
- Name lookups accept old names: `CustomerStore.find_by_name` falls back to the customer that
  records stored under that name link to, and quote price lookups match every name linked to the
  same customer.
- Customers in use can't be deleted; they can be marked **Inactive**, which removes them from the
  pickers only.
- Recovery restores the links from exports, and older exports are backfilled after import.
- Setup is idempotent and cheap: a single `sqlite_master` check skips tables whose triggers exist.

## Consequences

- Renaming a customer no longer breaks pricing, terms, addresses or history.
- Records saved under a name before that customer existed are linked when the customer is added.
- If a snapshot record is deleted and re-saved under an old name after a rename, its link is lost.
  This is rare and accepted.
- Existing customers missing from the registry are added once from a reviewed list; walk-ins stay
  unlinked text.
