# Metrology

Metrology is a Python desktop application for an inspection-tool inventory. Standalone and direct local mode use a portable SQLite database file. When launched from the Open ERP shell with API mode enabled, Metrology uses the API-selected database, including PostgreSQL.

## Using Metrology inside Open ERP

When launched from the Open ERP master front end, Metrology uses the database selected at suite
startup. With API mode enabled, inventory, asset-tag settings, lookup lists and calibration history
are read and written through the application API, which supports SQLite and PostgreSQL. Its
`inspection_tools`, `calibration_events` and
`metrology_lookup_settings` tables coexist with
the operational tables owned by Part Builder and Quote Builder. The suite database picker is
the only place to switch the active database in this mode; Metrology's Database menu shows the
current location but does not switch only Metrology to a different file.

Calibration PDF files are uploaded to the API host and stored in the shared Document Folder.
Viewing a certificate remains a local action, so the client must be able to access that same
document root.

The standalone `metrology` launcher retains its own database picker for compatibility. If an
existing standalone Metrology database is selected by Open ERP, the suite asks before adding
its metadata and preserves the existing inventory tables and records.

## Start the application

From the `metrology-library` package folder, install it once in editable mode (only needed after pulling changes or on a new machine):

```powershell
pip install -e .
```

Then run either the installed console script:

```powershell
metrology
```

or, without installing, the source launcher:

```powershell
python scripts\run_metrology.py
```

The first screen asks which Metrology database to use. From there you can:

- **Create Database...** to choose a file name and location for a new database.
- **Browse...** to attach an existing SQLite database file (`.db`, `.sqlite`, or `.sqlite3`).
- **Open Selected** to attach to a database in the recent-database list.
- **Remove from List** to remove a shortcut from the list without deleting the database file.

