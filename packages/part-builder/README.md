# Part Builder

Describes how a part is built and what it costs to build one: an ordered Build Steps list
(costed operations, charge-only lines, and production notes) keeps production instructions
beside the operations they support. Costed operation rows use a persistent, shared Shop Rate,
and an Additional Expenses table adds any part-specific costs (material, outside processing,
packaging, etc.). Each Op Type is classified as **Value Add?**; the build cost is separated into
value-add work and other charges so Quote Builder only applies quantity-tier markup to eligible
work. This is the upstream source of a part's process requirements and build cost for Quote
Builder, which loads a saved
part build, applies customer/quantity-tier markup, and produces the actual quote.

**Status:** first working pass. Recreates a scoped-down version of the "how is this part
built" half of the "Quote Sheet" tab from `TEMPLATE FILES/TRAVELER QUOTE 7_1 .xlsx` (the Excel
workbook this business used before this suite existed). The customer/quote header and
quantity-tier pricing half of that tab now lives in [Quote Builder](../quote-builder/README.md).

See the root [README](../../README.md) for how this module fits into the overall suite, and
[ENTITY_KEYS.md](../../libs/qms_common/ENTITY_KEYS.md) for the entity-key convention this
module's schema should follow as persistence is built out.

## What's built

- **Sub Component / assembly BOM** - add a **Sub Component** build step, then edit its
  automatically linked row in **Additional Expenses**. **Select Part...** uses the saved-part
  picker; choose the component's saved build/revision and enter its positive whole-number
  **Quantity per assembly**. The dialog previews current build costs, not a standalone selling
  price. Purchased components and stock retain their existing calculators.
  - Links, quantities and the assembly's pricing preference survive Save, JSON, drafts and
    recovery (Part Builder schema v9). Opening/calculating an assembly reads its components'
    current saved costs; ordinary expense edits do not overwrite those component builds.
  - Manufactured labor remains value-add; materials, tooling and other charges keep their
    existing treatment. Quantity-dependent outside services are included when Quote Builder
    has a quantity, not in this fixed build-cost preview.
  - Nested assemblies and reused components are supported. Incomplete selections, missing
    builds, invalid quantities and circular links are explicitly refused for saving/pricing.
    A linked component cannot be deleted while used by an assembly or a frozen assembly quote.
    New-work warnings also check obsolete components inside assemblies.
  - **Assembly pricing** defaults to **Component quantities**: each component's total required
    quantity determines its labor markup. **Assembly quantity** instead applies the finished
    assembly's labor markup to all in-house work. The outermost assembly governs nested builds.
    See [Quote Builder](../quote-builder/README.md) for comparison and frozen pricing.
  - **Commodity** passes manufactured components through at build cost, including nested
    assembly labor, without their quantity-tier markup. Only the finished assembly's own labor
    receives that markup. All outsourced operations, including assembly-level work, use
    **Minimum Cost / Piece x Service Markup**, ignoring batch minimum charges. This assumes
    production batches large enough to reach those unit-cost floors; check the configured
    per-piece costs before using it for an order. Existing pricing policies remain available.
  - Component jobs, readiness and Schedule/Board rows are generated when an order for the
    assembly is saved in Job Builder (see the Job Traveler README); this module only authors
    and costs the BOM.

- **Single-window operation editing** - Manage Operation Rates **Add...** and **Edit...**
  show one form for Op Type, Value Add classification, rate ratio, minimum charge/cost,
  markup, standard time/charge, work center and default routing time. **Save** validates
  and persists all fields together; **Cancel** discards the edits. Invalid values,
  duplicate names and save errors leave the form open with the entered values retained.
  The **Work Center...** shortcut remains available for routing-only changes.

- **Saving existing builds** - older records sharing a customer, part number and revision
  remain editable in place. Save updates only the opened record; it does not merge or delete
  other builds. Creating a new duplicate or changing another build to a conflicting identity
  is still blocked (ignoring case and surrounding whitespace).
  - Saves and lifecycle changes check the version loaded by the editor. If another window
    has changed the record, the stale write is refused; reload and reapply your changes.
    Part Builder schema v10 adds an edit-version token, carried in drafts and recovery.
    Update every client before relying on this protection; older clients do not check it.

