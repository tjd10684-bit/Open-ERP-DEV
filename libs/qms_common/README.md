# qms_common

Shared infrastructure and conventions for the Open ERP modules.

## Database backend groundwork

SQLite remains the supported production backend. The PostgreSQL target, OS credential-vault
store and connection/row/placeholder adapter are development groundwork, not a complete server
mode. There is no server picker or production migration yet; schema migrations, SQL dialects,
file-based workflows and multi-user transaction invariants still need end-to-end implementation
and validation. See [ADR 0023](../../docs/adr/0023-postgresql-multi-user-backend.md).
Server registry entries contain only non-secret fields and an OS-vault credential reference;
passwords must not be written into JSON. Part Builder already rejects stale edits on SQLite.

## Shared user guide

`user_guide.show_user_guide(parent, topic="")` provides the searchable, read-only viewer
used by the suite and standalone Inspection. The sole maintained guide is
[assets/user-guide.txt](src/qms_common/assets/user-guide.txt), packaged with this library.
Pass a section heading to open at that topic. Missing files or topics produce an explicit
error instead of an empty help window. The suite keeps its screenshot tour separately.

## Dialog placement

`gui_helpers.center_window` preserves the themed dialog API. The geometry, monitor bounds
and temporary transparency handling live in `window_geometry`, independent of the theme.
The theme's standard-input-dialog hook uses the same placement helper and supplies its
preparation callback before the dialog becomes visible, avoiding a theme/dialog import cycle.
Type-ahead `search_field.Suggestions` uses the same owning-monitor work area, including negative
desktop coordinates. An open list follows window/layout changes without rerunning its search
or losing the selected result, and is dismissed when its field or window is hidden.

## Shared CPI data and updates

`inflation` owns the CPI-U annual table and conversion functions used by Quote History
and Crystal Ball (`crystal_ball.inflation` re-exports them for compatibility).
The values live in the shared database table `cpi_annual` (year, value, source, who and
when), so every PC uses one table. The bundled 2000-2025 values seed an empty table once;
after that the database wins and a later release never overwrites an administrator's data.
`refresh_cpi()` reloads the table into the exported `CPI_ANNUAL` dictionary in place, so
imported references stay current; the master shell loads it at startup and
`dollar_base_year` (the start of every adjusted calculation) re-reads it at most every five
seconds, so an administrator's update reaches other PCs without a restart. An unreadable
or invalid table logs a warning and keeps the values already loaded. The old per-user
`cpi-annual.json` and `cpi-check.json` files are no longer read.

`cpi_updates.get_cpi_updater(parent)` supplies one background controller per Tk root.
**Only an administrator updates CPI data**: the master shell records the `access_admin`
permission and the signed-in employee with `qms_common.administrator` (`set_administrator`,
`set_signed_in_employee`; embedded modules read them with `is_administrator`,
`signed_in_employee` and `restricted_to_self`). Metrology uses the administrator flag for its
shared asset tag settings, and Inspection uses the employee to default and limit its Inspector
pull-down. The updater's `allowed` comes from it (a module running on its own, or a database
with sign-in off, has no restriction), and
`add_update_command` disables the menu item for everyone else.
The master shell schedules a startup check; `cpi_update_state` records the last attempt in
the database, so one administrator PC checks per quarter for everyone (the check and the
write share one transaction). Automatic requests are gated to three calendar months
(end-of-month dates clamp appropriately).
Manual **Update CPI Data...** commands in both modules bypass the throttle and share
in-flight work. Failed attempts are also throttled; administrators can retry manually.
HTTP requests use HTTPS, a 15-second timeout and bounded responses, with no API key,
credentials or business payload. Each request covers the last ten completed calendar
years, within BLS's unauthenticated range. Only finite positive annual values from the
expected series are accepted; duplicate/out-of-range years or incomplete prior-year
coverage fail validation. The newest completed-year average may not be published yet;
its absence is not replaced with a guessed factor.

