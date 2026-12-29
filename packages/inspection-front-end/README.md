# Quality Builder (inspection-front-end)

The Python package and folder keep their original `inspection_front_end` / `inspection-front-end`
names; operators see this module as **Quality Builder**.

Inspection and document packets share `qms_common.inspection_documents` for read-only workbook
parsing/validation, attachment paths, exact recorded calibration-event certificate lookup, and
report naming/metadata. `excel_storage` retains its public dataclasses and write APIs; its readers
delegate to the shared projection with those dataclass factories. Report and asset helper exports
remain available at their existing module paths.

`drawing_callouts.parse_callout` interprets one complete dimension offline, not a fragment
of a PDF or a GD&T frame. The optional **Drawing Callout** (text) and **Manual Limits**
columns travel with the approved numeric values in plans and jobs. Readers do not recompute
limits. A G7 hole or g6 shaft can have a signed stored tolerance: lower is still nominal
minus Minus Tolerance and upper is nominal plus Plus Tolerance. Upgrade every editing PC
before using these fields; older releases can discard them on save.

`pdf_scanner.scan_callout` uses a one-based page and an unrotated `(x0, y0, x1, y1)` box.
It reads selectable text and renders only that area for review and local English OCR. The Qt
client supplies `tessdata.fast-eng` for PyMuPDF's Tesseract engine. The separate whole-drawing
`scan_pdf` command remains text-only.

## Visual and two-gauge checks

Inspection Plan's **Type** choices are `direct`, `indirect`, `gonogo`, `visual`, and
`twogauge`. Go/no-go and visual checks may leave Nominal and either tolerance blank;
numeric measurement types still require numeric limits.

- **Visual** checks use **Accept / Reject**, recorded as Pass/Fail without an asset,
  calibration, or numeric reading from a gauge. They do not contribute equipment to
  the asset list or calibration attachments. Go/no-go checks still require a gauge.
- **Two-gauge** checks combine a height gauge reading **H** with an indicator reading
  **I**. Set Inspection Method for the height gauge and **Indicator Method** for the
  indicator. The extra Indicator Method and **Reverse Ind.** columns appear only
  while the plan contains a two-gauge balloon. The result is **H + I**, or **H - I**
  when Reverse Ind. is Yes. Assign Equipment provides a separate row for each gauge.
- Zero both gauges together on the datum before starting; the app shows a reminder.
  Repeat that setup if either gauge is moved, reset, or replaced. With manual input,
  enter H and I at the feature. In Capture mode, one **Ctrl+M** requests H and then I
  from their assigned assets at the same position; this is sequential, not
  simultaneous sampling. Identical device-source IDs are rejected for the pair.
- Recorded two-gauge measurements retain both readings, the calculation, and each
  gauge's asset/calibration evidence. Changing either gauge requires confirmation;
  earlier results remain unchanged. Results, asset lists, and document gathering
  include both gauges. In Process checks remain temporary.

Existing workbooks still load. Upgrade every PC that edits new-type plans or jobs
before using these fields: older versions do not recognize the new types and can
discard the indicator assignments and evidence when saving.

## Batch asset lists and calibration traceability

Final Inspection's **Inspection Method** choices use the same editable category list
as Metrology Library (Settings > Manage Lookup Lists), stored in the selected shared database.
Reopen the method dropdown to refresh changes from another PC. Lookup failures show an
error rather than silently becoming empty choices; saved cell text is preserved.
The shared lists are included in database and JSON recovery backups. For each characteristic, its
**Asset Tag** dropdown offers only serviceable, non-overdue tools whose category
matches that method, ignoring case and surrounding spaces. Choices refresh when
changing characteristics and opening the dropdown. For example, Height Gauge offers
only Height Gauge assets, not calipers or micrometers.

A blank method or a method with no eligible assets shows guidance rather than falling
back to every tool. Older saved asset tags remain visible, with an explicit warning if
ineligible; new Pass/Fail records revalidate the current asset category and calibration.
Correct the plan method or choose an appropriate tool before continuing. Existing
measurements, equipment evidence and reports are not rewritten. Category matching
does not validate tool range, resolution or capability. **In Process** temporary checks
retain their existing unfiltered asset choices; this restriction applies to Final
Inspection only.

