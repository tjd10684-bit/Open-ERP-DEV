# Quote Builder

Costs and generates customer quotes across multiple line items and quantities: loads a saved
Part Builder part build, attaches customer/quote header info, applies the quantity-tier markup
only to its **Value Add Cost**, then adds the already-priced **Other Charges** to preview a
Price Each for a chosen quantity. Previewed lines are frozen into the quote's **Quote Lines**
list, so one quote can hold several parts - or the same part at several different quantities,
matching how a customer RFQ is usually written (e.g. "Part X - Qty 4 & 8"). Produces the quotes
that a PO can be issued against and that Master Schedule turns into jobs.

**Status:** first working pass. Recreates the customer/quote header and quantity-tier pricing
half of the "Quote Sheet" tab from `TEMPLATE FILES/TRAVELER QUOTE 7_1 .xlsx` (the Excel workbook
this business used before this suite existed). The "how is this part built" half of that tab
lives in [Part Builder](../part-builder/README.md). Customer-facing quote PDFs are supported.

See the root [README](../../README.md) for how this module fits into the overall suite, and
[ENTITY_KEYS.md](../../libs/qms_common/ENTITY_KEYS.md) for the entity-key convention this
module's schema should follow as persistence is built out.

## What's built

- **Assembly pricing** - loading a Part Build with **Sub Component** steps snapshots the
  current saved component revisions, required quantities and underlying cost breakdowns.
  The preference saved on the outermost assembly governs the complete nested BOM:
  - **Component quantities** (default): pool repeated uses of the same saved component,
    select its markup at `assembly quantity x units per assembly`, and add the assembly's
    own work at its quantity tier. No second markup is added to component selling totals.
  - **Assembly quantity**: apply the finished assembly's labor markup to all underlying
    value-add costs. Purchased inputs retain their own markup once, flat charges stay flat,
    and each outside-service minimum is allocated at its component's required quantity.
  - **Commodity**: pass component build costs through without quantity-tier markup on their
    labor; only the finished assembly's own labor receives the selected quantity markup.
    Nested subassembly labor also passes through at cost. Every outside service, including
    the finished assembly's services, uses `Minimum Cost / Piece x Service Markup` regardless
    of order quantity. Batch minimums remain recorded in snapshots but are not applied.
    This assumes economical production batches; it may not cover supplier minimum charges
    for a small one-off order. Purchased inputs and other charges retain their usual treatment.
  - All policies round only the final assembly price. The Part Build panel compares all three
    at the entered quantity using compact **Component qty**, **Assembly qty** and **Commodity**
    boxes, each showing just its label and price. The loaded Part Build's policy is highlighted. That policy
    supplies the pricing table, Price Each, extended price and **Add to Quote** calculation.
    To use a different preference, save it in Part Builder, then **Load Part Build...** again.
    **Assembly Cost Breakdown...** expands each part's costs, quantities and service inputs.
    The customer receives one finished-assembly line, not a list of internal components.
    The upper panels stay compact as the window grows, leaving extra height for Quote Lines.
  - **Add to Quote** freezes the policy, component identities/revisions, cost inputs, tiers
    and rounding increment on that line (schema v14). Subsequent BOM/rate changes and loading
    another part do not change it. Reopening a saved quote keeps its original staged snapshot;
    **Load Part Build...** explicitly refreshes current costs for newly added lines.

- **Customer / Quote Info** - header fields (Customer, Cust Code, Quote #, Date Req'd,
  Requested By). A new quote defaults Date Req'd to two business days after the current date
  (weekends are skipped); use **Choose...** to select another date. The date is stored as
  `YYYY-MM-DD`.
- **Customer** is a dropdown of customer-marked Contact Registry names (`customer_registry.picker`); picking
  one also fills Cust Code. You can still type a name that isn't in the registry, e.g. for a
  walk-in. The name is stored as text, not as a registry UUID. A registry foreign key is still
  a future step.
- **Requested By** is an editable dropdown of the selected customer's active named contacts
  from Contact Registry. For example, select Brightwater Tool, then choose Jamie Rivera
  if he is listed under that company. The list reloads whenever it opens, so newly saved
  contacts appear without restarting. Inactive contacts and other companies' contacts are
  excluded. You can still type a one-off name; saved quotes, reports and recovered drafts
  retain their original Requested By text even if a contact is later changed or removed.
  Changing customers updates the dropdown choices but does not replace the entered name;
  review Requested By when changing the customer on an existing quote.
