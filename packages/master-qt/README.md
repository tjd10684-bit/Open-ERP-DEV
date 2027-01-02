# Open ERP Qt desktop client

PySide6/Qt Widgets desktop client for Open ERP Windows 0.6.2. Linux 0.5.3 and 0.6.1 are compatible
on API contract 2; no server update is needed. **Server Access > Connection Code** shows a QR code
beside the code for the [Android app](../../clients/mobile/README.md) to scan. Keep the database and document folder
backed up before installing updates, and upgrade all PCs that share inspection workbooks
together. The remaining Qt cutover and recovery work is tracked in the checklist below;
Tk is frozen for new features ([ADR 0027](../../docs/adr/0027-qt-only-desktop-client.md)).

## Run from source

Use an existing Open ERP development environment with the repository's dependencies,
PySide6, QtAwesome and the English Tesseract model installed. To install the Qt dependencies:

```powershell
python -m pip install "PySide6>=6.8" "QtAwesome>=1.4" "tessdata.fast-eng==1.0.0"
```

From the repository root, with the environment activated:

```powershell
.\packages\master-qt\run.ps1
```

The launcher places this checkout's package and library sources on `PYTHONPATH` for the
child process. It works in an isolated worktree without redirecting editable installs
from another checkout. To select a Python interpreter explicitly:

```powershell
.\packages\master-qt\run.ps1 -Python "C:\path\to\venv\Scripts\python.exe"
```

For an offline layout preview:

```powershell
.\packages\master-qt\run.ps1 -Layout
```

An installed package also provides `open-erp-qt` and `python -m master_qt`.

## Current screens

- **Shell:** existing module groups and access rules, lazy pages, and Back/Forward navigation.
  The sidebar's « button folds it to an icon rail and back; the active screen resizes smoothly
  alongside it. Groups open as an accordion: opening one closes the others, and the open page's
  group opens automatically. Double-click a group header to keep it always open (a pin marks
  it); double-click again to release it. On the rail, clicking a group icon unfolds the sidebar
  to that group. The folded state and always-open groups are saved separately from Tk. Icons
  come from QtAwesome's Material Design Icons.
- **Administration** and **IT & Systems** at the bottom of the sidebar open workspace pages
  with Back/Forward history. The Database and Help menus also open these pages.
  - **Administration** (a role with Users & Permissions, such as Admin): Document Management
    and Company Settings. **Users & Permissions** opens Employees and Roles locally, or
    Accounts and Roles on a private server. On a server the command also requires setup access.
  - **IT & Systems** (server setup administrator): Database & Backups, Server Access
    (sessions, history and connection codes), Server Health and Updates & Troubleshooting.
    A setup administrator without Administration also finds Company Settings here. One with
    no roles signs in without business modules. An older server may refuse to report the
    idle timeout to this account; Qt warns and locks after five idle minutes.
  - An account with both grants sees both groups. Local administrators see both, with local
    snapshot restore instead of server-only tools. Regular users keep their existing menus.
- **Database > Database & Backups** shows the current SQLite path or server sign-in and address
  in a read-only field. In a local workspace anyone can open **Recovery Snapshots** to create
  a snapshot or **Restore to New Database** from the selected snapshot's JSON exports. The new file sits
  beside the original; neither the open database nor the snapshot is replaced. Administrators
  can change automatic snapshots and retention in **Backup Settings**. Back/Forward keeps
  unsaved changes. **Save Changes** (Ctrl+S) saves the policy; **Clean Up Now** asks before
  saving and pruning expired snapshots from the primary folder and configured mirrors.
- **Database > Company Settings** shows the sections available to the signed-in person:
  **Company Profile** (contact details, branding, packing labels and application icon),
  **Messages** (quote closings and To Do all-clear messages), **Business Defaults** (rounding,
  margin thresholds and reminder days) and **Security** (idle timeout). **Preview Quote**
  opens a movable, live sample using unsaved branding and the current closing-message line.
  It draws an approximate page without generating a PDF or accessing a customer or quote.
  **Save Changes** (Ctrl+S) checks all tabs before writing changed groups through their existing
  API calls. Quote and To Do options each save together across tabs. If a request fails, the
  page lists completed and outstanding groups; retry only writes what's still pending. Edits
  survive navigation. **Reload** asks before discarding them.
