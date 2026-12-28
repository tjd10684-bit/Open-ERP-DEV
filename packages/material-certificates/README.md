# Material Library

Searchable material certificate registry in the shared Open ERP database (SQLite or PostgreSQL).
Concurrent registrations of the same PDF reuse the existing record unless a separate material
line is explicitly requested. PDFs still live in the shared document folder. Each record
has an internal UUID, supplier-issued cert number, supplier, optional class and subclass, material/specification, heat/lot,
notes and a portable PDF link. Cert numbers may repeat; the picker shows supplier, heat and
internal ID to distinguish them. Supplier suggestions come from active supplier-marked Contact
Registry records, with name/contact-code search and refresh when opened. Saved inactive or typed
supplier names remain on existing certificates; hiding a choice does not rewrite a record.

## Classes and finding certificates (Qt)

Below **Supplier**, choose a **Class**, then optionally a **Subclass** from that class.
Changing the class clears the subclass. Existing certificates start unclassified. Classification
does not change the supplier's **Material / Spec**, the printed tag line or PDF identity.

Use **Material Library > Manage Classes...** on the ribbon to add, rename or remove
workspace choices. The starting classes are STEEL, STAINLESS STEEL (with subclass 316L),
BRASS, COPPER, ALUMINUM and PLASTIC. Renaming updates linked certificates, including finished
ones. Only unused choices can be removed; remove subclasses before their parent. You can add
choices while filling out a certificate. Save or discard edits before renaming or removing.

The filter bar above the buttons is independent of the editor. Choose a class to narrow
the subclass list. **Search** checks all columns plus the tag line, notes, file path and
internal ID. Words can match different fields. Exact matches rank above partial matches.
If nothing matches directly, labelled spelling suggestions stay within the selected filters.
Verify the supplier, certificate number and heat before using a suggestion. Click a column
heading to sort. Changing the search returns to match order.

**Refresh** reloads the registry, choices and a clean open record without replacing unfinished
edits. Filters can hide a record without discarding its form; the screen indicates this.

## Used or finished material

Select a record, check **Used / Finished**, and **Save** when its material is physically gone.
The registry keeps the record and PDF and displays its status. Finished records are excluded
from the inspection certificate picker, and their QR tags and manually browsed PDFs cannot
attach them to a new job. Existing jobs retain their links and can still be opened and saved.
Availability is checked again on Create/Save, so an unsaved selection cannot bypass the flag.

Uncheck the flag and Save to correct a mistake and make the material available again.
Existing records default to Available after the database upgrade. This flag applies to the
whole certificate record, not quantities or individual pieces sharing a certificate.

## Physical material tags (Brother QL-800 / DK-2251)

Each certificate has a short **Material Tag Line** used only on the physical tag; the full
**Material / Spec** field is unchanged. The tag line must fit exactly two lines at 12 pt; the
form shows a live hint (for example "Fits: 2 of 2 lines, last line 64% full.") and printing is
refused until a tag line is entered or while it is too long. Fit is measured by printed width,
not character count. Existing certificates need a tag line before their labels can print.

Save and select a certificate, then click **Material Label...**. The app generates a
**300-DPI PNG** sized **62 x 88 mm** with fixed font sizes:

- **MATERIAL CERT** heading, 14 pt bold, in the company report colour when the Company Profile
  packing-label mode is Color (black when Monochrome).
- **Mat:** the Material Tag Line, 12 pt, two lines.
- **Supplier:** 10 pt, one line; shrinks (down to 6 pt) only if a long name requires it.
- **Cert:** 10 pt, one line; shrinks the same way.
- **Heat / Lot:** 6 pt, one line; a value too long for one line reports an error.

Below the text is the QR code. There is no printed internal ID or scan note. The QR uses
**error-correction level H** (recovers roughly 30% damage) and spans the full **56 mm**
printable width, including its white border, at a fixed position. Overlong values report an
error rather than silently truncating traceability information. Labels use saved metadata.
Standard font punctuation, including en/em dashes and curly quotes copied from supplier text,
prints unchanged. Unsupported characters report the field and Unicode code point instead of
being silently replaced.

The managed PNG is saved in a **Labels** subfolder beside the registered certificate PDF.
A convenience copy goes to the current user's **Downloads > Open ERP - Material Labels**
(including redirected Windows Downloads folders). The confirmation describes the ERP location
and provides a clickable Downloads path that opens its folder. If that copy fails, an error identifies the managed
label that was saved; no success confirmation is shown. Certificate PDFs are never replaced.
Filenames include the internal UUID, so repeated cert numbers remain distinct. Identical labels
are reused; changed labels receive a numbered filename, preserving previous files. The Qt client
asks the workspace API to make and file the label (`/v1/generated/material-label`), so it works
on a PC that can't see the document folder; the frozen Tk screen still writes it from the PC.

Import the **PNG, not a PDF**, into **P-touch Editor** and size the image to **62 x 88 mm**.
Print through the Brother Windows driver with **DK-2251 / 62 mm continuous** media, an **88 mm**
label length and **Actual Size / 100%** scaling, not Fit to Page. The content stays within the
QL-800's 58 mm maximum print width, with a four-module white quiet zone around the QR code.
The red capability of the roll is not needed. Test one physical label and scan it before
printing a batch; generating a label does not send jobs directly to the printer.

In **Quality Builder > Job Info**, click **Scan Material Tag**, then scan with a handheld
scanner configured as a keyboard/HID device with QR enabled. An Enter suffix automatically
looks up the tag; scanners without Enter can use **Use Tag** (Tab-suffixed scans also work with
the button). The scan fills the certificate number and retrieves its existing PDF, without
copying or saving the job automatically. Review the supplier and heat/lot shown below the scan
field, then **Create Job** or **Save Job**.