Network work runs off the Tk thread. Validation and the database write complete in one
transaction before the live table changes; failures retain existing values and log errors
(manual checks also warn). Successful updates raise `<<CPIDataUpdated>>`; `on_cpi_updated`
refreshes registered charts and removes handlers when widgets are destroyed. `stop()` cancels
pending UI callbacks on shell shutdown. Both tables are in the `inflation` recovery export
and SQLite backups; a snapshot from before this change restores with the bundled values.

## PDF packet output validation

Finished PDF/label outputs retain their ERP copy and create a verified user-facing copy in
the appropriate `Downloads\Open ERP - ...` folder. `generated_files.generated_destination`
resolves/creates the ERP location and explicitly offers Save As when it cannot be used.
`confirm_generated_replacement` defaults to No. `complete_generated_files` verifies copies
using the no-overwrite document-store helper, preserving changed Downloads versions with
numbered filenames. Copy failures identify the saved originals and never show success.
`show_generated_files` describes the ERP location generally and provides a mouse/keyboard
link that opens the actual Downloads folder. Temporary stock labels and blanket travelers
remain Downloads-only. CSV exports, backups and editable Sales notes retain explicit Save As.

Combined packets use the selected record's `DOCUMENT PACKETS` subfolder and a verified copy in
`Downloads\Open ERP - Document Packets`. Only the combined PDF is copied, not its sources.
Document collection skips generated packet subfolders so packets do not contain old packets.
The toolkit-free combining (`unique_pdfs`, `combine_pdfs`) lives in `qms_common.pdf_combine`,
which the API uses to make packets (`/v1/generated`, ADR 0029); the Qt screens send their
choices there. Invoice packets use `combine_pdfs(..., keep_versions=True)`: `publish_new_version`
uses `rename_no_overwrite` to claim the original name or the next numbered name without
replacing a previous packet. Other callers keep the default replacement behavior.

The legacy Tk Gather Documents dialog below deletes permanently; the Qt chooser
(`master_qt.pdf_packet`) moves deleted files to the API's 90-day recycle area instead.
Gather Documents includes **Delete Selected Documents** for highlighted rows (Ctrl/Shift
selection), independently of packet inclusion checkboxes. Confirmation lists full displayed
file paths and defaults to No. Deletion is permanent and removes only the displayed copy,
not other identical copies represented by that row. If another identical copy remains, the
row switches to that location; otherwise it disappears. Packet inclusion choices are preserved.
Files changed/missing since gathering block deletion before any removals. Individual filesystem
failures are reported with paths and successful removals are reflected immediately.
Database records and workbook links are not rewritten: deleting a referenced attachment may
require repairing its references. Temporary freshly generated traveler PDFs are protected
from deletion; exclude these with the packet checkboxes instead.

`PdfPacketDialog` accepts an optional `before_output` callback. It runs before opening an
individual source PDF, before resolving output, and again after any destination/replacement
prompt before combining PDFs. Raise an
`OSError`, `RuntimeError` or `ValueError` to show an error and block output. Existing callers
without this callback retain their behavior. Job Builder uses it to reject changed PO/traveler
sources while a packet checklist is open.
Callers supplying temporary generated reports pass their paths as `non_deletable_paths`.

The optional `categories` mapping associates resolved PDF paths with category labels. The
checklist displays expandable category headings; headings cannot be previewed, checked or
deleted. Document row IDs and inclusion choices remain independent of category headings.
The shared Invoice/Master Schedule gathering flow sorts by category and filename and uses
only existing saved invoice PDFs; it never creates a temporary invoice or requires one.

## Hover hints

`Tooltip(widget, text)` from `qms_common.tooltip` adds a themed hint after a 500 ms hover
without adding layout space or taking keyboard focus. It dismisses on leave, click, focus
loss, unmap or destruction and cancels pending timers when the target is removed.

## Suite database

`qms_common.database` provides the suite-wide database registry, selected-path management,
SQLite connection lifecycle, base schema initialization, consistent SQLite backups, and
human-readable per-module JSON exports. `qms_common.database_picker` provides the modal
database selector used by the master front end and standalone Part Builder / Quote Builder.

The database registry is a per-user JSON preference under `%APPDATA%\Open ERP`
(or `~/.config/open-erp` outside Windows). It stores only recent database paths;
operational records stay in the selected SQLite database.

