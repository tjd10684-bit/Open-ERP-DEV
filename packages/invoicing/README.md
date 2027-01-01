# Invoicing

Combines a Purchase Order's lines into an Invoice, Packing Slip, and Signature Page - one PDF,
three views of the same frozen line items - the final step that closes out a job.

**Status:** first working pass. Picks a saved PO Builder purchase order, invoices some or all of
its lines (supporting partial shipments across more than one Invoice per PO), and generates the
3-section PDF.

See the root [README](../../README.md) for how this module fits into the overall suite, and
[ENTITY_KEYS.md](../../libs/qms_common/ENTITY_KEYS.md) for the entity-key convention this
module's schema follows.

## What's built

- **Gather Documents cleanup** - highlight unwanted saved PDF rows and use **Delete Selected
  Documents**. A confirmation lists exact paths, defaults to No and warns about linked records.
  Deleted files go to the document folder's recycle area for 90 days. Only the displayed copy
  is deleted; other identical copies remain. Packet inclusion checkboxes are separate. Category headings are not documents and
  cannot be selected for deletion or included in a packet. Database/workbook references are not
  automatically removed when a PDF is deleted.
- **Scan Traveler** - scan the QR from a newly generated traveler into this field and press
  Enter or **Use Traveler**. Uses the same traveler payload/validation as Inspection, resolves
  the exact saved PO and line even when PO numbers repeat, and starts a new invoice through
  the existing PO-loading workflow. Customer, PO number, addresses, default Terms and Attn
  load normally; the scanned line is selected and Qty to Invoice uses its remaining unbilled
  quantity, not blindly the traveler's original quantity. Review and Add to Invoice normally;
  scanning does not add invoice lines, price, save or generate an invoice automatically.
  Unsaved changes require discard confirmation. Invalid/unknown/out-of-sync travelers and
  closed/missing PO lines are rejected without replacing the invoice. Uses the currently
  selected database; camera scanning is not included.
