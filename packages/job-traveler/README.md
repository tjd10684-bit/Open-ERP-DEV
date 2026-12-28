# Job Traveler

PO-driven review and printing of shop-floor travelers. PO Builder owns order information;
Job Builder shows the selected PO line's read-only header and its saved operation instructions.
Every production tree belongs to a saved PO line; its component jobs link through their
parent assembly. Enter standalone internal work in PO Builder too.

The `Job` and `JobTraveler` identities remain stable when a traveler is updated. Master
Schedule shows each PO line and its internal component jobs, not extra billable order lines.
This screen does not yet track live shop-floor sign-off or quantities good/scrapped.

In Qt Job Builder, right-click a PO line or a manufactured **Assembly Components** row and
choose **Open in Part Builder...**. The shortcut needs Part Builder access and opens the
clicked revision without switching the traveler review. **Back** returns to the review with
pending component edits intact. Purchased requirements do not have a part build to open.

See the root [README](../../README.md) for how this module fits into the overall suite, and
[ENTITY_KEYS.md](../../libs/qms_common/ENTITY_KEYS.md) for the entity-key convention this
module's schema follows.

## Assembly components

Sub Component links create a recursive preview of manufactured jobs; repeated parts under one
parent combine, while the same part under different parents gets separate jobs. Quantities
cover the full order without subtracting shelf stock. Purchased components are Received
requirements, not jobs. One Create / Update Traveler saves the tree atomically.

Each child defaults to five calendar days before its parent. Double-click a component date
to edit it; explicitly edited dates stay fixed on later updates, while untouched defaults
recalculate. Double-click a purchased requirement's status to toggle Received. Both edits
are staged until Create / Update Traveler, survive preview rebuilds and session drafts, and
must be saved before printing. Changing selections asks before discarding pending edits.
Readiness counts completed descendant jobs and received purchases; it never gates production.

Select a manufactured component and choose **Component PDF...** for its own traveler and QR.
Assembly PDFs list components instead of Sub Component operation steps; child PDFs name their
parent assembly. Quality Builder accepts component scans; Invoice Builder requires the
finished assembly's traveler. Main-suite inspection synchronization covers every saved job,
using component job UUIDs to keep repeated parts' inspections separate.

BOM changes flag the assembly and its components OUT OF SYNC in Job Builder, Schedule and
Board. Updating preserves matching job/traveler IDs, receipts and frozen instructions.
Obsolete jobs require removal confirmation, including their Board progress. Their document
files are retained. The date-override flag, hierarchy and receipts are included in recovery.

## Review workflow

1. Use **Find PO** (type-ahead) or **Choose PO...**. A visible, searchable/sortable list shows
   the order's lines and traveler state. Standard orders, Releases and internal POs are
   available, plus Blanket lines billed on a saved closeout invoice. Unbilled Blanket commitments
   are excluded. Closeout lines show the frozen invoice quantity, not the original commitment.
   The initial visit loads the newest customer
   PO that still has an open line (`PurchaseOrderStore.newest_id(exclude_fully_closed=True)`),
   when available. Returning to the screen preserves your selected review.
