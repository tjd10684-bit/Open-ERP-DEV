# Open ERP Qt client migration

Incremental PySide6/Qt Widgets replacement for the desktop client, developed on
`feature/qt-client-rework`. The existing Tk application remains the production client.
This is not a release-ready replacement.

## Run from source

Use an existing Open ERP development environment with the repository's dependencies and
PySide6 installed. If PySide6 is missing, install it in that environment:

```powershell
python -m pip install "PySide6>=6.8"
```

From the repository root, with the environment activated:

```powershell
.\packages\master-qt\run.ps1
```

The launcher places this checkout's package and library sources on `PYTHONPATH` for the
child process. It works in an isolated worktree without redirecting editable installs
from another checkout. To select a Python interpreter explicitly:

```powershell
.\packages\master-qt\run.ps1 -Python "C:\path\to\venv\Scripts\python.exe"
```

For an offline layout preview:

```powershell
.\packages\master-qt\run.ps1 -Layout
```

An installed package also provides `open-erp-qt` and `python -m master_qt`.

## Current screens

- **Shell:** existing module groups and access rules, lazy pages, Back/Forward navigation.
- **Appearance:** Light/Dark selector; dark by default. The Qt preference is stored separately
  from Tk using `QSettings("OpenERP", "QtClient")`. Both use the existing shared color palettes.
- **Workspace chooser:** local existing SQLite files and employee-number access, or private
  HTTPS server username/password sign-in. Reuses Tk's local preparation, saved workspace list,
  verified server profiles, and business-role mapping.
- **Part Builder:** familiar header/drawings, ordered operations, additional expenses, and
  computed build costs. Open saved parts through the API; include obsolete parts optionally.
- **Quote Builder:** customer/quote header, part snapshot, quantity-tier pricing/margins,
  and saved quote lines, including overrides and No Quote reasons. Uses saved cost snapshots,
  not current Part Builder costs, and the API's rounding settings.
- **Record pickers:** search across columns, click headings to sort, drag headings to reorder.
  Automatic row numbers are hidden. Column order resets when the picker is reopened.

Everything is read-only at this stage. Editing, saving, printing/report generation, documents,
follow-up/settings dialogs, assembly comparison/breakdown, and quantity preview are not migrated.
Unimplemented actions are disabled; other modules show explicit placeholders.

## Connection limits and safety

Local startup uses the same preparation routine as Tk, which can upgrade schemas and refresh
workspace data. Read-only module screens do **not** mean read-only startup. Use a disposable
training copy for migration evaluation. No new API routes or database schemas are introduced.

Out-of-date or possibly already-open local copies are refused; Tk's override dialogs are not
migrated. Workspace creation, recovery, and server setup/admin screens remain in the Tk client.
The Qt client does not start measurement modules.

Server sign-in uses the existing HTTPS checks, workspace identity validation, and server-issued
role. Passwords are cleared from the dialog on submission and are not saved in profiles.
Server sessions are checked periodically and close on inactivity, access changes, or a failed
session check. Sign Out closes the client and revokes the remote session.

The current private-server pilot permits Schedule/Calendar/Board workflows only. Qt does not
bypass those restrictions: Part Builder and Quote Builder API reads may be refused on that host.
Evaluate these two screens using the local loopback API for now. Treat broader server support
as a recorded gap, not a reason to change the API during screen migration.

## Tests

From the repository root, use this checkout's sources and your development interpreter:

```powershell
$sources = Get-ChildItem .\packages, .\libs -Directory |
    ForEach-Object { Join-Path $_.FullName "src" } |
    Where-Object { Test-Path $_ -PathType Container }
$env:PYTHONPATH = $sources -join [IO.Path]::PathSeparator
python -m pytest .\packages\master-qt\tests -q
```

Tests use offscreen Qt, disposable data, and real local API reads. They cover navigation/access,
themes, workspace helpers, read-only Part/Quote loading, picker selection, and narrow layouts.

## Resume

Continue replacing screens incrementally using existing API contracts and local helpers.
Record gaps and defer enhancements; stop for gaps that block critical existing workflows.
Before cutover, prove measurement capture, workflow parity, session handling, packaging,
and all deferred actions. No Tk/Qt embedding or production cutover is attempted yet.