The selected database is remembered as the default for the next launch and remains in the selectable list. The chooser still appears each time, so you can switch to another saved database. Preferences are stored in `config\databases.json` next to the application (see [Configuration files](#configuration-files)); database contents are stored in the `.db` file you chose.

When you select an existing SQLite file without the Metrology inventory schema, the application asks before adding its inventory table. It does not replace or delete the file. Newly created Metrology databases are initialized automatically.

## Switching databases while Metrology is running

Once the main window is open, use the **Database** menu to manage or switch databases without restarting:

- **Manage Databases...** reopens the same chooser used at startup, so you can create, browse to, open, or remove databases from the recent list. Selecting a different database attaches to it immediately and refreshes the open tabs.
- **Current Database Location...** shows the full file path Metrology is currently connected to.

The recent/default database list is stored in `config\databases.json`, a small JSON file that only records file locations - never the inventory data itself.

## Shared asset tag and lookup settings

Asset tags look like `PREFIX-TYPE-NUMBER`, for example `TJD-CAL-0007`:

- **PREFIX** is your company's prefix (up to 8 letters or numbers, default `TAG`). An
  administrator sets it with **Settings > Asset Tag Prefix...**, so each company chooses its own.
- **TYPE** is a short code (2 to 4 letters or numbers) for the tool's Category, which makes labels
  easier to read at inventory time. **Settings > Asset Tag Type Codes...** (administrators) lists
  every Category with its code and lets you change one. The standard categories have codes ready
  (`CAL` Caliper, `IDM` ID Micrometer, `THD` Thread Gauge, ...). Other categories get a suggested
  code (an acronym or the first letters, made unique) that is saved the first time it is used.
- **NUMBER** is one persistent counter across every prefix and type; a number is never reused.

The prefix, the codes and the counter live in the shared database (`metrology_tag_settings` and
`metrology_type_codes`), so every PC agrees and they are included in SQLite and JSON recovery
backups. The two commands are disabled unless the signed-in user has administrator access in the
Open ERP shell (Metrology running on its own has no sign-in and is unrestricted). A prefix or code
edit made from a stale dialog is refused rather than overwriting someone else's change.

A tag is assigned once, when the tool is saved, inside the same transaction that saves the tool, so
two PCs adding tools at once can never receive the same number. The Add Tool dialog previews the
tag and follows the Category you pick; if another PC saved first, the dialog says which number the
tool actually received. Tags are stored as plain text and never change afterwards: renaming a
category, changing its code or changing the prefix affects only tags assigned later, so labels
already on equipment stay valid. Tags created before type codes existed (for example `TAG-0007`)
are untouched and set where the counter starts. The old per-PC `config\settings.json` prefix is no
longer read.

For an explicitly reviewed legacy-tag migration, `asset_tags.retag_legacy_tools` changes
the current tag and retains the old tag as an alias to the same tool ID in one transaction.
Aliases are included in database and JSON recovery and are reserved against reuse by other
tools. Inspection can resolve them without changing historical measurements. This is not a
normal prefix-setting action: upgrade every PC to an alias-aware version and back up the
database and inspection documents before any migration.

Use **Settings > Manage Lookup Lists...** to add, rename, remove or reorder the **Category**
and **Manufacturer** options. These lists now belong to the selected database, not to an
installation. Inspection Plan's **Inspection Method** choices read the same category list.
Reopen a dropdown to refresh changes made on another PC; no restart is required.

Each successful action saves immediately. If another PC changed the same list while this
dialog was open, the edit is refused with a message to close and reopen the dialog. Changes
to the other list are preserved. Failed saves do not change the displayed list.
Lookup load failures are shown explicitly rather than treated as empty choices.

Use **Settings** menu > **Open Config Folder...** to open the `config` folder directly in File Explorer at any time.

## Configuration files

Metrology's local launcher preferences remain in a `config` folder next to
the application: the package root when running from source, or beside the `.exe` when packaged.
They are separate from the shared reference lists and asset tag settings:

- `config\databases.json` - the recent/default database list (see above).
- `config\lookup_lists.json` - a **legacy migration source only**. After migration, editing
  this file no longer changes dropdowns. Use Manage Lookup Lists for shared settings.

The database-list file is created with defaults when needed. Lookup lists
are no longer written to a local JSON file.

### One-time lookup migration and recovery

- Upgrade first on the PC whose existing lists should be authoritative. The suite upgrades
  the database at startup; standalone Metrology initializes the lists when first used.
  If the shared settings are absent, import that PC's legacy file exactly, including order
  and intentionally empty lists. If no legacy file exists, seed the built-in defaults.
- Once initialized, the database wins. Other PCs' files are not merged or allowed to
  overwrite it. The original file is left untouched; keep it as a migration backup.
  An invalid/unreadable migration file produces an error, not silent default replacement.
- All PCs using the shared lists must run the updated version. Existing tool, plan and
  measurement text is not renamed or rewritten. Keep tool categories and plan methods aligned.
- Shared settings are in `metrology_lookup_settings` and are included in database backups
  and the Metrology JSON recovery export. New exports preserve even empty lists. An older
  export without this table initializes from a legacy file/defaults on first use; it cannot
  recover list edits that the old version never included in its backups.
- `ReferenceData(database_path=None, legacy_path=None)` uses the selected suite database
  by default. Standalone Metrology explicitly supplies its selected inventory database.

## Database contents

### Calibration PDF certificates

**Record New Calibration...** accepts an optional PDF certificate. In a tool's
calibration history, select an event and use **Attach PDF...** to add its first
certificate later, or **View PDF** to open it. Attaching evidence changes only the
certificate link, never the event's dates, vendor, notes, or the tool's current
calibration. Existing certificates cannot be replaced.

Attachments require the workspace's **Document Folder** on the API host. Qt's
**View PDF** downloads a private copy; the PC does not need a mapped drive.
Recording a calibration without an attachment does not require
one. Missing roots/files and unreadable, empty, encrypted, or non-PDF documents
produce explicit errors; failed attachment saves do not record a partial calibration.
Source files are retained. Managed copies are published atomically under
`400 QUALITY\CALIBRATION CERTIFICATES\<tool UUID>\<event UUID>-<copy UUID>.pdf`.
Back up that document folder along with the database.

`CalibrationEvent.certificate_path` is an optional final field (default `""`).
The `calibration_events.certificate_path` column stores a portable, document-root-relative
link; older databases are upgraded additively by `has_inventory_schema` and
`initialize_schema`, with existing events defaulting to empty links.
The `inspection_tools.certificates` API provides `record_calibration_event(tool_id,
values, certificate_source=None)`, `attach_calibration_certificate(event_id, source)`,
`resolve_calibration_certificate(event)`, and `open_calibration_certificate(event)`.
The first two own their database transaction and return the saved `CalibrationEvent`.

The `inspection_tools` table stores physical tools, including stable UUIDs, names, categories, manufacturer/model, optional serial and asset tags, calibration information, status, an optional measurement size range (`range_min`/`range_max`/`range_unit`), and timestamps. A separate, append-only `calibration_events` table records every calibration/qualification event performed on a tool (performed-on date, next-due date, performed-by/vendor, certificate number, offset/deviation notes, free-text notes) so historical calibration data is preserved even as tools are re-qualified over time. The schema is readable SQL in `inspection_tools/schema.sql`. SQLite is included with Python for standalone and direct local use; API mode can use the configured PostgreSQL backend.

Category and Manufacturer choices come from the selected database through
`inspection_tools/reference_data.py`. Manufacturer also accepts free text. Use
**Settings > Manage Lookup Lists...** to edit either list. Existing values outside the
current choices remain displayed on saved tools. The built-in starting categories cover
ID/OD/Depth Micrometer, Caliper, Indicator, Height Gauge, Gauge Block, Pin Gauge, Thread
Gauge, Bore Gauge, Protractor, Surface Plate, Torque Wrench, Scale/Rule and Other.

The optional size range (`Range Min` / `Range Max` / `Range Unit`, in `mm` or `in`) records the usable measurement span for instruments that have a limited range, such as a 0-6 in caliper or a 25-50 mm micrometer. Leave these blank for comparative instruments (dial indicators, etc.) that do not have a fixed working range. This is intended to be used later by the inspection module to match a tool's capability to a part's required measurement range.

Because a SQLite database is one file, it can be copied, backed up, or opened by another SQLite-capable project. Keep a backup before making changes with other software. Older Metrology database files created before the size-range columns or the `calibration_events` table existed are automatically upgraded in place the next time they are opened.

Inspection Plan's Inspection Method options share this category list. Final Inspection
filters available asset tags by the characteristic's method/category and revalidates
the tool when recording Pass/Fail. Keep category names aligned when editing legacy
plans/tools; blank or unmatched methods do not allow unrestricted final-inspection
assets. In Process temporary checks remain unchanged. Historical measurement evidence
is preserved rather than rewritten after category changes.

When adding a tool, the **Asset Tag** field is the first field in the dialog and previews the tag the tool will receive (e.g. `TJD-CAL-0008`: prefix, the Category's type code, the next number; the type shows `???` until a Category is chosen). It is read-only - you can select and copy it, but not type over it. The tag is assigned when you save, so it always matches what the database assigns. The **Name** field is auto-filled from `{category} {manufacturer} - (size range)` as you fill in Category, Manufacturer, and the size range fields; it stops auto-filling as soon as you type your own value, so manual edits are never overwritten.

## Editing a tool and tracking calibration history

Tools go through repeated qualification/calibration cycles over their working life, and past calibration results need to stay available for audits (for example, if a part made in the past is later found to be out of tolerance). Metrology supports this with an **Edit Tool** workflow that is separate from a permanent, append-only calibration history:

- **Find by Asset Tag** - a search box above the tool list accepts a scanned or typed asset tag and, on Enter (or the **Find & Edit** button), opens the matching tool directly in the Edit Tool dialog. This is intended to work with a barcode scanner, which types the tag and then sends an Enter keystroke.
- **Sortable columns** - click any column heading in the tool list (Name, Category, Size Range, Serial Number, Asset Tag, Calibration Due, Status) to sort by it; click again to reverse. An arrow marks the active column. Text sorts naturally (`TJD-CAL-2` before `TJD-CAL-10`; tags group by prefix and type code, then number), size ranges and dates sort by value, blank values always go last, and ties fall back to name. The chosen sort stays in place through refreshes and edits, and the selected tool stays selected. The list starts sorted by name.- **Edit Tool** button - opens the Edit Tool dialog for whichever tool is selected in the list.
- In the Edit Tool dialog, the **Asset Tag** is shown read-only (it is a fixed identifier once assigned), while Name, Category, Manufacturer, Model, Serial Number, Calibration Interval, Range, Status, and Description can all be changed and saved.
- The dialog also shows the tool's **Last Calibrated / Next Due** status and a **Calibration / Qualification History** list of every past calibration event (date performed, next due date, who performed it, certificate/reference number, and offset/deviation notes).
- **Record New Calibration...** adds a brand-new calibration event (performed-on date, next-due date, performed-by/vendor, certificate number, offset/deviation notes, and free-text notes). This appends a row to the history and updates the tool's cached Last Calibrated / Next Due status - it never edits or removes earlier calibration rows, so the full qualification history remains intact for audits even as the tool is re-qualified over time.

Because calibration dates are only ever changed by recording a new calibration event, saving general edits (name, category, etc.) in the Edit Tool dialog cannot accidentally overwrite calibration history.

## Command-line interface

The desktop entry point and CLI are separate. The CLI uses the `METROLOGY_DATABASE_PATH` environment variable to identify a database file:

```powershell
$env:METROLOGY_DATABASE_PATH = "C:\Metrology\Data\inspection-tools.db"
python -m inspection_tools init-db
python -m inspection_tools add --name "Digital Caliper" --category "Caliper" --manufacturer "Example" --serial-number "DC-001" --calibration-interval-days 365 --last-calibrated-on 2026-01-15 --next-calibration-due-on 2027-01-15 --range-min 0 --range-max 6 --range-unit in
python -m inspection_tools list
python -m inspection_tools list --json
```

Run `python -m pip install -e .` to install the package and register its command-line entry point.

## Project layout

- `scripts/run_metrology.py` starts the application from source (or use the installed `metrology` console script).
- `src/inspection_tools/database_picker.py` provides the database chooser.
- `src/inspection_tools/database_registry.py` remembers recent and default database files.
- `src/inspection_tools/app.py` owns the tabbed application shell (formerly the separate
  `metrology_library` package; merged so the two no longer import each other).
- `src/inspection_tools/gui.py` provides the inspection-tool inventory tab.
- `src/inspection_tools/db.py` implements SQLite storage and inventory queries.
- `src/inspection_tools/app_paths.py` resolves the local preferences/legacy migration folder.
- `src/inspection_tools/asset_tags.py` owns the shared `PREFIX-TYPE-NUMBER` asset tag settings,
  category type codes and the atomic tag allocator.
- `src/inspection_tools/reference_data.py` stores shared Category/Manufacturer settings,
  performs one-time legacy migration and detects stale edits.
- `src/inspection_tools/schema.sql` defines the readable SQLite schema.
- `tests/test_cli.py` verifies model, database, chooser, and CLI behavior.
