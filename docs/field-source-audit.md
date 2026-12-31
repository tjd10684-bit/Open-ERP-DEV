# Field sources and dependencies

Source audit: November 5, 2026.

## What this covers

This maps selectable/reference-data field families across all 18 application modules,
including dropdowns, type-ahead searches, shared lookup helpers and their backing stores.
It distinguishes hardcoded choices from database seeds and installation-local files.
It is not a dependency graph of every free-text box, calculated output or database column.

The baseline is tester release 0.2.5 plus the **unreleased** supplier-picker, selector and
shared-lookup and machine-identity changes in the current worktree. No live shop database was
read or changed for this audit. Findings 1, 2, 3, 4 and 6 are addressed in source; finding 5 remains open.

## Main findings

| Priority | Field / location | Actual source and consequence | Recommended direction |
|---|---|---|---|
| 1 - addressed in source | Finance > Reconciliation > Create Expense > Supplier | Previously used only `expense_suppliers`. Now shares Expense Entry's active registry/payee picker, name/contact-code search and refresh. First-use payee resolution joins the expense-and-match transaction, with current eligibility rechecked. | Implemented and tested; not yet in tester release 0.2.5. |
| 2 - addressed in source | Tooling > Tool Assemblies > Machine | Scheduling and tooling now share machine UUIDs, names and former-name aliases. Tooling stores `machine_id`; exact legacy names link existing machines, unmatched names start unclassified with zero capacity. Work-center types remain separate. | Implemented and tested; not yet in tester release 0.2.5. |
| 3 - addressed in source | Metrology > Category / Manufacturer; Inspection Plan > Inspection Method | Now stored in `metrology_lookup_settings` in the selected database. The first legacy file initializes the lists once; later PC files cannot overwrite/merge them. Shared changes refresh on dropdown-open and are included in backups/recovery exports. | Implemented and tested; not yet in tester release 0.2.5. |
| 4 - addressed in source | Tooling supplier prices and Material Certificates > Supplier | Now share the active, role-filtered Contact Registry picker, including name/code search, refresh and stale-selection checks. Quote Requested By also requires an active company. Saved inactive values and historical lookups remain intact. | Implemented and tested; not yet in tester release 0.2.5. |
| 5 | Quote Builder > Quantity Preset; Invoice Builder > nonquoted pricing preset | High / Standard / Low quantity-and-markup schedules are hardcoded. Per-quote tiers can be edited, but the shared preset definitions are not shop-maintained records. | Consider editable shop-level pricing presets, while retaining issued quote/invoice snapshots. |
| 6 - addressed in source | Metrology / Inspection lookup load/save failures | Errors are shown explicitly. Failed initial loads prevent empty Add/Edit/Manage dialogs; dropdown refresh preserves saved text while reporting failures. Failed settings saves do not alter the displayed list; stale same-list edits are refused. | Implemented and tested; no silent defaults replace malformed data. |

### Evidence for those findings

