# 0020: App-managed document storage

Status: Proposed — implementation tracked by the checklist below.

## Context

Documents live in a hand-built Google Drive tree (`G:\Example Shop`, about 3,350 folders and
13,200 files). Its numbered top-level areas work well, but part folders are named
inconsistently (`SMT520310C`, `A12345 REV2`, `BWT231007 - TIE ROD`, description-only names),
subfolders differ (`GCODE` vs `GCD PROGRAMS`), and customer names vary between areas. Links
saved by the app store absolute paths, so they break whenever another computer maps the
shared drive to a different letter, and relinking on one computer breaks the others.
Choosing files is browse-only; drag and drop is not supported.

The app must not own or risk users' documents: files stay ordinary files that can be opened,
backed up and recovered without Open ERP.

## Decision

### Document root

- Each database has one document root, e.g. `G:\Example Shop ERP`. It contains a hidden
  `.open-erp-root` marker holding the database ID.
- Each computer finds the root by checking a per-computer setting first, then the folder
  next to the database, then searching drive letters for the marker. The resolved location
  is saved per computer (in `%APPDATA%`), never in the shared database.
- The database stores document paths relative to the root. Paths outside the root keep an
  absolute path and are flagged as "not shared".
- If the root is unavailable, document actions are disabled with a clear message; all other
  ERP work continues.

### Layout

```text
<root>\
  100 CUSTOMERS\
    <CODE - Name>\
      PARTS\<part number>\REV <rev>\
        DRAWINGS\  PROGRAMS\  INSPECTION PLAN\
        JOBS\PO <po> - <due date> - QTY <qty>\
      ORDERS\<year>\PO <po>\[RELEASE <due date>\]
      QUOTES\<year>\
      INVOICES\<year>\
  200 MATERIAL CERTS\<year>\
  300 FINANCE\RECEIPTS\<year>\  PAYMENTS\<year>\  REPORTS\<year>\
  400 PRODUCTION\MATERIAL PLANS\  TOOL BUILD SHEETS\
  800 TEMPLATES\
  900 INBOX\
```

### Rules

- Finished generated PDFs/labels are retained in their ERP record/report location and
  copied to the user's category-specific Downloads folder. The confirmation describes
  the ERP location generally and links to the Downloads folder. If the ERP location
  cannot be used, an explicit Save As exception is offered rather than silently falling back.
- Combined document packets live in a record's `DOCUMENT PACKETS` subfolder, which is
  excluded from subsequent gathering; only the completed packet is copied to Downloads.
  Inspection reports remain beside their managed workbook. Stock labels and temporary
  blanket travelers remain Downloads-only; CSV exports, backups and editable Sales notes
  retain their explicit export/save workflows.
- Rules choose a folder once, when it is first needed, and the record stores that path.
  It is never recalculated. Renaming a record offers, but never forces, a folder rename.
- Folder names use identifiers only (no descriptions). Revision is always its own folder.
  Customer folders are `CODE - Name`, fixed at creation. Records without a part number get
  an app-generated ID.
- Fixed subfolder names are created automatically.
- Names are sanitized (Windows-invalid characters, trailing dots/spaces, reserved names) and
  length-capped; the app warns before a full path approaches 260 characters.
- Customer, part, revision, order and job folders get a hidden `.open-erp-id` tag
  containing the record type and UUID, so moved or renamed folders can be found again.
- Files are copied into the structure, never moved. Each copy is verified with a hash.
  Existing files are never overwritten; collisions get `-02`, `-03` and so on.
- The app never deletes or renames files or folders without explicit confirmation.
  Deleting a record leaves its folder untouched. Files removed through the API go to the
  root's hidden `.open-erp-recycle` area for 90 days ([ADR 0029](./0029-api-serves-document-files.md)).
- Files added in Explorer are shown in the record's folder view. Missing linked files are
  flagged for relinking rather than treated as errors.
- Generated documents (quotes, invoices, travelers, inspection reports) save directly to
  their record folder; Save As remains available.
- Unassigned dropped files go to `900 INBOX` for filing from within the app.
- System files (`desktop.ini`, `~$*`, `.tmp.drive*`, tags and markers) are ignored.
- Any field that accepts a file accepts drag and drop (via `tkinterdnd2`, verified to load
  with Tk 9 on Python 3.14). Browse remains available and is the fallback if drag and drop
  cannot load.

### Legacy files

`G:\Example Shop` stays untouched as a legacy archive. Records can link to a legacy folder
for reference. Active parts are matched by a read-only report and their current files are
copied in only after approval. New work uses the new structure from an agreed cutover date.

## Consequences

- Document links survive drive-letter differences and folder moves.
- Since [ADR 0029](./0029-api-serves-document-files.md) (2026-12-26), screens reach the files
  through the Open ERP API instead of a folder on the PC, starting with the record file lists.
