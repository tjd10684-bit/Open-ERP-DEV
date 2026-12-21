"""SQLite access for Master Schedule.

Master Schedule reads PO Builder, Job Builder, Invoice Builder and Quote Builder tables, and
owns ``master_schedule_line_notes`` and the independent ``shop_board_*`` planning/progress tables. Closing a line
and marking an invoice paid write through the owning modules' stores so every module sees them.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Collection
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta, timezone

from customer_registry.persistence import ensure_schema as ensure_customer_schema
from invoicing.persistence import ensure_schema as ensure_invoice_schema
from job_traveler.persistence import ensure_schema as ensure_job_schema
from job_traveler.po_review import out_of_sync_lines
from po_builder.persistence import PurchaseOrderStore, cancellation_states
from qms_common.database import (
    DatabaseError,
    Connection,
    StaleRecordError,
    database_backend,
    initialize_database,
    open_connection,
    record_schema_version,
    run_script,
    schema_setup,
    begin_write,
    table_exists,
)
from quote_builder.persistence import ensure_schema as ensure_quote_schema

from .schedule_model import (
    MANUAL_STATUSES, PAID_AUTO_CLOSE_DAYS, InvoiceRef, ScheduleRow, due_to_auto_close, local_day,
    manual_status_choices,
)
from .board_schema import ensure_board_schema, migrate_board_stages

# Board history actions. A reopening restarts the Paid auto-close count, so keep this text stable.
LINE_REOPENED = "Line reopened"
AUTO_CLOSED = "Closed automatically"


def ensure_schema(connection: sqlite3.Connection) -> None:
    _ensure_tables(connection)
    # Not gated: a not-yet-updated client on another PC can still write the old column names.
    migrate_board_stages(connection)


@schema_setup
def _ensure_tables(connection: sqlite3.Connection) -> None:
    initialize_database(connection)
    ensure_quote_schema(connection)
    ensure_job_schema(connection)
    ensure_invoice_schema(connection)
    ensure_board_schema(connection)
    run_script(
        connection,
        """
        -- Keyed by PO line id without REFERENCES: PO Builder rewrites its line rows on every
        -- save (keeping their ids), so a hard FK would break or cascade-delete these notes.
        CREATE TABLE IF NOT EXISTS master_schedule_line_notes (
            purchase_order_line_item_id TEXT PRIMARY KEY,
            manual_status TEXT NOT NULL DEFAULT '',
            comment TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );
        """
    )
    version_row = connection.execute(
        "SELECT version FROM schema_migrations WHERE module = 'master_schedule'"
    ).fetchone()
    if version_row is None or version_row[0] < 2:
        # v2 added the BLANKET status. The workbook import had only tagged blanket balance
        # lines by comment; mark them once (later manual changes are left alone).
        connection.execute(
            "UPDATE master_schedule_line_notes SET manual_status = 'BLANKET', updated_at = ?"
            " WHERE manual_status = '' AND comment LIKE 'Blanket balance%'",
            (datetime.now(timezone.utc).isoformat(),),
        )
    record_schema_version(connection, "master_schedule", 6)


@contextmanager
def board_connection(*, write: bool = False, before_commit: Callable[[Connection], None] | None = None):
    try:
        with open_connection() as connection:
            ensure_schema(connection)
            connection.commit()
            if write:
                begin_write(connection)
            else:
                connection.execute("BEGIN")
            yield connection
            if before_commit is not None:
                before_commit(connection)
    except sqlite3.Error as error:
        raise DatabaseError(f"Could not access shop board: {error}") from error


@contextmanager
def schedule_write_connection(
    before_commit: Callable[[Connection], None] | None = None, *, prepare_postgresql: bool = False,
):
    with open_connection() as connection:
        if database_backend() != "postgresql" or prepare_postgresql:
            ensure_schema(connection)
            connection.commit()
        begin_write(connection)
        yield connection
        if before_commit is not None:
            before_commit(connection)


def component_schedule_rows(
    connection: sqlite3.Connection, root_rows: list[ScheduleRow], *, include_comments: bool = True,
) -> list[ScheduleRow]:
    roots = {row.line_id: row for row in root_rows if row.has_job and not row.is_component_job
             and not row.is_blanket_balance}
    line_ids = list(roots)
    if not line_ids:
        return []
    result: list[ScheduleRow] = []
    root_jobs: dict[str, list[str]] = {}
    for start in range(0, len(line_ids), 400):
        batch = line_ids[start:start + 400]
        placeholders = ",".join("?" for _ in batch)
        records = connection.execute(
            f"""WITH RECURSIVE descendants(root_line_id,root_job_id,job_id) AS (
                    SELECT purchase_order_line_item_id,id,id FROM jobs
                    WHERE purchase_order_line_item_id IN ({placeholders})
                    UNION
                    SELECT d.root_line_id,d.root_job_id,child.id
                    FROM descendants d JOIN jobs child ON child.parent_job_id=d.job_id
                ), progress AS (
                    SELECT c.line_id,c.location,COUNT(s.position) AS steps,
                           COALESCE(SUM(CASE WHEN s.completed=0 THEN 1 ELSE 0 END),0) AS unfinished
                    FROM shop_board_cards c LEFT JOIN shop_board_steps s ON s.line_id=c.line_id
                    GROUP BY c.line_id,c.location
                )
                SELECT child.*,d.root_line_id,d.root_job_id,parent.part_number AS parent_part_number,
                       {"note.comment" if include_comments else "''"} AS comment,
                       progress.location,progress.steps,progress.unfinished
                FROM descendants d JOIN jobs child ON child.id=d.job_id
                LEFT JOIN jobs parent ON parent.id=child.parent_job_id
                LEFT JOIN master_schedule_line_notes note ON note.purchase_order_line_item_id=child.id
                LEFT JOIN progress ON progress.line_id=child.id
                ORDER BY d.root_line_id,LOWER(child.part_number),child.id""",
            batch,
        )
        for item in records:
            root = roots[item["root_line_id"]]
            if item["id"] == item["root_job_id"]:
                root_jobs.setdefault(root.line_id, []).append(item["id"])
                continue
            if item["purchase_order_line_item_id"]:
                continue
            result.append(ScheduleRow(
                line_id=item["id"], purchase_order_id=root.purchase_order_id,
                po_number=root.po_number, customer=root.customer,
                part_number=item["part_number"], revision=item["revision"], quantity=item["quantity"],
                due_date=item["due_date"], has_job=True, closed=root.closed, order_type=root.order_type,
                blanket_order_id=root.blanket_order_id, blanket_po_number=root.blanket_po_number,
                release_number=root.release_number, line_number=root.line_number,
                job_count=1,
                is_component_job=True, job_id=item["id"], parent_job_id=item["parent_job_id"],
                root_line_id=root.line_id, assembly_part_number=root.part_number,
                parent_part_number=item["parent_part_number"] or "",
                part_build_id=item["part_build_id"] or "", job_status=item["status"],
                traveler_out_of_sync=root.traveler_out_of_sync, cancellation_state=root.cancellation_state,
                comment=item["comment"] or "", board_location=item["location"] or "",
                board_has_steps=bool(item["steps"]), board_unfinished=bool(item["unfinished"]),
            ))
    for line_id, identities in root_jobs.items():
        roots[line_id].job_id = identities[0] if len(identities) == 1 else ""
    readiness = {
        row["ancestor_id"]: row for row in connection.execute(
            """WITH RECURSIVE descendants(ancestor_id,id) AS (
                   SELECT id,id FROM jobs
                   UNION SELECT d.ancestor_id,child.id FROM descendants d
                   JOIN jobs child ON child.parent_job_id=d.id
               ), receipts AS (
                   SELECT parent_job_id,COUNT(*) AS total,SUM(received) AS ready
                   FROM job_purchased_component_requirements GROUP BY parent_job_id
               )
               SELECT d.ancestor_id,
                      SUM(CASE WHEN d.id!=d.ancestor_id THEN 1 ELSE 0 END)
                          + SUM(COALESCE(r.total,0)) AS total,
                      SUM(CASE WHEN d.id!=d.ancestor_id AND LOWER(j.status)='complete' THEN 1 ELSE 0 END)
                          + SUM(COALESCE(r.ready,0)) AS ready
               FROM descendants d JOIN jobs j ON j.id=d.id
               LEFT JOIN receipts r ON r.parent_job_id=d.id GROUP BY d.ancestor_id"""
        )
    }
    for row in [*roots.values(), *result]:
        if row.job_id in readiness:
            row.component_count = readiness[row.job_id]["total"]
            row.components_ready = readiness[row.job_id]["ready"]
    return result


class ScheduleStore:
    @staticmethod
    def load_rows(
        include_closed: bool = False, *, connection: sqlite3.Connection | None = None,
        include_components: bool = False, prepare: bool = True, include_financials: bool = True,
        include_comments: bool = True, include_traveler_sync: bool = True,
        include_invoice_quantities: bool = False, purchase_order_ids: Collection[str] | None = None,
    ) -> list[ScheduleRow]:
        """Financial callers get PO lines only; production views opt into internal jobs.

        ``prepare=False`` is for callers that supply a read-only connection to a database
        already prepared by Open ERP. It deliberately skips schema setup and migrations.
        ``include_financials=False`` avoids reading prices, quotes, customer terms, or invoices.
        ``include_comments=False`` and ``include_traveler_sync=False`` avoid unrelated note and
        traveler/build comparison data.
        ``include_invoice_quantities=True`` reads invoiced quantities and blanket closeouts without
        invoice amounts when financial details are disabled.
        ``purchase_order_ids`` limits the result to those orders' lines. Whole orders are read so
        blanket release allocation stays the same as in a full load.
        """
        order_ids = None if purchase_order_ids is None else list(dict.fromkeys(purchase_order_ids))
        if order_ids == []:
            return []
        order_filter = "" if order_ids is None else f"WHERE li.purchase_order_id IN ({','.join('?' * len(order_ids))})"
        with nullcontext(connection) if connection is not None else open_connection() as connection:
            if prepare:
                ensure_schema(connection)
                ensure_customer_schema(connection)
            financial_columns = """
                       li.unit_price,
                       (SELECT qli.price_each FROM quote_line_items qli
                        JOIN quotes q ON q.id=qli.quote_id
                        WHERE (LOWER(q.customer)=LOWER(TRIM(po.customer)) OR q.customer_id=po.customer_id)
                          AND LOWER(qli.part_number)=LOWER(TRIM(li.part_number))
                          AND LOWER(qli.revision)=LOWER(TRIM(li.revision))
                          AND qli.quantity=li.quantity
                          AND qli.price_each > 0
                        ORDER BY q.updated_at DESC LIMIT 1) AS quoted_price,
                       COALESCE(
                           (SELECT c.default_terms FROM customers c WHERE c.id=po.customer_id),
                           (SELECT c.default_terms FROM customers c
                            WHERE TRIM(po.customer)<>'' AND LOWER(c.name)=LOWER(TRIM(po.customer))
                            ORDER BY c.updated_at DESC LIMIT 1)
                       ) AS customer_terms,
            """ if include_financials else ""
            line_rows = connection.execute(
                f"""
                SELECT li.id, li.purchase_order_id, li.position, li.part_number, li.revision, li.quantity, li.part_build_id,
                       li.due_date, {financial_columns}
                       po.po_number, po.customer, po.order_type, po.blanket_order_id, po.release_number,
                       parent.po_number AS blanket_po_number
                FROM purchase_order_line_items li
                JOIN purchase_orders po ON po.id = li.purchase_order_id
                LEFT JOIN purchase_orders parent ON parent.id=po.blanket_order_id
                {order_filter}
                ORDER BY po.id, li.position
                """,
                tuple(order_ids or ()),
            ).fetchall()
            closed_ids = {
                row[0]
                for row in connection.execute(
                    "SELECT purchase_order_line_item_id FROM purchase_order_line_closures"
                )
            }
            cancellations = cancellation_states(connection)
            jobs_by_line: dict[str, list[str]] = {}
            for job in connection.execute(
                "SELECT id,purchase_order_line_item_id FROM jobs WHERE purchase_order_line_item_id != ''"
            ):
                jobs_by_line.setdefault(job["purchase_order_line_item_id"], []).append(job["id"])
            mismatch_ids = out_of_sync_lines(connection) if include_traveler_sync else set()
            note_fields = "purchase_order_line_item_id, manual_status, comment" if include_comments else (
                "purchase_order_line_item_id, manual_status"
            )
            notes = {
                row["purchase_order_line_item_id"]: row
                for row in connection.execute(f"SELECT {note_fields} FROM master_schedule_line_notes")
            }
            progress = {row["line_id"]: row for row in connection.execute(
                """SELECT c.line_id,c.location,COUNT(s.position) AS steps,
                   COALESCE(SUM(CASE WHEN s.completed=0 THEN 1 ELSE 0 END),0) AS unfinished
                   FROM shop_board_cards c LEFT JOIN shop_board_steps s ON s.line_id=c.line_id
                   GROUP BY c.line_id,c.location"""
            )}
            invoices_by_line: dict[str, list[InvoiceRef]] = {}
            invoice_quantities: dict[str, int] = {}
            if include_financials:
                for row in connection.execute(
                    """
                    SELECT il.purchase_order_line_item_id, il.quantity_invoiced, il.price_each,
                           i.id, i.invoice_number, i.date, i.terms, i.paid_date
                    FROM invoice_line_items il
                    JOIN invoices i ON i.id = il.invoice_id
                    JOIN purchase_order_line_items pl ON pl.id=il.purchase_order_line_item_id
                        AND pl.purchase_order_id=i.purchase_order_id
                    WHERE il.purchase_order_line_item_id != ''
                    """
                ):
                    invoices_by_line.setdefault(row["purchase_order_line_item_id"], []).append(
                        InvoiceRef(
                            invoice_id=row["id"],
                            invoice_number=row["invoice_number"],
                            date=row["date"],
                            terms=row["terms"],
                            paid_date=row["paid_date"] or "",
                            quantity=int(row["quantity_invoiced"]),
                            price_each=float(row["price_each"]),
                        )
                    )
            elif include_invoice_quantities:
                for row in connection.execute(
                    """
                    SELECT il.purchase_order_line_item_id, SUM(il.quantity_invoiced) AS quantity
                    FROM invoice_line_items il
                    JOIN invoices i ON i.id = il.invoice_id
                    JOIN purchase_order_line_items pl ON pl.id=il.purchase_order_line_item_id
                        AND pl.purchase_order_id=i.purchase_order_id
                    WHERE il.purchase_order_line_item_id != ''
                    GROUP BY il.purchase_order_line_item_id
                    """
                ):
                    invoice_quantities[row["purchase_order_line_item_id"]] = int(row["quantity"])
            # Read-only callers may open a database written before closeout invoices existed.
            closed_out_orders = {
                row[0] for row in connection.execute(
                    """SELECT DISTINCT i.purchase_order_id FROM invoices i
                       JOIN blanket_closeout_rows r ON r.invoice_id=i.id"""
                )
            } if (
                (include_financials or include_invoice_quantities)
                and table_exists(connection, "invoices")
                and table_exists(connection, "blanket_closeout_rows")
            ) else set()

            rows: list[ScheduleRow] = []
            released_by_part = {}
            for row in connection.execute(
                """SELECT p.blanket_order_id,LOWER(TRIM(l.part_number)) AS part_number,
                          LOWER(TRIM(l.revision)) AS revision,SUM(l.quantity) AS quantity
                FROM purchase_orders p JOIN purchase_order_line_items l ON l.purchase_order_id=p.id
                WHERE p.order_type='Release' GROUP BY p.blanket_order_id,
                LOWER(TRIM(l.part_number)),LOWER(TRIM(l.revision))"""
            ):
                key = (row["blanket_order_id"], row["part_number"].strip().casefold(),
                       row["revision"].strip().casefold())
                released_by_part[key] = released_by_part.get(key, 0) + row["quantity"]
            allocated_releases = {}
            for line in line_rows:
                closed = line["id"] in closed_ids
                if closed and not include_closed:
                    continue
                note = notes.get(line["id"])
                invoices = invoices_by_line.get(line["id"], [])
                key = (line["purchase_order_id"], line["part_number"].strip().casefold(),
                       line["revision"].strip().casefold())
                released = 0
                if line["order_type"] == "Blanket":
                    available = released_by_part.get(key, 0) - allocated_releases.get(key, 0)
                    released = min(line["quantity"], max(available, 0))
                    allocated_releases[key] = allocated_releases.get(key, 0) + released
                rows.append(
                    ScheduleRow(
                        line_id=line["id"],
                        line_number=line["position"] + 1,
                        job_count=len(jobs_by_line.get(line["id"], [])),
                        purchase_order_id=line["purchase_order_id"],
                        po_number=line["po_number"],
                        customer=line["customer"],
                        part_number=line["part_number"],
                        revision=line["revision"],
                        quantity=int(line["quantity"]),
                        due_date=line["due_date"],
                        has_job=line["id"] in jobs_by_line,
                        job_id=jobs_by_line[line["id"]][0] if len(jobs_by_line.get(line["id"], [])) == 1 else "",
                        part_build_id=line["part_build_id"] or "",
                        traveler_out_of_sync=line["id"] in mismatch_ids,
                        manual_status=note["manual_status"] if note else "",
                        comment=note["comment"] if include_comments and note else "",
                        closed=closed,
                        cancellation_state=cancellations.get(line["id"], ""),
                        po_unit_price=line["unit_price"] if include_financials else None,
                        quoted_price=None if not include_financials or invoices or line["unit_price"] is not None else (
                            None if line["quoted_price"] is None else float(line["quoted_price"])
                        ),
                        invoices=invoices,
                        invoiced_quantity=invoice_quantities.get(line["id"], 0)
                        if include_invoice_quantities and not include_financials else None,
                        order_type=line["order_type"],
                        blanket_order_id=line["blanket_order_id"] or "",
                        blanket_po_number=line["blanket_po_number"] or "",
                        released_quantity=released,
                        release_number=line["release_number"],
                        blanket_closed_out=line["purchase_order_id"] in closed_out_orders,
                        terms=(line["customer_terms"] or "") if include_financials else "",
                        board_location=progress[line["id"]]["location"] if line["id"] in progress else "",
                        board_has_steps=bool(progress[line["id"]]["steps"]) if line["id"] in progress else False,
                        board_unfinished=bool(progress[line["id"]]["unfinished"]) if line["id"] in progress else True,
                    )
                )
            if include_components:
                rows.extend(component_schedule_rows(connection, rows, include_comments=include_comments))
        return rows

    @staticmethod
    def set_manual_status(
        line_id: str, manual_status: str, *, expected: str | None = None,
        before_commit: Callable[[Connection], None] | None = None,
    ) -> None:
        """Set a manual status (one of ``MANUAL_STATUSES``) or ``""`` to go back to automatic."""
        if manual_status and manual_status not in MANUAL_STATUSES:
            raise ValueError(f"{manual_status!r} can't be set by hand.")
        with schedule_write_connection(before_commit) as connection:
            row = connection.execute(
                """SELECT po.order_type, COALESCE(n.manual_status, '') AS manual_status,
                          EXISTS (SELECT 1 FROM invoice_line_items il JOIN invoices i ON i.id=il.invoice_id
                                  WHERE il.purchase_order_line_item_id=li.id AND i.purchase_order_id=po.id) AS invoiced
                   FROM purchase_order_line_items li JOIN purchase_orders po ON po.id=li.purchase_order_id
                   LEFT JOIN master_schedule_line_notes n ON n.purchase_order_line_item_id=li.id
                   LEFT JOIN purchase_order_line_closures c ON c.purchase_order_line_item_id=li.id
                   WHERE li.id=? AND c.purchase_order_line_item_id IS NULL""",
                (line_id,),
            ).fetchone()
            if row is None or (expected is not None and row["manual_status"] != expected):
                raise StaleRecordError("This line changed or is no longer open. Refresh the schedule.")
            if line_id in cancellation_states(connection, line_id):
                raise StaleRecordError("This line is on cancellation hold or has been cancelled. Refresh the schedule.")
            if manual_status not in manual_status_choices(row["order_type"], invoiced=bool(row["invoiced"])):
                raise ValueError("Only open, uninvoiced Standard lines can be a manual blanket balance.")
            _upsert_note(connection, line_id, "manual_status", manual_status)

    @staticmethod
    def set_comment(
        line_id: str, comment: str, *, before_commit: Callable[[Connection], None] | None = None,
    ) -> None:
        with schedule_write_connection(before_commit, prepare_postgresql=True) as connection:
            _upsert_note(connection, line_id, "comment", comment.strip())

    @staticmethod
    def set_line_closed(line_id: str, closed: bool) -> None:
        if closed:
            PurchaseOrderStore.set_line_closed(line_id, True)
            return
        with schedule_write_connection() as connection:
            if PurchaseOrderStore.reopen_line(connection, line_id):
                _record_line_events(connection, [line_id], LINE_REOPENED, _REOPEN_DETAIL)

    @staticmethod
    def close_confirmed_lines(
        line_ids: list[str], *, before_commit: Callable[[Connection], None] | None = None,
    ) -> None:
        """Close only the confirmed set; a stale selection must be reviewed again."""
        if not line_ids:
            raise ValueError("Select at least one line to close.")
        with schedule_write_connection(before_commit) as connection:
            rows = ScheduleStore.load_rows(
                connection=connection, prepare=database_backend() != "postgresql", include_traveler_sync=False,
            )
            eligible = {row.line_id for row in rows if row.can_close}
            if not eligible.issuperset(line_ids):
                raise StaleRecordError("A confirmed line is no longer open, delivered and paid. "
                                       "No lines were closed. Refresh the schedule and review the selection.")
            PurchaseOrderStore.close_lines(connection, line_ids)

    @staticmethod
    def reopen_confirmed_line(
        line_id: str, *, before_commit: Callable[[Connection], None] | None = None,
    ) -> None:
        with schedule_write_connection(before_commit) as connection:
            exists = connection.execute(
                "SELECT 1 FROM purchase_order_line_items WHERE id = ?", (line_id,),
            ).fetchone()
            if not exists or not PurchaseOrderStore.reopen_line(connection, line_id):
                raise StaleRecordError("This line is no longer closed or was removed. Refresh the schedule.")
            _record_line_events(connection, [line_id], LINE_REOPENED, _REOPEN_DETAIL)

    @staticmethod
    def paid_lines_to_close(today: date, *, connection: Connection | None = None) -> list[str]:
        """Open lines that have been in the board's Paid view for ``PAID_AUTO_CLOSE_DAYS`` by ``today``."""
        own = connection is None
        with open_connection() if own else nullcontext(connection) as connection:
            if own and database_backend() != "postgresql":
                ensure_schema(connection)
                ensure_customer_schema(connection)
            # Every Paid date is on or after the move to Delivered and the last reopening, so lines
            # whose card moved or reopened too recently are skipped before the full row load.
            cutoff = today - timedelta(days=PAID_AUTO_CLOSE_DAYS)
            cards = {record["line_id"]: (record["purchase_order_id"], record["updated_at"])
                     for record in connection.execute(
                         """SELECT c.line_id, c.updated_at, li.purchase_order_id
                            FROM shop_board_cards c
                            JOIN purchase_order_line_items li ON li.id=c.line_id
                            LEFT JOIN purchase_order_line_closures x ON x.purchase_order_line_item_id=c.line_id
                            WHERE c.location='Delivered' AND x.purchase_order_line_item_id IS NULL""")}
            reopened: dict[str, list[str]] = {}
            for record in connection.execute(
                "SELECT line_id, happened_at FROM shop_board_events WHERE action=?", (LINE_REOPENED,),
            ):
                if record["line_id"] in cards:
                    reopened.setdefault(record["line_id"], []).append(record["happened_at"])
            candidates = {
                line_id: (delivered_at, reopened.get(line_id, []))
                for line_id, (_order_id, delivered_at) in cards.items()
                if all(day is not None and day <= cutoff for day in map(
                    local_day, (delivered_at, *reopened.get(line_id, [])),
                ))
            }
            if not candidates:
                return []
            rows = ScheduleStore.load_rows(
                connection=connection, prepare=False, include_comments=False, include_traveler_sync=False,
                purchase_order_ids={cards[line_id][0] for line_id in candidates},
            )
        return [row.line_id for row in rows
                if row.line_id in candidates and due_to_auto_close(row, *candidates[row.line_id], today)]

    @staticmethod
    def auto_close_paid_lines(
        today: date | None = None, *,
        audit: Callable[[list[str]], Callable[[Connection], None]] | None = None,
    ) -> list[str]:
        """Close every line ``paid_lines_to_close`` finds and return their ids.

        The check is repeated inside the write transaction, so a payment cleared meanwhile keeps
        its line open. ``audit`` builds the audit hook for the lines actually closed; it is not
        called when nothing closes.
        """
        today = today or date.today()
        if not ScheduleStore.paid_lines_to_close(today):
            return []
        closed: list[str] = []

        def before_commit(connection: Connection) -> None:
            if closed and audit is not None:
                audit(list(closed))(connection)

        with schedule_write_connection(before_commit) as connection:
            closed.extend(ScheduleStore.paid_lines_to_close(today, connection=connection))
            PurchaseOrderStore.close_lines(connection, closed)
            _record_line_events(connection, closed, AUTO_CLOSED, f"After {PAID_AUTO_CLOSE_DAYS} days in Paid")
        return closed


_REOPEN_DETAIL = f"Reopened in Master Schedule; Paid closes it again after {PAID_AUTO_CLOSE_DAYS} days"


def _record_line_events(connection: Connection, line_ids: list[str], action: str, detail: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    connection.executemany(
        "INSERT INTO shop_board_events(line_id,happened_at,action,detail) VALUES (?,?,?,?)",
        [(line_id, now, action, detail) for line_id in line_ids],
    )


def _upsert_note(connection: sqlite3.Connection, line_id: str, column: str, value: str) -> None:
    try:
        connection.execute(
            f"""
            INSERT INTO master_schedule_line_notes (purchase_order_line_item_id, {column}, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(purchase_order_line_item_id) DO UPDATE SET
                {column} = excluded.{column}, updated_at = excluded.updated_at
            """,
            (line_id, value, datetime.now(timezone.utc).isoformat()),
        )
    except sqlite3.Error as error:
        raise DatabaseError(f"Could not save schedule note: {error}") from error
