# ADR 0029: The Open ERP API serves the document folder

**Status:** Accepted; phases 1 and 2 built, phase 3 mostly built, phase 4 in progress (2026-12-28)
**Date:** 2026-12-26
**Builds on:** ADR 0020 (app-managed document storage), ADR 0025 (one API for every client)
**Replaces:** the network-share option in HANDOFF's "Decide file security"

## Context

On the shop server the document folder lives at `/srv/open-erp/documents`, but the desktop
screens opened documents straight from a folder on the PC (the Google Drive copy). The PCs needed
either a network share of the server's folder (Samba) or the API serving the files.

A share gives anyone with share access every file, including employee files and pay, outside the
roles and the audit history the server enforces for records. Phones and remote access can't use
it either. The API already checks every request and records every change.

## Decision

1. **One path in both modes.** Screens reach stored files only through the API (`/v1/files`,
   `erp_api.files`): the shop server for a server workspace, the desktop's own local API for a
   single-user workspace. Show in Explorer stays, for a document folder on this PC.
2. **Open downloads a copy.** The copy goes into a private folder on the PC
   (`%LOCALAPPDATA%\Open ERP\Opened files`). When the person comes back to Open ERP, changed copies
   are offered back (Send Back, Not Now, Discard My Changes), and each file list has a **Send Back
   Changes** button. Sending back names the version (sha256) the copy started from. If someone
   changed the stored file since, the server refuses (412) and the copy can be added beside it as
   a new file, so nobody's work is overwritten.
3. **Files follow their screens' roles.** Each area of the folder names the screens that may read
   it, write it (add files, send back changes, make folders) or manage it (rename, move, delete);
   a role may do what one of its screens may. For example, only Part Builder writes drawings, and
   only Employee Registry opens employee files. Certificates are read-only here, because they
   change only through their own screens. The database folder and SQLite files are never served.
4. **Deletes go to a recycle area.** Deleted and replaced files move to the folder's hidden
   `.open-erp-recycle` area and are kept for 90 days. Putting one back is done by hand for now.
5. **Audit.** On a server, every change is recorded as the signed-in person in the same
   transaction; if the record can't be written, the change isn't made. Downloads are recorded only
   for finance and employee files.

Files are limited to 500 MB. An added file never replaces another: a taken name gets `-02`, `-03`.

6. **The API makes generated documents.** Quotes, cut sheets, tool build sheets, invoices,
   packing labels, travelers and document packets are drawn by the API from saved records and
   filed in their usual place (`/v1/generated`, `erp_api.generated`). It asks before replacing a
   file, and the old one goes to the recycle area. If the document folder can't be used, the
   person may **Save on this PC only**: the API sends the document back without filing it. For a
   packet, the API lists the saved PDFs the role can read, the person checks the ones to
   include, and the API combines only files it gathered that haven't changed since.
7. **Inspection jobs are records, not editable downloads.** The API keeps the `.xlsx` file
   and exchanges the plan, batch, parts, measurements and documents as JSON through
   [`/v1/inspection-jobs`](../../packages/erp-api/README.md#inspection-jobs). Clients need
   neither Excel nor a desktop UI toolkit to work with a job. The folder-relative path names
   the job; the workbook's sha256 identifies the version. Excel copies are for viewing only:
   Send Back refuses to replace an inspection job. Make changes in Quality Builder.

## Rollout

1. **Done (2026-12-26):** the file service: routes, `ApiClient` methods and tests.
2. **Done (2026-12-26):** the Qt record file lists: Part Builder drawings, PO Builder customer
   documents, Job Builder job documents and Employee Registry files (`master_qt.document_panel`,
   `master_qt.opened_files`).
3. **Mostly done (2026-12-28):** generated documents (decision 6). Still on the PC: the Shop
   Board card's document list and Quality's full, summary and asset reports. The frozen Tk
   screens keep their own packet dialog.
4. **In progress (2026-12-28):** the rest, one area at a time. Done: material certificates
   (registering, New Material Line, Open PDF and Material Label go through the API; labels are
   filed in a `Labels` folder beside the certificate, which Material Library may write).
   Quality Builder step 1 is built: the API opens, prepares and saves job workbooks, including
   traveler sync, certificate attachments, production counts and Material Recall links.
   Step 2 moves reusable plans, filling waiting jobs, drawings and images; step 3 moves
   inspection reports and asset lists. Other areas left: the board's drawing lookup and card documents, PO
   supporting files, finance files, the inbox, Part Builder's Save As drawing copy, folder
   cleanup, Crystal Ball reports and folder moves after renames.
5. Copy the Drive tree to the server, check every file's hash, and retire the Drive copy.

## Consequences

- Every file request carries the account's role, so employee and finance files stay private on a
  server, and phones or remote access can use the same routes later.
- Editing is "open a copy, send it back". An unsent copy exists only on that PC; closing a
  workspace with unsent changes asks first.
- A server workspace's folder can't be browsed in File Explorer from a PC.
- Server documents need their own backup; the nightly timer covers the database only.
- Job details, counts and recovered results use version checks. Routine measurement saves
  replace the whole job without a version check: use one measuring station per job at a time.
- Until phase 4 is complete, actions not yet moved still use the PC's folder. Saving a plan
  there cannot fill jobs in a different server folder. Opening a waiting job checks for a
  matching plan on the API host. Load Job and Material Recall's **Rebuild Index** see only
  the workspace's folder; neither imports workbooks from a PC.