- **Select PO...** - pick a saved PO Builder purchase order (searchable picker, same as other
  modules' "Open..." dialogs). Customer PO # is read-only; choose a saved PO with this button
  or scan a traveler instead of typing a PO number manually.
  Pickers and the loaded-order label distinguish blanket releases as `78051-R01`, etc.
  Customer PO # remains the original customer number; generated invoices print the release
  sequence in a separate **Release** field. Existing saved PDFs are not rewritten.
  The PO's customer name is looked up in Customer Registry to
  source a Bill To/Ship To address for the PDF; if no record matches, the report still prints
  with just the customer name. On a new invoice it also pre-fills **Terms** from the
  customer's Default Terms (else NET30) and **Attn** from its contacts: the active "Attn on
  invoices" contact, or else the primary one. Attn is an editable header field saved with the
  invoice (`invoices.attn`, schema version 3). When it isn't blank, it prints as
  "Attn: Name, Title" under the customer name in each Bill To/Ship To block.
- **Purchase Order Lines** - every line on the selected PO, showing Ordered / Already Invoiced /
  Remaining (summed across every saved Invoice against that line, so a PO can be shipped across
  more than one Invoice). Select a line, adjust **Qty to Invoice** down from the prefilled
  remaining amount for a partial shipment, then **Add to Invoice**.
- **Default price lookup** - a saved PO line Unit Price is used first, including estimates
  entered without a quote. This is frozen onto the new invoice line and can still be changed
  with **Edit Price Each...**. Editing the PO later never changes an existing invoice.
  When the PO price is blank, a line's initial Price Each is looked up from a
  saved Quote Builder quote line matching the same Customer/Part #/Revision/**the PO line's full
  ordered quantity** (not the quantity being invoiced right now - a quoted price is tied to the
  quantity break that was originally ordered). If no matching quote line exists (a quantity the
  customer never had quoted, or a walk-in/verbal order), a **Price Non-Quoted Quantity** popup
  opens instead: a cut-down Quantity & Pricing window (Qty / Markup % / Price Each / Ext Price)
  priced from the most recent saved Quote's cost snapshot for that Customer/Part #/Revision, or
  - if there is none - the Part Build at current rates. Pick a markup preset (the quote's own
  tiers, High, Standard, or Low) or override the Markup % to reach the price you want, then
  **Accept**. If neither a Quote nor a Part Build exists, the line can't be added until one does.
  Assemblies use the same BOM policy, component quantity tiers and service minimums as Quote
  Builder. Under **Component quantities**, the selected preset supplies component markups;
  the manually entered Markup % overrides the assembly's own work, not every component tier.
  Under **Commodity**, components pass through at build cost, all services use their per-piece
  floors with service markup, and only the finished assembly's labor receives quantity markup.
- **Invoice Lines** - the frozen (numbers-only) lines actually on this invoice: Qty Invoiced, Qty
  Shipped (defaults to Qty Invoiced, adjustable via **Edit Qty Shipped...** for a short
  shipment), Price Each, Ext Price, and a running Total.
- **Edit Price Each...** - select an Invoice Line to enter an agreed unit price, such as
  blanket-contract pricing. This overrides only that invoice line; it does not change the
  quote, PO, or default prices. Price Each must be finite and greater than zero. The extended
  price and total recalculate immediately; Save persists it and the report uses that price.
- **Save** - there is no Save As action. On first save, auto-assigns an Invoice # as
  `<CustomerCode><YYMMDD>` (the customer's Customer Registry code, or the first 3 letters of its
  name if no record exists), adding a `-2`/`-3` suffix if that customer already has one or more
  invoices that day. Invoice numbers are unique (case-insensitive): saving a number another
  invoice already uses is refused, and an auto-assigned number that collides retries with the
  next suffix. The unique index is added automatically on databases with no existing
  duplicates; a database that already has duplicates still gets the check on save.
  Before saving, billed quantities are rechecked against the current PO, excluding this
  invoice when updating it. Missing PO lines or quantities that would exceed the order
  are refused rather than creating duplicate billing. Valid partial shipments remain allowed.
  Generate Invoice automatically saves the standard invoice filename in the customer's ERP
  invoice folder and asks before replacing an existing PDF. A verified copy goes to
  `Downloads\Open ERP - Invoices`, with a clickable folder link in the confirmation.
  If the ERP folder cannot be used, a message offers Save As instead; no ERP copy is made.
- Qty Shipped must be greater than zero, and the invoice date is stored as `YYYY-MM-DD`.
- Loading another PO or invoice while the current one has unsaved changes asks Yes (save,
  then continue) / No (discard) / Cancel (stay) via `qms_common.unsaved_changes`
  (Part Builder, PO Builder, Quote Builder and Contact Registry use the same question).
- **Generate Invoice** - the 3-page PDF: **Invoice** (Bill To, Part #/Qty/Price Each/Total Price,
  Total Invoice), **Packing Slip** (Ship To, Qty Ordered vs. Qty Shipped), **Signature Page**
  (Ship To, line items with price again, a Received By/Date block) - matching the Inspection/
  Quote Builder/Job Traveler reports' visual theme (logo, company-color accent bar, gray-shaded metadata
  table). The company name, address, phone, email and logo come from **Database > Company
  Profile** in the main window; with no profile the letterhead is left blank. Company Color
  controls accent bars/colored table headers, with automatically contrasting header text.
- **Inspection reports in Gather Documents** - the checklist offers both the **Full** and
  **Summary** inspection reports made by Inspection > Results > Generate Report; uncheck the
  level the packet should not include.
  Shared scanning/types live in `qms_common.document_gathering`; Job Traveler owns the
  saved-record/packet adapters. Inspection and gathering share the read-only workbook,
  certificate and naming contract in `qms_common.inspection_documents`.
  Invoicing adds saved invoice/packing-label PDFs and manages invoice packet history.
  Standalone Traveler Packet does not depend on Invoicing.
- **Calibration Records in Gather Documents** - saved batch asset-list PDFs and calibration
  certificates referenced by actual Pass/Fail measurements are also offered (the Full report
  already contains them; uncheck duplicates as needed). A missing separate asset list is
  only warned about when no combined Full report exists. The batch's PO/
  release reference must match the selected order. Unused assets and newer calibration
  events are not substituted. Missing lists/PDFs and potentially stale lists/reports are
  warned about; regenerate in Inspection > Results first. Attaching a PDF later to the same
  recorded event makes it available for gathering.