- **Save As for part families** - right-click **Save** and choose **Save As...**. Enter the
  new part number and revision; the current customer, description, build steps, expenses,
  tooling churn and assembly settings are copied, including unsaved edits. The original
  saved build is unchanged, and the editor switches to the new independent, Active build.
  An existing customer/part/revision cannot be overwritten by Save As.
  **Copy manufacturing drawings** is off by default; enable it to copy only the original
  build's stored drawings into the new revision folder. Source files are never changed;
  inspection plans and other documents are not copied. A drawing-copy failure explicitly
  reports that the new build was saved and lets you finish with **Add Drawings...**.

- **Default routing time** - Manage Operation Rates shows **Default Routing Min/Piece**
  beside **Work Center Type**. Select an operation and use **Work Center...** to edit both.
  Kanban uses this time when a matching Part Build step has no positive minutes; positive
  build times take precedence. Existing Inspection types initially default to 1 minute per
  part; other types (including Material Certs) default to 0. Explicit zero defaults stay zero.
  This is a planning estimate only, separate from **Std Min**, shop rates and pricing.
  Changes affect unfrozen/new routes, not already saved routes or production progress.
  Defaults persist in the database, JSON rate files and recovery exports (schema v8).

Deletion and folder cleanup share the conservative checks in `reference_checks.py`;
neither workflow imports the other's implementation. Checks and deletion safeguards are unchanged.

- **Refresh efficiency** - operation/expense redraws and build-cost summaries share one
  operation-rate read per calculation, including nested summaries. The snapshot expires
  when that calculation finishes (also on errors); the next redraw reads current settings.
  Prices, service classifications and markup calculations are unchanged.

