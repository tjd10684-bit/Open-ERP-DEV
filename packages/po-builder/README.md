# PO Builder

Historical schedule prices live in `historical_order_line_prices`, keyed by PO line with
the source unit price, original worksheet total, import batch and source-row reference.
An optional reviewed `reporting_year` preserves source workbook-year metadata without changing
the original PO received date or line due date. It does not override Finance's selected
date basis or Crystal Ball's due-date year.
They survive ordinary saves of retained line IDs and are included in JSON recovery.
They are not invoice/payment evidence: Crystal Ball can value historical orders, while
Finance shows a separate historical series excluded from actuals and forecasts.

Records that a customer purchase order came in, and what was ordered against it: a PO header
(PO #, Customer, Date Received) and a list of lines, each sourced from a saved Part Builder part
build with its own Quantity, Due Date and optional Unit Price. It is the front door for new work entering
the shop; Job Builder creates production jobs from saved Standard or Release orders.

**Status:** first working pass. Header + PO Lines, New/Open/Save against the shared Open ERP
SQLite database, and a searchable "Load Part Build..." picker matching Part Builder's. Does not
create `Job` records itself or link back to a specific Quote line.

See the root [README](../../README.md) for how this module fits into the overall suite, and
[ENTITY_KEYS.md](../../libs/qms_common/ENTITY_KEYS.md) for the entity-key convention this
module's schema follows.

## What's built

- **Order Type** - **Standard** for an ordinary order, **Blanket** for a total commitment,
  or **Release** for work drawn against a saved Blanket. This is separate from production
  status: a Release still progresses through NEW, IN PROCESS, DELIVERED and PAID.
  For a new Blanket, enter the **total committed quantities** by part/revision and save.
  Create a separate Release, select its **Parent Blanket**, and enter the quantities/due
  dates being released. **Parent Blanket** is hidden and disabled for Standard and Blanket
  orders; it appears automatically when Order Type is Release, including loaded orders/drafts.
  The customer must match and each part/revision must exist on the
  parent (comparison ignores case and surrounding whitespace).
  Master Schedule's Blankets tab automatically subtracts all linked Release quantities,
  including closed history. Saving rejects over-release and parent edits that invalidate
  existing releases. Ordinary commitments cannot receive jobs, deliveries or invoices;
  create those on the Release, not its parent. The exception is Master Schedule's final
  blanket closeout, which creates an invoice and jobs for the unreleased remainder while
  preserving the original commitment quantity. Parent selections show the PO, customer and
  identity fragment to distinguish duplicate PO numbers.
  A blanket closed out from Master Schedule (*Close Blanket...*) is locked: saving the blanket
  PO, adding a release, or increasing a quantity on an existing release names the closeout
  invoice and refuses the change. Other edits to existing releases still save.
- **Permanent release references** - keep the customer's actual PO # in the header.
  Saving a Release whose PO # already ends in a typed reference (`78051-R04`) asks whether to
  save the plain number (`78051`, recommended), keep it as typed, or cancel; it asks only
  when the PO # is new or changed, and an unattended timeout save keeps a draft instead.
  `release_reference()` never doubles a matching suffix (packing labels once printed
  `78051-R04-R04` for such a release).
  The parent displays as `78051 - Blanket`; its releases display as `78051-R01`,
  `78051-R02`, etc., based on the parent number. The sequence is allocated atomically on
  the first successful save, independently per blanket. Saving/editing quantities or dates
  does not renumber it; deleted numbers are never reused. A numbered release cannot change
  its parent or order type. The generated reference appears above the editor and in PO
  searches/pickers throughout the suite. Database schema v4 stores `release_number` and
  the parent's high-water `release_counter`, both included in readable recovery exports.
  Existing unnumbered releases migrate by earliest line due date, with received date,
  creation timestamp and ID breaking ties; undated orders sort last. New releases thereafter
  get the next number, even when their due dates are earlier. Record and line UUIDs and
  customer PO numbers remain unchanged.
  New release folders include `RELEASE R01 - <due date>`; existing tagged folders are reused
  in place, not renamed. Existing PDFs/workbooks are not rewritten automatically.
- **Existing records** - old orders remain Standard; legacy manual BLANKET balance rows
  continue using their original remaining-balance convention. No relationships are guessed
  or imported records rewritten. Do not simply reclassify a legacy remaining balance as a
  new total commitment; deliberately reorganize the total commitment and its separate releases
  first. The save guard prevents that ambiguous conversion.
- **Keyboard and layout** - customer prefix typing completes matching registry names while
  still allowing unmatched names; readonly dropdowns jump/cycle by initial letter. The screen
  scrolls vertically to keep new header fields and line actions accessible in smaller windows.

- **Customer / PO Info** - header fields (PO #, Customer, Date Received). A new PO defaults
  Date Received to today; use **Choose...** to pick another date, or type one directly. The
  date is stored as `YYYY-MM-DD`. Hover over Date Received or its input for format/default
  help; hover over Parent Blanket or its dropdown for the blanket/release explanation.
  These hints do not take up rows in the form.
- **Customer Documents** - keeps the customer's PO PDF, terms and other paperwork with the
  order, styled like Part Builder's Customer Drawings box. Drop files on
  the compact two-row list or use **Add Documents...**, even before saving the PO.
  Unsaved attachments show **Filed on Save** and can be opened while entering the order;
  Save copies them straight into the PO's order folder (sources are never changed).
  Keep the source files in place until Save. Pending attachments count as unsaved changes
  and are included in session drafts; missing sources remain visible with a warning.
  A cancelled folder setup or failed copy leaves attachments pending for the next Save
  (the PO itself may already be saved). Saved POs without pending attachments file new
  documents immediately. **Open** (or double-click) and **Remove Selected...**
  work on the selection. Removing a pending attachment only removes its reference;
  removing a filed attachment requires confirmation and deletes only the stored copy. The list
  shows the order folder's own files, not Release subfolders. Gather Documents picks up these
  PDFs automatically.
- **Supporting files (Qt)** - **Change Quantity...**, **Change Due Date...** and
  **Cancel / Review Line...** upload attachments to **Customer Documents** through the
  workspace API. Open them from that list without a shared drive. Each changed line's
  history records the stored names, including any numbered copies. If a file fails to
  upload, the line change stops. Files already uploaded stay with the PO; retrying with
  the same names and contents reuses them.
- **Load Part Build...** - opens a searchable tree-view picker (search by Part # or Customer,
  click-to-sort any column) listing every saved part build in the shared database, matching
  Part Builder's own "Open Part Build" dialog. Selecting one stages its Part # and Revision in
  the Add PO Line panel.
- **PO Lines (Qt)** shows each linked part build's description. Older unlinked lines use a
  customer, part number and revision match. Drag headings to reorder columns or drag their
  edges to resize them. The layout is saved locally for this user. Right-click a heading
  and choose **Reset Columns** to restore the defaults.
- **Add PO Line** - labels sit above the aligned Part #, Revision, Quantity and Due Date inputs;
  Revision and Quantity use matching compact widths.
  **Unit Price**, above Due Date, is optional. On a Release, selecting the parent Blanket
  and matching customer, part and revision fills it without waiting for the release quantity.
  PO Builder uses the first priced matching blanket line in PO order: its saved unit price,
  or a quote for that line's original quantity. Without a blanket price, the usual lookup
  uses the most recently saved quote matching the customer, part, revision and ordered quantity.
  If neither has a price, the field stays blank; earlier releases' overrides are not reused.
  Override or clear the price before adding. Changing the release quantity keeps a blanket-based
  override; for quantity-based quotes it refreshes the lookup. Prices must be finite and
  nonnegative; blank means unknown, not zero. Added prices are frozen, not linked to later changes.
  With a part build staged, enter a Quantity and a Due Date (required; use
  **Choose...** for a date picker, or type `YYYY-MM-DD` directly), then **Add to PO** to freeze
  that Part #/Revision/Quantity/Due Date as a new row in **PO Lines**. The same part can be
  added more than once at different quantities/due dates - each PO Line is independent and never
  recalculated after it's added, even if the source part build later changes.
- **PO Lines** - the frozen list of everything ordered on this PO. Select a row and **Remove**
  to delete it before saving. Ctrl/Shift-click selects several rows for **Change Quantity...** or
  **Change Due Date...**;
  Remove, Edit Unit Price and Cancel / Review Line work on one row at a time.
  **Edit Unit Price...** changes or clears only the selected line's price, retaining its UUID
  and all traveler/invoice links. Save persists the change; Cancel leaves it unchanged.
  Unit prices and staged input (including invalid draft text) participate in unsaved-change
  tracking and draft recovery. Schema v7 adds nullable `unit_price` without backfilling old lines;
  JSON exports include it, and older exports restore with blank prices.
  Master Schedule and Finance planning use the latest invoice price, then the saved PO price,
  then an exact quote match. PO estimates are not actual revenue or receivables.
  Invoice Builder and Schedule Deliver default to the PO price before looking for a quote.
  Existing invoice amounts never change when a PO price is edited.
- **Change Quantity...** (Qt) records the old and new quantities, the signed-in employee, and any
  supporting files on saved lines (schema v10, `purchase_order_quantity_changes`). Several selected
  lines change together or not at all, and unit prices stay as they are. A line cannot go below its
  shipped or invoiced quantity, blanket/release limits apply as on Save, and closed, cancelled or
  on-hold lines are refused. Existing jobs, travelers and material plans keep their quantities
  until reviewed. Save refuses to overwrite a line with recorded quantity changes.
- **Change Due Date...** records the old and new dates, the signed-in employee, and any
  supporting files on a saved line. Master Schedule shows the new date; existing jobs and
  travelers keep their reviewed dates until updated in Job Builder. With several lines selected
  (for example every line of an extended blanket), one new date and one set of supporting files
  apply to all of them together; each line keeps its own history. Cancelled or on-hold lines and
  lines already on that date are skipped and listed.
- **Cancel / Review Line...** records the reason and cancels only the remaining unshipped,
  unbilled quantity. Linked work, material plans, or billing put the line on hold until staff
  review it and confirm. Existing jobs, travelers, invoices, and original PO quantities are
  retained. Cancel a Release line, not the parent Blanket commitment.
- **New PO / Open... / Save** - mirrors Quote Builder's file toolbar. PO # and
  Customer are required before saving. **Open...** lists every saved PO (search by PO # or
  Customer) and loads its header and lines back in. Save As is removed. Interactive saves
  reject another Standard/Blanket PO for the same customer, PO # and order type. For Releases,
  an exact match also includes parent blanket, received date and all part/revision/quantity/
  due-date lines; distinct releases remain allowed under the same PO number. Matching existing
  records must be opened rather than replaced with new line IDs, preserving downstream links.
- **Auto-load latest PO** - whenever the PO Builder screen is shown with a blank form (e.g. at
  startup), the most recently *created* PO is opened automatically (Job Builder's internal
  `INT...` POs excluded) so returning to finish a PO takes no clicks. Each PO is auto-loaded only
  once, and opening or saving a PO counts, so a deliberate **New PO** form is never overwritten.
  A PO entered since then (e.g. from Job Builder) does load into a blank form on the next visit.

## Not yet built

- Linking a PO (or its lines) back to the Quote/quantity tier it's fulfilling.
- Storing a Customer Registry UUID on the PO. The Customer field is a registry dropdown that
  still saves the name as text. Saving a name that isn't in the registry asks for confirmation,
  because Invoice Builder then can't find that customer's address or default terms.

## Layout

- `pyproject.toml` - package metadata, dependencies (`customer-registry`, `part-builder`, `qms-common`), and the
  console-script entry point.
- `src/po_builder/po_model.py` - the `PurchaseOrder`/`PurchaseOrderLineItem` dataclasses.
- `src/po_builder/persistence.py` - `PurchaseOrderStore` (SQLite CRUD in the shared database).
- `src/po_builder/gui.py` - `POBuilderFrame` (the screen), plus the shared `_DatePicker` and
  searchable `_RecordPicker` dialogs.
- `src/po_builder/app.py` - `build_content`/`add_menu`, used by the master front end to embed
  this module, and by `__main__.py` to launch it standalone.
- `tests/` - pytest test suite for this module.