- **Load Part Build...** - selects a saved part build from the shared Open ERP SQLite database,
  then stores its UUID, Part # / Revision, Value Add Cost, Other Charges, and total build cost
  as the quote's currently **staged part** (shown in the Part Build panel). The picker shows
  each part build's Customer alongside Part # / Revision / Description, since Part Builder now
  records Customer too. The cost snapshot is taken at load time, not re-read live, so a quote
  line's pricing stays stable even if the referenced part build or shop rate changes later -
  reload the part build to stage a fresh snapshot before adding more lines from it.
- **Quantity & Pricing table** - one row per quantity tier, each with its own markup %, scoped
  to the currently staged part. Price Each = `Value Add Cost x (1 + markup%) + Other Charges +
  Service Operation Cost`, rounded **up to the next Rounding Increment** (see **Settings...**
  below; defaults to $0.50). This keeps non-value-add
  costs from receiving the higher customer/quantity markup a second time; their applicable
  Service Markup is already included in Other Charges. Any **Service**-classified build step
  (e.g. an outside finish billed with a minimum charge - see
  [ADR 0011](../../docs/adr/0011-service-op-type-minimum-charge-pricing.md)) is priced per tier
  instead: at that tier's own quantity `Q`, `total_line_cost = max(min_charge, min_cost x Q)`,
  `unit_price = total_line_cost / Q`, then that operation's own Service Markup is applied
  (`unit_price x markup`) before it's added alongside Value Add and Other Charges. Multiple
  build steps of the same Service Op Type are each priced independently, never pooled into one
  shared minimum charge. Defaults to the workbook's **Standard** quantity set with
  workbook-matched markups: 1/200%, 2/100%, 5/90%, 10/75%, 25/60%, 50/50%, and 100/40%. Select
  and apply the **High**, **Standard**, or **Low** preset to update both the quantity and markup
  columns from the workbook's quantity reminder and value-add markup rows. Applying a preset
  replaces tier markups with its defined defaults; individual tiers can then be adjusted.
  A **Margin** column follows Price Each: `(Price Each - cost) / Price Each`, where cost is the
  Total Build Cost plus each Service operation's `total_line_cost / Q` at that tier (the shop's
  cost, before Service Markup); an assembly totals its components the same way its pricing
  policy does. Each tier row is shaded red below the shop's **Red below** limit, green above its
  **Green above** limit, and yellow from one to the other (defaults 25% and 50%) - the same bands
  as Crystal Ball's Pricing tab (both use `quote_builder.margin`). Administrators change the two
  limits under **Company Settings > Business Defaults > Margin Colors** in Qt; the colors
  themselves are fixed. No CPI adjustment is applied. The column stays blank while a tier has no
  price.
- **Markup Reference...** - displays the workbook's value-add markup ladder (10%-100% in 5%
  steps, then 150%-500% in 50% steps) and the corresponding sell price per each based on the
  current Value Add Cost, Other Charges, and any Service Operation Cost at the selected tier's
  own quantity, rounded up to the next Rounding Increment. Select a quantity tier before opening it to apply
  a selected markup to that tier; it is a quick reference, not an automatic change to all tier
  prices.