When starting each loaded job on **Inspection** or **In Process**, **Assign Equipment**
opens once with the complete characteristic list. Existing assignments are prefilled
and missing/ineligible assets are flagged. Select one row, or Ctrl/Shift-select several
compatible rows, then choose an asset to stage their assignments together.
**Save & Start** saves Final Inspection assignments in one workbook write before
starting; Cancel leaves the assignments and workbook unchanged. A failed save keeps
the review open for correction/retry. Continuing with incomplete assignments requires
explicit confirmation; normal asset/calibration checks still apply to measurements.

The **Assign Equipment...** button reopens the review without changing the current
part or previously recorded measurements. It is not shown again automatically for
each part or tab visit, but loading another job (including reloading the same job)
requires a new review. **Measurement Devices...** is available inside the review for
module-owned transmitter pairing. Pending captures
and part-advance timers are stopped while reviewing equipment. In Process assignments
stay on its private plan copy and never change the workbook or reusable plan, including
temporary stock checks.

Non-visual Pass/Fail entry requires an Asset Tag identifying a unique, serviceable Metrology tool
in the **selected** database, not overdue for calibration. Each characteristic keeps its
assignment across parts; different characteristics can use different tools. A switch
after recorded use prompts for confirmation. The first record with the replacement stores
the previous asset tag; declining does not save the measurement. Skipped characteristics,
including those automatically skipped after a failed part, do not claim equipment use.

New tool selections and measurements store the tool's stable Metrology ID as well as its
readable asset tag. If an administrator migrates a tag with an old-tag alias, existing
tag-only workbooks can still resolve the same tool. New measurements record the current tag;
previous measurements retain their original tag and are not falsely reported as a tool change.
All PCs must run an ID-aware version before tags are migrated or workbooks are edited:
older versions cannot resolve old aliases and may discard the new ID columns on save.
Database backups contain aliases; inspection workbooks remain external documents and need
their own backup.

The workbook preserves actual asset tag, name, calibration-event ID, certificate number/
portable attachment path and any previous tag on each measurement. Calibration selection
uses the latest event effective on the recording date, never a future event. No event or
certificate number is allowed but explicitly flagged in the report. Old workbooks still
load; missing historical fields are not guessed from current inventory.

**Results > Asset List...** writes a deterministic `... ASSET LIST PO ...pdf` beside the
batch workbook, prompting before replacement. It groups actual Pass/Fail use by asset/
calibration, shows Asset Tag / Asset Name / Calibration Certificate # / Characteristics,
and lists exact measurement/part/time change records. It uses Company Profile branding.
Results displays each characteristic's recorded asset/change below its measurement;
the inspection PDF also lists equipment-change records.

Invoice Builder/Master Schedule gathering offers every saved PDF in the checklist, including
both the **Full** and **Summary** inspection reports; uncheck the ones the packet should not
include. Saved asset lists and their referenced calibration PDFs are also offered under
**Calibration Records** (the Full report already contains them, so uncheck duplicates as
needed). A missing separate asset list is only warned about when no combined Full report
exists. The selected order's PO/release reference must match the workbook batch. No report
is generated during gathering. Missing reports/certificates and potentially stale
reports/asset lists produce warnings; regenerate after changes.
Certificates attached later resolve through the exact recorded calibration-event ID, never
a newer calibration. Shared document-root paths survive different drive letters.

A Tkinter desktop application for running part inspections against an inspection plan: plan setup, job info, in-process tracking, inspection entry (with pass/fail audio cues), and results/report generation.

Tabs open in workflow order: **Job Info**, **Inspection Plan**, **In Process**, **Inspection**,
then **Results**. Job Info is selected initially in both the suite and standalone application.

## User guide

**Help > User Guide...** opens the same searchable, read-only
[Open ERP guide](../../libs/qms_common/src/qms_common/assets/user-guide.txt) used by the main
suite. Standalone Quality Builder opens directly at **Quality Builder**; all other sections
remain available. Update that single guide for operating instructions, including image
assignment and stock-library settings. The guide and viewer ship with `qms-common`, so
standalone Inspection does not need the master-front-end package for help.

**Ctrl+R** retries the current measurement in Inspection and In Process, including
choosing **Remeasure** in the failure dialog. It clears unfinished input, cancels
any pending capture and restarts indirect measurements at A or two-gauge readings at H. It does not take a
new reading automatically, change saved results or go back to a passed
characteristic. A pedal can send a complete Ctrl+R press/release; holding it does
not repeatedly reset the reading. The inspection view or its failure dialog must
have focus, not the separate drawing window.

