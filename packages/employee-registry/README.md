# Employee Registry

Shared employee identities, profile details and document links in the selected Open ERP database.
Open **Employee Registry** under **Business Operations**. The toolbar is **New Employee**,
**Save**, **Documents...**, **Refresh**; search/sort the list and double-click
(or Open Selected) to edit. The list shows employee number, name, title, department,
work email and active status, not pay or personal contacts.

Profiles are grouped into four scrollable tabs in the legacy Tk screen. The Qt client shows one
scrolling profile under a header (name, Active/Inactive, number, title, department and the Active
switch) with Employee, Contact (Work beside Personal), Emergency Contact, Pay and Notes boxes. The
same fields and rules apply:

- **Employee:** required name, optional employee number, title, department, employment
  type and Active flag. Nonblank employee numbers are unique, ignoring case.
- **Contacts:** personal cell/email, multiline mailing address, work phone,
  work cell and work email.
- **Employment / Pay:** optional hire/end dates (`YYYY-MM-DD`) and pay amount with
  **Hourly** or **Annual salary** basis. End date cannot precede hire date. Amounts
  are nonnegative with at most two decimal places in the company's currency
  (maximum 999,999,999.99). Blank means not recorded; zero is an explicit amount.
- **Emergency / Notes:** emergency contact name, relationship, phone and multiline notes.

Names do not have to be unique: employee UUIDs keep people separate. There is no deletion; mark an
employee inactive to hide them from new quote selections while keeping historical references.
Existing quotes retain their employee selection, including inactive employees.

**Personal/work separation:** existing cell/email fields remain personal, and are
never copied to work fields automatically. Quote PDFs use only the selected employee's
name, work cell and work email, plus Company Profile's address/main phone. Existing
employees must have work contacts entered to print them on newly generated quotes.
Work phone is stored for internal reference; the company main phone still prints.
Existing PDFs are not modified.

Save an employee before adding documents. This uses the shared document-root setting.
In the Qt client, the **Files** tab on the profile's right edge slides a files drawer over the
profile (Add Files..., drag/drop onto the profile, Open, Show in Explorer and Remove Selected...);
the legacy Tk screen uses **Documents...** and the shared Documents window. Originals
are copied, not moved. One employee folder lives under `500 EMPLOYEES`, with a UUID in
its name so duplicate names stay separate. Tagged folder links survive employee name
changes, deactivation, and folder moves/renames inside the document root. Employee files
are not included with customer quote/order documents.

Edits are guarded when opening another employee or starting a new one, and participate in
session timeout saving/draft recovery, including invalid/incomplete pay or date entries.
If someone else saved the employee after you opened it, **Save** asks whether to replace
their changes (**Yes**), discard yours and load theirs (**No**), or keep editing (**Cancel**).
Schema upgrades preserve old profiles. Recovery snapshots include profiles and folder links,
but do not embed the document files; back up the document root separately.

In API mode (the default; `OPEN_ERP_API=0` turns it off), the list, open and save go through the API
(`erp_api.client.RemoteEmployeeRegistryStore`), including from Quote Builder's
**Employee Registry...** button; documents stay on this PC. The API has no per-user permissions
yet, so before multi-user use its employee endpoints must be restricted to people allowed to see
pay and personal details.

**Shared access, not restricted HR:** anyone with database/document-folder access can
read pay, personal details and contracts. Recovery exports/drafts also contain profile data.
There are no user permissions, payroll calculations or time tracking. Do not enter banking,
medical, Social Security or similarly sensitive information.