- **Part lifecycle** - each saved build/revision has one reversible **Active / Obsolete**
  status. **Mark Obsolete...** and **Reactivate...** sit below Revision beside the Customer row.
  Save or discard edits first, then enter an optional reason (Cancel makes no change).
  Opening an obsolete build shows an **OBSOLETE** banner and the last change's UTC timestamp,
  Windows/login username and reason. Retirement does not alter operations, costs, quotes,
  orders, jobs, invoices, inspection workbooks, sales history, material plans or documents.
  Older databases migrate to Active (Part Builder schema v6); metadata travels in JSON,
  drafts and recovery exports. Ordinary saves cannot overwrite status changed in another
  open window. Obsolete builds retain their identity and are reactivated explicitly.
  - Part Builder **Open...**, Quote/PO/Traveler **Load Part Build...** and Inspection
    **Select Part...** hide obsolete builds by default and have a **Show obsolete** checkbox.
    The **Part Builder** menu has a **Show obsolete in part search** checkbutton.
    New-work type-ahead only suggests active builds. History lookups, existing documents and
    reports still resolve obsolete builds.
  - Using a revealed obsolete build for new quotes, PO lines, jobs or an inspection plan
    requires a Yes/No warning. Yes permits the work without reactivating it; No keeps the
    previous selection. Status is rechecked when adding/saving new work (including PO batch
    jobs, copied orders/quotes and restored drafts), so retirement after staging is not missed.
    An accepted warning is remembered by that screen for that status-change timestamp to avoid
    prompting again at every step; a new quote/order/traveler clears that approval.
    Existing unchanged historical records remain editable without an obsolete-use warning.
  - **Part Builder > Delete Part Build...** is for genuinely unused/test builds. Database references are checked by
    explicit part-build ID and by customer/part/revision for frozen quote lines, PO/invoice
    lines, jobs/travelers, Crystal Ball and material plans. Workbooks in the registered or
    conventional revision folder (including old nested inspection folders) conservatively
    count as history. Used builds list their references and offer **Mark Obsolete** instead.
    Deletion is refused if the document root/linked folder cannot be checked.
  - Unused builds require typing `DELETE`; a consistent database backup and readable module
    exports are created first beside the database in `<database>_backups/<timestamp>`.
    Reference checks are repeated under a database write lock. Backup failures abort deletion.
    Only the build, owned operation/expense rows and its `record_folders` link are removed.
    **No files or folders are deleted**, and File Explorer can show the retained folder.
    Unregistered inspection files stored outside known part folders cannot be discovered by
    this check; they are never modified. Use Obsolete rather than Delete when unsure.
    In API mode, reference checks, the inspection-folder scan and recovery snapshot run on the
    API host; configure its document root and PostgreSQL backup settings
    ([see server setup](../../docs/postgresql-server.md#4-set-up-server-side-backups)).
    In Qt, review retained revision folders in **Database > Document Management > Folder Cleanup**.
    A monthly review notice offers cleanup; selected eligible folders require a separate
    `DELETE` confirmation before their files are permanently removed. Orphans cannot be deleted
    here. In Qt, select one standard revision folder and choose **Rebuild Part...** to link
    its existing files to a blank part. Confirm the Part # and revision; the customer comes
    from the folder. Rebuilding reuses the tagged part ID (or creates one if untagged) and
    removes the `ORPHANED - ` prefix without replacing another folder. See
    [Folder Cleanup](../master-front-end/README.md) for safeguards and document backup advice.

- **Manufacturing drawings** - the header's **Manufacturing Drawings** box lists the clean
  prints kept in the part revision's `DRAWINGS` folder (inside the Document Folder). Use
  **Add Drawings...** or drop files on the box to copy them in; **Open** and **Show in Explorer**
  work on the selection. **Remove Selected...** permanently deletes the selected stored copies
  after confirmation (including from the shared document folder on other computers); original
  source files and Inspection Plan working copies are left untouched. Deletion cannot be undone,
  and any files that cannot be removed are reported. A saved build with no drawing shows a "No manufacturing drawing on file"
  reminder. Clean copies are never overwritten (a second file with the same name gets `-02`) and
  the app never edits them; a new revision starts with an empty box because the print changes
  with the revision. In the Quality Builder, picking a clean drawing as the Inspection PDF
  makes a `<part> REV x BALLOONED.pdf` working copy directly in the revision folder and uses
  that instead. Inspection Plan's **Select Part...** reuses the same saved-part picker as
  Part Builder's **Open...**, loading a saved inspection plan or prefilling its details and
  offering these attached drawings for a new plan.
- **Operation order and standards** - in **Manage Operation Rates**, select an operation and use
  **Move Up / Move Down** to set your preferred sequence. Each move saves immediately to the
  shared database; reopening the window and the **Add/Edit Step** operation dropdown use that
  exact order, without re-sorting by name or classification. New operations append at the end;
  editing an operation keeps its position. Existing databases without an order start with
  value-add operations first, then non-value-add operations, then services, alphabetically
  within each group. Custom ordering does not rearrange any saved part's Build Steps.
  Customer and operation dropdowns
  support prefix typing; readonly dropdowns support initial-letter jumps. **Manage Operation
  Rates** stores **Std Min** and **Std Charge** for each value-add operation. In Add/Edit Step,
  **Use Standard Time / Charge** copies both into the step; custom values remain editable.
  Operation cost is `minutes x cost/minute + line charge`: set charge to zero for time-only
  work, or minutes to zero for a flat charge. Standards start at zero and do not silently
  reprice existing steps or frozen quotes. The rates table scrolls horizontally to reach all
  columns. Non-value-add expenses and service minimum-charge costing retain their existing
  workflows. The vertical scrollbar sits alongside the table and the horizontal scrollbar
  directly below it; saved ordering is also included in recovery exports.

- **Operation work centers** - in **Manage Operation Rates**, select an operation type and
  choose **Work Center...** to save its default work-center type (Turn -> Lathe, Mill -> Mill).
  Blank means unassigned. Known types receive initial defaults; unknown types need a choice.
  Use **Master Schedule > Board > Add Work Center...** for additional types such as Welding.
  In **Add/Edit Step**, **Work Center Override** overrides that type default for this one
  operation; leave it blank to inherit. Notes and charge-only steps have no work center.
  Defaults and overrides are independent of costing and survive database/JSON saves,
  drafts, copying builds and recovery; old steps inherit defaults (schema v7).
  The board suggests the operation override first, then the saved type default. Matching
  traveler/build sequences are required to apply build overrides safely. Route Review can
  still override the center just for one PO line. Reviewed routes retain their frozen
  centers when type defaults change; changing a build override requires explicit re-review
  without silently erasing progress.
  Centers represent overall work types, not specific machines. All Lathe operations
  contribute to Lathe load, including repeat visits. **Board > Machine Capacity...** configures
  individual machines' available hours/day and working weekdays, rolled up by type.
  Individual job assignment and machine-level job load remain future work; do not use machine names as separate
  center types if their load should roll up together.

- **Part Info** - header fields (Part #, Revision, Customer, Description). Customer is
  a Customer Registry dropdown that still accepts typed names (same as Quote Builder) and is recorded here so a part
  build can be found/sorted by customer even before a quote exists - see
  [Future Customer Registry integration](../quote-builder/README.md#whats-built) in Quote
  Builder's README for the planned registry-backed replacement.
- **Ordered Build Steps** - one ordered list containing costed operations, charge-only lines,
  and production notes. Operations use an Op Type (looked up against an editable Operation
  Rates reference table for its $/min), Description / Notes, Total Min., optional Line Charge,
  and computed Op Total. With no Op Type, a row is a note (no cost) or a charge-only line
  (flat Line Charge, no minutes). This keeps useful context such as stock numbers, material
  callouts, fixture instructions, and inspection reminders beside the operations they support.
  Note and charge-only rows are visually distinguished; build steps can be moved up/down to
  keep their sequence correct. **Purchase Stock** is a non-value-add process signal only: it
  accepts no time or line charge, and its row points the user to Additional Expenses, which
  automatically gets a linked expense row for its stock cost (see below). See
  [ADR 0007](../../docs/adr/0007-purchase-stock-expense-requirement.md) (superseded) and
  [ADR 0010](../../docs/adr/0010-standardized-non-value-add-expense-editing.md). A
  **Service**-classified Op Type (e.g. an outside finish billed with a minimum charge, see
  below) behaves the same way: no time or line charge here, since its real per-part cost is
  quantity-dependent and only known in Quote Builder. See
  [ADR 0011](../../docs/adr/0011-service-op-type-minimum-charge-pricing.md).
- **Additional Expenses table** - a named list of part-specific costs. Every non-value-add
  operation - including Purchase Stock - automatically has a linked row named `Op# - Op Type`;
  its name tracks the operation's current position/type, but its cost is yours to define and
  is never silently overwritten once set. Linked rows are fully editable in the same Add/Edit
  Expense dialog as manual rows, using the calculators below (only the row's Name field stays
  disabled, since it's auto-managed); removing a linked row directly is still blocked - remove
  or reclassify its source operation instead. See
  [ADR 0008](../../docs/adr/0008-non-value-add-operation-expenses.md) (superseded in part) and
  [ADR 0010](../../docs/adr/0010-standardized-non-value-add-expense-editing.md). Other expense
  lines are entered in one of four modes, selected by radio button in the Add/Edit Expense
  dialog:
  - **Flat cost** - a name and a dollar amount (e.g. "Outside Heat Treat: $2.00"). Charged
    as-entered, with no markup applied.
  - **Purchased component** - for parts that consume only some of a purchased package (e.g.
    screws, o-rings, bearings bought in a box of several), enter **Pkg Qty** (units per
    package), **Asm Qty** (units this part uses), and **Cost per Pkg** (the package's purchase
    cost); the raw cost attributed to this part is derived as `Cost per Pkg / Pkg Qty * Asm
    Qty`, matching the original workbook's "PURCHASE COMPONENT" block (`Y15 = Y14/Y13*Z13`).
    Negative values are rejected.
    Unlike value-add operations (Mill, Turn, Inspect, ...), a purchased component is a vendor's
    invoice being resold, so the "Purchase Component" Op Type's **Service Markup** (15% by
    default; editable in Manage Operation Rates, same as every other Op Type) is applied on
    top to get the amount actually charged - previewed live in the dialog as both "Cost per
    Asm (raw)" and "Charge (with markup)". The expense table's Basis column summarizes this
    (e.g. "1 of 10 @ $60.40/pkg (x1.15 markup)"); flat-cost rows leave it blank.
  - **Bar stock / Plate stock** - for a part cut from a purchased bar or plate that yields
    several parts, a built-in quick calculator derives **Parts Per Bar/Plate** so the per-part
    cost never has to be worked out outside the program:
    - *Bar stock*: enter Bar Length (ft, in) and Cut Length (in), then press "Calculate Parts
      Per Bar" to fill Parts Per Bar with `floor(bar length in inches / cut length)`, matching
      the workbook's "PARTS PER BAR CALC" block.
    - *Plate stock*: enter Part Dimension X/Y and Plate Dimension X/Y, then press "Calculate
      Parts Per Plate" to fill Parts Per Plate with `floor(plate X / part X) * floor(plate Y /
      part Y)`, matching the workbook's "PARTS PER PLATE CALC" block.
    - Either way, enter **Cost Per Bar/Plate** (the stock's purchase cost); the raw per-part
      cost is `Cost Per Bar/Plate / Parts Per Bar/Plate`, matching the workbook's "PURCHASE BAR
      STOCK" / "PURCHASE PLATE STOCK" blocks. The "Calculate" button only fills Parts Per
      Bar/Plate - it stays editable afterward, so typing in a manual override isn't silently
      overwritten by later edits to the calculator's own inputs.
    - Like purchased components, bar/plate stock is a vendor's material being resold, so the
      "Purchase Stock" Op Type's Service Markup (15% by default) is applied on top, previewed
      live as "Cost per part (raw)" and "Charge (with markup)". The expense table's Basis
      column summarizes this (e.g. "288 parts/plate @ $9600.00/plate (x1.15 markup)").
  - For a Purchase Stock build step's linked expense, pick whichever of the four modes best
    matches how its cost is known (flat, purchased component, or bar/plate stock) and fill it in
    directly on that row - no separate manual expense is needed.
  - **Tooling Churn...** calculates normal cutter/insert wear by operation type (see below).
    Finish-specific calculators remain deferred.
- **Cost breakdown** - value-add operation cost plus non-value-add operation/service charges and
  other Additional Expenses (each flat cost as-entered, or purchased-component/bar/plate-stock
  cost after its Service Markup). Quote Builder applies customer/quantity markup only to the
  value-add portion, then adds other charges. The screen's total build cost is the sum of both
  portions.
- **Manage Operation Rates** - a dialog (also reachable from the module's menu when embedded
  in the master front end) with a single, persistent **Shop Rate ($/hr)** field plus a table of
  every Op Type's **Value Add?** classification and **Shop Rate Ratio** (Cost $/Hr and Cost
  $/Min are derived, read-only:
  `Cost/Hr = Shop Rate x Ratio`, `Cost/Min = Cost/Hr / 60`). This matches "Info Tables" cell
  `F2` (the shop rate) and `Table2` in the original workbook: bump the Shop Rate once (e.g.
  once a year for economic changes) and every operation's cost re-prices automatically,
  without re-entering anything per Op Type. **Value Add?** is a 3-way classification - **Yes**
  (value-add services like Mill, Turn, Hand Work, which receive the Quote Builder quantity-tier
  markup), **No** (flat non-value-add types like purchased material/finishing/outside
  processing, which use their own Service Markup), or **Service** (an outside service billed
  with a quantity-dependent minimum charge and minimum per-unit cost floor - see
  [ADR 0011](../../docs/adr/0011-service-op-type-minimum-charge-pricing.md) and
  [Quote Builder's README](../quote-builder/README.md#whats-built) for how the floor is
  allocated per quote quantity). Min Charge and Min Cost are both editable per Op Type here; no
  default Op Type is pre-classified as Service (including the Finish-* ops that already carry a
  Min Charge) - reclassify one explicitly if it should use this pricing. Settings are persisted
  in the shared SQLite database and included in its Part Builder JSON recovery export. A new
  database starts with neutral default rates.
  Purchased-component expenses use the **Purchase Component** Op Type's Service Markup;
  bar/plate-stock expenses use the **Purchase Stock** Op Type's Service Markup.
- **New / Open / Save** - part builds are stored as relational records in the selected
  Open ERP SQLite database. Each part build, ordered step, and expense has a UUID; part builds
  can be searched in the database-backed Open dialog. The Open dialog's list shows Customer
  alongside Part #, Revision, Description, and Last Saved; a search box filters by Part # or
  Customer, and clicking any column header sorts by it (e.g. to group every part build by
  Customer). Right-click **Save** for **Save As...** (see above). A new build with the same customer, part number
  and revision (case-insensitive) is refused; open the existing record to edit it. Changing
  an existing build to another saved build's identity is also refused. No duplicate records
  are automatically merged. Recovery snapshots also export the module's tables as readable JSON.
- **Opened from Master Schedule** - its right-click *Open in Part Builder...* calls
  `PartBuilderFrame.open_part_for(customer, part, rev, part_build_id)`. It shows the existing build
  (the PO line's linked build, else `PartBuildStore.find_id`: newest for the part/rev, preferring that
  customer's, which is the same lookup Invoice Builder prices from). If there is none, it starts a new
  build with Part Info filled in. It asks to save unsaved changes in the open build first.

## Deferred to a later pass

Per-finish-type cost tables and job-specific tooling/fixture purchase amortization are not yet
built. Their effect on a part's cost can be approximated by manually-entered Additional Expense
flat-cost lines. Normal consumable tooling wear is now supported separately below. Non-labor Op
Types (Purchase Stock, Amortize - Tooling/Fixtures, Finish - *, Outsource - *) default to a
Shop Rate Ratio of `0.0` pending real cost data for those.

## Tooling churn: normal cutter and insert wear

Open **Tooling Churn...** in **Additional Expenses**. Add a breakdown for **Mill**, **Turn**, or another
operation type, and optionally apply a reusable profile from
[Tooling Library](../tooling-library/README.md#tooling-churn). A profile is copied into the part,
not kept live-linked; customize its percentages, life estimates and replacement-price snapshots.

All matching operation-type steps contribute their Part Builder minutes, across setups.
Inspection, sawing and other types do not contribute to a Mill breakdown.
Fusion's total program/tool times are calculator inputs only: a 4-minute tool in a 5-minute
Fusion program yields 80%; if Part Builder estimates 7 minutes, that tool consumes 5.6 minutes.
Changing the build time recalculates wear without replacing your chosen percentages.

Enter replacement cost per piece and expected life in minutes or hours. Inserts can specify
several pieces changed together and several usable edges; life is per edge.
The formula is `cost x pieces x tool minutes / (life minutes x edges)`.
Usage must total at most 100%; the remainder covers non-cutting/unassigned time.
Missing prices, nonpositive life and invalid numbers are rejected rather than counted as free wear.

**Apply to Part** stages edits; **Save** persists them with the part. Cancel leaves the part unchanged.
Generated **Tooling Churn - Mill/Turn** rows appear in Additional Expenses and update when build-step
times change. Double-click one to reopen the calculator; remove its breakdown there.
No matching timed steps means $0, with an explicit notice in the calculator.

Wear is added once to **Other Charges**, without service or customer/quantity markup.
Quote Builder snapshots that amount with the other part costs, so existing quotes remain unchanged.
Do not duplicate the allowance in manual expenses or in your shop rate.
Catalog prices change estimates only through **Update Prices from Catalog**.
Saved profiles survive profile/catalog deletion and participate in JSON files, session drafts
and database recovery. Database schema v5 stores them in the readable `tooling_churn_json` column
of `part_builds`; older builds default to no churn.


## Layout

- `pyproject.toml` - package metadata, dependencies, and the console-script entry point.
- `src/part_builder/`
  - `operation_rates.py` - SQLite-backed Shop Rate + Op Type -> Shop Rate Ratio reference table,
    with `cost_per_hour()`/`cost_per_min()` derived on the fly and one-time import from the
    previous JSON configuration format.
  - `part_model.py` - the `PartBuild`/`OperationLine`/`ExpenseLine` data model and calculation
    engine with JSON export/import representation; operation rows also represent note-only and
    charge-only build steps.
  - `persistence.py` - SQLite schema and repository for saved part builds in the suite database.
  - `gui.py` - the `PartBuilderFrame` screen and its Add/Edit dialogs.
  - `app.py` - `build_content()`/`add_menu()`, the embeddable entry points used by both
    `__main__.py` (standalone) and the master front end shell.
- `tests/` - pytest test suite for this module (currently covers the calculation model and
  operation-rates reference data; GUI construction is smoke-tested manually).