The QR contains `OPEN-ERP:CERT:<internal UUID>`, not a file path or supplier-issued cert number.
It only resolves in a database containing that record. Repeat supplier numbers cannot select
the wrong record. Invalid/unknown tags and missing/changed PDFs report an error and leave the
current certificate unchanged. There is no global scanner capture: keep the scan field focused.
Tags trace certificates, not stock quantity, remaining lengths or individual inventory pieces.

Use **New Certificate**, choose a PDF, enter its number and **Save**. PDFs are copied once to
`200 MATERIAL CERTS/<current year>` in the configured Document Folder. Browse to an existing
PDF already in that certificate folder to register it in place, without moving or copying it.
Existing files are not automatically indexed: enter their metadata as you register them.
Normally, identical PDF contents reuse the existing registry record, even with a different
filename or year. Reuse does not overwrite metadata.

For one supplier packet covering several bars/specifications/heats, register the first
material normally, select it, then click **New Material Line...**. The new form keeps the
supplier, cert number and registered PDF; enter the other material's **Material / Spec**,
**Heat / Lot** and **Material Tag Line**, and optionally a distinguishing cert-number
suffix (for example `ORDER-002`). Save, then repeat for another line. Material / Spec
is required for a separate line sharing a PDF. Use the actual supplier certificate/heat
identifiers and record any local line suffix consistently; no supplier PDF is altered.
Each line has its own UUID, metadata, availability flag and QR label, sharing one unchanged
PDF rather than creating renamed copies. Identical cert-number/supplier/material/heat
entries are reused, not duplicated, even if notes or tag text differ; edit that line instead.
Once a PDF covers multiple records, browsing it alone cannot choose a material for inspection:
use **Choose from Library...** or scan that material's QR tag. The same PDF may appear in
multiple jobs; changing one line's metadata or finished status does not affect the others.

Existing PDFs cannot be replaced or deleted here;
register a corrected certificate separately to preserve historical job links.

Saving edited metadata checks that nobody else saved the record since it was opened. If someone
did, the save is refused with a "changed by someone else" message: refresh and re-enter the edit.

In API mode (the default; `OPEN_ERP_API=0` turns it off), the registry screen lists, opens,
registers and saves certificates through the API. A new PDF is uploaded (50 MB limit) and
the API host copies it into `200 MATERIAL CERTS`; a PDF already in that folder is registered in
place after a content-hash check. The API host and every desktop must use the same Document
Folder. Opening PDFs and printing labels stay on the desktop.

In **Quality Builder > Job Info**, open a job and use **Choose from Library...** or scan a
tag. Confirming saves the cert number, internal ID and relative PDF link without copying
the PDF. The workbook also saves the supplier, class, subclass, material/spec, heat/lot
and tag line from that exact material record. Changing the library record later does not
rewrite a job. Confirming a new attachment replaces the job's link and snapshot together.
Older links remain readable without a snapshot.

**Material tag scanned on a phone.** A signed-in phone can also scan a job's material tag at the
saw (see "Phone certificate at the saw" in the API README). The server saves an audited link
(who, when, the checks that passed, the PDF's sha256 and the certificate version) in
`job_material_certificates`, one tag per job, and never edits the workbook. Job Info then fills
**Scan Material Tag** with the same text a desktop scanner would type and notes who scanned it and
when. Press Enter or **Use Tag** to save it to the workbook through the usual confirmation; the
job's own certificate is never replaced until you confirm. A certificate that has a
job link cannot be deleted from the library. Removing or correcting a link is not built yet.

**Material Recall index.** Material Planner's **Material Recall** tab lists every job that used a
certificate. Quality Builder jobs come from `inspection_certificate_links`
(`material_certificates.inspection_links`): one row per job workbook, keyed by its
folder-relative path, with the certificate ID, inspection record ID, PO, customer, part,
revision, quantity and inspection date. **Save Job** records the row through the API when the
job names one material certificate by its library ID, replacing that job's earlier row.
**Rebuild Index...** reads every job workbook in the Document Folder, skipping templates,
Office lock files and recycled files. A workbook that names a library ID links to it. An older
job whose copied PDF has the same sha256 as a library PDF links to that certificate, or is a
*possible* match when several material lines share the PDF. A blank customer comes from the
job's `100 CUSTOMERS\CODE - Name` folder. Rebuild replaces only the rows of workbooks it read,
keeps the rows of workbooks it could not see or read, and never replaces a Save Job row newer
than the workbook. It never edits a workbook. The API adds saw scans and Material Planner
lines; see the erp-api README.

In the legacy editor, browsing/dropping a PDF registers it on Create/Save when a shared document
root is available. A cert number is required for registration. Outside the configured root,
the previous standalone copy-next-to-job workflow remains available.

PDF links are relative to the Document Folder, so different drive letters work. Missing or
changed PDFs report an error; they are not silently replaced. SQLite recovery exports include
metadata and IDs, not PDFs: back up the shared Document Folder separately.
Schema v4 removes PDF uniqueness while retaining existing UUIDs, timestamps, metadata and
planner links atomically. Shared-PDF lines are included in existing JSON/SQLite recovery.
All PCs sharing the database should run the updated version before using multi-line packets.
Schema v6 adds the job link table; it is included in the JSON/SQLite recovery export.
Schema v7 adds the Material Recall table `inspection_certificate_links`; it is included too.

Run from the master shell under **Quality & Tooling**, or use `material-certificates` from the
shared virtual environment. Install this package before Quality Builder (after
`qms-common` and `customer-registry`).

For label tests, install the optional test extra:
`pip install -e ".\packages\material-certificates[test]"` from the repository root.
It adds a QR decoder for verifying the generated PNG and PDF at 300 dpi; the production app does not
need decoder software because the handheld scanner supplies text.