2. Select a line. **Job Info** always shows the current PO number, customer, part, revision,
   quantity and due date, all read-only. Change these in PO Builder, then **Refresh**.
   If the saved build link is missing, unavailable or points to another part/revision, the
   screen searches active builds for the exact same part number and revision. One match is
   offered as an underlined clickable relink suggestion; multiple matches use a dropdown
   showing customer and build ID to distinguish them. Confirm the chosen build to repair only
   this PO line's link, preserving its identity, quantity, dates and downstream history.
   With no match, an instruction directs you to link a saved build in PO Builder first.
   Repair controls appear only when needed, disappear when leaving the selection, and reject
   stale PO data or candidates that are no longer active/exact matches. Existing travelers
   remain unchanged until explicitly updated. This link-only repair also works for billed
   closeout lines without changing their invoice, original commitment or history.
   **Shelf stock.** The PO Lines list has a **Stock** column and Job Info a stock line (green
   covers, amber partial, grey none or no count; a count over 30 days old is flagged), read from
   Crystal Ball's hand counts through `qms_common.part_stock` (`stock_check.py` holds the wording
   and thresholds). **Update Stock...** sets the same count (blank clears, dated today). The host
   decides who may do that through `POReviewFrame.stock_update_allowed` (the master front end
   passes Crystal Ball's module permission; standalone allows it). Stock is not reserved: two
   lines for one part see the same count.
3. For an uncovered line, **Operation Review** previews the linked part build without saving.
   Click **Create Traveler** explicitly to save its complete job/traveler tree atomically. Creation
   refuses existing jobs, including concurrent creation, instead of silently making copies.
   New blanket closeouts already create these trees with their invoice. For an older closeout
   without jobs, use Create Traveler here; no new invoice or release is made. Update Traveler,
   inspection synchronization and PDFs keep using the closeout's billed quantity.
4. A covered line loads its saved identity and frozen instructions, not today's build steps.
   If historical duplicates exist, choose which saved traveler to review. Canceling leaves
   actions disabled; double-click the line or Refresh to choose again. Existing duplicates
   and their documents are never deleted by this workflow.
5. The first button changes from **Create Traveler** to **Update Traveler** when a saved
   traveler is selected. Its hover hint reads "Saves record to database." Neither action
   generates a PDF. PO/header or part-build-link differences show **OUT OF SYNC**. Updating
   requires confirmation and updates the same saved records:
   - PO number, customer, quantity or due-date changes preserve saved operation steps.
   - Part, revision or linked build changes rebuild the instructions from the linked build
     only after confirmation. Obsolete-part warnings still apply.
   - Editing the contents of the same part build does not retroactively replace frozen steps.
   - In the main suite, both save actions also prepare the inspection workbook. A missing
     or empty plan triggers a warning, not a stop: material and counts can be recorded now.
     Update Traveler can add a first plan to a waiting job. Existing plans and measurements
     are preserved when PO/quantity headers change. File errors clearly
     report the already-saved traveler and allow retry through Update Traveler. Save any pending
     inspection edits first. Standalone Job Traveler keeps its independent workflow.
   - In Qt, **Batch Travelers + PDFs...** previews all lines of the open PO. Run creates
     missing travelers, updates eligible ones and regenerates PDFs even for current travelers.
     It includes lines covered by stock. Review skipped lines individually, including changes
     to manufactured or purchased components. If a line changes after preview, refresh and
     review it again before saving or printing. Existing traveler
     PDFs are replaced in the respective job folders, including manufactured component PDFs.
     Check the report for inspection or file problems; these do not undo a saved traveler.
6. **Generate PDF** saves a fresh standalone traveler PDF automatically in the ERP job folder,
   creating that folder if needed, plus a verified copy in `Downloads\Open ERP - Travelers`.
   The confirmation describes the ERP location and links to the Downloads folder.
   If the ERP folder cannot be used, a message offers Save As instead; that exception
   does not create an ERP copy.
   For blanket releases, PO selection, the reviewed header and newly generated PDFs/filenames
   show the permanent reference (e.g. `78051-R01`). Jobs/travelers retain the customer's PO
   snapshot and UUID links, so adding a release number does not make them out of sync.
   New job folders use `<part> PO <order/release>`, without quantity or due date.
   Existing tagged folders stay in place unless explicitly moved. Folder tags retain stable
   job identity; separate jobs with the same part/PO keep distinct suffixed folders.
   Its suggested filename includes part/revision, PO number and the stable job UUID
   (not an incrementing copy number). Repeated exports of the same job suggest the same
   filename; distinct jobs remain identifiable even when their parts/POs match. Replacing
   an existing PDF requires confirmation; the replaced PDF goes to the recycle area for 90 days.
   Older PDFs with other names are not renamed or deleted.
   Every newly generated traveler PDF includes a QR identifying its saved traveler UUID.
   In Inspection's Job Info tab, scan it into **Scan Traveler** to load the exact PO line's
   number/quantity and the linked build's inspection plan/drawing workflow. The QR contains
   `OPEN-ERP:TRAVELER:<UUID>`, not customer data, a filesystem path or a PO-number-only lookup.
   Scans require the same selected database and reject missing/out-of-sync records.
   Existing PDFs must be regenerated to gain the QR.
   **Traveler Packet...** reuses the same document gathering as Invoice Builder and Master
   Schedule. It lists saved PDFs in the ERP document folder, including travelers. Related drawings, job PDFs,
   historical PDFs, linked inspection attachments, quotes and PO/parent-blanket PDFs can appear.
   Both saved Full and Summary inspection reports are offered; uncheck the level not needed.
   Recorded calibration certificates and saved batch asset lists are also offered, with
   missing/stale-file warnings. This works standalone without importing Invoice Builder or
   Inspection's UI/report modules; gathering reads the saved workbook/document contract only.
   In Qt each heading shows the file count. Check a category or expand it to choose individual
   PDFs. Other or unmatched PO files start unchecked; **Select All** includes them too.
   **Combine and Open** has the API save the packet as `<part> TRAVELER PACKET.pdf` in the
   job's `DOCUMENT PACKETS` subfolder and opens a verified copy in
   `Downloads\Open ERP - Document Packets`. It asks before replacing an earlier packet, which
   goes to the recycle area for 90 days. If the ERP folder cannot be used, a message offers to
   save it on this PC instead. Unlike Invoice Builder, Traveler Packet keeps one packet per job
   rather than version history.
   Only the finished packet is copied; existing source files are unchanged. Generated packet
   folders are excluded from later gathering. Gathering warnings are shown;
   identical contents appear only once. If the selected traveler's PDF is missing, use
   **Generate PDF** to save it in the ERP job folder, then reopen the packet. Saved PDFs
   are not automatically updated or verified; regenerate the traveler after changes.
   **Delete Selected Documents** permanently removes highlighted saved PDFs after confirming
   their full paths; packet checkboxes do not select files for deletion. Only displayed copies
   are deleted.

The toolbar contains Create/Update Traveler, Generate PDF, Component PDF and Traveler Packet.
Job file attachments remain accessible through file drag/drop on the review screen.
Existing PDFs are not rewritten by an update; generate fresh output after updating.
Printing/packet output is blocked while the
traveler differs from its PO, and database sources are rechecked after review and file dialogs.
Concurrent PO/build/traveler/classification changes require another review rather than saving
or printing a stale selection.

Opening/reviewing uses database-local migration-version checks to avoid repeatedly executing
the nested Part/PO/Job schema migrations on an already-current database. These checks are not
cached across database switches. Operation classifications load once per preview rather than
once per step; review fingerprints still query current sources, and PO-list mismatch checks
are limited to the selected order. Missing/stale schemas and rate defaults still initialize.

There is no standalone editor, Save/Save As, batch creation or arrow-based PO navigation in
the active screen. Browsing never saves a preview; an unedited review needs no save prompt.
Pending component edits are protected and recoverable as drafts; create/update is always explicit.
Legacy drafts can reopen their linked saved PO, but unsaved legacy edits are explicitly not
applied. Unlinked drafts are retained with a repair message.

## API mode

In the Open ERP shell's API mode (the default), Job Builder searches and opens production POs,
loads saved jobs and travelers, previews component edits, repairs build links, and creates or
updates the reviewed job tree through the application API. The server rechecks the reviewed PO,
part build and traveler before saving. Changing a PO due date does not update the traveler
automatically; it stays out of sync until reviewed and updated.

Stock updates, print checks and packet record lookups use the API. Printing and file operations
remain on the desktop. Standalone and default single-user operation continue to use local stores.

## Not yet built

- Live shop-floor tracking (operator sign-off per step, qty good/scrap, due-date status) -
  deferred until Master Schedule needs it.
- Linking a Job back to the Quote it was priced against (`quote_id`); PO Builder itself doesn't
  carry that link yet either.

## Layout

- `pyproject.toml` - package metadata, dependencies (`part-builder`, `po-builder`,
  `quote-builder`, `qms-common`, `openpyxl`, `reportlab`), and the console-script entry point.
- `src/job_traveler/job_model.py` - the `Job`, `JobTraveler`, and `TravelerOperationStep`
  dataclasses.
- `src/job_traveler/persistence.py` - `JobStore` and `JobTravelerStore` (SQLite CRUD in the
  shared database). `Job.purchase_order_line_item_id` is intentionally not a database foreign
  key - see the module docstring for why.
- `src/job_traveler/review_screen.py` - active `POReviewFrame`, used by both launch modes.
- `src/job_traveler/stock_check.py`, `stock_dialog.py` - shelf-stock status for a PO line
  (covers / part / none, 30-day staleness) and the count entry dialog.
- `src/job_traveler/document_gathering.py` - resolves saved part, quote, PO and job documents
  through the domain-free collector in `qms_common.document_gathering`.
- `src/job_traveler/inspection_documents.py` - read-only adapter for saved inspection workbook
  attachments and packet warnings; never generates reports. Inspection and gathering both
  consume `qms_common.inspection_documents` for workbook parsing/validation, exact recorded-event
  certificate lookup, report naming and metadata, rather than maintaining separate rules.
- `src/job_traveler/po_review.py` - synchronization comparison, reviewed-source fingerprints,
  atomic explicit create/update and output guards, shared with Master Schedule.
- `src/job_traveler/traveler_factory.py` - builds a `Job`/`JobTraveler` pair from a saved
  part build and validates due dates.
- `src/job_traveler/report_generator.py` - builds the PDF traveler report.
- `src/job_traveler/app.py` - `build_content`/`add_menu`, used by the master front end to embed
  this module, and by `__main__.py` to launch it standalone.
- `tests/` - pytest test suite for this module.
