# ADR 0029: The Open ERP API serves the document folder

**Status:** Accepted; phases 1 through 4 implemented. Live data migration has not started.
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
   for finance, employee and Sales files.

Files are limited to 500 MB. An added file never replaces another: a taken name gets `-02`, `-03`.

6. **The API makes generated documents.** Quotes, cut sheets, tool build sheets, invoices,
   packing labels, travelers, inspection reports, asset lists and document packets are drawn by the API and
   filed in their usual place (`/v1/generated`, `erp_api.generated`). It asks before replacing a
   file, and the old one goes to the recycle area. If the document folder can't be used, the
   person may **Save on this PC only**: the API sends the document back without filing it. For a
   packet, the API lists the saved PDFs the role can read, the person checks the ones to
   include, and the API combines only files it gathered that haven't changed since.
7. **Inspection jobs and reusable plans are records, not editable downloads.** The API keeps the `.xlsx` file
   and exchanges the plan, batch, parts, measurements and documents as JSON through
   [`/v1/inspection-jobs`](../../packages/erp-api/README.md#inspection-jobs). Clients need
   neither Excel nor a desktop UI toolkit to work with a job. The folder-relative path names
   the job; the workbook's sha256 identifies the version. Excel copies are for viewing only:
   Send Back refuses to replace a job or reusable plan. Make changes in Quality Builder.
   [`/v1/inspection-plans`](../../packages/erp-api/README.md#inspection-plans) requires the
   version read to update a plan. Saving the standard plan fills matching waiting jobs on
   the host, independently, so one locked job does not undo the plan or other jobs.
   Plan JSON uses document-root-relative keys for drawings and images. Workbooks and job
   JSON keep workbook-relative links. Private viewing copies never become those links.
   A clean customer drawing stays untouched; edit a separate working copy with Send Back.
   Results names the job and the version reviewed. The API renders the full and summary
   reports from one snapshot and files both or neither. It checks that the job is still
   current before publishing the pair or a separate asset list. A recorded link is not
   permission to attach a file: only readable PDFs in the calibration certificate area qualify.
8. **The Shop Board opens viewing copies.** The API checks the saved PO line or component
   and its part revision before gathering existing PDFs. It checks each file's actual area.
   The board lists paths separately even if two files have identical bytes, and opens only
   a download matching the listed version. **Reload** checks for changes. The board neither
   generates documents nor offers edits back to the workspace.
9. **Finance records keep workspace links.** Qt uploads receipts, credit memos, bank evidence
   and payment documents before saving the link returned by the API. A refused record edit
   does not delete the upload. Interactive reconciliation reports are local exports: copy
   verified downloads into the export, check bank originals against their recorded hashes
   and warn about missing or changed files rather than searching the PC for replacements.
10. **Inbox filing copies first.** The API files the selected version to a saved part build,
    PO, job or contact. Only after confirmation may it recycle the inbox original, and only
    if both the original and the filed copy still match that version. A failed filing or
    a newer scan must not lose the original.
11. **Sales stays with the customer ID.** Use `Sales/<customer folder>` in the document
    root, separate from `100 CUSTOMERS`. The existing `sales_customer` tag identifies the
    folder even after a rename. Browse and edit through the file routes. Export the saved
    default Word notes, or populate a template on the host if absent. Neither browsing nor
    exporting creates a workspace file. A separate [verified transfer](../postgresql-server.md#copy-legacy-sales-files)
    copies legacy folders; never serve the database directory.

## Rollout

1. **Done (2026-12-26):** the file service: routes, `ApiClient` methods and tests.
2. **Done (2026-12-26):** the Qt record file lists: Part Builder drawings, PO Builder customer
   documents, Job Builder job documents and Employee Registry files (`master_qt.document_panel`,
   `master_qt.opened_files`).
3. **Implemented:** generated documents and the Qt Shop Board card's document
   list (decisions 6 and 8). The frozen Tk screens keep their own packet dialog.
4. **Implemented:** material certificates
   (registering, New Material Line, Open PDF and Material Label go through the API; labels are
   filed in a `Labels` folder beside the certificate, which Material Library may write).
   Quality Builder step 1 is built: the API opens, prepares and saves job workbooks, including
   traveler sync, certificate attachments, production counts and Material Recall links.
   Step 2 covers reusable plans, filling waiting jobs, drawings and images.
   Step 3 covers full and summary inspection reports and asset lists.
   Shop Board drawing lookup and PO supporting files use the API too. The Qt
   line actions upload through the PO's existing file routes before recording the change.
   Finance files and Document Inbox use the file service (decisions 9 and 10).
   Part Builder's Save As checks drawing versions before saving and copies the selected
   versions on the host after the new build is saved. No drawing bytes pass through the PC.
   For Folder Cleanup and Crystal Ball reports, the API host scans,
   deletes and flags folders (Admin only, audited), files each pricing analysis as a new
   PDF/JSON pair, and returns stock labels without filing them.
   Metrology opens a downloaded copy of each calibration PDF. After a contact, part, PO
   or traveler save, the host can offer a folder move. Only a confirmed, still-current
   offer may move the folder. The host checks permissions across the tree and updates
   nested record links, Material Recall workbook paths and the audit together. Declining
   leaves the existing folder linked; a failed move does not undo the record save.
5. Copy the Drive tree to the server, check every file's hash, and retire the Drive copy.

## Consequences

- Every file request carries the account's role, so employee and finance files stay private on a
  server, and phones or remote access can use the same routes later.
- Editing is "open a copy, send it back". An unsent copy exists only on that PC; closing a
  workspace with unsent changes asks first.
- A server workspace's folder can't be browsed in File Explorer from a PC.
- The default nightly timer covers the database only. Use the [paired backup](../linux-server-install.md#optional-local-restic-backup)
  or arrange coordinated protection for the database and document folder.
- Job details, counts and recovered results use version checks. Routine measurement saves
  replace the whole job without a version check: use one measuring station per job at a time.
- Opening a waiting job also checks for a matching plan on the API host. **Load Job**, **Load Plan**
  and Material Recall's **Rebuild Index** see only the workspace's folder; they do not import
  workbooks from a PC.
