# Contact Registry

Canonical customer and supplier records (name, contact code, mailing address, phone, email,
default terms and contact people). Separate **Customer** and **Supplier** checkboxes allow either
role or both; at least one must be selected. Existing records automatically remain customers.
Invoicing uses saved records for Bill To/Ship To addresses, terms and the "Attn:" line.
Part/Quote/PO Builder, Job Builder and Inspection Plan Setup offer only active customer-marked names in
their Customer dropdowns. Supplier-only contacts remain visible here, not in customer choices.
Dropdowns refresh when opened, without clearing previously saved names or preventing typed names.
Customer and supplier selectors share role/activity filtering and name/contact-code search;
cached selections are checked again before applying them. Tooling Library and Material
Certificates use active supplier choices. Quote's Requested By suggestions also require an
active customer company as well as an active contact person.
Historical lookup, saved values and explicit history views still resolve inactive records.
Document Inbox keeps inactive contacts available for archival filing and labels them `(inactive)`.

Expense Tracker and Finance's Create Expense offer active Supplier contacts alongside the
existing Supplier/Payee list,
refreshing when the dropdown opens and searching contact codes as well as names. First use saves
the name as an expense payee (or reuses the matching existing payee without changing its ID).
An inactive expense payee stays inactive. Later registry edits do not rename, deactivate or merge
accounting payees or purchases.

**Agreements and Documents.** The company form has an Agreements and Documents box with the
**Documents...** button and a line saying how many loose documents are in the company's folder
(`100 CUSTOMERS\<Code> - <Name>`), for signed agreements, NDAs and similar papers. The count comes
from `folders.customer_document_count`, which only reads the stored folder link: it never creates or
searches for a folder, and it ignores the PARTS, QUOTES and INVOICES subfolders. It refreshes on
selection, save and when the Documents window closes.

**Status:** working. A plain list-and-edit screen with a Documents window, but no
"preview then save" staging, because nothing here needs freezing. Other modules store the
customer *name* (picked from `customer_registry.picker`) **and** a `customer_id` link to the
customer record, so a rename doesn't break the connection. See
[ADR 0021](../../docs/adr/0021-customer-links.md).

See the root [README](../../README.md) for how this module fits into the overall suite, and
[ENTITY_KEYS.md](../../libs/qms_common/ENTITY_KEYS.md) for the entity-key convention this
module's schema follows.

## What's built

- **Contact Registry list** (left) — every saved customer and supplier, with a Relationship
  column, searchable by Name or Contact Code.
- **Contact Info form** (right): Name, Contact Code, Street Address, City, State, Zip, Phone,
  Email, Default Terms and Customer/Supplier flags. Selecting a row loads it into the
  form; **New Contact** clears the form for a new record, defaulting to Customer. **Save** writes
  the form directly, and **Delete** removes the selected record after confirmation. Changing
  either relationship flag is an unsaved edit protected by the existing discard prompt.
- **Inactive** checkbox and **Status** column: an inactive customer is left out of the builder
  Customer dropdowns and search, but stays on record and still counts as registered, so old jobs,
  quotes and invoices keep working.
  Inactive companies remain selectable/editable, appear gray in both themes and stay
  below active companies under every column sort (ascending or descending). Sorting
  applies independently within the active/inactive groups and survives search/refresh.
  Clear Inactive and Save to return a company to the active group.
- **Delete is refused** while any record links to the customer; the message lists what uses it
  (e.g. "3 quotes, 2 invoices") and suggests marking it Inactive instead.
- **Customer links:** saving a customer links every record whose customer text matches its name
  (ignoring case and surrounding spaces). Renaming a customer updates the name on working records
  (part builds, POs, jobs, travelers, Crystal Ball parts). Issued paperwork (quotes, quote history,
  invoices, material plan lines) keeps the name it was printed with but stays linked, and screens
  show the current name. Typed names that match no customer (walk-ins) stay unlinked.
- Contact Code is a short identifier (e.g. "SMT") used by Invoicing for customers to build
  `<CustomerCode><YYMMDD>` invoice numbers.
- Default Terms (e.g. "NET45") is what a new invoice starts with when its PO is picked in
  Invoice Builder. If blank, the invoice starts with NET30.
- **Contact People** (under the form): any number of people per company (`customer_contacts` table),
  each with Name, Title, Role (free text, with suggestions such as Purchasing or Accounts
  Payable), Phone, Email and three flags:
  - **Primary**: the main contact. At most one per company.
  - **Attn on invoices**: the person invoices are addressed to. At most one per company.
  - **Inactive**: a contact who no longer works there. They stay on record but are never used for
    Attn.

  Add, Edit, Remove, Set Primary and Attn on Invoices save the company record straight away. The
  company needs a Name and at least one relationship flag first.
- **Invoice Attn:** Invoice Builder copies "Name, Title" from the active Attn on Invoices contact,
  or else the primary contact, into an editable Attn field on a new invoice. The invoice keeps
  its own copy, so changing contacts later doesn't rewrite old invoices.
- **Schema history:**
  - Version 2 added the Default Terms column, plus single Contact Name and Contact Title columns.
  - Version 3 added `customer_contacts`. Any version 2 contact is moved into it as the primary
    contact, and the old columns are blanked; they stay in the table, unused.
  - Version 4 adds `is_customer` (default true) and `is_supplier` (default false). The upgrade
    preserves record IDs, addresses, people and folders. Recovery exports include both flags;
    older exports restore as customers. Historical name lookups remain available for existing
    invoices and documents even if a company is later marked supplier-only.
  - Version 5 adds `inactive` (default false) and sets up the `customer_id` links on every
    customer-bearing table.

The package/import name `customer_registry`, existing console script `customer-registry`, database
table names and `100 CUSTOMERS` document-folder layout are retained for compatibility. The
user-facing name is Contact Registry; supplier documents use the same existing folder layout.

## Not yet built

- A secondary phone (the original Excel `CUSTOMER LIST` table had one); add it if needed.
- Using contacts anywhere other than the invoice Attn line, e.g. Quote "Requested By" or a PO
  "Buyer". The user deferred these.

## Layout

- `pyproject.toml` — package metadata, dependencies (`qms-common`), and the console-script entry
  point.
- `src/customer_registry/customer_model.py` — the `Customer` and `Contact` dataclasses
  (`Customer.attn_text()` picks the invoice Attn).
- `src/customer_registry/picker.py` — `customer_combobox`, the registry-backed Customer dropdown
  used by Part/Quote/PO Builder.
- `src/customer_registry/persistence.py` — `CustomerStore` (SQLite CRUD in the shared database),
  including `find_by_name` (case-insensitive, falling back to records' old names) used by
  Invoicing, `usage` and the delete guard.
- `libs/qms_common/src/qms_common/customer_links.py` — the shared link helper: column, triggers,
  backfill, rename propagation and name aliases.
- `src/customer_registry/gui.py` — `CustomerRegistryFrame` (the screen).
- `src/customer_registry/app.py` — `build_content`/`add_menu`, used by the master front end to
  embed this module, and by `__main__.py` to launch it standalone.
- `tests/` — pytest test suite for this module.
