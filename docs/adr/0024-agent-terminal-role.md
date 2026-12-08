# ADR 0024: Agent Terminal role for shared shop-floor Edgar use

**Status:** Proposed - not implemented; build after the shop server and the PostgreSQL backend
(ADR 0023) are in production
**Date:** 2026-12-08

## Context

Open ERP's built-in roles (Admin, Office and Shop Floor in
`packages/master-front-end/src/master_front_end/access.py`) all assume a person works the screens.
A role is one set of permissions: module ids plus `master_schedule_full` and `access_admin`.
Sign-in is by employee number and is a convenience guard, not security.

The Agent API (`packages/master-schedule/src/master_schedule/agent_api.py`) lets one paired
assistant (Edgar) read data and request UI actions from a running Open ERP window. Today:

- Edgar's reach is exactly the signed-in person's permissions; every query checks
  `Access.module_allowed`.
- The Database menu offers Agent API and Start Assistant to anyone who can open Master Schedule,
  which includes the Shop Floor role. There is no separate permission for using Edgar.
- The API listens on `127.0.0.1` only, supports local SQLite databases only, and is documented for
  training databases, not live data.
- Writes are limited: a Part Builder step edit is only proposed and the person saves it in Part
  Builder, but adding PO lines to the weekly Material Planner plan saves directly after approval
  in Edgar's chat.
- Session timeout stops the API, but Open ERP does not keep the Edgar process it launched, so
  Edgar's window and chat stay open for the next person at a shared computer.

The shop wants a shared terminal (planned on the Linux shop server) where floor employees can ask
Edgar questions such as a part's cut length, use Edgar to pass messages to other users, and
request changes that a supervisor approves before they are made. With today's model that does not
work: the Shop Floor role has no Part Builder permission, so Edgar cannot read bar or plate stock
sizing for a floor employee. Open ERP also has no message, change-request or approval records, and
no way to say who approves what; employees have only a free-text department.

## Decision

**A new built-in Agent Terminal role.** Its screens match Shop Floor (Master Schedule Calendar
and Board, Inspection, Job Traveler, Time Tracker). Employees sign in with their own employee
number, so questions, messages and requests are attributed to them.

**Roles gain a separate Edgar data scope.** Each role keeps its screen permissions and adds an
"Edgar may read" list. For existing roles the list equals the screen permissions, so nothing
changes for them. For Agent Terminal it adds production data such as Part Builder steps and
bar/plate stock sizing (cut length), still without prices, charges, costs, billing, pay or
contact details. Anything Edgar can read, the person at the terminal can learn by asking, so the
list is chosen as "what floor employees may know". The Agent API enforces the list; Edgar's
instructions are not relied on to hide data.

**A Use Edgar permission.** The Agent API and Start Assistant menu items require it instead of
Master Schedule access. To preserve current behavior, existing roles that can open Master
Schedule receive it when the schema is upgraded.

**Changes are requests, never direct writes from the terminal.** In the Agent Terminal role, Edgar
cannot save anything, including the Material Planner plan. It files a change request: who asked,
the record, the current and proposed values, and the reason. Open ERP stores the request and
routes it to an approver. The approver reviews it signed in on their own computer, in the normal
editor (like today's build-step proposals), so the editor's validation and edit-version conflict
checks still apply. Approvals and rejections record the approver and time, and the requester is
told the outcome. An approver must hold the permission to edit that record.

**Messages between users.** A message store in the database holds sender, recipient, text,
related record, and sent/read times. Edgar may draft and send a message for the signed-in person,
and it is always shown as "sent by Edgar for <name>". Recipients see messages and pending
approvals in Open ERP.

**Shared-terminal sessions.** Open ERP keeps the Edgar process it starts. On session timeout,
closing Open ERP or signing out, it stops the Agent API, closes Edgar, and Edgar discards its
chat. Terminal conversations are not saved to disk; the request and message records are the
lasting trail.

## Prerequisites

- The PostgreSQL backend (ADR 0023) in production. Messages and approvals on a Drive-synced SQLite
  file would arrive late or be lost in a rollback.
- Agent API support for PostgreSQL and a review of the API for live data, replacing its
  training-database-only limit.
- Linux support for launching Edgar (the launcher accepts only `.exe`, `.cmd` and `.bat`) and for
  the other Windows-only actions the terminal uses.

## Consequences

- Access checks gain a second question: what the person may open versus what Edgar may read for
  them. Agent API queries use the Edgar scope; screens keep using the role's permissions.
- New tables for change requests, approvals and messages; the request and approval records are
  also the audit trail.
- Edgar needs tools to file requests, check their status and send messages, and must stop
  offering direct saves when the API reports the Agent Terminal role.
- Employee-number sign-in means anyone who knows a coworker's number can make requests in that
  person's name at the terminal. Approvals happen at the approver's own computer, which limits
  the harm, but requests and messages are only as trustworthy as sign-in.

## Open questions

- Exactly which data Edgar may read for floor employees (cut length and routing are agreed; for
  example, drawings, inspection results, schedule dates, quantities).
- How approvers are chosen: per module, per department, or a named supervisor per employee.
- Whether approvers are also notified outside Open ERP (for example email or text from the
  server).
- Whether a supervisor may approve at the terminal after signing in there, or only from their own
  computer.
- Whether terminal sign-in should require a PIN in addition to the employee number.