- **Menu ribbon:** replicates Tk's top ribbon as a stopgap: Back/Forward, Database, View, the
  active module's menu (Part Builder, Quote Builder, PO Builder, Job Builder, Invoice Builder, Master Schedule,
  Shop Board, Material Planner, Crystal Ball or Quality Builder) and Help, with To Do at the
  right for Master Schedule users. Items follow Tk's permission rules. The Help menu and the
  Database menu work except the Agent API commands; on a server workspace some Database
  commands need a role with Users & Permissions or a setup administrator and restores stay on the server PC (see the
  [cutover checklist](#cutover-checklist)).
  Other commands are listed but disabled until migrated, and the layout preview disables every
  workspace command. The connected workspace appears in the window title.
- **Help:** User Guide... opens the same bundled guide as Tk in a read-only window: type in
  Search to highlight every match, Enter/Next and Shift+Enter/Previous step through them, and
  Copy All or Ctrl+C copies text. Guided Tour... opens the bundled picture tour in the web
  browser. Getting Started, Job Pipeline, Quality Builder, Invoice Builder, Schedule (By Job
  and By PO), Blankets and Shop Board show Qt. Other pages and the checklist are labeled Legacy Tk.
  **Check for Updates...** is also on the chooser. The shared release check starts there
  without requiring a workspace, at most once per 24 hours; manual checks bypass that limit.
  All desktop checks now use the stable Windows installers in the release list, not the
  **Latest** badge used by the 0.5.3 Linux helper. On a 0.5.3 PC check from the chooser or
  a server workspace, not the old local Help check.
  If sign-in finishes first the shell takes over without repeating an offer. Prompts wait
  for workspace requests, other dialogs and popups. Measurement modules have their own
  daily check after connection. `--layout` schedules neither check. Setup updates the
  Windows installation, not a Git checkout running from VS Code.
  Interrupted installer downloads retry after 3, 10 and 20 seconds. On approval, Qt checks for
  unsaved work once, starts the verified Setup process and closes. The next installed launch
  compares its version with the requested update. Setup starting is not proof of installation.
- **Updates & Troubleshooting** combines Windows update checks and diagnostics. **Help >
  Check for Updates...** opens the page and starts a check; **Help > Troubleshoot...** opens
  it without checking. Results appear on the page; **Review Update...** opens the existing
  update prompt for a compatible release. The chooser keeps its own troubleshooting dialog.
  **Check File** (local only) and **Check Installer** run without changing the workspace
  or installing an update. The report includes
  opening timings, available save evidence, local update history, cache verification and free
  download space. Copy Report excludes paths, user names, credentials and raw log messages.
  Cloud sync is never certified by a file check.
- **Local opening:** Copy Progress captures the timed steps even while waiting. Only temporary
  file/lock failures and API startup failures before preparation retry (3, 10, 20 seconds).
  Each attempt checks access and sync warnings again. Cancel can stop read-only checks and
  retry waits, not active preparation. The opening SQLite check allows 10 seconds for locks,
  with no overall integrity deadline. Local server startup allows 30 seconds; preparation
  alone gets a 120-second HTTP timeout. Shutdown still drains running requests before retry.
- **Start-up:** installed measurement modules start after connecting. Qt also applies the
  company's window icon, offers session drafts and the To Do window (unless "Don't show again
  today"), and shows the monthly folder cleanup reminder in the status bar (on a server
  workspace, only to a role with Users & Permissions). The local idle timeout
  warns two minutes before closing; supported unfinished work is kept as drafts. Tooling Library
  drafts and other unsupported screens or dialogs may be lost.
- **Appearance:** View > Dark Mode; dark by default. The Qt preference is stored separately
  from Tk using `QSettings("OpenERP", "QtClient")` (tests redirect it with
  `OPEN_ERP_QT_SETTINGS`). Both use the existing shared color palettes.
  In both modes, selected rows, text and autocomplete suggestions use the same blue and white
  as the active sidebar item and primary buttons, independent of the system accent color.
  Use the shared `master_qt.toggle_switch.ToggleSwitch` for on/off settings and
  `widgets.segmented` for a choice among a few options. Drop-downs and number boxes ignore the
  mouse wheel until clicked or tabbed into, so scrolling a page never changes them
  (`wheel_guard`, installed at start-up for every box).
- **Shared building blocks:** new screens should reuse these instead of copying them.
  `requests.RequestOwner` runs API calls off the GUI thread (`launch`, with `freeze` and
  `queue`) and keeps stale replies away from the screen; `editing.ValidatedDialog` and
  `edit_fields` are the OK/Cancel forms that show a validation problem in place;
  `result_colors` holds the Pass/Fail/Skip/Pending banner colors; `opening.open_local`,
  `open_local_or_alert` and `open_document` open folders and files and report a refusal;
  `formatting` has `money`, `plain` and `parse_number` (which refuses NaN and infinity); and
  `widgets` has `restyle`, `set_notice`, `warning_label`, `bold`, `menu_button` (a button that
  opens a QMenu, for folding related actions into one control) and `IconButton` (an icon-only
  button whose tooltip names and explains it, and whose glyph follows the light/dark theme).
  Use `date_field.DateField` for date entry: it keeps ISO text values, provides a blue-themed
  calendar button, accepts typed dates, supports optional blank dates and keyboard day/month
  stepping, and can be used in `edit_fields` via its `date_fields` option; its `chosen` signal
  fires when a date is picked or cleared in the calendar. Use
  `date_field.date_input_dialog` when a date is needed in a focused prompt.
  `flow_layout.flow_row` wraps a row of buttons; `flow_layout.columns` puts group boxes in
  equal-width columns that stack only when the window is too narrow (Quality Builder Job Info).
  `editing.RefreshCombo` reloads registry choices each time its list opens (customer fields).
  `document_panel` is a record's stored-files list for any screen: describe it with a
  `DocumentSource` (title, record type, folder, wording) and use `DocumentPanel` or the
  `DocumentFlyout` drawer. It lists, adds, opens and removes files through the API's file routes
  in both modes, so it works the same on a server. **Open** goes through `opened_files`, which
  downloads a private copy (`%LOCALAPPDATA%\Open ERP\Opened files`, or `OPEN_ERP_OPENED_FILES`),
  offers changed copies back when the user returns to Open ERP (`tracker().check`), sends them
  with the version they started from, and asks before a workspace closes with unsent changes.
  `part_search.PartPicker` is the shared saved-build search for Part Builder, Sub Components,
  Quote and PO Builder, Job Builder relinking and Inspection Plan. It starts with the current
  customer; choose **All customers** to widen the list. The **Part #** fields in Part, Quote and
  PO Builder use the same ranking, including partial and multi-word matches and labelled close
  suggestions. Pick a revision explicitly. Quote, PO and relink offer active builds only;
  relink stays limited to the PO line's exact part and revision.
  `widgets.RecordPicker(customer_key=...)` adds the same **Customer** drop-down (All customers,
  then each listed customer once, ignoring case) to other choosers; every PO chooser passes
  `widgets.PO_CUSTOMER_FILTER`: Job Builder (Choose PO), PO Builder (Open... and the Release's
  Parent Blanket), Invoice Builder (Select Purchase Order), Material Planner (Add Parts from PO)
  and Quality Builder (Choose PO / Inspection). The search box still filters within the chosen
  customer. Choosers sharing a `remember` name start on the customer last chosen in any of them
  (all PO choosers share one, all part-build searches another) until the workspace closes
  (`forget_customer_filters`); a customer already on the form comes first, and a remembered
  customer with nothing listed falls back to All customers.
- **Workspace chooser:** Employee # first, then the remembered workspaces as a list of file
  names (the folder is added only when two names match) with the selected one's full path
  below. Double-click opens; right-click **Remove from List** forgets an entry without touching
  the file. The bottom row has **Open Workspace**, **Recover Database...** (restore a backup
  into a new file) and **Open Existing...**, whose arrow holds **Create Local Workspace...** and
  **Example Workspace...**. The **Private Server** tab signs in to a private HTTPS server. On a
  new PC, **Connection Code...** (`connection_code_dialog.py`) adds the server first: it
  downloads the server's certificate authority, checks it against the pasted code in four
  ticked steps and saves it for that server only, then fills in the server for sign-in.
  **Reset Workspace** appears only when the server reports a different workspace. Confirm
  the change with the administrator first. Reset clears the old workspace ID, keeps the
  certificate and requires a fresh sign-in. **Forget Server** beside the URL removes the
  entire selected profile, including the saved certificate, after confirmation.
  The chooser has no parent window, so Windows gives it a taskbar button
  (`__main__.workspace_chooser` copies the shell's theme onto it). A first-run example is
  created or reused; replacing it requires confirmation. Reuses Tk's local preparation,
  workspace list and server profiles.
- **Part Builder:** create, edit, save, **Save As** (new part # and revision, optionally copying
  manufacturing drawings) or delete builds, and mark them obsolete or reactivate them with a
  reason. Obsolete parts are hidden from searches unless included. Type in **Customer** to
  filter active Contact Registry customers by any part of their name, or open the dropdown
  to refresh the list. One-off names are also accepted. The identity (customer, part
  number, revision) must stay unique, and a renamed record offers to move its document folder.
  - **Open...** searches all five part columns and narrows results by **Customer**. Choosing
    a **Part #** suggestion opens that build, asking before discarding other edits. Typing
    without choosing a suggestion still lets you enter a new number.
    **Include obsolete** is beside the filters and shares its setting with the Part Builder
    menu. Change any filter to clear the selection, then select a visible build to open it.
  - **Steps and expenses:** native dialogs add, edit (also by double-click), reorder and remove
    steps; the Move Up / Move Down arrow buttons sit to the left of the step table. Purchase
    Stock, Sub Component and Service types carry no time or charge, and
    **Use Standard Time / Charge** fills in the rate's standard values. Expenses are flat
    costs, purchased components, bar stock or plate stock (with Parts Per Bar/Plate calculators
    and markup previews) or Sub Component links, with a circular-reference check. Rows are
    colored by kind, and an unfinished Sub Component shows "Build cost unavailable".
  - **Tooling Churn:** per-op-type wear breakdowns built from the Tooling Library, with
    **Apply Profile Copy**; costs follow the build's summed minutes.
  - **Manage Operation Rates...:** shop rate and each op type's ratio, markup, minimum,
    standard time, work center and order, saved to the workspace immediately.
  - **Manufacturing Drawings & Documents:** add (drag and drop too), open, send back changes or
    remove stored drawings through the API (`document_panel`); removed drawings stay in the
    recycle area for 90 days. **Show in Explorer** and **Documents...** open the part's folder
    when it is on this PC.
- **Quote Builder:** start a draft or open a saved quote. Choose an active customer and contact
  or type a one-off name, select a salesperson, load a part and save with **Ctrl+S**. **Settings...**
  opens Company Settings at Business Defaults; closing messages are on Messages. **Part Build** and **Quantity & Pricing**
  start at equal widths when space allows. Drag the divider to adjust them.
  Choose a **Part #** suggestion or use **Load Part Build...**. Editing the number clears
  the staged revision and costs, not the tiers or existing quote lines. Another customer's
  build asks to switch a quote with no lines to that customer (clearing **Requested By**);
  a quote with lines keeps its customer.
  - **Quantity & Pricing:** right-click a tier to add, edit or remove it. Right-click an empty
    table to add the first tier. Select a row or type directly in **Qty** to preview markup,
    unit price and total. **Markup Reference** compares prices for the selected tier.
    **Apply Preset** replaces the tier list. **Add to Quote** freezes a line's price; later
    tier or rounding changes do not reprice it. Select one line and use **No Quote...** or
    enter zero in **Override Price...** to open **No Quote Reason**. The reason prints on
    the customer PDF. Cancel keeps the original price and reason. **Restore Calculated**
    returns to the frozen calculation and clears the reason.
  - **Assembly Breakdown** compares component costs and pricing policies. **Quote History**
    filters saved prices by customer, revision and quantity, with nominal and CPI-adjusted
    charts. Only administrators can refresh CPI data from the Quote Builder menu.
  - **Generate Quote** writes a PDF and a Downloads copy, or offers a local Save As if the
    managed folder is unavailable. Successful generation marks a saved quote sent. For a
    draft, save the quote to record the reminder. Regenerating preserves existing reminders.
    **Follow-up** edits or clears the reminder.
- **PO Builder:** customer/PO header, order type and parent Blanket, plus ordered part/quantity/
  unit-price/due-date lines. PO Lines shows part descriptions and shares column widths and
  order with both Invoice Builder tables on this computer. Right-click a heading for
  **Reset Columns** in all three tables. Opens the newest non-INT PO on entry or another saved PO from the API;
  search saved POs by number or customer, choose a registered customer or type an unregistered
  name, and use **Load Part Build...** to search by part number or customer, or choose a
  part-number suggestion. Another customer's build asks to switch a PO with no lines to
  that customer; a Release or a PO with lines keeps its customer. Adding a line requires an
  active saved part build and rechecks it before adding. Price preview uses a matching parent
  Blanket line's price (or its original-quantity quote), then an exact customer/part/revision/
  quantity quote. Create Standard, Blanket or
  Release orders, add or remove lines, edit unit prices and save or reschedule orders. A selected
  saved line can be cancelled with a
  reason, typed confirmation and optional supporting files; if work, material or billing needs
  review, Qt records a hold before a second confirmation finalizes the remaining quantity.
  Change due dates for selected lines with employee attribution, supporting files and change
  history; cancelled or held lines are reported as skipped. **Change Quantity...** (Line Actions
  or right-click) works the same way with one new-quantity box per selected line, keeps unit
  prices, and changes all selected lines or none.
  Saving checks release-number suffixes, warns for unregistered customers and obsolete parts,
  prevents direct due-date edits, and offers to move an existing document folder when PO details change.
  **Customer Documents** holds the customer's PO files: files dropped before the first save are
  filed through the API on Save, and a saved PO's files are listed, added, opened, sent back and
  removed through it. Supporting files for quantity changes, due dates and cancellations
  go to the same list through the API. If any upload fails, the line change stops. Copies
  already filed remain in **Customer Documents**, even if the PO change is refused.
  Permanently delete a PO from the module menu after checking references; deletion requires an
  employee, a reason and typed confirmation, creates a recovery snapshot, and keeps document folders.
- **Job Builder:** PO-driven traveler review. Opens the newest open PO on entry, or another one
  via Find PO / Choose PO...; lists its lines with shelf stock and traveler status (Saved
  traveler, Not created, OUT OF SYNC); shows the selected line's job info, saved or previewed
  operation steps and assembly components. With Part Builder access, right-click a PO line or
  manufactured component for **Open in Part Builder...**. This keeps the current review and
  pending component edits. **Job Info** and **Assembly Components** fold to
  one-line summaries and remember their open state locally. **Batch Travelers + PDFs...**
  previews Create, Update, PDF only or Skip with reasons for every line, regardless of stock.
  One API call reviews the whole PO. Each line is version-checked again before saving or printing.
  Run replaces traveler and component PDFs in job folders, copies them to Downloads and
  reports skipped lines and inspection or output problems. Previews do not save. Create or update a traveler
  after review, relink a build, edit component due dates or Received status, and update stock
  with Crystal Ball access (leave the count blank to clear it). **Job Documents** accepts file
  drops anywhere on the page and lets you add, open, send back changes or remove stored files
  through the API. Opening a job no longer makes its folder; the first added file does.
  Component edits stay staged until Create / Update Traveler; output
  is disabled while edits are pending, and changing lines asks before discarding them. Save a
  local recovery draft on close or session timeout, then use Job Builder > Resume Draft... to
  restore it. Drafts are version-checked and retained if the PO or assembly changed. Traveler
  saves prepare inspection workbooks even while waiting for a plan. Before a rebuild, Qt rechecks and
  confirms obsolete part builds; updates confirm when saved component jobs will be removed.
  After an update, Job Builder offers to move the job folder if PO details changed its target
  and the user can manage part files.
  **Generate PDF** prints the saved instructions and QR to the job folder and Downloads.
  Select a manufactured component for **Component PDF...** with its own QR and parent assembly.
  **Traveler Packet...** shares the invoice checklist's expandable categories and checkboxes.
  It warns if the traveler PDF is missing. The API files the combined PDF in the job's
  `DOCUMENT PACKETS` folder, asking before it replaces one, and Qt opens the verified Downloads
  copy. Refresh and review any changed records before printing.
  Updating a traveler does not replace its PDF; use Generate PDF again for a fresh copy.
- **Invoice Builder:** open a saved invoice, select a PO or scan a traveler. Both line tables
  show Part Build descriptions; Purchase Order Lines also shows the PO due date. Drag a heading
  or its edge to move or resize matching columns in both builders. Review the remaining
  quantity and add partial or full shipments. Pricing uses the PO price, a matching quote, or a
  pricing preview from a quote or build. Edit prices, shipped quantities and header details;
  Save assigns the invoice number. Generate PDFs and packing labels, record or clear payment
  and upload a payment PDF or image. **Open Payment Document** opens a verified private copy.
  Clearing payment keeps the file. Deletion checks references and requires typed confirmation
  and a recovery snapshot.
  **Gather Documents...** lists saved PDFs by category with file counts. Check the group or
  expand it to pick individual files. Other orders start unchecked. Delete Selected Documents
  requires confirmation and targets highlighted files in expanded groups, not checkboxes.
  Deleted files go to the recycle area for 90 days.
  **Combine and Open** keeps each version in ERP and opens a verified Downloads copy.
  **Saved Packets...** lists [previous versions](../invoicing/README.md) newest first.
  Double-click or choose **Open a Copy** to retrieve one without gathering again.
- **Master Schedule:** four tabs with shared filters
  (search, customer, production, billing, Show closed) and Tk's summary line. Schedule: By Job
  list or By PO tree with order progress, sortable/reorderable columns and Tk's colour legend.
  With Part Builder access, right-click a line, component or blanket part for **Open in Part
  Builder...**. A whole PO heading does not identify one part.
  Blankets: per blanket PO + part balances with Crystal Ball stock. Quotes: sent quotes needing
  follow-up with Show/Salesperson/Customer filters. Select one or more open quotes (Ctrl or Shift
  for several) and choose **Clear Follow-ups...** to mark them **Won**, **Lost** or **No response**.
  This stops reminders and keeps each sent date. Use **Show > All** to find closed quotes.
  Calendar: month grid for PO Due, Invoice Due or Quotes. On a server workspace, Office and Admin
  get the same tabs as on the desktop
  (Tk's server window hides Blankets and Quotes); shop-floor (schedule-limited) users see only
  Calendar here and can open Shop Board separately. Status shows the board column; Set Status
  uses the board move rules. Edit comments, close eligible lines or reopen them. With access,
  open the linked job, invoice, payment or quote follow-up.
- **Planning & Reports > Shop Board:** open the Kanban board directly with existing Master Schedule
  access. It shares production data, moves and Undo with Master Schedule, but keeps its own search,
  customer, production and billing filters. Both pages apply search after a brief typing pause
  and refresh hidden views when reopened. An open Shop-floor Display continues to receive updates.
  Shop-floor users do not see the billing filter.
  Work-center columns (click a header to collapse it) show here/upcoming
  hours and a capacity bar; cards show part, PO, customer, due date (late in red), current
  operation and machine, a route strip, the comment and route warnings, with a stripe in the
  next work center's colour. Drag a card onto its next work center (dashed outline while
  dragging) to finish the current operation, or onto the current operation's work center to
  start it. Dropping farther along the route offers "Finish Ops ... and move" or "Move ... without
  finishing"; any other column only moves the card. Finishing Saw or the last Inspection
  (including Finish through) offers to save missing cut or finished counts in the existing
  inspection workbook linked to that PO line or component. **Skip** advances without writing;
  **Cancel** leaves the card where it is. A failed count save stops the move. Undo reverses
  the board move, not a saved hand count. Right-click a card for Finish/Start, Finish
  through, Move only to, Reopen, the current operation's machine, Open Traveler/Drawing, and
  Print Job Tag... (Complete through Paid, not component jobs): the line's packing label with an
  editable quantity, saved in Downloads / Open ERP - Job Tags, whose folder then opens. Each
  change shows the card in its new column at once, then an Undo bar for 20 seconds (Ctrl+Z also
  works); Undo only reverses the latest change. Click a card to slide details in beside the board.
  The board scrolls just enough to keep the selected column visible. Dragging does not open or
  switch details. Esc or the close button restores the board's full width. The panel shows the
  main action, route (right-click an operation to finish through it), one comment per line,
  board history and existing PDFs the account can read. **Traveler**, **Drawing** and a
  double-click on a listed file open a verified viewing copy, not the original. **Reload**
  picks up new or changed files. Drawings work even before a traveler is saved. Older servers
  need an update; the board never searches a folder on the PC instead.
  Filters: All cards, Late, Due this week, Needs review; a Read-only switch that locks the board on this PC;
  Add Work Center... Delivered and Paid are always visible in Qt. Paid is a derived view of
  Delivered cards whose full invoice coverage is paid; their saved board location remains Delivered.
  After 60 days in Paid a line closes automatically when a full-access user opens or refreshes
  Shop Board or Master Schedule. The card leaves the board, the Schedule shows it Closed, and a notice says how
  many lines closed. Reopen Line restarts the 60 days.
  Refusals use the API's rules (closed lines, unfinished routes, invoice coverage for Invoiced and
  Delivered, component jobs). A card changed elsewhere is refused and the board reloads. Right-click for
  Review Route or Job Builder. Same-PO cards are grouped in Complete, Invoiced, Delivered and Paid.
  Drag a group header from Complete, Invoiced or Delivered to Invoiced or Delivered to move its
  eligible cards together; Paid groups are automatic and not draggable. Moving an underbilled
  group or card to Invoiced offers Invoice Builder for the first uncovered line. Opening the
  builder does not bill anything; saving an invoice does not move the cards.
- **Material Planner:** create, reopen, edit and delete plans through the workspace API.
  Import open lines from multiple POs or add parts manually. Duplicate orders and a blanket
  with its own release are refused. Select lines to move together (Alt+Up/Down), assign
  remembered materials or link certificates. Right-click to open a build with permission;
  returning refreshes stock lengths and notes. Save to keep changes. Material to Order
  shows matching colors, bars, feet and drop. Set Bar Length accepts inches or feet and
  overrides the purchase length for this plan only. Cut Sheet PDF saves to the ERP document
  folder and opens a Downloads copy. Reload Plan asks before discarding unsaved edits.
  The **Material Recall** tab (beside **Plans**) lists every job that used one certificate:
  scan its tag or **Choose from Library...** (finished material included). Rows merge Quality
  Builder jobs, saw scans and Planned plan lines per job, newest first. **Open in Quality
  Builder** opens a job's workbook, **Open Certificate PDF** shows the PDF, and **Rebuild
  Index...** asks, then indexes older job workbooks in the background.
- **Crystal Ball:** the four Tk tabs, loaded through the API in the background. Shared filters
  (search, customer, year, Show inactive, Only parts that need building) and Tk's summary line.
  Projections: sortable part table with a totals row; the selected part shows its yearly history
  chart, orders and stock/notes. Update Stock..., Edit Part Info..., Edit History... and Add
  Part... save through the API (double-click a row to update stock; right-click for the same
  edits). Rankings: Top 10-100 by quantity or revenue, with a trend chart for the selected part
  (fit years, excluded years, chart notes, metric, Nominal or CPI-adjusted dollars). Forecasting:
  Demand Outlook, Customer Outlook, Part Demand and Customer Comparison (monthly outlook or
  multi-year trend with projection for the customers you tick). Pricing: build cost steps, recent
  orders, current and proposed price with profit and margin colored by the saved margin limits,
  and a quantity and selling price by year chart. Combine / Set Revision... requires confirmation
  and respects prior-year locks.
- **Quality Builder:** connect to a local or server workspace. **Load Job** browses folders and
  `.xlsx` files on the API host, starting at the document root or the last job's folder.
  Select the job, not a plan template. If the role cannot list the root, scan the traveler or
  use **Choose PO / Inspection...** (Hide closed lines on by default). These can also prepare
  a missing job after confirmation. Material, counts and job details need no plan. Saving the
  revision's standard plan fills matching waiting jobs on the API host and refreshes the
  open job. If a job could not be updated, reopen it to pick up the plan. Existing job
  plans, measurements and counts stay intact.
  `master_qt.job_store` exchanges [job JSON](../erp-api/README.md#inspection-jobs) using
  folder-relative paths and sha256 versions. Excel copies are for viewing, not Send Back.
  **Save Job** finishes pending result saves and verifies job details and counts without
  changing autosave. The API records the job's library certificate for Material Recall on a
  whole-job write; a failed index update does not undo the save. The new workbook is saved with its
  hidden PO link in one write and never replaces a file another PC created meanwhile. Job fields sit
  in two columns, **Job** (PO, quantity, inspector, date) and **Material** (tag scan and
  certificate), which stack only on a narrow window. The Inspection Date picker saves to the job
  when a date is picked or typed; Edit Job updates inspector, date and quantity. Scan a tag
  or **Choose from Library...** and confirm. The picker uses the Material Library's ranked search,
  spelling suggestions and Class / Subclass filters, but only lists available materials.
  **Scan Material Tag** takes the same tag from a phone: when a phone has scanned this job's tag at
  the saw and it is not yet saved on the job, the field is filled with the same text a desktop
  scanner would type, and a line below it says who scanned it and when (hover for the supplier,
  heat/lot and checks that passed). Press Enter or **Use Tag** and confirm exactly as for a desktop
  scan; nothing is written until then. A tag you are typing is never replaced. The scan is read in
  the background, and an older server without it shows "Phone scan unavailable" rather than an error.
  **Material Snapshot** stays visible below **Material**, blank until the job has a saved snapshot.
  It shows the supplier, class, subclass, heat/lot, tag line and full material/spec. **Open Cert PDF** beside
  the tag line opens the job's linked certificate. Later changes in
  Material Library do not change this history. Older jobs keep their links without inventing a snapshot.
  **Stock and Scrap** sits below **Job**, above the job buttons. Use **Set Cut Count...**
  and **Finish Count...** to enter or correct the two production hand counts. The workbook stores
  the counts, not the estimates. Scrap is cut minus finished, as pieces and a percentage of cut.
  Expected stock change is finished minus the linked PO line or component quantity, not the
  inspection sample. Returning to Job Info refreshes the counts and Crystal Ball shelf reading;
  neither action adjusts stock.
  Inspection Plan: **Part Number** selects a saved part build (**Include obsolete** reveals
  retired builds). Use it to load the standard plan or start one from an attached drawing.
  **Plan > Load Plan** browses workspace workbooks. **Save Plan** checks the version opened;
  if someone else saved first, reload or use **Save Plan As...** with a new filename in the
  revision folder. An alternate plan does not fill waiting jobs. See the
  [inspection plan API](../erp-api/README.md#inspection-plans).
  **PDF > Browse...** selects a workspace PDF or uploads one from the PC. Choosing a customer
  original in `DRAWINGS` offers a separate `BALLOONED` working copy. **Open PDF** opens the
  working copy for editing; use Send Back to keep changes. **Show Drawing** outlines the
  selected balloon (zoom, pan, Fit). **Balloons** adds, removes and refreshes balloons and
  sets locations and images. Select a stock image or choose or upload a custom image for the
  part. Uploads leave the source alone. Plan, Inspection and In Process share private viewing
  copies of drawings and images; saved links do not point to this PC. Double-click an
  **Inspection Method** (or two-gauge **Indicator Method**) cell for an editable dropdown of the
  Metrology Library categories, refreshed each time it opens; picking a method, Enter or Tab keeps
  it and Esc cancels. Typed and historical methods are kept. Double-click any other cell to open
  Edit Characteristic. Only two-gauge checks show both methods and reversal; visual checks hide
  equipment. The image and PDF location drawers stage assignments until Save. Double-click the
  Image cell to open its drawer. The symbol button or Ctrl+Space in Drawing Callout and Description
  inserts at the cursor or replaces a selection; the six recent choices are shared locally.
  Enter `1.250 ±.005`, `1.205 +.005/-.000`, `1.245 - 1.255` or `Ø60 mm H7` to preview the limits.
  Offline ISO lookup covers H/h and JS/js grades 6–9, G7 and g6 above 0 through 500 mm. Case
  matters. Unsupported notation requires explicit Manual limits; GD&T is not evaluated. Leave
  the callout blank for ordinary numeric entry.
  **PDF Balloon Location > Scan Callout** reads the selected box only, including unsaved locations.
  It prefers selectable text and falls back to local Tesseract OCR via PyMuPDF. **Try OCR** reads
  the same crop when the text layer is incomplete. Check or correct the result beside the preview
  before **Use Callout**. No extra Tesseract executable or online service is needed.
  Inspection: one characteristic at a time: Assign Equipment, PASS/FAIL with
  Skip/Fail/Remeasure, indirect, go/no-go, visual and two-gauge checks, Next/Last Part, chime,
  characteristic images, Ctrl+M measurement capture and Ctrl+R remeasure. Results save through
  the API in the background. Unlike job edits, counts and recovery, measurement autosaves do
  not require a matching version. Measure a job at only one station at a time. In Process supports
  temporary job checks and stock checks from the selected plan; its current-part results and
  equipment changes are never written to the job workbook. Assign Equipment and the live
  asset dropdowns filter by Metrology category, separately for each gauge. In Process allows
  all eligible assets only for blank or unrecognized methods; a known category with no eligible
  tools has an empty list. Multi-selection offers only assets compatible with every selected row.
  Results: **Generate Report** files the full and summary PDFs together. **Asset List...**
  files a separate equipment list. The [API](../erp-api/README.md#generated-documents)
  uses the job version shown, not a local file. If it has changed, **Refresh** and review
  before printing. Missing calibration PDFs are flagged. Confirm before replacing existing
  reports; the old copies go to the recycle area. Verified copies go to
  `Downloads\Open ERP - Inspection Reports`. Settings > Measurement
  Devices... shows installed measurement modules and their setup windows. Settings > Stock
  Inspection Images... manages the shared library. On a server only Admin can upload stock images.
- **Employee Registry:** search and edit employee profiles through the API, with stale-edit
  protection and the existing access rules. A header names the employee; fields are grouped
  into Employee, Contact (Work beside Personal), Emergency Contact, Pay and Notes boxes. The
  **Files** tab on the right edge slides a drawer of the employee's files over the profile
  (`document_panel.DocumentFlyout` on `side_flyout.SideFlyout`); files dropped on the profile
  are added. It finds the employee's tagged folder through the API, so files stay linked after
  a rename; on a server only roles with Employee Registry see them, and each download is
  recorded.
- **Time Tracker:** record and review manual time sessions through the API. Its Sunday-first month
  grid shows worked hours and Sunday-Saturday weekly totals, including adjacent-month and overnight
  hours. The session editor uses a 12-hour clock picker, independent Set Current Time buttons and
  Ctrl+S; save and delete errors are shown explicitly. Saves atomically check the original session,
  including after draft recovery; older drafts without an original cannot be reopened safely.
  Access is scoped to the signed-in employee; Qt does not expose another employee's time records.
- **Contact Registry:** browse and edit companies and contacts through the API. Deleting a
 company with linked contacts is guarded rather than silently removing those relationships.
- **Sales:** select a customer and use **Open Customer Folder**, double-click or press Enter for
  the **Sales Files** drawer. Add, open and send back edits to workspace files through the API.
  **Save As Copy...** exports the stored Word notes or a prefilled template without overwriting
  files. The host needs `sales-documents` and a configured document folder. For older notes
  [copy and verify the Sales folders](../../docs/postgresql-server.md#copy-legacy-sales-files) first.
- **Expense Tracker:** manage purchases and receipts through the API. Entry groups Purchase,
 Payment and Receipt side by side above the Item editor and Lines; narrow windows stack them.
 The Item editor previews the line total, and its price label reads Amount for flat pricing.
 Save uploads a selected receipt or credit memo to the workspace. Opening a saved receipt
 downloads a verified private copy; before saving, Open shows the file you selected.
- **Finance:** the API-backed P&L Overview compares monthly revenue and expenses and charts
  cumulative net. Choose a year, period and timing basis. Order and payment estimates are
  labelled separately from actuals; Reconciled Cash is provisional. Review timing exclusions,
  export the selected report, click a monthly bar or double-click a row for its breakdown.
  Breakdowns group by category, supplier, customer or receivable aging, with monthly totals,
  top-group charts, focused/all detail and CSV export. Double-click a detail or use Open Source
  Record to open its invoice, expense, PO or bank transaction. Outstanding invoices span all
  years. Projections include a monthly net chart, detailed totals, recurring budgets, one-time
  adjustments and included/excluded scheduled work; scenarios save through the API.
  **Tax Preparation:** review the selected year's recorded expenses through today, map shop
  categories across all years, or open a purchase in Expense Tracker. Show unmapped only filters
  detail; both review export buttons refresh the API data and include all lines. The quick estimate
  uses the displayed P&L net and editable federal and state rates. The detailed worksheet uses
  2025 rules for every report year, requires explicit deduction approvals and flags missing local
  inputs. Export it before closing to keep your work. Neither estimate is for filing.
  **General Ledger:** view the Trial Balance, cash-basis Profit & Loss, Balance Sheet, Cash Flow,
  Accounts Payable aging or one account's General Ledger for a date range, with the Tk totals
  and an unverified-opening-balance notice. Preview cash postings, then post only that reviewed
  snapshot; items that need review stay unposted. Post a balanced manual journal, or select a
  General Ledger row and reverse its entry with a reason. Opening Balances records verified
  2026-01-01 balances after a preview and explicit authorization; afterwards they are read-only.
  Period Close checks a month's readiness and closes it; only administrators can reopen a closed
  month, with a reason. Export PDF or Export Current Report refreshes the report, then saves it.
  **Reconciliation:** manage bank accounts and statements through the API. Use **Bank Setup** to
  rename accounts and edit bank rules and payee hints. **Bank Files / Import** imports interim
  posted CSVs or verifies complete CSVs against statement PDFs. Use **Statements** to add or edit
  periods and attach saved originals. The Board connects expenses, bank debits, credits and
  invoices. Solid green links are fully matched; dotted yellow or red links
  indicate partial matches or changed sources. Dashed blue **Amount** suggestions match an open
  amount (including invoices paid together); solid blue **Strong** suggestions also match a payee
  hint. Click a blue link, drag between cards or use **Link Selected** to review the amount and
  confirm. No suggestion is applied automatically. Search keeps selected and linked records in
  view. Double-click a source to open it, or switch to **Tables** for the same records. In either
  view, **Details** at the bottom shows the review note count. Click it to slide up the statement
  summary and selected transaction without moving the board. Click again or press **Esc** to close.
  Use **Transaction** to match, classify, add notes or evidence, or create an expense after
  checking same-total candidates. **Payments** requires explicit confirmation for owner-paid sources
  and invoice paid dates. Use **Review** to inspect warnings and open items or mark a balanced
  statement reviewed. **Transaction > Attach Evidence...** uploads the file to the workspace.
  Use **Reports** to export a CSV review or create a portable interactive report in a folder
  you choose. It downloads verified copies of linked documents and warns about missing files
  or changed bank originals.
  Bank rules and payee hints suggest posting accounts and matches but never post automatically.
  Period reopen permissions follow the administrator access rule.
- **Metrology Library:** combine **Search** and **Category** to filter the inventory. Search
  covers every table column plus manufacturer, model and description. Close spellings appear
  as suggestions only when there are no direct matches. **Find by Asset Tag** still looks up
  an exact tag or alias and clears filters if needed to reveal that tool. Manage tools,
  calibration records and certificates through the API; asset tag settings remain administrator-only.
- **Material Library:** choose a PDF and enter the certificate number, then use **Save**
  or **Ctrl+S**. The same action edits a saved entry without replacing its PDF. Choose an
  active supplier by name or contact code, type a name or leave it blank. Optional **Class**
  and **Subclass** dropdowns use the workspace list in **Material Library > Manage Classes...**
  on the ribbon. Filter by both levels, click column headings to sort or search across fields.
  Close-spelling suggestions are labelled and appear only if no direct matches remain.
  **New Material Line** can share a registered PDF. Switching records prompts before discarding unfinished work.
  **Material Label** has the workspace make and file a PNG, and **Open PDF** opens a downloaded copy, so no
  certificate action needs the document folder on this PC.
- **Tooling Library:** edit or duplicate catalog items, assemblies and reusable wear profiles
  through the workspace API. **Keep Draft** and **Resume Draft** hold unfinished work on each
  tab for the current Qt session only.
  - **Catalog:** expand types and series, sort by column or search for a size (`.201`, `13/64`,
    `5mm`) to see the nearest match and diameters within 0.005 inches. Edit geometry, product
    links and multiple suppliers with pack prices, price dates and a preferred source. Supplier
    suggestions come from active Contact Registry suppliers. **Types & Series** manages custom
    types and families; merges require confirmation. **Where Used** links to the assemblies
    that prevent deleting an item. Mark it discontinued to keep existing assemblies intact.
  - **Assemblies:** select a shared machine, order components with **Alt+Up/Down**, and edit
    quantities, roles, notes and stick-out. Review live costs and fit checks. **Open in Catalog**
    keeps pending assembly changes as a draft. Generate build sheets with optional costs from
    the open editor or multiple selected assemblies. PDFs go to Production / Tool Build Sheets
    with a verified Downloads copy. If the ERP folder is unavailable, Save As creates a local
    copy, not an ERP-managed document.
  - **Import Fusion Library:** preview a `.tools` or JSON file before **Apply Import**. Changing
    the machine requires a new preview. Re-import updates Fusion geometry and components but
    keeps edited names, suppliers, prices, notes and added components.
  - **Tooling Churn:** enter catalog or manual estimates with life per edge, pieces, usable
    edges and usage percentages. Calculate percentages from Fusion times or adjust them by hand.
    **Update Prices from Catalog** replaces price snapshots only after confirmation and only
    if every line has a current catalog price. Saved Part Builder copies remain independent.
- **Record pickers:** search across columns, click headings to sort, drag headings to reorder.
  Automatic row numbers are hidden. Column order resets when the picker is reopened.

Commands not migrated yet are greyed out with a "Not yet migrated" tooltip; use Tk for them.
The [cutover checklist](#cutover-checklist) lists them in working order.

## Connection limits and safety

Local startup uses the same preparation routine as Tk, which can upgrade schemas and refresh
workspace data. **Saves affect the connected workspace.** Use a disposable training copy and
document folder for migration evaluation. The editors use existing API routes. The record
file lists (Part Builder drawings, PO customer documents, Job Documents, Employee Files and Sales Files) use
the API's file routes. Inspection workbooks and reusable plans stay on the API host. Back up
the workspace document folder separately from its database.

Out-of-date or possibly already-open local copies require explicit confirmation before opening.
Opening an out-of-date copy anyway can overwrite newer work.
Closing Qt stops its measurement modules; running Tk and Qt at the same time
starts them from both clients.

Server sign-in uses the existing HTTPS checks, workspace identity validation, and the
server-issued business roles, their combined permissions and the setup administrator flag. A
server without contract 2 (several roles) asks for a server update; an older desktop is told to
update. Passwords are cleared from the dialog on submission
and are not saved in profiles.
Server sessions are checked periodically and close on inactivity, access changes, or a failed
session check. Sign Out closes the client and revokes the remote session.

A private server serves the screens in
[what the server workspace opens](../erp-api/README.md#what-the-server-workspace-opens). Qt
offers only the screens the server reports in `modules` for the account's roles; every screen is
served now. In Company Settings, saving the profile needs setup access and changing quote
defaults needs Quote Builder. Session Timeout, To Do options, Margin Colors,
Folder Cleanup and the CPI update need a role with Users & Permissions (such as Admin).
The server reads To Do options through Master Schedule and margins through Quote Builder.
Business settings respect the server's Make changes and price permissions. On a private server,
**Database & Backups** shows only the connection to users without setup access. Setup administrators
can create database-only snapshots and see **Backup Settings** (SQLite) or **Backup Status**
(PostgreSQL). Browse and restore snapshots on the server PC.

**Administration > Users & Permissions** is for owner-level administrators on a private
server: setup access **and** a business role with Users & Permissions. **Accounts** manages
sign-ins, employee links and assigned roles. **Roles** edits shared permissions. Save Changes
(Ctrl+S) asks for the administrator's own password. Navigation keeps unsaved role edits;
save or reload them before changing accounts. **IT & Systems > Server Access** shows
Signed In Now, History and Connection Code. Setup administrators without owner access get
limited account controls here instead, not the Roles editor.

Document Folder only finds the folder the server PC set up. The record file
lists, PO supporting files, Shop Board PDFs, Finance attachments, Document Inbox, Folder Cleanup
and Crystal Ball pricing reports use the server's own folder ([Document files](../erp-api/README.md#document-files)).
Drafts are kept on this PC per server workspace and account, and the idle lock uses the
server's timeout, read at sign-in.

**IT & Systems > Database & Backups > Backup Status** is for PostgreSQL server setup administrators, not the
Admin role alone. With [monitoring enabled](../../docs/linux-server-install.md#optional-backup-status-and-retry),
backup problems at sign-in show **Backup needs attention - Review** in the status bar without switching
pages. Click it to see the last attempt and verification for the paired backup and optional
off-site copy in this PC's time. Refresh manually or leave the tab visible for 30-second
updates. Local **Retry** asks everyone to stop work first because
the server briefly disconnects users; off-site **Retry** copies missing verified points
without interrupting the API. A queued request is not a verified result. Older servers
without the feature do not trigger sign-in warnings.

**IT & Systems > Server Health** ([monitoring.py](./src/master_qt/monitoring.py),
[ADR 0031](../../docs/adr/0031-replaceable-monitoring-provider.md)) is for server setup
administrators. Seven tiles (service, database, backups, load, network, disk space,
certificates) sit in a four-column grid, each with a word and symbol as well as a colour;
the eighth spot is free for a later GPU/AI tile. Below them, **Alerts** and **Connected
devices** are `DrawerBox` drawers (closed by default, remembered under
`drawers/server_health/...`) with five-row scrolling lists, and the page scrolls on short
screens. A firing alert blinks the closed Alerts drawer's symbol. **Connected devices** lists
signed-in PCs with their last contact; **Sign Out Selected...** ends another PC's session after a confirmation. The
page refreshes every 30 seconds while visible. A quiet check every 5 minutes never changes
pages: the sidebar item and IT & Systems header show a dot (`NavigationSidebar.set_badge`)
when something needs a look.
Load, network and alerts need a [monitoring provider](../../docs/linux-server-install.md#server-health-and-prometheus)
on the server; older servers leave the page asking for a server update.

The **Server Updates** drawer reads the last result. Only **Check for Updates** requests
a new release check on the server. With the [Linux helper installed](../../docs/linux-server-install.md#optional-server-updates),
a compatible release and no other sessions, **Install &lt;version&gt;...** asks for confirmation
and checks for unsaved work. Approval signs the administrator out and closes Qt. Sign back
in and read the result after the backup and restart. This does not update the desktop.

**Version check at sign-in** ([how it works](../erp-api/README.md#version-compatibility)).
The chooser filters Windows releases using the selected private server's compatibility
numbers without sending a password. The automatic check contacts only a saved server;
a manual check can use a typed URL. If no server is selected or reachable, only releases
with the same contract as this desktop are offered.
Before sending the password, the chooser asks which API contracts the server accepts. A copy
with too old a contract is offered the update; one with too new a contract is offered the
newest release that matches it, from the release list (Yes downloads and verifies it, starts
Setup and closes). While signed in to a server, **Check for Updates...** only offers releases
that server accepts and explains when a newer one is held back. A copy with too new a contract still sends the
password once so the server can note it. Setup administrators of any server then see
**Newer Open ERP Desktops** after the backup check, only when there is something to show:
**Plan Update** closes it until the next sign-in, **Skip This Version** hides that version and
older ones for every administrator. Servers without the list (`newer-clients` in `/health`)
stay quiet.

**Folder moves after saving** a contact, part, PO or traveler use the API. Review both
paths before choosing **Yes**. **No** keeps the old folder linked. A failed move does not
undo the save. A successful move updates child folders and Material Recall workbook links.
Only opening a folder in File Explorer requires access to it from this PC.

**Database > Document Management** keeps the Document Folder status above both tabs.
Set up a local folder there, or use **Locate...** to find an existing one on this PC.
**Database > Open Document Folder** still opens it directly. On a server the tabs work
without a mapped drive, and only the server PC sets up the folder.

**Document Inbox** shows the file count. On a server it needs access to prices and contact details,
Contact Registry, Part Builder, PO Builder and Job Builder. Drop files or use **Add Files...**.
**Open** views a private copy; **Open Inbox Folder** is local only.
Select files, choose a saved part build, PO, job or contact,
then **File Selected**. Drawings, programs and inspection spreadsheets go into their usual
subfolders when available. Review the results before confirming removal. Only successful
copies are eligible, and both copies must still match the selected version. Removed originals
go to the recycle area for 90 days.

**Folder Cleanup** opens from the tab or the monthly **Review Folders...** reminder.
Select one row to see its contents and safeguards alongside the list. Only eligible
recorded deletions can be permanently removed (type `DELETE`). **Rebuild Part...** links
one orphan folder to a blank part. Opening the inbox or checking the folder does not
acknowledge the reminder; a successful review or **Dismiss This Month** does.

## Tests

From the repository root, use this checkout's sources and your development interpreter:

```powershell
$sources = Get-ChildItem .\packages, .\libs -Directory |
    ForEach-Object { Join-Path $_.FullName "src" } |
    Where-Object { Test-Path $_ -PathType Container }
$env:PYTHONPATH = $sources -join [IO.Path]::PathSeparator
python -m pytest .\packages\master-qt\tests -q
```

Tests use offscreen Qt, disposable data, and real local API reads and writes. They cover
navigation/access, the folding sidebar and accordion groups, themes, workspace helpers, the shared
date field and formatting/opening helpers, the record file lists and opened copies (send back,
conflicts and the close guard), Part Builder Save As, lifecycle, steps, expenses, rates,
tooling churn and drawings, quote tiers, history, PDFs, follow-ups and stable pricing layout, Part
through Quote, PO, traveler and Invoice creation, partial billing, payments, invoice documents and
deletion, material plan imports, stock refresh, bar overrides, certificates, cut sheets and stale
edits, Master Schedule loading (including server and shop-floor tab visibility), Kanban board
drops, Undo, comments, refusals, stale-card reloads and verified PDF viewing without a shared drive,
Crystal Ball projections,
edits, rankings, forecasts, customer comparison and background pricing, Quality Builder job opening
and creation, certificate attachment, plan setup and drawing, inspection with remeasure and failed
parts, In Process checks, results, report filing and Save As, the close guard, employee/time (including calendar totals,
overnight splits, 12-hour entry and employee scoping), contact and sales/expense/finance pages,
metrology/certificate/tooling workflows, picker selection, the user guide's search and topic jumps,
update checks and downloads, Company Profile and icon cropping, the Database menu commands (drafts,
To Do, document folder, inbox and cleanup, snapshots, backup and margin settings, users and
permissions), and narrow layouts. Sales tests include opening a private copy, sending back edits
and exporting the saved Word notes with desktop document-folder lookup disabled.

`tests/conftest.py` answers any message box, input or file dialog a test didn't patch with the
cautious choice (Escape) and fails the test with its title and text. Offscreen, nobody can click
it, so a real one would hang the run. A test that must see the real pop-up uses
`@pytest.mark.real_dialogs` and closes it itself.

## Cutover checklist

Every command still greyed out in a connected local workspace with full access, plus workspace
setup. Work through them in this order and tick each one off when its Qt version and tests land.
The Tk equivalent is named where the label differs.

**Help**

1. [x] **User Guide...** - searchable bundled guide, with topic jumps (Company Profile's logo
   help uses one).
2. [x] **Guided Tour...** - opens the bundled tour. Getting Started, Job Pipeline, Quality
   Builder, Invoice Builder, Schedule (By Job and By PO), Blankets and Shop Board show Qt
   screenshots; other pages and the tester checklist remain marked Legacy Tk.
   - [ ] Refresh remaining pages and the tester checklist from the Qt client.
3. [x] **Updates & Troubleshooting** - automatic and manual desktop checks on the workspace
   chooser before sign-in. After sign-in the Help commands open a shared page with inline
   results, Review Update, diagnostics, installer checks and log access. Module checks continue.

**Database menu**

Commands marked *local* are unavailable on a server workspace. Other commands follow the
account's roles and setup privileges.

4. [x] **Company Settings > Company Profile** - live quote preview and window icon, applied at start-up and after saving.
5. [x] **Company Settings > Security > Session Timeout**
   - [ ] Idle timeout for local workspaces, with a two-minute warning and draft report.
     - [x] 1. Recover Quality Builder plans, measurements and pending workbook writes.
       - [x] Inspection-plan drafts preserve unfinished fields, balloons and extracted dimensions.
         Workspace drafts keep the plan's sha256 and portable file links, including an image
         in an unfinished balloon. A changed source plan is not overwritten; Save Plan As
         saves the draft to a new file.
       - [x] Inspection and in-process drafts preserve unfinished readings and temporary results.
         **Save Recovered Results** checks the job's sha256 on the server. A lost connection
         allows retry; **Keep Recovery Draft** retains unsaved results. Drafts with old local
         file signatures are retained but cannot reopen. Interrupted captures need a new reading.
     - [ ] 2. Verify existing Qt draft recovery and stale-record protection. Unfinished Tk drafts that
       cannot be opened in Qt will need to be reentered.
       - [ ] Verify Qt drafts retain their original record versions or baselines and do not
         overwrite records or files changed since the draft was captured.
         Time Tracker, PO Builder and Invoice Builder keep the original record in drafts.
         Their API saves check it inside the write transaction, so a changed or deleted
         record is not overwritten and the user's edits stay on screen for review.
         Recovered Tooling Library item drafts can overwrite later edits; other Tooling editors
         still need verification.
       - [ ] Test Qt recovery, cancellation and failures, retaining drafts when their contents
         cannot be safely restored.
     - [x] 3. Connect local timeout to the warning, existing draft recovery, recovery snapshot,
       report and closure. Unfinished Tooling Library work and unsupported dialogs may be discarded;
       the warning says so. If a draft or snapshot fails, Qt stays open and reports the failure.
       When automatic backups are disabled, the report notes that no snapshot was created.
     - [ ] 4. Test recovery and failure cases, including the combined-run PO selection test failure.
     Local timeout is enabled; the remaining draft-safety and failure checks are still open.
6. [x] **Unsaved Drafts...** - plus Tk's offer to restore drafts at start-up.
7. [x] **To Do** (ribbon button, Master Schedule users) and **Company Settings > Messages / Business Defaults** (administrators),
   including Tk's automatic To Do at start-up.
8. [x] **Document Management > Document Folder** and **Open Document Folder**
9. [x] **Document Management > Document Inbox** - local and server workspaces, with version-checked filing and removal.
10. [x] **Document Management > Folder Cleanup** - inline contents and the monthly status bar reminder.
11. [x] **Database & Backups > Recovery Snapshots** - read-only Current Database, create a
    snapshot and **Restore to New Database** (*local*). Tk without the API uses **Restore
    Database from JSON Exports...** and **Open Backup Folder** instead.
12. [x] **Database & Backups > Backup Settings** (SQLite administrators) or **Backup Status**
    (PostgreSQL setup administrators, with sign-in warning and Retry).
13. [x] **Users & Permissions** - local administrators assign employee roles and overrides
    through `/v1/access`; server owners manage accounts through `/v1/auth` (setup item 24).
    Both use `roles_editor.RolesEditor` on **Roles**. **Save Changes** (Ctrl+S) saves edits.
    Navigation keeps them; **Reload** asks before discarding them.
14. [x] **Company Settings > Business Defaults > Margin Colors** (administrators) - open Quote Builder and Pricing screens
    recolor on save.
15. [ ] **Agent API...**, **Start Assistant** and **Assistant Program...** (Master Schedule users) -
    the existing Agent API and assistant are not yet connected to the Qt shell; all three
    commands remain disabled. Agent/API integration is being handled in the agent and API
    workspace. Qt provides `MasterQtShell.agent_api_modules()` and `agent_open_module(module_id)`
    for v1 module navigation; the integration must dispatch them to the Qt GUI thread and verify
    workspace identity. They reject locked or closed sessions and open modal dialogs. Record
    loaders are asynchronous and must report completion before their capabilities are advertised.
    Qt still needs compatible hooks for the assistant's screen requests: open a part,
    review a step edit, add Material Planner lines, show parts in Crystal Ball, open a saved
    record, and show, list and open record documents.

**Module commands**

16. [x] Crystal Ball menu: **Update CPI Data...** (administrators), plus Tk's automatic quarterly
    CPI refresh at start-up. Quote Builder and Crystal Ball share the update logic. On a private
    server they need a role with Users & Permissions, and the server records the signed-in person as the updater.
17. [x] Crystal Ball part right-click menu: **Print Stock Label...**
18. [x] Crystal Ball Pricing: **Save PDF + JSON** in the part revision's ERP document folder.
19. [x] Master Schedule, Blankets tab: **Show on Schedule**
20. [x] Master Schedule, Blankets tab: **Temporary Traveler...**
21. [x] Master Schedule, Blankets tab: **Close Blanket...**
22. [x] Master Schedule and Shop Board: **Machine Capacity...** (disabled while the board is read-only).
23. [x] Master Schedule and Shop Board: **Shop-floor Display...** (read-only, with manual refresh).

The Master Schedule menu opens Machine Capacity and Shop-floor Display through the shared Shop Board.

- [x] Sales: **Open Customer Folder** and **Save As Copy...** through the API.

**Setup**

24. [ ] Workspace setup and start-up:
    - [x] Creating a new workspace, and the first-run example workspace (create or replace).
    - [x] **Recover Database...** from the chooser, and returning there when preparation fails.
    - [x] **Reset Workspace** after a confirmed mismatch, separate from **Forget Server**.
    - [x] Out-of-date and open-elsewhere copy warnings, with explicit confirmation and rechecks.
    - [ ] PostgreSQL workspaces in the local chooser.
    - [x] Separate Administration and IT & Systems shortcuts and allow a setup administrator
      to sign in without a business role.
    - [x] **Server Health** page with a background badge and **Server Updates** drawer:
      review a compatible release, require exclusive access, confirm the interruption and
      close the desktop on accepted hand-off.
      - [ ] Rehearse the optional helper with real Linux services and a disposable workspace.
    - [x] **Server Access** (`server_accounts.py`): setup administrators see sessions
      (Sign Out Selected), audit history and **Connection Code** (check before copying).
      Without owner access they also manage sign-ins here, but cannot grant business access.
    - [x] **Users & Permissions** on private servers: owners create and manage accounts,
      give several roles (**Give Roles...**), edit shared **Roles**, link employees and
      reset role holders' passwords. Owner actions require password confirmation.
      Change your own roles or password on the server PC.
    - [x] Measurement modules and automatic CPI refresh (item 16) at start-up.
    - [x] An error dialog and log entry for unexpected errors.

## Resume

Follow [ADR 0027](../../docs/adr/0027-qt-only-desktop-client.md)'s order. First make Qt
load without Tk: stop importing `master_front_end` and tkinter-importing `qms_common` modules
by splitting their logic into plain modules. Then close the remaining checklist gaps that block
retiring Tk (item 5's draft safety, the in-process measurement accessory settings hook,
the packaged self-test, gauge capture and the guided tour). Item 15 and the PostgreSQL and server
setup items can follow Tk's removal. No Tk/Qt embedding or production cutover is attempted yet.
