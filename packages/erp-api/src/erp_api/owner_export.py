"""Offline owner's copy: ordinary current documents, a part finder and a single-user workspace."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from html import escape
from pathlib import Path, PurePosixPath
from urllib.parse import quote
from uuid import uuid4

from invoicing.invoice_model import Invoice
from invoicing.packet_files import packet_filename, packet_folder_name
from invoicing.packing_labels import default_labels_filename
from invoicing.report_generator import default_report_filename as invoice_filename
from qms_common import database
from qms_common.database import Connection, DatabaseError, open_connection
from qms_common.database_adapter import PostgreSQLConnection
from qms_common.document_store import (
    CUSTOMERS_FOLDER, DOCUMENT_PACKETS_FOLDER, FOLDER_TAG_NAME, PATH_LIMIT, DocumentRootSetting,
    DocumentStoreError, FolderTag, create_document_root, free_version_name, invoices_folder,
    is_system_file, read_folder_tag, read_root_setting, sanitize_component, workspace_file_key, write_root_setting,
)
from qms_common.record_folders import CUSTOMER, JOB, PART_BUILD, PURCHASE_ORDER
from qms_common.sync_guard import IN_USE_SUFFIX, STAMP_SUFFIX
from qms_common.workspace_backup import inventory_entries, registered_documents
from qms_common.workspace_move import LEGACY_COLUMNS, check_copied_values, lock_workspace
from quote_builder.followup_notes import notes_filename
from quote_builder.quote_model import Quote
from quote_builder.report_generator import default_report_filename as quote_filename

from .files import DATABASE_FOLDER, is_database_path
from .recovery import restore_database_from_exports

# SQLite rebuilds its own migration records. Server sign-ins and their history stay on the server.
_SERVER_ONLY = {
    "schema_migrations", "erp_user_accounts", "erp_user_sessions", "erp_login_attempts",
    "erp_account_roles", "erp_schedule_access", "erp_auth_audit", "erp_newer_clients",
}


@dataclass(frozen=True)
class OwnerExport:
    documents: int
    part_numbers: int
    gaps: int


def _current(path: Path) -> bool:
    name = path.name.casefold()
    if is_database_path(path.parts) or name.endswith((STAMP_SUFFIX, IN_USE_SUFFIX)):
        return False
    if len(path.parts) == 1 and name.endswith("_backups"):
        return False
    return not is_system_file(name) or name in {FOLDER_TAG_NAME, ".open-erp-inspection-images"}


def _staging_parent(parent: Path) -> Path:
    # Only the temporary path needs the Win32 extended-length prefix. The final
    # documents still have to open in Explorer and ordinary shop applications.
    name = str(parent)
    if os.name != "nt" or name.startswith("\\\\?\\"):
        return parent
    if name.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + name[2:])
    return Path("\\\\?\\" + name)


def _copy_documents(root: Path, documents: Path, final: Path) -> dict[str, str]:
    expected = inventory_entries(root, (root,), include=_current)
    if os.name == "nt":
        longest = final / max(expected, key=len)
        if len(str(longest)) > PATH_LIMIT:
            raise DatabaseError(f"Choose a shorter export path. This would exceed {PATH_LIMIT} characters: {longest}")
    # The server may allow names that would overwrite one another on a Windows PC.
    if len({key.casefold() for key in expected}) != len(expected):
        raise DatabaseError("Document names differ only by case. Resolve the conflict before exporting.")
    for key, digest in expected.items():
        if key != "." and not is_system_file(Path(key).name):
            try:
                if workspace_file_key(key) != key:
                    raise DocumentStoreError("The name would change on Windows.")
            except DocumentStoreError as error:
                raise DatabaseError(f"Cannot export {key}: {error}") from error
        if digest:
            shutil.copy2(root / key, documents / key, follow_symlinks=False)
        else:
            (documents / key).mkdir()
    if inventory_entries(documents, (documents,)) != expected:
        raise DatabaseError("Documents changed or did not copy correctly. Stop all writers and retry.")
    return expected


def _rebuild(source: Connection, documents: Path) -> Path:
    target = documents / DATABASE_FOLDER / "Open ERP.sqlite3"
    records = target.parent / "JSON"
    records.mkdir(parents=True)
    tables = database.export_module_tables(source, records)
    unknown = database.table_names(source) - tables - _SERVER_ONLY
    if unknown:
        raise DatabaseError("Cannot export unsupported tables: " + ", ".join(sorted(unknown)))
    restore_database_from_exports(target, records)
    with open_connection(target) as restored:
        database.begin_write(restored)
        columns = {table: sorted(database.table_columns(source, table)) for table in sorted(tables)}
        for table, names in columns.items():
            missing = set(names) - database.table_columns(restored, table)
            for name in missing:
                # Empty JSON tables have no rows from which to infer optional legacy columns.
                kind = LEGACY_COLUMNS.get((table, name))
                if not kind:
                    raise DatabaseError(f"SQLite did not restore column {table}.{name}.")
                restored.execute(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {kind}')
        check_copied_values(source, restored, columns)

        # A remembered root wins over the database's own folder. Re-key only the verified
        # copy, without registering the staging path or changing the business workspace ID.
        original = read_root_setting(restored)
        if original is None:
            raise DatabaseError("The rebuilt workspace is missing its document folder setting.")
        setting = DocumentRootSetting(str(uuid4()), documents.name)
        create_document_root(documents, setting.root_id)
        write_root_setting(restored, setting)
        for table in ("deleted_part_folders", "document_cleanup_reminders"):
            restored.execute(
                f'UPDATE "{table}" SET root_id=? WHERE root_id=?', (setting.root_id, original.root_id),
            )
        database.export_module_tables(restored, records)
    return target


def _record_folders(
    connection: Connection, root: Path, entries: dict[str, str], gaps: set[str],
) -> dict[tuple[str, str], str]:
    folders = {}
    for kind, identity, link in connection.execute("SELECT record_type, record_id, folder_path FROM record_folders"):
        key = link.replace("\\", "/")
        if entries.get(key) != "":
            gaps.add(f"Missing {kind} folder: {link}")
        elif read_folder_tag(root / key) != FolderTag(kind, identity):
            gaps.add(f"Missing or mismatched {kind} folder tag: {link}")
        else:
            folders[kind, identity] = key
    return folders


def _part_paths(
    connection: Connection, folders: dict[tuple[str, str], str], entries: dict[str, str], gaps: set[str],
) -> dict[str, set[tuple[str, str, str]]]:
    """Match saved folders and generated reports, keeping equal numbers at different customers separate."""
    by_path: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
    for kind, query in (
        (PART_BUILD, "SELECT id, part_number, customer, revision FROM part_builds"),
        (JOB, "SELECT id, part_number, customer, revision FROM jobs"),
        (PURCHASE_ORDER, "SELECT o.id, l.part_number, o.customer, l.revision FROM purchase_orders o "
                         "JOIN purchase_order_line_items l ON o.id=l.purchase_order_id"),
    ):
        for identity, number, customer, revision in connection.execute(query):
            folder = folders.get((kind, identity))
            if folder and number.strip():
                by_path[folder].add((number, customer, revision))

    # The printing year can differ from the request year or a corrected invoice date.
    quotes: dict[tuple[str, str], list[str]] = defaultdict(list)
    packets: dict[tuple[str, str], list[str]] = defaultdict(list)
    for key, digest in entries.items():
        path = PurePosixPath(key)
        if digest and path.parent.parent.name.upper() == "QUOTES":
            quotes[path.parent.parent.parent.as_posix(), path.name.casefold()].append(key)
        elif path.parent.name == DOCUMENT_PACKETS_FOLDER and path.parent.parent.name.isdigit():
            packets[path.parent.parent.parent.as_posix(), path.name.casefold()].append(key)
    for identity, ref, customer_id, customer, number, revision in connection.execute(
        "SELECT id, quote_number, customer_id, customer, part_number, revision FROM quotes UNION "
        "SELECT q.id, q.quote_number, q.customer_id, q.customer, l.part_number, l.revision "
        "FROM quotes q JOIN quote_line_items l ON q.id=l.quote_id"
    ):
        folder = folders.get((CUSTOMER, customer_id))
        if folder and number:
            record = Quote(entity_id=identity, quote_number=ref)
            try:
                filenames = (quote_filename(record), notes_filename(record))
            except DocumentStoreError as error:
                gaps.add(f"Cannot locate documents for quote {ref or identity}: {error}")
                continue
            for filename in filenames:
                for key in quotes.get((folder, filename.casefold()), ()):
                    by_path[key].add((number, customer, revision))

    for identity, ref, issued, customer_id, customer, number, revision in connection.execute(
        "SELECT i.id, i.invoice_number, i.date, i.customer_id, i.customer, l.part_number, l.revision "
        "FROM invoices i JOIN (SELECT invoice_id, part_number, revision FROM invoice_line_items UNION "
        "SELECT invoice_id, part_number, revision FROM blanket_closeout_rows) l ON i.id=l.invoice_id"
    ):
        folder = folders.get((CUSTOMER, customer_id))
        if folder and number:
            invoice = Invoice(entity_id=identity, invoice_number=ref)
            try:
                year = invoices_folder(PurePosixPath(folder), issued)
                labels = default_labels_filename(invoice)
                reports = (invoice_filename(invoice), labels, labels.removesuffix(".pdf"))
                packet_names = (packet_filename(invoice), packet_folder_name(invoice)) if ref.strip() else ()
            except DocumentStoreError as error:
                gaps.add(f"Cannot locate documents for invoice {ref or identity}: {error}")
                continue
            for name in reports:
                by_path[(year / name).as_posix()].add((number, customer, revision))
            for name in packet_names:
                for key in packets.get((year.parent.as_posix(), name.casefold()), ()):
                    by_path[key].add((number, customer, revision))
    return by_path


def _part_files(
    connection: Connection, root: Path, entries: dict[str, str], gaps: set[str],
) -> dict[str, set[tuple[str, str]]]:
    folders = _record_folders(connection, root, entries, gaps)
    by_path = _part_paths(connection, folders, entries, gaps)
    parts: dict[str, set[tuple[str, str]]] = defaultdict(set)

    def add(number: str, customer: str, revision: str, path: str, note: str = "") -> None:
        if number.strip():
            label = " | ".join(item for item in (customer, f"Rev {revision}" if revision else "", note) if item)
            parts[number.strip()].add((label, path))

    for path, digest in entries.items():
        item = PurePosixPath(path)
        if not digest or is_system_file(item.name):
            continue
        for parent in (item, *item.parents):
            matches = by_path.get(parent.as_posix())
            if matches:
                for number, customer, revision in matches:
                    add(number, customer, revision, path)
                break
        else:
            # Files placed directly in the standard tree need not have a Part Builder record.
            names = item.parts
            if len(names) >= 5 and names[0].upper() == CUSTOMERS_FOLDER and names[2].upper() == "PARTS":
                add(names[3], names[1], "", path)

    def linked_file(link: str, label: str, digest: str = "") -> str:
        key = link.replace("\\", "/")
        if not entries.get(key):
            gaps.add(f"Missing or external {label}: {link}")
        elif digest and entries[key] != digest:
            gaps.add(f"Changed {label} (SHA-256 mismatch): {link}")
        else:
            return key
        return ""

    certificates = {
        identity: linked_file(path, "material certificate", digest)
        for identity, path, digest in connection.execute("SELECT id, file_path, sha256 FROM material_certificates")
    }
    for number, customer, revision, workbook, cert, possible in connection.execute(
        "SELECT part_number, customer, revision, workbook_path, certificate_id, possible "
        "FROM inspection_certificate_links"
    ):
        path = linked_file(workbook, "inspection workbook")
        if path:
            add(number, customer, revision, path)
        if certificates[cert]:
            note = "Possible inspection match" if possible else "Inspection"
            add(number, customer, revision, certificates[cert], note)
    for number, customer, revision, path, digest in connection.execute(
        "SELECT j.part_number, j.customer, j.revision, c.file_path, c.verified_pdf_sha256 "
        "FROM job_material_certificates c LEFT JOIN jobs j ON j.id=c.job_id"
    ):
        key = linked_file(path, "job certificate", digest)
        if key and number:
            add(number, customer, revision, key, "Saw scan")
    for number, customer, revision, cert in connection.execute(
        "SELECT part_number, customer, revision, certificate_id FROM material_plan_lines WHERE certificate_id <> ''"
    ):
        if certificates[cert]:
            add(number, customer, revision, certificates[cert], "Material plan")

    for table, field, label in (
        ("calibration_events", "certificate_path", "calibration certificate"),
        ("expense_purchases", "receipt", "receipt"),
        ("invoices", "payment_document", "payment document"),
    ):
        for (link,) in connection.execute(f"SELECT {field} FROM {table} WHERE {field} <> ''"):
            linked_file(link, label)
    for csv, pdf, digest, evidence in connection.execute(
        "SELECT csv_link, pdf_link, sha256, evidence_json FROM finance_bank_imports"
    ):
        if csv:
            linked_file(csv, "bank CSV", digest)
        if pdf:
            try:
                details = json.loads(evidence or "{}")
            except json.JSONDecodeError:
                details = None
            if not isinstance(details, dict) or not isinstance(details.get("sha256", ""), str):
                gaps.add(f"Unreadable bank statement evidence: {pdf}")
                continue
            linked_file(pdf, "bank statement", details.get("sha256", ""))
    for table in ("purchase_order_date_changes", "purchase_order_quantity_changes", "purchase_order_actions"):
        for order, documents in connection.execute(f"SELECT purchase_order_id, documents FROM {table}"):
            # PO changes store the names filed inside the order's folder, not root-relative paths.
            try:
                names = json.loads(documents)
            except json.JSONDecodeError:
                names = None
            if not isinstance(names, list) or not all(isinstance(name, str) and name for name in names):
                gaps.add(f"Unreadable PO attachment list in {table} for order {order}")
                continue
            folder = folders.get((PURCHASE_ORDER, order))
            for name in names:
                if not folder:
                    gaps.add(f"Missing PO folder for attachment: {name} (order {order})")
                else:
                    linked_file(f"{folder}/{name}", "PO attachment")
    return parts


def _write_finder(folder: Path, parts: dict[str, set[tuple[str, str]]], gaps: set[str]) -> None:
    by_part = folder / "By part"
    by_part.mkdir()
    stamp = datetime.now().astimezone().isoformat(sep=" ", timespec="seconds")

    def page(title: str, prefix: str = "") -> str:
        warning = (
            f'<p><strong>INCOMPLETE</strong> &middot; <a href="{prefix}INCOMPLETE.txt">'
            'Check missing and changed links before relying on this copy</a>.</p>'
        ) if gaps else ""
        return (
            '<!doctype html><html lang="en"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{escape(title)}</title><style>'
            'body{font:1rem/1.5 system-ui,sans-serif;max-width:64rem;margin:2rem auto;padding:0 1rem;'
            'color:#203441;overflow-wrap:anywhere}a{color:#075e86}ul{list-style:none;padding:0}'
            'li{border-top:1px solid #ced9df;padding:.6rem 0}small{display:block;color:#475b67}'
            'strong{color:#962e14}</style>'
            f'<small>Open ERP &middot; Private owner copy &middot; {stamp}</small><h1>{escape(title)}</h1>{warning}'
        )

    if gaps:
        (folder / "INCOMPLETE.txt").write_text(
            "INCOMPLETE - Check these links before relying on this copy:\n\n" + "\n".join(sorted(gaps)) + "\n",
            encoding="utf-8",
        )
    links = []
    for number in sorted(parts, key=str.casefold):
        filename = free_version_name(by_part, sanitize_component("Part " + number.upper()) + ".html")
        links.append(f'<li><a href="By%20part/{quote(filename)}">{escape(number)}</a></li>')
        items = [
            f'<li><a href="../Documents/{quote(path)}">{escape(PurePosixPath(path).name)}</a> '
            f'{escape(label)}<small>{escape(path)}</small></li>'
            for label, path in sorted(parts[number])
        ]
        (by_part / filename).write_text(
            page(f"Part {number}", "../") + '<a href="../START%20HERE.html">All parts</a>'
            '<p>Check the customer and revision before using a file.</p><ul>' + "\n".join(items) + "</ul></html>\n",
            encoding="utf-8",
        )
    (folder / "START HERE.html").write_text(
        page("Find documents by part number") +
        '<p>Press Ctrl+F for a part number or search the <b>By part</b> folder by name. '
        '<a href="Documents/">Browse all current documents</a>, '
        'including files not linked to a part.</p>'
        '<p>This unencrypted copy includes employee and finance records. Keep the whole folder private.</p>'
        '<details><summary>Single-user recovery and readable records</summary>'
        '<p>For single-user recovery, open Documents / 000 DATABASE / Open ERP.sqlite3. '
        'This copy has its own document folder. Keep the whole export together. '
        'Never enter work in both copies; they do not sync. '
        '<a href="Documents/000%20DATABASE/JSON/">Browse the JSON records</a>.</p></details>'
        '<ul>' + "\n".join(links) + "</ul></html>\n", encoding="utf-8",
    )


def export_workspace(source: Connection, destination: Path) -> OwnerExport:
    """Read a stopped workspace on a fresh connection. Publish only after both copies compare."""
    if isinstance(source, PostgreSQLConnection):
        source.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        lock_workspace(source)
    else:
        database.begin_write(source)
    workspace, root = registered_documents(source)
    destination = destination.expanduser()
    if not destination.is_absolute() or destination.parent.resolve(strict=True) != destination.parent:
        raise DatabaseError("Choose an absolute destination in an existing folder, without redirects.")
    if destination.is_relative_to(root) or os.path.lexists(destination):
        raise DatabaseError("Choose a new export folder outside the document folder. Nothing was overwritten.")
    with tempfile.TemporaryDirectory(prefix=".open-erp-export-", dir=_staging_parent(destination.parent)) as temp:
        staged = Path(temp) / "export"
        staged.mkdir(mode=0o700)
        documents = staged / "Documents"
        entries = _copy_documents(root, documents, destination / "Documents")
        database_path = _rebuild(source, documents)
        gaps: set[str] = set()
        with open_connection(database_path) as restored:
            parts = _part_files(restored, documents, entries, gaps)
        _write_finder(staged, parts, gaps)
        if (registered_documents(source) != (workspace, root)
                or inventory_entries(root, (root,), include=_current) != entries or os.path.lexists(destination)):
            raise DatabaseError("The workspace or destination changed during export. Nothing was overwritten.")
        staged.rename(destination)
    count = sum(bool(digest) and not is_system_file(Path(key).name) for key, digest in entries.items())
    return OwnerExport(count, len(parts), len(gaps))