- **Packing Labels...** - creates **PNG images** and a gathering PDF for Brother QL-800 /
  DK-2251 continuous rolls. It creates a folder named `PACKING LABELS <invoice number>`
  in the customer's ERP invoice folder, containing `Label 001.png`, `Label 002.png`, etc.,
  in invoice-line order. If the ERP folder cannot be used, a message offers Save As instead;
  that exception does not create an ERP copy.
  Images are RGB, 300 DPI (733 x 733 pixels for 62 mm, rounded to whole pixels).
  Import the PNGs into P-touch Editor, set their printed size to **62 x 62 mm**, and use
  appropriate printer color mode. Verify with one physical label before printing a batch.
  A matching standard-named PDF is saved beside the image folder for Gather Documents.
  Re-export asks before replacing the image set/PDF. The old PDF and the whole old image folder,
  including any Windows `desktop.ini`, go to the recycle area for 90 days, so no stale labels
  from a longer previous batch remain. `desktop.ini` does not block regeneration, including in
  the Downloads copy. Folders containing other unrelated files are refused, not overwritten.
  All labels are rendered before replacing outputs; a failed PDF replacement restores
  the   previous image set. Saving outside the standard invoice folder prevents automatic gathering.
  An additional convenience copy is automatically saved under the
  Windows user's configured **Downloads / Open ERP - Packing Slips** folder (including
  redirected Downloads locations). Each invoice has its own named subfolder with its full
  invoice ID to prevent collisions. Batches include their images and `Packing Labels.pdf`.
  Click the Downloads path in the confirmation to open the folder. Regenerating refreshes this copy, removing
  old batch images; unrelated files cause a refusal rather than deletion. This is a disposable
  convenience copy, not the managed record used by Gather Documents. If copying fails, an
  explicit error identifies the successfully saved managed output and warns that Downloads
  may be out of date.
  Each page is **62 x 62 mm**, one label per current invoice line, in invoice order.
  In **Color** mode the customer heading uses the shared Company Color (red by default);
  the black detail table shows **PART#, QTY, PO#, DUE DATE**, with the original-color
  Company Profile logo below. **Monochrome** mode uses black text/grid and a grayscale
  logo. Choose the mode in **Company Settings > Company Profile > Packing labels** in Qt; it is shared
  through the database and applies to generated PDFs, PNGs and their Downloads copies.
  Other reports and stored logo bytes are unchanged. Existing files must be regenerated.
  QL-800/DK-2251 cannot reproduce arbitrary company colors; the driver controls black/red
  conversion, so test a sample or choose Monochrome.
  The compact heading leaves a larger logo area. White/transparent image-edge padding is
  trimmed only in the rendered label, preserving logo proportions and the original saved logo.
  Without a logo, the saved company name prints instead (blank if no profile).
  The label never includes prices.
  **QTY uses Qty Shipped**, including an edited short shipment, not the full PO quantity.
  Due dates are read from the exact linked PO line, not matched by part number or taken from
  the invoice's payment due date. Missing due dates print `-`; malformed dates and missing
  PO/line links are refused. Release labels include the permanent `-R01` reference.
  Labels can be generated before saving the invoice, without saving/changing quantities or
  recording a shipment. The default filename is `PACKING LABELS <invoice number>.pdf`
  (full invoice ID before numbering), alongside invoices; replacing a PDF asks first.
  A failed render does not replace an existing output. Long fields shrink/wrap, and fields
  too long to fit are explicitly rejected rather than clipped.
  Open the PDF and choose the QL-800, **62 mm continuous roll / 62 mm length**,
  **Actual Size / 100%**, **Black/Red** mode, and cut after each page. Do not use Fit to Page.
  Driver/PDF viewer settings control physical colors, margins and cutting; print one test
  label to verify orientation and length before printing the batch. There is no direct
  printer integration or automatic print job. The regular three-page report is unchanged.
  **Gather Documents...** includes saved standard-named label PDFs from that invoice folder
  under **Packing Slips**, before Invoice. It never generates labels while gathering.
  Files saved elsewhere or renamed are not automatically discovered by the invoice lookup.
  **Job tags** use the same label for one PO line (`generate_job_tag_images`): the Qt Shop
  Board's **Print Job Tag...** (cards in Complete through Paid, not component jobs) asks for
  the quantity, prefilled with the line quantity, and saves `Label 001.png` and a PDF under
  **Downloads / Open ERP - Job Tags** as `JOB TAG <PO> LINE <n> <part>`. A reprint replaces it.