`qms_common.sync_guard` detects an out-of-date synced copy at start-up: `check_stale(path)`
compares the database's `save_stamp` (`suite_metadata`) with the `.open-erp-stamp.json` sidecar
and recent snapshot manifests, and `open_elsewhere(path)` reads another PC's in-use marker.
`begin_session` / `stamp_if_changed` / `end_session` are no-ops until the master front end
starts a session, so tests and standalone tools are unaffected. See the master front end's
"Synced-copy check" section.

`qms_common.company_profile` stores the shop's own letterhead (name, address, phone, email and
logo), `report_color` (default `#D71920`) and `packing_label_mode` (`Color`/`Monochrome`)
in the shared database. One company color drives report accent bars/colored headers;
`header_text_color` selects contrasting black/white lettering. Inspection status colors
remain independent. Packing-label mode affects generated label PDFs/PNGs, not other
reports or original logo bytes. Legacy schemas/exports default to red/Color; saves migrate
columns additively and recovery preserves both settings.
An optional `application_icon` stores a separately validated 256 x 256 PNG for the app's
windows, not reports. It is embedded in the same row, travels with recovery snapshots, and
defaults to empty for older databases. Cropping and applying it belong to the master front
end; original report-logo bytes are never replaced by the icon crop.

The letterhead and print settings occupy one row. Reports read the shared profile;
a blank profile prints without a letterhead.

Part Builder, Quote Builder, and Metrology own their schemas and persistence logic, while
sharing the chosen database file. Module-owned tables remain clearly prefixed/grouped by their
schema and are exported separately in recovery snapshots. Keep module schema changes versioned
and migratable; do not drop or replace unrelated tables when opening an existing database.

## Save shortcut

Use `qms_common.save_shortcut.SaveButton` instead of `ttk.Button` for an editor's
normal Save action, retaining its command, label and state. It installs Ctrl+S
once per Tk application, including standalone modules. The shortcut invokes the
nearest visible editor's designated button in the focused window; hidden tabs,
other Toplevels and disabled buttons cannot be saved instead. Ambiguous targets
ask the user to focus an editor rather than guessing. Held keys and reentrant
save commands are ignored.

Do not use it for exports, Save As Copy, destructive actions or measurement
submission. Do not route Ctrl+S through `session_save`: unattended timeout saves
can intentionally skip prompts or treat unfinished input differently.

## Module keyboard shortcuts

Every module embedded in the master front end shares one main window, so a binding on
`winfo_toplevel()` also fires while someone works in another module. Bind a module's own
shortcuts with `gui_helpers.bind_within(frame, sequence, callback)`: the callback runs only
for events from inside `frame`, including dialogs parented to it. Bindings that only clear a
held-key flag (key release, focus loss) may stay window-wide.

Do not call `focus_get()` or look up an event's widget by name in handlers that can see other
widgets' events. While a ttk.Combobox list is open, focus is on its Tk-only popdown, which
has no Python widget, and the lookup raises KeyError('popdown'). Compare Tk path strings, or
use `gui_helpers.application_has_focus`.

## Movable table columns

For tables with movable headings, attach `qms_common.column_layout.ColumnLayout(tree, view_key)`
using a stable, module-specific settings key. Only the displayed columns move; row values
and existing heading commands keep their column IDs. Right-click a heading to reset the
current layout. For a table that switches schemas, call `layout.show(key, visible_columns)`
for each view. Pass `footer=totals_tree` to keep a separate totals row in the same order.

## Pill view switches

`pill_switch.PillSwitch(parent, variable, options)` provides the shared themed segmented
control. Pass two or more distinct labels and a StringVar initialized to one of them.
Click selects a segment, Left/Right moves one segment without wrapping, and Space cycles.
Listen to the variable for view changes; selecting the current segment does not fire a change.
Set `switch.enabled = False` to grey it out: it keeps its selection, leaves the tab order and
ignores clicks and keys until it is enabled again.

## Shelf stock counts

