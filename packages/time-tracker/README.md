# Time Tracker

Open **Business Operations > Time Tracker**. Choose an employee (including inactive
employees for historical entries). When the database uses employee-number sign-in,
the employee box is locked to the person who signed in unless they have Users &
Permissions access (`TimeTrackerFrame(parent, employee_id=...)`). The Sunday-first monthly calendar shows daily
hours and Sunday-Saturday week totals. Adjacent-month days count toward week totals,
but not the month's total. An asterisk marks today. Each week total and the selected
day show the week number for tracking weekly pay: weeks run Sunday-Saturday and week 1
is the week containing January 1 (Excel `WEEKNUM`/Outlook style). The week spanning
New Year is week 1 of the new year, shown as e.g. "Week 1 (2027)" on the December
calendar. Material Planner's weekly plan names use ISO (Monday-start) weeks instead.

Select a day, then **New Session**. Enter start and end dates (`YYYY-MM-DD`) and use
the Clock-style hour/minute/AM-PM controls: type values, click arrows, or use Up/Down.
Arrows change one column independently, wrapping hours 1-12 or minutes 00-59;
AM/PM changes separately. Save one session per uninterrupted work period. Add
another session whenever you return to work. Notes are optional.

For overnight work, explicitly change the end date. Hours are split at midnight
into the dates actually worked, including across week/month/year boundaries.
Overlaps for the same employee are rejected; adjacent sessions (end equals next
start) are allowed. Other employees may work at the same time. Start/end must be
valid, minute-precision dates/times, with end after start (years 2 through 9998).
Totals are exact hours/minutes, with no payroll rounding, break deductions,
overtime, pay calculations or job links. Times are local wall-clock time with no
automatic timezone/daylight-saving conversion.

Select a session and **Open Selected** (or double-click) to edit the entire session.
**Delete Selected** asks before permanently removing it; deleting an overnight
session removes its hours from every affected day. **Refresh** reloads employees
and saved sessions without discarding entry edits. Unsaved changes are guarded when
changing employee/date or starting/opening/deleting a session. Invalid/incomplete
entries participate in the shell's session timeout draft recovery.

Sessions are stored in `work_sessions`, linked to employee UUIDs, and included in
readable `time_tracker.json` recovery exports. Old snapshots without this module
restore with an empty tracker. The database also enforces overlap prevention (SQLite and
PostgreSQL), including concurrent writes and recovery. There are no restricted access permissions or
payroll approval/audit workflows.

In API mode (the default; `OPEN_ERP_API=0` turns it off), the employee list and session
list/open/save/delete go through the API (`RemoteEmployeeStore`, `RemoteSessionStore`); the
employee list carries only names, numbers and active status. The own-time-only lock is still
applied by this screen; the API does not yet check who is asking.