**Ctrl+N** starts the next part only after the current part is complete, in both
Inspection and In Process. It never submits a measurement, presses GO or skips an
unfinished/paused part. Program the Next Part pedal to send a complete Ctrl+N
press/release; held keys do not repeatedly advance, even if pressed before
completion. It also cancels the pending next-part timer when used to continue
early. Focus must be in the inspection view, with no dialog open. Space/Enter
remain keyboard alternatives; do not program them on a pedal because they can
activate other focused controls.

## Optional measurement capture

The GUI-free `qms_common.measurement_accessory` version 1 contract lets one
provider register before Inspection is built. Open ERP's provider is the
measurement-module host, `qms_common.measurement_modules`: it runs each installed
module as a separate helper program under the public helper protocol
(`PROTOCOL.md` in the Open-ERP-Module-SDK repository) and is registered while at
least one module is installed. It never replaces another registered provider.
No vendor driver or device module ships with Open ERP.

With a provider registered, Inspection and In Process show **Input: Gauge button /
Capture** and **Capture (Ctrl+M)**. Capture is the default each time the app opens;
this choice is not persisted or restored from a draft. A pedal can send a complete
Ctrl+M press/release in the active inspection view. Without a provider, the existing
keyboard/HID controls are unchanged. In Capture mode, measurement fields are
read-only and Enter does not submit HID readings; turn off the vendor's keyboard
output to prevent it typing elsewhere.