`qms_common.part_stock` owns the shelf count per customer + part # + revision (trimmed,
case-insensitive) with its count date. It lives in Crystal Ball's `crystal_ball_parts` table,
created by `ensure_part_stock_schema`, so Crystal Ball, Job Builder and Master Schedule's
blanket view read and write the same rows. Use `stock_counts()` / `set_stock()` instead of
importing Crystal Ball: Crystal Ball depends on Invoicing, which depends on Job Builder, so a
direct import would be a cycle.

## Record selection

`qms_common.record_picker.RecordPicker` is the shared modal selector for saved records.
Pass records with stable `id` values and `(key, heading, width)` column definitions; `result`
is the selected ID or `None` on cancel. For batch selection use `multiple=True` and read
`selected_ids` (empty on cancel); `preselect` can select the available rows initially.
Optional `filter_toggle=(label, predicate)` adds an initially unchecked checkbox. Until it is
checked, only records satisfying the predicate are shown (for example, **Show obsolete** on
saved-part pickers). This does not change the record loader or bypass selection validation.

Every displayed column is searchable, case-insensitively, with space-separated search words
matched across the row. `search_keys` adds hidden fields to search. Clicking a column heading
toggles ascending/descending sorting; numbers and currency sort by value, ISO dates by date.
Sorting keeps selection; filtering drops selections that are no longer visible.
Down moves from search to the results, Enter or double-click selects, and Escape cancels.
Double-clicking a heading does not select a record. Both scrollbars are available.

`RecordList` provides the same searchable/sortable table for specialized dialogs, such as
material certificates and tooling components, which retain their own validation and fields.
Part, Quote, PO, Traveler, and Invoice builders use the shared picker, as do Material Planner's
PO selection and Traveler's batch-line selection. Inspection's Select Part uses the same part
picker. OS file/date/database choosers and ordinary dropdowns are separate controls.

## Type-ahead record fields

`qms_common.search_field.SearchField` is an editable entry with non-modal record suggestions.
Pass a `StringVar` as `textvariable`, a `search(query)` callback returning `SearchResult(id,
label, value)` objects, and an `on_pick(result)` callback that reloads the record by its stable
ID using the same loader/validation as the Browse button. Returning `False` rejects a choice
(including cancelled discard prompts); otherwise the entry adopts its value, retaining any
canonical spelling supplied by the loader. `on_edit()` can invalidate staged relationships.
The widget exposes its controller as `.suggestions`.

- Search starts after a 150 ms typing pause. `matching_records` and the modal pickers share
  `record_matches`: case-insensitive contains matching of all space-separated words across
  the provided columns. Labels can include revision, customer, supplier and description.
- Up/Down navigates, Enter picks, clicking picks, and Escape dismisses. Typing keeps focus;
  suggestions do not take a modal grab. Focus loss/destruction dismisses and cancels timers.
- At most 50 suggestions are displayed, with an explicit match count/refine-search message.
  Full Browse/Open/Load buttons and native combobox dropdowns remain available.
- Editing clears the controller's selected identity. Callers must also invalidate staged
  model IDs/costs, or block actions against an unmatched lookup query; typing alone never
  selects a saved record. New customer names and other previously editable fields still
  accept manual input. Saved-part-required fields still require a selection.
- Lookup/selection failures are logged and shown, not treated as successful empty searches.
  Providers must retain existing role/status/availability filters and revalidate on selection.

`Suggestions(widget, variable, search, on_pick, on_edit=...)` attaches the same behavior to an
existing entry, combobox or spinbox. `searchable_combobox(combo, variable)` adapts ordinary
value lists, retaining the full dropdown, refresh callback and `<<ComboboxSelected>>` event.
Focus checks compare Tcl window paths so native dropdown selections do not require
Tkinter objects for the dropdown's internal windows or open type-ahead suggestions.
`RecordList.enable_typeahead(value_key)` adds suggestions that select the exact table row;
specialized certificate/component dialogs retain their explicit Use/Add actions.