- Database recovery covers document links only; the document root is backed up separately
  (Google Drive or the user's own backup), consistent with the app not owning documents.
- A new runtime dependency (`tkinterdnd2`) is added.

## Implementation checklist

### Phase 1 — Foundation (`qms_common`)

- [x] `document_store` module: root setting, marker creation, per-computer resolution
      (setting → beside database → drive scan), relative ↔ absolute conversion.
- [x] Path-rule builder for each record type, with sanitizing, length checks and collision
      suffixes.
- [x] Safe operations: create folder, copy with hash verification and no overwrite, write
      and read folder ID tags, find a folder by tag.
- [x] Legacy-link repair: re-root an old absolute path when the root folder name is found
      in it.
- [x] Unit tests: multiple drive letters, missing root, collisions, long paths, Unicode
      names, tag relocation (`libs/qms_common/tests/test_document_store.py`).

### Phase 2 — Setup and settings (Master Front End)

- [x] Document Root settings: choose/create the root, show resolved path, "Locate root" and
      "Open root" actions, and status for an unavailable root.
- [x] Store the per-computer location in `%APPDATA%`; store the root ID in the database.
- [x] Update recovery export/restore and the documentation to cover document links.

### Phase 3 — Shared file input with drag and drop

- [x] Add `tkinterdnd2` dependency, with a fallback when unavailable. Instead of creating each
      root window through it, `qms_common.file_field` loads tkdnd into the running Tk
      interpreter the first time a drop target is registered, so every launcher and the
      embedded shell work unchanged. `OPEN_ERP_DISABLE_DRAG_AND_DROP=1` turns it off.
- [x] Shared file-field widget (entry + Browse + drop target, file-type filter, relative
      storage, missing-file indicator).
- [x] Replace Inspection Front End PDF, plan, job and certificate pickers. Dropping a PDF on the
      plan tab sets it and an `.xlsx` loads the plan; on the Job Info tab an `.xlsx` loads
      the job and any other file becomes the material certificate.
- [x] Replace database pickers (`qms_common` and Metrology Library). The Document Folder
      dialog also accepts a dropped folder.

### Phase 4 — Record folders

- [x] Schema: a shared `record_folders` table (record type, record id, root-relative folder)
      instead of per-table `folder_path` columns, so a stale whole-row save of a customer,
      part build, PO or job can never wipe its link. Included in recovery export/restore.
      Every folder carries a `.open-erp-folder.json` tag; a moved folder is found again by
      its tag and the link repaired.
- [x] Customer Registry: customer folder (`CODE - Name`); a customer code is required before
      it is created.
- [x] Part Builder: `CUSTOMERS/<customer>/PARTS/<part #>/REV <rev>` (or `NO REV`) with
      DRAWINGS, PROGRAMS, INSPECTION PLAN and JOBS subfolders. Generated IDs for parts
      without a number are deferred; Part # is still required.
- [x] PO Builder: `ORDERS/<year received>/PO <number>`; a Release with a blanket goes under
      the Blanket's folder as `RELEASE <earliest line due date>`.
- [x] Job Traveler / Inspection Front End: job folders `<revision>/JOBS/PO <po> - <date> - QTY
      <n>`; plan Save As starts in the revision's INSPECTION PLAN folder and PO inspections
      created from such a plan go in the matching JOBS folder. Generate Report starts in the
      job folder.
- [x] Open Folder action in each builder and in the Master Schedule Open… menu and
      right-click menu (creates the folder on first use).
- [x] Offer folder rename after saving a record whose identifying fields changed.

### Phase 5 — Documents

- [x] Drop files onto a record to copy into the correct subfolder: drop anywhere on
      Customer Registry, Part Builder, PO Builder or Job Traveler (or on their Documents
      window). Drawings go to DRAWINGS, programs to PROGRAMS and spreadsheets to INSPECTION
      PLAN when those exist; dropping on a folder row files into that folder. Copies only.
- [x] Record Documents window (builder toolbar **Documents...**) listing the folder as a
      tree, with Add Files, Open, Show in Explorer, Open Folder and Refresh. Missing linked
      files are flagged by the file fields' "Not found" indicator and relinked by dropping or
      browsing a replacement.
- [x] Generated documents: Quote Builder (`QUOTES/<year>`), Invoicing (`INVOICES/<year>`)
      and Job Traveler (job folder) reports open Save As in the record folder with the
      name filled in, so Enter saves there but the user can still choose elsewhere.
      Inspection reports save beside their PO inspection workbook. New managed inspection
      plans, ballooned drawings and job workbooks use the revision folder directly to shorten
      paths; existing nested files remain readable and are updated in place. Job Traveler's
      own folders and other modules' standard subfolders are unchanged.
- [x] Expense Tracker receipts are copied on save to `300 FINANCE/RECEIPTS/<year>` as
      `<date> - <supplier> - <file>` and stored as a root-relative link; Expense and Finance
      exports start in `300 FINANCE/REPORTS/<year>`.
- [x] Customer payment PDFs/images are copied when recording an invoice payment to
      `300 FINANCE/PAYMENTS/<year>`. Invoice Builder and Master Schedule share the dialog.
      Clearing a payment/document link never deletes its file.
- [x] Material certificates for job folders inside the document folder are copied to
      `200 MATERIAL CERTS/<year>` (`<cert #> - <file>`, identical certs reused) and linked
      from the PO inspection by a relative path; legacy job folders keep the copy beside
      the job.
- [x] Database > Document Inbox... lists `900 INBOX`, collects dropped files there and files
      selected ones to a chosen customer, part, PO or job (then offers to clear them).

### Phase 6 — Legacy migration (approval-gated, live data)

- [ ] Read-only matching report: each part/revision to its likely legacy folder; list
      unmatched parts and folders.
- [ ] User review of matches.
- [ ] Copy approved current files (drawing, programs, inspection plan) and record legacy
      folder links. Never modify `G:\Example Shop`.
- [ ] Re-root existing absolute links stored in the database and inspection workbooks.
- [ ] Agree the cutover date and update HANDOFF.

### Decisions (agreed 2026-10-04)

- [x] Root location and name: `G:\Example Shop ERP`.
- [x] Customer folder format: `CODE - Name`.
- [x] App-generated part IDs: `EXS-00001` and up (prefix configurable).