**Settings > Measurement Devices...** is always available. It opens the registered
provider's setup; for the module host (and when nothing is registered) that is the
module list: **Open Setup...**, **Add Module...** (package trust prompt),
**Restart**/**Start**, **Remove** and **View Log**. Afterwards the host registers or
unregisters itself and refreshes the capture controls, so no restart is needed. A
module's setup window receives eligible equipment UUIDs, tags, names and
categories. The module owns the changeable asset/transmitter mapping, resolves the
requested UUID and verifies the connection. Metrology records do not gain permanent
transmitter bindings.

Open Setup also sends the active light/dark mode and palette using the optional
SDK 1.2 `theme` field (theme version 1; the module protocol remains version 1).
Supporting modules use it to match the current screen without reading Open ERP's
settings files. It is a snapshot for that opening: close and reopen setup after
changing the theme. Older modules may ignore it and keep their own appearance.

Each request has a unique capture ID, selected asset UUID, explicit `mm`/`in`,
input name and timestamp. The provider returns a future carrying a structured
reading (identities, source, number, units, status, receipt time and `latest` or
verified `fresh` acquisition mode). Errors must raise `AccessoryError` or return
non-`ok` status. All transport work stays off the Tk thread; the host polls futures.
Cancellation must discard late responses, not retag them as a newer request.

The host accepts only the current request, with matching identities and units,
finite numbers, valid status and receipt time. Timeout is **five seconds**.
Direct capture evaluates one reading; indirect capture takes A and B separately
from the **same instrument**, then uses the existing **ABS(A - B)** calculation.
Two-gauge capture reads H and then I automatically from the two assigned assets.
Failed or timed-out pairs restart at the first reading. GO/NO-GO and visual checks
stay manual. Repeated Ctrl+M
while held or pending does not submit another reading. Navigation, settings,
asset/mode changes and session save cancel unfinished captures; partial native
readings are not recovered from drafts.

A latest-value response is not proof of a fresh physical sample; no device sample
time is fabricated, and equal values are allowed. The adapter must verify actual
transport capabilities and source status. Existing tolerance, calibration,
Pass/Fail decisions and workbook fields are unchanged; In Process stays temporary.

## Unsaved stock checks

To inspect stock before putting it away, select the part on **Inspection Plan**, then open
**In Process** with no job loaded. It starts a temporary **STOCK** check from that plan, using
the normal inspection controls and current-part results. No job, PO, quantity, workbook,
report or database record is required or created. A loaded job takes priority; use
**New Job** in Job Info to return to stock checks.

## Scan a traveler to start inspection

In the Qt suite, the [inspection job API](../erp-api/README.md#inspection-jobs) keeps the
workbook in the connected workspace's document folder. This is the local API for single-user
work and the shop server for a server workspace. The PC can record measurements, review
results and generate reports without a shared drive. Keep Excel copies for viewing only; Send Back cannot replace
an inspection job. Use one measuring station per job: routine measurement saves replace the
whole workbook, unlike version-checked edits, counts and recovered results.

In the main Open ERP suite, **Create Traveler / Update Traveler** also creates or updates
the inspection workbook. **Inspection plan needed** means the job can record material,
production counts and job details while QC prepares the characteristics. In Qt, saving the
part revision's standard plan fills matching waiting jobs on the API host. Counts, material
and the PO link are preserved. A problem with one job is reported without undoing the plan
save or blocking other jobs. Opening a waiting job or updating the traveler also checks for a
plan there. Jobs with a plan or measurements keep them.
An unrelated plan with a different part, revision or customer is not substituted.
New workbooks are prefilled with the available PO, part, revision and ordered quantity;
inspection date and material certificate remain for the user to enter, and the inspector is
chosen on Job Info (see **Inspector** below).
Qt **Save Job** settles pending measurement writes and checks the loaded job details and
counts against the workbook. It does not replace **Save Plan** or change automatic saving.
Use **Choose PO / Inspection...** or scan a traveler to prepare a job. File errors report that
the traveler was saved but inspection setup needs attention; they do not undo the traveler.

Inspection filenames use `<part> INSPECTION PO <order/release>.xlsx`; quantity is editable
batch metadata, never file identity. Blanket releases retain `-R01`, `-R02`, etc. A hidden
`ERP Link` sheet stores the stable PO-line UUID. Repeated saves reuse that workbook and
update only its quantity/PO header, preserving its plan, measurements, inspector, dates,
certificates and extra worksheets. Duplicate part/PO lines get a line-ID filename suffix.
Ambiguous legacy matches, part/revision changes and quantities below recorded part counts
require review rather than overwriting or discarding inspection records.
An unchanged header is not rewritten, so an unchanged traveler update does not falsely make
an inspection report appear stale. Save pending inspection edits before updating the traveler;
a clean loaded job is refreshed.
A new workbook is written once, batch and ERP link together, to a `~$` temporary file beside
it, then published only if no file of that name exists
(`qms_common.document_store.rename_no_overwrite`). A failed creation removes only its temporary
file, never a workbook another PC created meanwhile. Before creating, linked jobs saved in other
folders are found by reading just the hidden link cell from each workbook, falling back to the
full Excel reader for other layouts, so a job moved to another part/revision folder still blocks
a duplicate.
The standalone Job Traveler does not perform the suite's inspection synchronization.

Assembly saves synchronize the manufactured component inspections too. Their hidden ERP link
is the component job UUID, not the assembly PO-line UUID; identical parts under different
parents therefore keep separate workbooks (with a job-ID suffix when necessary). Updates keep
existing plans and measurements. Component scans use the component's build and full required
quantity. Unlinked legacy inspections are not automatically claimed by a component job.

In **Job Info**, focus **Scan Traveler**, scan the QR on a newly generated traveler PDF,
then press Enter (or **Use Traveler**). Use a QR-capable scanner configured to type into the
focused field; camera scanning is not provided. The QR identifies the exact saved traveler,
not just the displayed PO number, so repeated PO numbers and multiple lines remain distinct.

If an inspection already exists, the scan opens it with its recorded measurements.
Otherwise it loads its linked Part Build through the existing **Select Part** workflow: saved
inspection plan, revision, customer, characteristics and linked inspection PDF, or the normal
attached-drawing setup if no plan exists yet. It then selects the exact open PO line and fills
PO number and ordered quantity. Quantity remains editable. Inspector/date/material fields
still need review; scanning does not create or save an inspection job automatically.

## Inspection Date

**Inspection Date** on Job Info starts at today. Type `YYYY-MM-DD` or click **Choose...** for the
shared Sunday-first date picker used across Open ERP.

## Inspector

In Qt, Job Info shows the saved **Inspector**, or the signed-in employee if none is saved.
Use **Edit Job...** to change the inspector, date or quantity.

In the older Tk client, **Inspector** on Job Info is a read-only pull-down of the active people in the shared Employee
Registry (`employee_registry`), refreshed each time it opens, so names are spelled consistently.
Only the name text is stored in the workbook (batch header and each part/measurement), so an
inspection keeps the inspector it was made with after a rename or deactivation.

- **Sign-in off or standalone:** anyone may choose any active employee; the field starts blank.
- **Signed in:** a new job, **New Job** and a loaded job with no inspector start with the signed-in
  employee, taken from the shell through `qms_common.administrator.signed_in_employee`. The
  prefill is not unsaved work, so it does not prompt or autosave a draft by itself.
- **Administrators** may choose anyone. **Other employees** may choose only themselves, the same
  rule Time Tracker applies to its employee box (`restricted_to_self`).
- A saved job shows the inspector it was recorded with, even if that person is inactive, no
  longer listed, or not the signed-in user; nothing is rewritten unless Save Job is clicked.
  Loading a job with no inspector also sets the Inspection tab's batch in memory to the
  signed-in employee, so measurements are stamped with the name the form shows. The workbook
  itself is unchanged until saved.
- A registry read failure is shown when the list opens (not when the screen is built), and an
  empty registry says where to add employees. The current value is kept in both cases.

In the older Tk client, Job Info has one **Create Job / Save Job** button. It shows Create Job for a new inspection
and Save Job when a job is loaded or the matching part/revision/PO-line workbook already exists.
Saving updates an existing workbook in place, preserving measurements and other job data.
Both actions also save the reusable inspection plan, so a new plan loaded from a traveler
does not need a separate visit to Inspection Plan first. Plans may be unfinished (no drawing
or characteristics yet); a part number, PO number and positive whole-number job quantity are
still required. A plan-save failure is reported and stops the job save.

In Tk, Inspection Plan has **Save Plan**, not Save As. Save Plan creates the first workbook in the
managed revision folder, then updates it in place; loaded legacy plans keep their location.
Without a configured document folder, a folder is requested only for the first save.

Changing an existing plan/job form still asks for confirmation. A saved inspection job must
be cleared with **New Job** first. Invalid/unknown codes, closed or missing PO lines,
unavailable builds and travelers out of sync with the PO are rejected explicitly. Update the
traveler in Job Builder before scanning an out-of-sync record. Lookups use the currently
selected workspace. The older Tk client needs the document root on the inspection
machine; Qt looks up the job on the API host. Older PDFs need regeneration to gain a QR;
a QR resolves current saved data rather than preserving a historical printed quantity.

Blanket releases appear with their permanent reference (e.g. `78051-R01`) in matching-PO
choices and traveler scans. New inspections use that reference in the PO field, workbook
and report filenames, distinguishing releases even when part and quantity match. Older
workbooks are not renamed or rewritten; use Load Job to continue an existing inspection.

## Start the application

From the `inspection-front-end` package folder, install it once in editable mode (only needed after pulling changes or on a new machine):

```powershell
pip install -e .
```

Then run either the installed console script:

```powershell
inspection-front-end
```

or, without installing, as a module from the `src` folder:

```powershell
python -m inspection_front_end
```

## Project layout

- `src/inspection_front_end/__main__.py` builds the notebook window and starts the app (`main()`).
- `src/inspection_front_end/gui/` — one Tkinter frame per tab (Plan Setup, Job Info, In Process, Inspection, Results).
- `src/inspection_front_end/modules/` — non-GUI logic: Excel-backed storage, PDF plan scanning, report generation, balloon/characteristic bookkeeping, tool lookups, audio chimes.
- `src/inspection_front_end/stores.py` — where Quality Builder reads shared records (part builds,
  POs, jobs/travelers, certificates, customers, employees, Metrology assets). Defaults use the
  selected database; in API mode (the default) the Open ERP shell swaps in API-backed stores.
- `src/inspection_front_end/job_service.py` — toolkit-independent job lookup, preparation,
  synchronization and versioned workbook reads and writes for the API.
- `src/inspection_front_end/plan_service.py` — reusable plan lookup, identity checks and
  version-checked workbook saves on the API host.
- `modules/report_paths.py` re-exports the shared inspection-report filenames. Asset reports use
  these names without importing the full report generator; the full generator reuses the
  asset-list content. Existing report paths and PDF contents are unchanged.
- `src/inspection_front_end/assets/` — icons, sounds, and starter inspection images bundled with the package.
- `packaging/InspectionFrontEnd.spec` — PyInstaller spec; build with `pyinstaller packaging\InspectionFrontEnd.spec` from this folder.
- `docs/proposed_measurement_scheme.xlsx` — reference/planning document.

## Results

- In Qt, the [workspace API](../erp-api/README.md#generated-documents) makes the PDFs
  from the saved job shown in Results. Finish any pending measurement save first. If someone
  changes the workbook, **Refresh** and review the results before generating again. The
  server must support `inspection-reports`; no shared folder or local Excel file is needed.
- **Generate Report** saves two PDFs beside the inspection workbook:
  - **Full** (`... INSPECTION REPORT PO ...pdf`): the front page, every part's detailed
    record, the batch asset list, then the exact calibration certificate PDFs recorded with
    the measurements. Missing or unreadable certificates are noted in the report and in the
    completion message. The API only attaches PDFs the user can read in the managed
    calibration certificate folder. It never substitutes a newer calibration.
  - **Summary** (`... INSPECTION SUMMARY REPORT PO ...pdf`): only the front page (lot
    information and the characteristic summary tables).
- **Asset List...** makes a separate PDF of the equipment used for recorded Pass/Fail
  measurements. Skipped and visual checks do not count.
- Full/Summary reports and **Asset List...** also create verified copies in
  `Downloads\Open ERP - Inspection Reports`. The confirmation describes the ERP location
  and links to the Downloads folder. If the API can read the job but cannot file a report,
  **Save As** can save it on this PC only. For a pair, choose the Full PDF's name; the
  Summary keeps its usual name in the same folder. Neither is filed for gathering.
  The standalone application can also use Save As for workbooks outside the ERP folder.
- Filenames are deterministic, based on the inspection workbook's part and PO/release.
  Quantity changes keep the same report target. Repeated generation asks once before
  replacing either existing report (default No); it no longer creates `(2)`, `(3)` copies.
  Legacy quantity-named workbooks retain their report naming until explicitly migrated.
  Older exports are not automatically renamed or deleted.
- A part passes only if every characteristic was measured and passed. A part with any skipped
  characteristic is recorded and reported as **INCOMPLETE**, not PASS.
- Gage lookups read the shared Metrology Library (`inspection-tools` package), so install that
  package too.

## Continuing to the next part

- Reopen the saved job and start Inspection to restore its recorded progress. The last recorded
  unfinished part resumes at its first unrecorded characteristic. If that part is already marked
  PASS, FAIL or INCOMPLETE, the next unused Part ID is selected instead of restarting at 001.
  Earlier unfinished parts are not automatically selected; review them separately. Explicitly
  entered Part IDs are preserved. In Process checks remain temporary and do not resume final
  inspection history.
- Normal window close waits for confirmed measurements' background writes. If writing fails,
  restore the API connection or close a locked workbook in Excel, then **Retry**. **Cancel** keeps
  the application open with the unsaved results. This does not submit unfinished measurement
  input. An unreadable saved workbook reports an error instead of silently starting over.
- Choose **Button** (default) or **Timer** beside the next-part controls.
- **Button** waits for **Space**, **Enter**, or **Next Part** after completion.
- **Timer** starts the next part **2 seconds after completion**; Space, Enter or Next Part
  can start it sooner. Changing back to Button cancels the pending timer.
- Timers stop when leaving the inspection screen, changing/clearing the job, selecting
  another part, or closing the screen. Returning to a completed part starts a fresh
  two-second wait in Timer mode. Inactive inspection screens do not consume continuation keys.
- The choice is retained in session drafts, including the shared In Process inspection controls.

## Inspection audio

- **Chime** beside Part ID enables pass, failure and part-completion cues (on by default).
- Windows chimes play sequentially on a background worker, so quick measurements do not
  interrupt a sound already playing or block entry. Earlier passing characteristics use
  the pass chime; the final passing characteristic uses only the completion chime, once
  the part is saved as complete. Part completion sounds once per part.
- Playback adds a 750 ms silent lead-in and 150 ms tail in memory so idle Bluetooth outputs
  can wake before the short cue and finish its ending. Original WAV assets are unchanged.
  The cue is intentionally delayed; measurement entry remains responsive. Malformed or
  incomplete WAV files are reported through the same audio-error notification.
- While the next characteristic is being displayed, repeated submissions are ignored rather
  than recording the previous value on the next characteristic.
- If audio playback fails, inspection continues and the error is logged/shown. Chimes are
  turned off to avoid repeated warnings; check the output device and enable **Chime** to retry.

## Drawing attachments and portable links

- In connected Qt, [inspection plans](../erp-api/README.md#inspection-plans) live in the
  workspace. **Load Plan** browses that workspace. **Save Plan** updates only the version
  opened; a new plan cannot replace an existing one. **Save Plan As...** takes a new filename
  in the revision folder. Use it to keep a draft if another user saved first. An alternate
  plan does not fill waiting jobs.
- **Part Number** in Qt (**Select Part...** in Tk) uses Part Builder's searchable/sortable saved-part
  picker (Customer, Part #, Revision, Description, Last Saved). Selecting a build loads its
  revision's existing `inspection_plan_<revision>.xlsx`, preferring the revision folder and
  then the legacy `INSPECTION PLAN` folder. Existing plans keep their save location.
  With no plan, Customer/Part #/Revision are filled in and Save targets the revision folder;
  attached clean PDFs are offered for a ballooned working copy (choose a drawing when there
  is more than one). No drawing is required to select the part; Browse/manual entry remain
  available. Switching confirms clearing current plan/job information. An unavailable document
  root, unreadable plan, or mismatched plan is reported without clearing the current work.
- In Qt use **PDF > Browse...** to select a workspace drawing or **Upload PDF...** to copy
  a local PDF to the revision folder. The picker starts in the revision's `DRAWINGS` folder
  and follows the same saved/moved Part Builder folder as the other builders. The older Tk
  client also accepts a PDF dropped on Plan Setup.
- New plans and PO inspection workbooks use the part's revision folder directly, without
  inspection-specific subfolders. Save Plan targets this folder. Workbooks are named
  `inspection_plan_<revision>.xlsx` and `<part> INSPECTION PO <number/release>.xlsx`.
  Several jobs can share the folder; a matching workbook is updated rather than
  duplicated or recreated. Existing inspection measurements are preserved.
- Selecting a clean customer drawing creates a separate `BALLOONED` working copy in
  the revision folder; the original in `DRAWINGS` is never modified. Existing working copies
  can be reused, and conflicting files get a numbered suffix rather than being overwritten.
- In Qt, **Open PDF** on the plan opens an editable copy of the working drawing. Use Send Back
  to update it. Viewing, highlighting and scanning use private downloads. **Set Image...**
  selects a shared stock image or a custom image from the revision's `INSPECTION PLAN`
  folder. Custom uploads are copied there without deleting the source. The workspace plan
  and recovery draft keep document keys, never the downloaded filenames.
- In Tk, Save Plan, Create Job and Save Job copy an outside PDF into inspection storage using
  the shared verified-copy helper. PDFs already inside the Document Folder remain linked.
  Standalone plans/jobs keep local copies beside their workbooks.
- Inspection PDFs, characteristic images and material certificates use **workbook-relative links**,
  not drive-specific links. This is intentional for Excel workbooks: the app resolves them
  when loading and rebases the PDF link when making a job from a plan. Moving the entire
  Document Folder or mapping it to another drive letter does not break these new links.
  The layout between the workbook and the attachment must remain intact.
- Connected Qt does not follow an old link to a file outside the workspace on someone's PC.
  File the PDF with the part and repair the link before using that plan on the server.
  This does not bulk-migrate existing workbooks or legacy files.
- Existing nested plans/jobs remain readable and Save updates them in place. New jobs from
  an old managed `INSPECTION PLAN` folder go directly into its parent revision folder.
  Standalone plans outside the document root retain their legacy per-PO folders.
- Missing PDFs and an unavailable configured Document Folder report an error rather than
  silently saving a broken attachment or falling back to another folder.

## Drawing highlight

- **Customer Drawing** (Inspection and In Process) opens the unedited customer PDF in the
  computer's default viewer. **Inspection Drawing** opens a pop-out window with the whole
  ballooned PDF. The current balloon's dimension is boxed in orange, and the box moves as
  you work through the balloons. Use the mouse wheel to zoom, drag to pan, and **Fit** to see the whole sheet again.
  The window is owned by (transient to) the main window, so it always stays in front of
  Open ERP while focus returns to the measurement box for wedge gauges.
  Its size, position and maximized state are saved per computer in
  `%APPDATA%\Open ERP\preferences.json` (`inspection_drawing_window`) about half a second
  after each move/resize and on close, so it reopens in place after a restart. A position
  whose title bar is no longer on a connected monitor is dropped and only the size is kept.
- Locations are the page and box saved with each balloon (`pdf_page`, `pdf_x`, `pdf_y`,
  `pdf_width`, `pdf_height`; page 1-based, PDF points, top-left origin). **Scan PDF** fills
  them with the whole text block around each dimension.
- **Set Location...** in Inspection Plan fixes or adds a location for the selected balloon:
  drag a box on the drawing, then **Save Location**. **Clear Location** removes it.
  Use **Save Plan** to keep the change; this does not replace an existing job's plan.
  Balloons without a location show a note in the drawing window instead of a box.

## Production counts in Qt

The **Batch** table appends two optional whole numbers, **Parts Cut** and **Finished Pieces**.
Blank means unknown; zero is a recorded count. **Job Info > Stock and Scrap** edits these
counts without replacing measurements, attachments or the inspection sample quantity.
The Shop Board can also enter missing counts when finishing Saw or the last Inspection.
It requires the exact **ERP Link**: the PO line ID for an order, or the job ID for a component.
It never creates a workbook from a board move. Upgrade all editing PCs together; older
workbook writers can drop the extra columns.

The finished hand count covers all good pieces, not only inspected pieces. The live scrap
estimate uses `(cut - finished) / cut` when cut is positive. The older **Summary** sheet's
Scrap Rate still describes failed inspections, not this production estimate. Expected stock
change uses the actual order or component quantity and never updates Crystal Ball.

## Material certificates

In Qt, **Job Info > Choose from Library...** and **Scan Material Tag** both ask for
confirmation before saving an attachment to the open job. The workbook's **Documents**
sheet keeps the six original link columns and adds Supplier, Material Class, Material
Subclass, Material / Spec, Heat / Lot and Material Tag Line. Job Info shows these as a
read-only **Material Snapshot** from the loaded job. Older links have no snapshot;
the reader does not fill them from today's library. Use the updated client on all PCs
editing these workbooks: earlier versions can drop the new columns when saving.

The legacy editor's **Choose from Registry...** searches the shared Material Library by
cert number, supplier, material, heat/lot or internal ID. Selecting a record fills the number
and retrieves its stored PDF; Create Job and Save Job link it without copying. A cert number
can repeat across suppliers, so use the supplier/heat/ID to choose the correct batch.

## Choosing a PO for inspection

**Choose PO / Inspection...** searches Standard, Release and billed Blanket closeout lines.
Closeout quantities come from the final invoice; unbilled Blanket commitments remain excluded.
Closed lines are hidden
by default; uncheck **Hide closed lines** to find completed work.
While the list loads, the loading dialog remains responsive and can be cancelled.
Choose a line to open its saved inspection and measurements without a QR. If no
inspection exists on an open line, the app offers to load its linked build and plan and
fill the PO and quantity for a new job. It will not start a new inspection on a closed line.
The linked part build is required, and ambiguous legacy files require manual review.
In Qt, **Load Job** browses the connected workspace's document folder or the last job's
folder. Select the job `.xlsx`, not the reusable plan. If your role cannot browse the top
folder, scan a traveler or choose the PO line instead.

In the older Tk client, typing a PO number also offers matching open lines for the loaded plan's customer, part and
revision. Selecting a line fills PO Number and ordered Quantity; quantity remains editable for
partial batches, and manual PO entry is still available. Creating a job for a selected line
records its PO-line identity in the workbook, including after a partial-quantity edit or draft
recovery. The selected line is checked again before saving.

Records marked **Used / Finished** in Material Library are excluded from this picker.
Their QR tags and browsed duplicate PDFs are rejected for new attachments. Create/Save checks
availability again in case the material was finished after selection. Existing jobs keep
their historical certificate links and remain editable even after the material is finished.

Browsing/dropping a new PDF registers it on Create/Save for app-managed job folders (a cert
number is required). Identical PDFs reuse their existing record; conflicting cert numbers
report an error instead of attaching a mismatched certificate. The registry module adds
supplier/material/heat details and can register existing `200 MATERIAL CERTS/<year>` files
without relocating them. Loaded jobs support selecting a different registry attachment;
old unregistered job links remain usable. Standalone jobs outside the Document Folder keep
the earlier copy-next-to-job behavior.

Material Library's **Material Label...** generates a QR material tag for the Brother
QL-800's DK-2251 roll. In Job Info, focus **Scan Material Tag** and scan using a QR-enabled
keyboard/HID scanner. Enter submits the scan, or click **Use Tag**. Most scanners send Enter
automatically. The unique internal ID retrieves the exact registry record and PDF, even
when suppliers repeat cert numbers. Check the supplier and heat/lot before confirming.
In Qt, confirmation saves the attachment. In the older Tk client, use Create/Save Job.
Invalid tags and unavailable PDFs report an error without changing the current certificate.