- **Gather Documents...** - in Qt, save the invoice with at least one line first. The checklist
  covers only parts/revisions on this invoice (not every line on its PO). It finds PDFs throughout
  those revision folders, including drawings, ballooned drawings, saved inspection reports,
  and legacy job subfolders. With an invoice PO selected, documents identifiable as belonging
  to another PO are grouped by PO under **Other PO Documents** and start unchecked; untagged
  inspection reports and legacy job documents with unknown PO are also grouped there as
  **Unmatched PO** and start unchecked. Expand the group to review those files in Qt
  (**Show documents from other POs** in the legacy client).
  Shared drawings remain included. Inspection workbook links bring in material certificates
  and attached PDFs stored within the ERP document folder; outside links are reported and
  excluded. Moved, tagged part/job folders are supported. Related PO-folder PDFs,
  linked job-folder PDFs (and the parent PO for a release, excluding other releases), and
  saved quote reports with their standard filenames in the
  customer's `QUOTES` tree are also offered. The invoice's existing standard-named PDF in
  the customer's `INVOICES/<year>` folder is included if present. No temporary invoice is
  generated, and an invoice PDF is not required: earlier pipeline stages can gather without
  it. Use Generate Invoice again if a saved invoice PDF needs updating.
  Different revisions/customers are not substituted.
  Identical PDF contents appear once even if shared by several parts or saved with different
  names; different documents with the same filename remain separate. Qt shows counts and
  checkboxes for each category. Check a group or expand it to change individual files.
  **Select All** includes other orders too. **Expand All** and **Collapse All** leave
  the selection alone. The checked PDFs combine in displayed order.
  System/working files and TEMP/TMP/Temporary subfolders are excluded, including workbook
  links to those files; numbered ballooned drawings are retained, not assumed temporary.
  Missing folders/attachments and unreadable workbooks are explicitly reported.
  A missing, changed, corrupt, or password-protected selected PDF prevents combining rather
  than silently dropping it. Source documents cannot be overwritten.
  Gathering does not generate missing reports or search arbitrary external folders.
  In Qt the API gathers and combines the documents. On a shop server, files your business role
  cannot read are left out, with a warning.
- **Combine and Open** (Qt) saves a separate version each time under the customer's
  `INVOICES/<year>/DOCUMENT PACKETS/<invoice number> - <invoice ID>` folder. The first file
  is `<invoice number> DOCUMENTS.pdf`; subsequent packets get `-02`, `-03`, etc. The ID
  keeps new versions separate if an invoice number is later reused. Previous packet folders
  are excluded from gathering. Only the finished PDF is copied to
  `Downloads\Open ERP - Document Packets`, verified and opened. If copying fails the ERP
  original remains available. If the ERP folder cannot be used, **Save on this PC only** saves
  the packet where you choose instead; that copy creates no history entry.
- **Saved Packets...** (Qt) lists versions for the open invoice, newest first. Double-click
  a row or use **Open a Copy** to retrieve the saved PDF without rebuilding it or saving
  current edits. The search includes earlier invoice years after a date correction and the
  previous standard filename directly under `DOCUMENT PACKETS`. Those older files are matched
  by customer and invoice number only. Custom Save As locations are not tracked.
  Back up the Document Folder separately from the database.
- **Due / Paid** - the header shows the invoice due date (Date + the day count in Terms:
  `NET30` -> +30 days, "Due on Receipt"/COD -> same day, otherwise `?`; not printed on the PDF).
  The NET number wins over other numbers, so `2/10 NET 30` is due in 30 days.
  **Mark Paid...** records the date, an optional payment method (including **Cash**, or
  **Owner personal account** when the customer paid into the owner's personal account, which
  Finance Reconciliation then treats as needing no bank deposit), and an
  optional PDF/image of a check or remittance. The same dialog is used by Master Schedule.
  Documents are copied, never moved or overwritten, into `300 FINANCE/PAYMENTS/<year>`.
  Qt Invoice Builder uploads through the workspace API and stores the returned portable
  link on the invoice (schema version 5). **Open Payment Document** downloads a verified
  private copy. No shared drive is needed. A payment without an attachment does not need a
  document folder. Use **Mark Paid...** again to change the method/document or remove its
  link. **Clear Paid** clears the date, method and document link without deleting files.
  Payment fields are written separately from Save, so re-saving an open invoice never clears
  a payment recorded from Master Schedule.
  A dialog opened before another payment edit refuses to overwrite it; reopen the dialog to
  review the current record. Editing only the date/method preserves an unchanged attachment
  link even when its file is unavailable. New attachments still must be available.
  Database exports/recovery include the links; back up the Document Folder separately.