- **Settings...** - an installation-wide **Price Each Rounding Increment** (defaults to $0.50),
  applied everywhere a Price Each is rounded: the Quantity & Pricing table, Markup Reference, and
  the Add to Quote preview. Stored in a single-row `quote_builder_settings` table (the same
  singleton-row pattern Part Builder's Shop Rate uses), so it is one setting per installation,
  not per quote - customers who want finer or coarser pricing precision (e.g. $0.25 or $1.00)
  change it once. It must be at least $0.01. Changing it only affects prices calculated from then on; already-frozen Quote
  Lines never recalculate (see below).
  In Qt, **Settings...** opens **Company Settings > Business Defaults**. The **Messages**
  tab offers **Quote closing messages**, prefilled with the original 15
  messages. Edit one message per line, then Save; blank lines are ignored. Clear the
  list and Save to omit the closing entirely. These settings belong to the selected
  database and are included in readable exports and recovery (schema v10).
- **Add to Quote** - a Quantity field below the Quantity & Pricing table for the staged part;
  typing a quantity previews its Price Each and Extended Price (Price Each x Quantity) live.
  Press Enter in the Quantity field (or click **Add to Quote**) to add the line; the field
  clears and keeps focus, so the next quantity can be typed straight away. The
  quantity does not have to match an existing tier exactly: it steps down to the highest-defined
  tier at or below the entered quantity (e.g. quantity 4 with tiers at 2 and 5 uses tier 2's
  markup), and clamps to the lowest or highest tier's markup if the quantity falls outside the
  whole tier range. **Add to Quote** freezes that preview - part #, revision, quantity, markup
  applied, price each, and extended price, as plain numbers - into a new row in **Quote Lines**.
  Frozen lines never recalculate afterward, even if the staged part, its rates, or its quantity
  tiers are later changed; this is deliberate for record-keeping, matching the already-quoted
  price history on a customer RFQ. The same part can be staged and added more than once at
  different quantities to produce multiple lines, exactly like a customer request for the same
  part at several quantities (e.g. "SMT520760 - Qty 4 & 8").
- **Quote Lines** - the quote's actual contents: every frozen line item added so far (Part #,
  Revision, Qty, Price Each, Ext Price), with a **Remove** button, a **Sort**
  button (by Part #, then Qty), and a **Generate Quote** button (see below). This list, not the
  staged Part Build/Quantity & Pricing panel, is what the quote is ultimately "made of."
  Ctrl+click or Shift+click selects several lines: **Remove** takes them all off (asking first
  when more than one is selected) and **Restore Calculated** restores each of them.
- **Override Price... / Restore Calculated** - select one Quote Line to set its final **Price
  Each** to a nonnegative amount with up to two decimal places. The extension and quote total
  update immediately; the Pricing column identifies overrides. Underlying cost snapshots and
  markup are unchanged. **Restore Calculated** restores the line's original frozen calculated
  price, not a new price based on today's rates. For older lines, the price before their first
  override becomes that restore value. Save the quote to persist either change. Reports and
  matching schedule/invoice pricing use the saved final price; already-saved invoices retain
  their own frozen prices. Recovery includes line overrides, service snapshots and settings.
- **No Quote** - entering **0.00** in Override Price... marks the line No Quote and asks for the
  reason (saved on the line; Cancel leaves the price unchanged). The Pricing column shows
  **No Quote** with the reason in the **No Quote Reason** column; any other override or
  **Restore Calculated** clears it. On the PDF the line's Price Each and Ext Price cells are one
  cell reading **No Quote - see reason (n)**, where n is the line's row number in the quote table.
  The reasons are listed in a second table that always starts on its own page after the quote
  and its closing message, as **Part # - Rev (line n)** and the reason. That table has the same
  total width as the quote table and its first column matches the quote table's first column.
  It is omitted when no line is No Quote. Zero-priced lines are never
  used as a price: invoice and PO price matching, Quote History, schedule quoted prices and
  Crystal Ball quoted prices all skip them.
- **Follow-up reminders** - **Generate Quote** marks a saved quote as sent the first time a PDF
  is made (a quote not yet saved is marked when first saved; regenerating or a failed PDF never
  restarts it) and sets its next reminder 14 days later (`followup.DEFAULT_FOLLOW_UP_DAYS`,
  a constant for now). The toolbar's **Follow-up...** (saved quotes only) opens
  `followup_window.open_follow_up`: a **Status** pull-down (Open, Won, Lost, No response), a
  **Next reminder** date picker, **Close Quote...** (Won/Lost/No response, saves at once), the
  **Sent** date (**Change...**, **Not Sent**) and an editable notepad. Closed quotes have no
  reminder; reopening sets one 14 days from today. State lives in `quote_follow_ups`
  (`FollowUpStore`; keyed by quote, cascades with it, in recovery exports) so a quote's lines,
  prices and issued PDFs are never touched. The notepad is a plain text file,
  `QUOTE <Quote #> - notes.txt`, in the customer's `QUOTES/<sent year>` folder beside the PDF
  (`followup_notes`): nothing is created until the first non-blank save, it is written UTF-8
  with CRLF line endings, and a content hash detects a change made on another PC (the window
  asks to replace, reload or keep editing). If the document folder is unavailable the notes
  are disabled but status and date still save. The notes are not in database backups. Master
  Schedule's **Quotes** tab lists sent quotes and opens this window. Not done yet: a Calendar
  view, a shop-wide setting for the 14 days, and idle-timeout participation (unsaved notes in
  the window are not kept by the idle lock). If a sent date is moved to a different year, the
  notes file is looked for in that year's folder.
- **Keyboard navigation** - type a customer prefix (for example, `S` for SAMPLETON MATERIALS)
  to complete a registry name; continue typing to narrow the prefix. Unmatched walk-in names
  remain editable. Readonly dropdowns cycle matching names by initial letter, including when
  their lists are open. Quote content scrolls vertically so line actions remain reachable in
  smaller windows.
- **Generate Quote** - exports the quote's current Quote Lines as a customer-facing PDF in
  the customer's ERP quotes folder, creating the folder if needed, with a
  `QUOTE <Quote #>.pdf` filename. It asks before replacing an existing PDF. If the ERP
  folder cannot be used, a message offers Save As instead; that exception does not create
  an ERP copy. A verified convenience copy is also saved in
  `Downloads\Open ERP - Quotes`; click its path to open the folder. Existing different
  Downloads files are not overwritten: numbered copies are created instead. If the copy
  fails, the saved quote remains available and an error identifies its location. The header places the
  Company Profile logo at left, the saved salesperson contact in the center and quote number/
  requested date at right, above the company-color accent bar. A letter-style **To:** block
  prints the customer name, quote's Requested By and matching Customer Registry mailing
  address; unmatched customers print their entered name/contact without an invented address.
  Internal customer codes do not print. The four-column pricing table combines **Part # - Rev**
  and suppresses consecutive repeated part/revision labels without combining quantities or
  changing prices. The report only includes frozen Quote Lines (Part # - Rev, Qty, Price Each,
  Ext Price). There is no grand total: quantity breaks are alternatives, not a combined order. It
  does not include the staged Part Build/Quantity & Pricing panel, since those are scratch space,
  not quote content. Disabled with an error message if the quote has no Quote Lines yet. Every
  page has a small right-aligned label at the top, `<Quote #> pg n/N` (`Quote pg n/N` when the
  quote has no number), drawn by a two-pass canvas once the page count is known, so printed
  copies can be checked and reassembled; the top margin and page capacity are unchanged.
- **Salesperson** - choose an employee in the quote header. **Employee Registry...** in
  that header or on the Quote Builder ribbon opens shared employee profiles (also available
  under Business Operations). The quote saves the employee UUID, and new quotes remember
  the salesperson on the last saved quote. Inactive employees are not offered for new
  assignments, but remain selected on existing quotes. Legacy quotes have no salesperson
  until one is chosen; they are not silently assigned the current default.
  The PDF prints the employee name, Company Profile mailing address and main phone, then
  the employee's cell (omitted entirely if blank) and email. These are read from current
  profiles when generating/regenerating a PDF; existing PDFs are not rewritten.
  Schema v8 adds quote/default employee references, included in draft and database recovery,
  without changing prices or rounding. Earlier manually entered sales-contact settings are
  retained in the database/exports but no longer drive the letterhead or create employees.
- **Lead Time (weeks)** - defaults to **4** on new and legacy quotes; enter a positive
  whole number per quote. Save/reopen and recovered drafts retain the value (including
  invalid draft input so it can be corrected). Schema v9 adds the saved lead time.
  Every PDF page prints **Lead time: X weeks** and **Call or email for expedited delivery**
  at bottom left. No shipping terms are added.
- **Closing message** - each PDF generation randomly selects one message from the shared
  editable list in **Settings...** (the original 15 messages are the defaults),
  centered in the remaining space below the pricing table and above the footer on the
  final page. The same quote can get a different message when regenerated; random choices
  can also repeat. Messages print as plain text and wrap as needed. An empty list prints
  no closing message. Taglines are presentation only, not stored on the quote; changing
  the list affects future PDF generation, not existing PDFs.
- **Quote History...** (in the Part Build box below the cost summary) - read-only history for the selected Quote Line's part, otherwise the
  staged/typed part (or a prompted part number). All customers/revisions appear by default;
  filters narrow customer, revision and quantity, and the searchable/sortable table includes
  date, quote number, unit price, line total, notes and source workbook/sheet/row.
  Matching ignores case and outer whitespace only; it does not merge punctuation or guess
  revisions. Imported blank revisions display as unknown. Existing Open ERP quote lines
  appear too, using the quote record's creation date, not the requested date; imported lines
  use the workbook's actual date.
  The resizable chart plots unit price over time, connecting only matching customer/revision/
  quantity series. Hover identifies points. Optional CPI-U adjustment uses latest completed-year
  dollars and the shared offline BLS annual averages. Current-year quotes without annual CPI
  stay on the graph at their nominal prices, with dotted connections to/from those points.
  Hover explicitly labels them Unadjusted; the title/status identify the mixed dollar bases.
  Other uncovered years are explicitly excluded from the adjusted graph, not from the table.
  No extrapolated inflation, price averaging, forecasts or price copying.
  Use **Quote Builder > Update CPI Data...** (also in Crystal Ball; administrators only) to
  fetch published annual BLS values. Both features read one CPI table in the shared database,
  with a background startup check every three calendar months since the previous attempt by
  any PC. Manual updates bypass the interval. Errors retain existing values and are logged;
  manual failures also show a warning. Open charts refresh when updated. No business
  information is sent.

Quote History can also show older quote lines stored in `historical_quote_lines` (schema v11).
They are kept apart from real quotes, orders and invoices, are included in the readable exports and
recovery, and a legacy export simply has none.

- **New / Open / Save** - quotes, ordered quantity tiers, Service build-step snapshots, and
  Quote Line items are all stored in related SQLite tables in the selected Open ERP database. A
  foreign key links a quote to its most-recently-staged part build, while copied value-add and
  other-cost snapshots preserve the staged pricing breakdown; each Quote Line item's own
  snapshot is independent of whatever is currently staged. Legacy quotes without the split
  remain readable and retain their prior pricing behavior. Recovery snapshots also export the
  module's tables as readable JSON. The Rounding Increment setting lives in its own
  `quote_builder_settings` table, separate from any individual quote. Save As has been
  removed. Interactive saves reject another record with the same customer and Quote #
  (case-insensitive); open that quote to update it, or use a genuinely new quote number.
  PDF generation reuses the standard quote filename and asks before replacing an existing file.

## Layout

- `pyproject.toml` - package metadata, dependencies (depends on `part-builder` for its
  `PartBuild`/`OperationRates` model, `qms-common` for the suite database, and `reportlab` for
  PDF report generation), and the console-script entry point.
- `src/quote_builder/`
  - `quote_model.py` - the `Quote`/`QuantityTier`/`ServiceOperationSnapshot`/`QuoteLineItem`
    data model and calculation engine (JSON export/import representation).
  - `report_generator.py` - builds the customer-facing PDF from a quote's Quote Lines.
  - `followup.py` - `FollowUpStore` and statuses for quote follow-up reminders (`quote_follow_ups`).
  - `followup_notes.py` - the quote's notepad text file in the customer's quotes folder.
  - `followup_window.py` - the Quote Follow-up window (`open_follow_up`).
  - `margin.py` - the shared margin rule and red/yellow/green bands, plus the shop-wide limits
    (`MarginLimits`, `load_margin_limits`/`save_margin_limits`) stored in `suite_metadata` as
    `margin_red_below`/`margin_green_above` (fractions such as `0.25`). Missing or invalid values
    fall back to 25%/50%; unreadable, invalid or incomplete saved settings are logged.
  - `margin_settings.py` - the Admin **Margin Colors** dialog (percent limits with up to two
    decimals; Green above must be higher than Red below, within 0-100%) and
    `add_margin_limits_listener`, which recolors open Quote Builder and Pricing screens on this
    computer after a save. Other computers read the limits on New/Open Quote or the next pricing
    load.
  - `assets/td_manufacturing_logo.png` - the shop logo used in the PDF header (a package-local
    copy of the same logo Inspection's report uses, so each module stays self-contained).
  - `persistence.py` - SQLite schema and repository for quotes, quantity tiers, Service
    build-step snapshots, quote line items, and the `QuoteSettingsStore` (Rounding Increment).
  - `gui.py` - the `QuoteBuilderFrame` screen and its Add/Edit dialogs.
  - `app.py` - `build_content()`/`add_menu()`, the embeddable entry points used by both
    `__main__.py` (standalone) and the master front end shell.
- `tests/` - pytest test suite for this module (currently covers the calculation model; GUI
  construction is smoke-tested manually).
