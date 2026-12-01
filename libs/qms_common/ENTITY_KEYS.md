# Entity keys and identifiers

Standard used by every module in this suite for how core entities (Part, Customer, Quote, Job,
Expense line, etc.) are identified, both internally and to a person reading the data.

## The rule

Every core entity has **two identifiers**, with two different jobs:

1. **Internal key — `<entity>_id`, a UUID.** This is the real primary key: what foreign keys
   between modules point at, and what joins tables together. It is generated on the client
   (e.g. Python's `uuid.uuid4()`) at the moment the record is created — never assigned by the
   database and never auto-incremented.
2. **Display key — a human-entered/human-readable identifier.** What people actually type, scan,
   search by, and see on screen, in print, and in exports (Part Number + Revision, Job/PO #,
   Quote #, Customer Name, ...). This is a *property* of the record, not what other tables use to
   reference it.

Foreign keys between entities/modules always reference the UUID. Every UI, report, export,
printed traveler, and barcode/QR always shows the display key. The UUID stays invisible during
normal use - it only shows up if someone opens the raw database file directly, and even then it
sits next to a display key they still recognize.

This mirrors the pattern [inspection_tools](../../packages/metrology-library/src/inspection_tools)
already uses: a tool's real primary key is a UUID (see `schema.sql`), and the Asset Tag is the
separate, human-facing identifier people scan and search by.

Physical machines follow the same rule across scheduling and tooling. Their UUID remains
in the existing `shop_board_machines.id` column; both `shop_board_assignments.machine_id`
and `tooling_assemblies.machine_id` point to it. Names and former-name aliases are lookup/display
values, not identities. The work-center type (`station`) is a separate classification, never
inferred from a machine's name. `qms_common.machines` owns the shared model and registry rules;
alias rows are auxiliary lookups, not separate core entities.

## Why UUIDs specifically (not auto-increment integers)

This workspace is synced across two physical locations via Google Drive, not a client-server
database. If two people create a new Part or Job at the same time on two different machines using
auto-increment integers, both machines can independently assign `id = 47` to two *different*
records, and there is no server arbitrating a single counter - that collision only surfaces later,
silently, once the files sync. UUIDs are generated independently on each machine and are
effectively guaranteed not to collide, so two people can create records offline/concurrently
without stepping on each other.

## Normalizing the display key

Display keys still need a uniqueness rule of their own (e.g. Part Number + Revision must be
unique), and should be normalized on entry - trimmed and uppercased at minimum - before that
uniqueness check runs or before it's used to look up an existing record. This avoids the class of
bug already visible in the existing `2026 MASTER SCHEDULE.xlsx` data, where the same part shows up
as both `'SMT520311-B'` and `'SMT520311 '` (trailing space) - cosmetic differences that would
otherwise silently create duplicate "parts" or fail to link a Job back to its Part.

## Example: how this plays out across modules

```
Customer(customer_id)
    └─ Part(part_id, customer_id?)
           └─ Quote(quote_id, part_id, customer_id)
                  └─ Job(job_id, part_id, customer_id, quote_id?, po_number,
                         blanket_parent_job_id?)      # created by Job Builder, from a PO line
                         └─ Job Traveler, Inspection, Crystal Ball history,
                            Finance revenue rollup
                         └─ Invoice(invoice_id, job_id)
                                # Invoice, Packing Slip, and Signature Page are one record's
                                # three printed views, not three separate entities
```

- `Job` (with its traveler) is created in one place - Job Builder (the Job Traveler module), from a
  PO line, when the user saves a reviewed traveler. PO Builder creates only `PurchaseOrder` and its
  line items and has no `Job` or `quote_id` concept. Master Schedule reads/reports on existing
  `Job` rows; it does not create or directly edit them.
- `Invoice` references `job_id` and is created once a job's parts are complete; its line items are
  the same Part #/Qty/Price rows already on the Job, not re-entered.
  **As actually built (Invoicing module):** an `Invoice` links to `purchase_order_id` and each
  line to a `purchase_order_line_item_id`, not `job_id` directly - a PO's lines can be invoiced
  across more than one Invoice for partial shipments, which `job_id` alone (one Job per PO line)
  doesn't model. Price is looked up from a matching `quote_line_items` row (same Customer/Part #/
  Revision/PO line quantity) rather than carried on `Job`, since `Job` still has no `quote_id`
  link (see Job Traveler's module docstring/README for that open question).
- `Customer(customer_id)` is real as of the Customer Registry module, but only Invoicing reads
  from it so far (a case-insensitive name lookup, to source a mailing address) - Quote Builder,
  PO Builder, and Job Traveler still store customer name as free text rather than `customer_id`.
- `blanket_parent_job_id` is a self-reference on `Job`, so a blanket order (parent) and its
  release rows (children) - what the Master Schedule template does today with a `SUMIFS` formula
  matching on part number + status text - becomes a real parent/child relationship instead.
- Crystal Ball aggregates "parts made per year" by `part_id`, not by matching raw part-number
  strings, so formatting differences in how a part number was typed don't split one part's history
  into two.
- A printed Job Traveler's barcode/QR encodes the human-facing Job #/PO (what a person scans and
  reads on the shop floor), never the internal UUID.

## Practical guidance for implementers

- Generate the UUID in application code when a record is created (`str(uuid.uuid4())`), and store
  it as a `TEXT` column in SQLite (SQLite has no native UUID type).
- Never let a user edit the UUID. It is not shown in ordinary UI - only in an "advanced" or
  debug/export view, if ever.
- When linking modules together (e.g. Inspection's Job Info tab and Master Schedule's job row),
  reference the same `job_id`, rather than each module inventing its own separate job identifier.
- If two modules need to look up an entity defined in another module (e.g. Quote Builder looking
  up a Part defined in Part Builder), prefer resolving by the normalized display key once, then
  storing the resulting `part_id` - don't re-resolve by display key on every read.