- **Delete Invoice...** permanently deletes a saved invoice only after typing `DELETE` and
  confirming it was not sent to the customer and no goods have shipped. It creates a recovery
  snapshot first and preserves invoice PDFs and other document files. Paid invoices, payment or
  bank-reconciliation records, General Ledger references, invoices dated in a closed period,
  and invoices with closeout jobs that have started or are otherwise in use are protected.
  Deleting a blanket closeout also removes its eligible generated jobs and reopens the blanket
  balance; the blanket PO and releases stay. Use this only to correct an invoice that has not
  become an external or accounting record.
- **Select PO...** hides purchase orders whose lines have all been closed in Master Schedule.
- **Blanket closeout invoices** - made from Master Schedule's Blankets tab (*Close Blanket...*),
  never from Select PO. `InvoiceStore.save_blanket_closeout` saves the invoice on the blanket PO
  itself plus its printed history in `blanket_closeout_rows` (schema version 6): one part row
  (blanket quantity, price) and one row per release (label, quantity, still open). It refuses a
  Release, a second closeout of the same PO and lines from another PO; a closeout with no lines
  ($0) is saved paid. Once saved, `save` accepts header changes only (date, terms, Attn).
  Invoice Builder loads `closeout_rows`, refuses line edits and retitles Invoice Lines.
  `generate_report(..., closeout=rows)` prints CLOSEOUT INVOICE with a *Type: Blanket closeout*
  header row, `› R01` / `› R02 (open, invoiced separately)` / `» Remaining on blanket` rows
  under each part and a closeout note. The packing slip ships only the remaining quantity.
  New closeouts also save reviewed job/traveler trees for the billed quantities in that
  transaction; inspection preparation follows in the main suite. **Open Closeout Job...**
  appears for a nonempty closeout when Job Builder access is available. Select an invoice
  line, or choose a part when prompted, to open its job. An older closeout with no traveler
  can use **Create Traveler** there without another invoice or release.
  Attach material certificates and save inspection reports in Quality Builder, then use
  **Gather Documents...** on this invoice. The original PO-line identity links the records;
  the job and inspection header use the frozen billed quantity, not the original blanket
  commitment. Other-release documents remain optional, unchecked **Other PO Documents**.

## API mode

When the main shell runs in API mode (the default), Invoicing routes invoice reads, saves,
quantity checks, invoice numbering, payment changes, payment recording and invoice deletion
through the local ERP API. Purchase-order and customer lookups used by the screen also use
API-backed stores.
The switch remains off by default, so standalone and normal single-user operation continue to
use the local database stores.

Pricing, traveler verification, document record lookups and Master Schedule blanket closeouts
use the API. PDF and label generation and gathering the files remain on the desktop.

## Not yet built

- Linking an Invoice to the Job/Job Traveler it closes out (today it only links to the
  Purchase Order and its lines).
- An audit-preserving void/cancel workflow for invoices that have already been sent, shipped
  against, paid, reconciled, or posted. Those invoices must not be hard-deleted.

## Layout

- `pyproject.toml` - package metadata, dependencies (`po-builder`, `quote-builder`,
  `part-builder`, `customer-registry`, `job-traveler`, `inspection-front-end`, `qms-common`,
  `reportlab`), and the console-script entry point.
- `src/invoicing/invoice_model.py` - the `Invoice` and `InvoiceLineItem` dataclasses.
- `src/invoicing/pricing.py` - cost-basis lookup and markup math for pricing a quantity that was
  never quoted.
- `src/invoicing/persistence.py` - `InvoiceStore` (SQLite CRUD in the shared database),
  including `quantity_invoiced_for_line` (partial-shipment remaining-quantity tracking) and
  `next_invoice_number` (`<CustomerCode><YYMMDD>` numbering).
- `src/invoicing/status.py` - `invoice_statuses`: each invoice's total, due date, paid state and
  aging as of a date. Plain rules with no screen; the Open ERP API (`packages/erp-api`) serves
  them, and Finance shares the same `aging_bucket` from `invoice_model.py`.
- `src/invoicing/gui.py` - `InvoicingFrame` (the screen), plus the shared `_DatePicker` and
  searchable `_RecordPicker` dialogs.
- `src/invoicing/report_generator.py` - builds the 3-section PDF.
- `src/invoicing/document_packet.py` - legacy checklist using the shared PDF discovery workflow.
- `src/invoicing/packet_files.py` - managed packet names, version folders and history lookup.
- `src/invoicing/app.py` - `build_content`/`add_menu`, used by the master front end to embed
  this module, and by `__main__.py` to launch it standalone.
- `tests/` - pytest test suite for this module.