Integrated fields include saved parts in the builders; customer names; quote/PO/invoice
lookups; Traveler's PO spinbox; inspection PO lines and certificate numbers; Master Schedule;
certificate and tooling selection lists; tooling catalog/assemblies and reusable profiles;
supplier/category choices; Crystal Ball parts; and Document Inbox filing targets.
Invoice actions reject unmatched lookup text and restore the current record numbers.
Traveler part changes require Preview Traveler before saving or printing a different part.

## Document storage

`qms_common.document_store` is the foundation for app-managed documents (ADR 0020). It has
no UI of its own. Use **Database > Document Management** in Qt or **Database > Document Folder...**
in the older Tk client to set up the folder.

- **Root:** `create_document_root` marks a folder with a hidden `.open-erp-root` file holding
  the database's root ID and creates the standard `100`–`900` folders.
  `locate_document_root` finds the root on this computer. It checks the remembered location
  first, then folders beside the database, then each drive and one level below it (e.g.
  `G:\My Drive\...`). Locations are remembered per computer in `document_roots.json`, beside
  `databases.json`.
- **Links:** `make_link` stores a root-relative POSIX path for files inside the root, and an
  absolute path otherwise. `resolve_link` rejects paths that escape the root.
- **Folder rules:** `customer_folder` (`CODE - Name`), `part_folder`, `revision_folder`
  (`REV x`/`NO REV`), `order_folder`, `release_folder`, `job_folder`, and the year folders for
  quotes, invoices, certificates, receipts and reports. Names are sanitized and capped at 64
  characters per folder.
- **Safe operations:** `ensure_folder` refuses paths over 259 characters. `copy_into_folder`
  copies through a temporary file, verifies a SHA-256 hash, and never overwrites. Identical
  files are reused; different ones get `-02`, `-03`.... `write_folder_tag`/`find_tagged_folder`
  locate moved folders, and tags are never replaced. `list_documents` skips `desktop.ini`,
  `~$` lock files, Google Drive temp folders and Open ERP housekeeping files.
  `safe_file_name` makes a name safe on every system (at most 120 characters, keeping the
  extension), and `publish_staged` moves a finished, hash-checked upload into a folder with the
  same reuse-or-number rule; `copy_into_folder` uses both. `MAX_DOCUMENT_BYTES` (500 MB) is the
  API's file limit.
- **Recycle area:** `move_to_recycle(root, relative, reason=, by=)` is this module's one
  exception to never deleting: it moves the file or folder to the root's hidden
  `.open-erp-recycle/<date>/<HHMMSS>-<id>/`, with a `.open-erp-recycle.json` record of its path,
  kind, reason, who and when, and returns the entry (`<date>/<HHMMSS>-<id>`). `purge_recycle`
  permanently removes days older than `RECYCLE_DAYS` (90). The API's file routes use both
  (ADR 0029).

- **Database setting:** the root ID and folder name are stored in `suite_metadata`
  (`document_root_id`/`document_root_name`) and travel in recovery snapshot manifests.
  `setup_document_root` creates and marks the folder, refusing a folder already marked unless
  `adopt_existing`. `locate_root_manually` points this computer at a moved or renamed root and
  marks an unmarked copy only on request. `current_document_root` returns the root on this
  computer, raising `DocumentRootNotConfigured`/`DocumentRootUnavailable`; callers should
  disable document actions and keep other work available.

## File fields and drag and drop

`qms_common.file_field.FileField` is an entry with a Browse button that also accepts a file
dragged in from File Explorer. It checks the file type against its Browse filter, shows "Not
found" when the stored file is missing, and, given a `root_provider`, stores files inside the
document root as root-relative links. `register_file_drop(widget, handler,
include_children=True)` makes a whole area a drop target and leaves any FileField inside it
alone. Drag and drop uses `tkinterdnd2`, loaded into the running Tk interpreter on first use.
The desktop package (`master-front-end`) installs it, not `qms-common`, so a server install
leaves it out.
If the package is missing or fails to load, or `OPEN_ERP_DISABLE_DRAG_AND_DROP=1` is set,
fields fall back to Browse only.

## Record folders