1. Shared supplier selection and first-use resolution:
   [Finance expense creation](../packages/finance/src/finance/reconciliation_page.py#L574),
   [shared picker](../packages/expense-tracker/src/expense_tracker/supplier_picker.py#L12),
   [payee resolution](../packages/expense-tracker/src/expense_tracker/persistence.py#L183),
   [new entry choices](../packages/expense-tracker/src/expense_tracker/persistence.py#L159).
2. Shared machine identity:
   [registry and migration rules](../libs/qms_common/src/qms_common/machines.py),
   [capacity adapter](../packages/master-schedule/src/master_schedule/capacity.py),
   [Tooling storage and ID scope](../packages/tooling-library/src/tooling_library/persistence.py).
3. Database-backed shared quality lookups and one-time legacy migration:
   [reference store](../packages/metrology-library/src/inspection_tools/reference_data.py),
   [legacy file location](../packages/metrology-library/src/inspection_tools/app_paths.py#L7),
   [lookup-list editor](../packages/metrology-library/src/inspection_tools/gui.py),
   [Inspection loader](../packages/inspection-front-end/src/inspection_front_end/modules/lookup_lists.py#L8).
4. Shared active supplier selection; historical lookup remains explicit:
   [Tooling supplier query](../packages/tooling-library/src/tooling_library/suppliers.py#L12),
   [shared Contact Registry picker](../packages/customer-registry/src/customer_registry/picker.py).
5. Pricing policy:
   [preset definitions](../packages/quote-builder/src/quote_builder/quote_model.py#L23),
   [Quote preset selector](../packages/quote-builder/src/quote_builder/gui.py#L517),
   [Invoice preset reuse](../packages/invoicing/src/invoicing/pricing.py#L38).
6. Explicit lookup failure handling:
   [Metrology field creation](../packages/metrology-library/src/inspection_tools/gui.py#L149).

## Selector activity policy

- New Contact Registry choices must have the requested Customer/Supplier role and be active.
  Dropdowns and type-ahead use the same source; stale choices are checked again when picked.
- Refreshing never clears a saved or manually typed name. Existing records remain readable
  and editable; inactive records are not deleted or silently substituted.
- Quote Requested By suggestions require both an active company and an active contact person.
  A saved requester remains on the quote.
- Historical lookups, issued-document data and explicit history views are not filtered as if
  they were new assignments. Time Tracker retains labeled inactive employees for history;
  Quote retains an already assigned inactive salesperson; Sales keeps Show inactive.
- Document Inbox can file old documents to inactive contacts and now labels those choices.
  Tooling's legacy vendor migration and import identity matching explicitly include inactive
  suppliers; new registry-name suggestions/canonicalization use only active suppliers.
- Expense payees remain independently maintained accounting records, as agreed for the
  supplier integration. Their own Active flag governs selection, not later registry changes.

## Dependency diagrams

Arrows mean "supplies choices or defaults to", not necessarily a permanent foreign-key link.
Dashed arrows identify a first-use copy or a missing integration.

### Contacts, people and accounting

```mermaid
flowchart TD
    Registry["Contact Registry: companies, roles, activity, people, terms"]
    Customers["Active Customer choices"]
    Suppliers["Supplier choices"]
    People["Active customer's active people"]
    BillTo["Invoice addresses, code, terms, Attn"]
    Builders["Part / Quote / PO Builders; Inspection Plan"]
    Requested["Quote: Requested By"]
    Tooling["Tooling: Supplier"]
    Certificates["Material Certificates: Supplier"]
    ExpenseEntry["Expense Entry: Supplier / Payee"]
    Payees["Expense accounting payees: saved IDs and names"]
    BankEntry["Finance: Create Expense supplier choices"]
    Finance["Expense history / credits / Finance reports"]
    Employees["Employee Registry"]
    Staff["Quote Salesperson / Time Tracker / employee sign-in"]
    Inspector["Inspection Job Info: Inspector pull-down"]

    Registry --> Customers --> Builders
    Registry --> People --> Requested
    Registry --> BillTo
    Registry --> Suppliers
    Suppliers -->|"active only; registry picker"| Tooling
    Suppliers -->|"active only; registry picker"| Certificates
    Suppliers -->|"active only; shared picker"| ExpenseEntry
    Payees --> ExpenseEntry
    ExpenseEntry -.->|"first use: create or reuse payee"| Payees
    Payees --> BankEntry
    Suppliers -->|"active only; shared picker"| BankEntry
    BankEntry -.->|"first use: payee + expense + match transaction"| Payees
    Payees --> Finance
    Employees --> Staff
    Employees -->|"active only; signed-in employee is the default"| Inspector
```

Tooling, Material Certificates, Expense Entry and Finance now exclude inactive registry
suppliers from new choices. Existing accounting payees remain independent, and later registry
edits do not rewrite their purchase history. Inspection's Inspector offers active employees
(non-administrators only themselves) and stores the chosen name as text, like other issued
records.

### Parts, operations and machines

```mermaid
flowchart TD
    Rates["Operation Rates: database; editable seeded defaults"]
    Centers["Shop-board work-center types: database"]
    Part["Part Builder: operations, costs, routing"]
    Quote["Quote: saved part/cost snapshot"]
    PO["Customer PO: saved parts, quantities, prices"]
    Traveler["Traveler / Inspection job choices"]
    Invoice["Invoice: PO lines and quoted pricing"]
    Board["Master Schedule / shop-board routes"]
    Machines["Shared physical machines: UUIDs, names, former-name aliases"]
    Capacity["Machine capacity: optional work-center type and availability"]
    ToolChoices["Tooling choices, assembly machine_id and Fusion scope"]
    Presets["Hardcoded High / Standard / Low pricing presets"]
    Materials["Previous Material Planner material names"]
    Plans["Material Planner material choices"]

    Rates --> Part
    Centers -->|"six built-in types only as fallback"| Rates
    Centers --> Board
    Part --> Quote
    Part --> PO
    Quote --> Invoice
    PO --> Invoice
    PO --> Traveler
    Traveler --> Board
    Centers -->|"allowed classification; never inferred from machine name"| Capacity
    Machines --> Capacity --> Board
    Machines --> ToolChoices
    ToolChoices -.->|"new name: unclassified, zero capacity"| Machines
    Presets --> Quote
    Presets --> Invoice
    Materials --> Plans
```

Work-center **types** and individual **machines** are different concepts. Part Builder already
uses the board's work-center type list when that table exists. Tooling and scheduling
share machine IDs; neither turns physical machine names into work-center types.
Renames retain aliases so former import filenames resolve the same machine.

### Quality lookups and asset eligibility

```mermaid
flowchart TD
    Defaults["Built-in starting categories and manufacturers"]
    JSON["Legacy local lookup_lists.json: retained, read once"]
    Shared["Selected database: metrology_lookup_settings"]
    Manager["Metrology: Manage Lookup Lists"]
    Category["Metrology tool Category choices"]
    Manufacturer["Metrology Manufacturer suggestions"]
    Method["Inspection Plan: Inspection Method suggestions"]
    Assets["Metrology tool records in database"]
    Eligible["Inspection Asset Tag choices"]
    Rules["Category match + status / calibration eligibility"]
    Recovery["SQLite backups and Metrology JSON recovery export"]

    Defaults -->|"initial seed only if no legacy file"| Shared
    JSON -.->|"first initialization only; never overwrites existing lists"| Shared
    Manager -->|"atomic per-list edit; stale-edit check"| Shared
    Shared --> Category
    Shared --> Manufacturer
    Shared --> Method
    Shared --> Recovery
    Assets --> Eligible
    Method --> Rules --> Eligible
```

The method list and Metrology categories share the same database-backed store. The legacy
file is no longer an active settings source after initialization; it is never rewritten.
Order, empty lists and saved tool/plan text are preserved. Inspection asset selection still
checks category and eligibility; existing measurement evidence is not rewritten.

## Hardcoded and file-backed choice inventory

| Fields / family | Where choices originate | Editable? / interpretation | Source |
|---|---|---|---|
| Metrology categories and manufacturer suggestions; Inspection methods | Shared database settings, seeded once from legacy JSON or defaults | Manage Lookup Lists edits the database; included in SQLite/JSON recovery. Different PCs cannot silently overwrite a changed list with a stale copy. | [ReferenceData](../packages/metrology-library/src/inspection_tools/reference_data.py), [Inspection loader](../packages/inspection-front-end/src/inspection_front_end/modules/lookup_lists.py#L8) |
| Metrology asset tag format (prefix, category type codes, sequence counter) | Shared database tables `metrology_tag_settings` and `metrology_type_codes`; standard categories have default codes in Python | Administrators edit the prefix and codes in Metrology Settings; the counter is one sequence across all prefixes and types, assigned atomically when a tool is saved. Tags already assigned never change. The old per-PC `settings.json` prefix is no longer read. | [asset tags](../packages/metrology-library/src/inspection_tools/asset_tags.py) |
| Quote History / Crystal Ball inflation adjustment (CPI-U annual averages) | Shared database table `cpi_annual`, seeded once from the bundled BLS values | Only an administrator refreshes it (Update CPI Data...), so every PC uses one table; included in SQLite/JSON recovery. The old per-PC `cpi-annual.json`/`cpi-check.json` files are no longer read. | [inflation](../libs/qms_common/src/qms_common/inflation.py), [updater](../libs/qms_common/src/qms_common/cpi_updates.py) |
| Quote quantity presets and markup reference percentages; Invoice nonquoted presets | Python `QUANTITY_PRESETS` and `MARKUP_REFERENCE_PERCENTAGES` | Preset policy is hardcoded; a quote's actual tiers remain editable/snapshotted. | [quote model](../packages/quote-builder/src/quote_builder/quote_model.py#L23) |
| Operation names, rates, markups and routing defaults | Python defaults seed database records | Manage Operation Rates edits the database. JSON is an optional explicitly supplied alternate store, not the normal suite source. | [defaults](../packages/part-builder/src/part_builder/operation_rates.py#L90), [store selection](../packages/part-builder/src/part_builder/operation_rates.py#L264) |
| Work-center types | Board database; six Python fallback types if the table does not exist | Shared with routing; not a hardcoded-only list. | [work-center choices](../packages/part-builder/src/part_builder/operation_rates.py#L77) |
| Physical machine choices and identities | Shared database registry and aliases; tooling links by `machine_id` | Names are editable in Machine Capacity. New unmatched tooling names have no type or availability until configured. | [shared machines](../libs/qms_common/src/qms_common/machines.py) |
| Expense supplier/payee and expense category defaults | Python seeds, then database records | Editable through Expense Tracker. Supplier seeds are McMaster-Carr, Uline, Amazon and OTHER; these are not the complete runtime list. Tax and Shipping are reserved categories. | [seed definitions](../packages/expense-tracker/src/expense_tracker/expense_model.py#L13), [seeding](../packages/expense-tracker/src/expense_tracker/persistence.py#L79) |
| Tooling item types and assembly roles | Built-in Python lists; custom types/series also saved in database | Manage Types adds custom catalog types/series. Built-in types and roles support application/import behavior. | [tool model](../packages/tooling-library/src/tooling_library/model.py#L9), [custom type combination](../packages/tooling-library/src/tooling_library/model.py#L72) |
| Tooling Churn Operation Type and time-unit suggestions | Mill / Turn and Minutes / Hours in Python | Reusable profile Operation Type is editable text. Part Builder's churn selector also includes the part's actual operation types and saved profile types. | [churn editor](../packages/tooling-library/src/tooling_library/churn_gui.py#L160), [part-specific choices](../packages/part-builder/src/part_builder/tooling_churn_gui.py#L34) |
| Tax Preparation accountant-category choices | Python `TAX_CATEGORIES` | Fixed classification vocabulary; mappings from shop expense categories are database records. Changing buckets is a deliberate reporting-policy change. | [tax categories](../packages/finance/src/finance/tax.py#L18) |
| Contact person's Role suggestions | Purchasing, Accounts Payable, Quality, Engineering, Shipping/Receiving | Suggestions only; users may type another role. These are not employee access roles. | [contact dialog](../packages/customer-registry/src/customer_registry/gui.py#L565) |
| Employment Type / Pay Basis | Python enumerations | Fixed validated choices; employee identities themselves come from Employee Registry. | [employee definitions](../packages/employee-registry/src/employee_registry/persistence.py#L46) |
| Invoice payment method | Blank, Cash, Check, Bank transfer, Card, Other | Fixed validated classification, not a supplier registry. | [payment methods](../packages/invoicing/src/invoicing/persistence.py#L27) |
| Inspection measurement type / units; Metrology range units and status | Shared/Python constants such as in/mm and serviceable/maintenance/retired | Intentional application semantics. Not every such list should become unrestricted master data. | [plan editors](../packages/inspection-front-end/src/inspection_front_end/gui/plan_setup.py#L1196), [range units](../packages/metrology-library/src/inspection_tools/gui.py#L165), [tool status](../packages/metrology-library/src/inspection_tools/gui.py#L683) |
| Schedule/billing status; initial board columns | Python statuses; initial columns seed the database | Status meanings are fixed. Operational work-center columns are database-maintained. | [schedule statuses](../packages/master-schedule/src/master_schedule/schedule_model.py#L32), [board initialization](../packages/master-schedule/src/master_schedule/board_schema.py#L32) |
| Finance account type / classification / budget basis / adjustment type / report basis and periods | Python options | Generally fixed semantics: Checking/Credit Card, Monthly/Annual/Hourly, Revenue/Expense, and report calculations. Account names, statements, scenarios and budgets are database records. | [account type](../packages/finance/src/finance/reconciliation_page.py#L286), [budget options](../packages/finance/src/finance/gui.py#L910), [revenue bases](../packages/finance/src/finance/finance_model.py#L16) |
| Crystal Ball view modes, rank metric, Top N and trend windows | Python UI options | Intentional view controls. Customer/part/year choices are record-derived, not a manually maintained customer list. | [view options](../packages/crystal-ball/src/crystal_ball/gui.py#L178), [rank controls](../packages/crystal-ball/src/crystal_ball/gui.py#L533) |
| Time AM/PM; label Color/Monochrome; Document Inbox record kind | Fixed UI/application choices | Keep constrained unless a feature change adds supported behavior. They are not shop entities. | [time control](../packages/time-tracker/src/time_tracker/gui.py#L35), [label mode](../packages/master-front-end/src/master_front_end/company_profile_dialog.py#L112), [inbox kind](../packages/master-front-end/src/master_front_end/document_inbox.py#L156) |

## Module-by-module source map

| Module | Important field dependencies |
|---|---|
| Contact Registry | Company records are the source; Customer/Supplier/Inactive flags control eligibility. People belong to a company; Role is editable text with fixed suggestions. [Store](../packages/customer-registry/src/customer_registry/persistence.py#L198). |
| Employee Registry | Employee identity/details are database records; Employment Type and Pay Basis are fixed enumerations. [Definitions](../packages/employee-registry/src/employee_registry/persistence.py#L46). |
| Part Builder | Customer from Contact Registry; saved part search from Part Builds; operation choices from Operation Rates; work-center choices from board types with a fallback. [Customer/part fields](../packages/part-builder/src/part_builder/gui.py#L1252), [operation fields](../packages/part-builder/src/part_builder/gui.py#L99). |
| Quote Builder | Customer/code from registry; Requested By from that customer's active people; Salesperson from Employee Registry; parts from saved nonobsolete builds; fixed quantity presets; history filters from saved quotes. [Contact and employee choices](../packages/quote-builder/src/quote_builder/gui.py#L595), [part lookup](../packages/quote-builder/src/quote_builder/gui.py#L461). |
| PO Builder | Customer from registry; part search from builds; order type fixed Standard/Blanket/Release; blanket choices from saved orders. [Fields](../packages/po-builder/src/po_builder/gui.py#L200). |
| Job / Traveler | PO choices from saved, eligible customer POs; relinking uses saved part builds. Not a separate hardcoded customer/part list. [Review choices](../packages/job-traveler/src/job_traveler/review_screen.py#L69). |
| Invoice Builder | Invoice search from saved invoices; PO/line and price basis from business records; address/code/terms/Attn from registry; saved or hardcoded pricing presets; fixed payment-method choices. [Invoice lookup](../packages/invoicing/src/invoicing/gui.py#L216), [pricing](../packages/invoicing/src/invoicing/pricing.py#L38). |
| Master Schedule / Shop Board | Customer filter from schedule rows, not every registry company; fixed business statuses; route types from board stages; physical machines share IDs with tooling and retain their own optional type/capacity settings. [Filters](../packages/master-schedule/src/master_schedule/gui.py#L215), [shared machines](../libs/qms_common/src/qms_common/machines.py). |
| Crystal Ball | Customer/part/year/revision choices from saved demand/history records; report controls are fixed options. A registry-only customer with no demand need not appear in a report filter. [Refresh](../packages/crystal-ball/src/crystal_ball/gui.py#L610). |
| Material Planner | Material suggestions from prior material assignments and plan lines, not a material master registry. Customer/part text can be filled from Part Builder. [Material query](../packages/material-planner/src/material_planner/persistence.py#L217), [line editor](../packages/material-planner/src/material_planner/gui.py#L154). |
| Inspection | Plan Customer from registry; PO-line and certificate pickers from their stores; Inspector from Employee Registry (active employees; signed-in employee is the default, non-administrators limited to themselves; the name is stored as text); measurement types/units fixed; method suggestions from shared database lookup settings; eligible assets from registered Metrology tools. [PO/certificate search](../packages/inspection-front-end/src/inspection_front_end/gui/job_info.py#L155), [inspector choices](../packages/inspection-front-end/src/inspection_front_end/modules/inspectors.py), [category matching](../packages/inspection-front-end/src/inspection_front_end/gui/inspection.py#L743), [asset eligibility](../packages/inspection-front-end/src/inspection_front_end/modules/tool_lookup.py#L21). |
| Material Certificates | Supplier from the shared active registry picker; saved inactive/typed suppliers remain on certificates. Certificate/material/heat details remain record data; this is not a central material-type registry. [Supplier picker](../packages/customer-registry/src/customer_registry/picker.py). |
| Metrology | Category/Manufacturer from shared database settings; local JSON is migration-only. Asset tag prefix, category type codes and the number counter are shared administrator-managed database settings. Tool/asset records remain in the database; range-unit and service-status choices are fixed. [Field factory](../packages/metrology-library/src/inspection_tools/gui.py#L149), [asset tags](../packages/metrology-library/src/inspection_tools/asset_tags.py). |
| Tooling Library | New supplier choices use the shared active registry picker; historical import identities retain inactive lookup. Catalog types are built-in plus database custom types; series/catalog/assembly/churn profile choices come from their stores. Machine choices use the shared registry; assemblies, filters and Fusion scope follow machine IDs. Fusion tool-type mapping is fixed import logic. [Types](../packages/tooling-library/src/tooling_library/model.py#L9), [machines](../libs/qms_common/src/qms_common/machines.py). |
| Sales | Customer documents are organized from Contact Registry identities; no separate hardcoded customer dropdown. [Customer source](../packages/master-front-end/src/master_front_end/sales.py#L73). |
| Expense Tracker | Saved payees/categories are database records. The unreleased picker adds active registry suppliers as choices, searching codes; first use creates/reuses an accounting payee. Existing payees and history remain independent. [Choice loader](../packages/expense-tracker/src/expense_tracker/persistence.py#L159). |
| Finance | Actual reports read invoices/expenses/orders; budget category choices reuse expense categories; scenarios, bank accounts and statements are database records; accountant categories and calculation modes are fixed. Create Expense now shares the registry/payee picker and resolves first-use payees atomically with expense creation and matching. [Entry point](../packages/finance/src/finance/reconciliation_page.py#L574), [tax source](../packages/finance/src/finance/tax.py#L110). |
| Time Tracker / shell access | Employee choices from Employee Registry. Access roles are saved configuration (11 editable templates plus the shop's own, shared with server accounts), distinct from contact-person Role suggestions. Sign-in/access is a shell feature, not a second employee-name list. [Time refresh](../packages/time-tracker/src/time_tracker/gui.py#L250), [access role selector](../packages/master-front-end/src/master_front_end/access_dialog.py#L173). |

Inspection job workbooks, Fusion import files, explicitly imported historical workbooks and
the bundled example tooling JSON are record/import/demo inputs. Their mere presence does not
make them live master dropdown sources. Operation-rate JSON support is similarly distinct
from the normal database-backed operation-rate editor.

## What was verified

Using a disposable database:

- The original audit confirmed that unused registry suppliers were missing from Finance's
  accounting-only picker. Regression tests now cover the shared picker, first-use payee
  creation, existing-ID reuse, current eligibility, cancellation and transactional rollback.
- The original audit found inactive suppliers in Tooling and Material Certificate choices.
  The shared picker now filters these consistently, with regression tests for inactive
  history, reactivation, role changes and stale selections.
- Capacity machines now appear in Tooling choices even before they have assemblies.
  Migration, renames/old import names, zero-capacity unclassified machines and ID-scoped
  conflicts are covered by regression tests.

The initial Expense Tracker fix passed 200 tests including front-end recovery. After Finance
integration, 234 targeted Expense Tracker, Contact Registry and Finance tests passed.
Selector standardization passed 303 targeted tests across Contact Registry, Tooling, Material
Certificates, Quote choices, type-ahead and Document Inbox. No new tester installer was published.
Shared lookup migration/error handling passed 197 focused tests, including two-process
initialization, stale-edit refusal, rollback, database selection, and SQLite/JSON recovery;
one previously documented Windows Tk menu test was excluded.
Shared machine identity passed 407 targeted tooling/scheduling/recovery/example tests,
including unchanged pending editor fields, migration collision rollback, legacy exports,
rename aliases and incomplete current-export rejection.
The CPI move to the shared database passed 581 targeted CPI, Quote Builder, Crystal Ball,
access and recovery tests, including seed-once, stale-PC refresh, failed-write rollback,
administrator gating, and SQLite/JSON recovery with an older snapshot.

## Suggested order of work

1. Bring Finance's Create Expense onto the same supplier-selection workflow: **done in source**.
2. Standardize active/inactive handling across registry-backed selectors: **done in source**.
3. Move Metrology/Inspection reference lists to shared database-backed settings and make
   lookup failures visible: **done in source**.
4. Unify machine identity across scheduling and tooling without conflating machine names
   with work-center types: **done in source**.
5. Move CPI inflation data into the shared database as an administrator-only update:
   **done in source**.
6. Decide the Metrology asset-tag format and move it out of the per-PC settings file:
   **done in source** (`PREFIX-TYPE-NUMBER`, shared database, administrator-managed).
7. Replace Inspection's free-text Inspector with an Employee Registry pull-down defaulting to the
   signed-in employee: **done in source**.
8. Decide whether shop-wide pricing presets should be editable.

Keep genuine behavior enums constrained. For business master data, prefer a single owner,
stable IDs, clear eligibility rules and refresh-on-open. For issued documents and accounting
history, preserve deliberate snapshots rather than rewriting the past.