`qms_common.record_folders` links customers, part builds, purchase orders and jobs to their
folders under the document root through the shared `record_folders` table (record type, id,
root-relative path). `ensure_record_folder` creates and tags a folder on first use;
`locate_record_folder` resolves a stored link and, if the folder was moved, finds it again by
its `.open-erp-folder.json` tag and repairs the link. `move_record_folder` renames a folder
(never overwriting) and updates links of records stored inside it. The per-record path rules
live in each package's `folders.py`. `qms_common.folder_actions` provides the shared GUI
helpers: `open_record_folder` (Open Folder buttons, with friendly messages when the root is
not set up or unavailable) and `offer_folder_move` (asked after a save changes a record's
identifying fields). `planned_move` offers nothing when another folder already holds the
new name - for example an obsolete duplicate's - because a move never overwrites.
`record_folder_or_documents` gives a Save As starting folder that falls back to Documents.

## Documents

`qms_common.documents` copies files into a record folder (`add_documents`), choosing
DRAWINGS, PROGRAMS or INSPECTION PLAN by file type when those subfolders exist, and lists a
folder without system or sync files. `qms_common.document_window.DocumentsWindow` is the
builders' **Documents...** window: a tree of the record folder with Add Files, Open, Show in
Explorer, Open Folder and Refresh. Dropped files go into the suggested subfolder, or into the
folder row they were dropped on. `open_record_documents(parent, title, resolve, files)`
resolves the folder (creating it on first use) and opens the window. Sources are always
copied, never moved. `register_file_drop(..., with_position=True)` passes the drop's screen
position to the handler.

`qms_common.pdf_packet` provides the legacy Tk **Gather Documents** checklist; the shared PDF
combiner is in `qms_common.pdf_combine`. `master_qt.pdf_packet` groups the Qt invoice and traveler checklists by category.
Callers supply discovered PDFs; identical SHA-256 contents are collapsed into one row while
retaining all source paths for overwrite protection. Both clients combine checked PDFs using
PyMuPDF; the legacy checklist also offers source preview. Combining verifies the sources have not
changed and writes through a temporary file, so an unreadable PDF cannot replace an existing
packet with partial output. Combining never modifies the original PDFs. Job Traveler owns
the shared part/PO/job/quote discovery; Invoicing adds invoice and packing-label PDFs.

## Conventions

- `gui_helpers.center_window` centers popups over their owning top-level window, including
  when invoked from an embedded module frame. On Windows it keeps the popup within that
  window's monitor work area, not the primary monitor's bounds. Monitors below or left of
  the primary screen are supported. Explicit dialog sizes take precedence over requested
  content sizes. Theme window hooks apply the same placement to standard Tk input prompts.

- [ENTITY_KEYS.md](./ENTITY_KEYS.md) — the suite-wide standard for how every module identifies
  its core entities (UUID internal key + human-facing display key).

## Layout

- `src/qms_common/database.py` — registry, SQLite connection, shared base schema, backup, and
  module JSON export functions.
- `src/qms_common/database_picker.py` — database create/open/recent picker.
- `src/qms_common/document_store.py` — document root, folder rules, links and safe copying.
- `src/qms_common/record_folders.py`, `folder_actions.py` — record folder links and GUI actions.
- `src/qms_common/documents.py`, `document_window.py` — adding and browsing record documents.
- `src/qms_common/part_stock.py` — shelf stock counts shared by Crystal Ball and Job Builder.
- `src/qms_common/pdf_packet.py` — legacy Tk PDF checklist dialog.
- `src/qms_common/pdf_combine.py` — unique PDF list and atomic combined-document output (no toolkit).
- `src/qms_common/measurement_accessory.py`, `measurement_modules/` — the optional capture-provider
  contract, and the host that installs and runs measurement modules as separate helper programs
  (public protocol: `PROTOCOL.md` in the Open-ERP-Module-SDK repository). The modules window
  maps the active palette to the SDK's 16 theme roles on each Open Setup. It supplies the
  optional `theme` keyword to `ModuleManager.open_setup`; callers that omit it retain the
  equipment-only request. The manager remains GUI-independent and needs no SDK dependency.
  Theme changes reach an existing module when setup is reopened, not through live notifications.
- `tests/` — tests for database setup, selection registry, integrity-checked snapshots, and
  readable exports.
