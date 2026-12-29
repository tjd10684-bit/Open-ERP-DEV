"""Portable reconciliation report and printable supporting-document packet."""

from __future__ import annotations

import hashlib
import html
import json
import tempfile
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote

import fitz
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

from customer_registry.folders import customer_by_name, customer_folder_relative
from expense_tracker.persistence import _load
from invoicing.invoice_model import Invoice
from invoicing.report_generator import default_report_filename
from qms_common.database import DatabaseError
from qms_common.document_gathering import is_working_file
from qms_common.document_store import (
    DocumentRootUnavailable, DocumentStoreError, current_document_root, invoices_folder, make_link, resolve_link,
    workspace_file_key,
)

from .reconciliation import allocation_effect, amount, balance_summary, connection, period_report, related_imports


_IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".gif"}
_COPY_TYPES = _IMAGE_TYPES | {".pdf", ".csv", ".doc", ".docx", ".xls", ".xlsx", ".txt"}
Download = Callable[[str, Path], str]


def _text(value: object) -> str:
    return html.escape(str(value) if value is not None else "", quote=True)


def reconciliation_snapshot(period_id: str, *, include_invoice_links: bool = False) -> dict:
    invoices = []
    with connection() as c:
        report = period_report(c, period_id)
        imports = {item["id"]: item for item in report["imports"]}
        for entry in report["entries"]:
            entry["import"] = imports.get(entry["import_id"])
            allocated = sum((allocation_effect(c, allocation["source"], allocation["source_id"],
                                               amount(allocation["amount"]), amount(entry["amount"]))
                             for allocation in entry["allocations"]), amount("0"))
            entry["unallocated"] = str(abs(amount(entry["amount"])) - allocated)
            entry["sources"] = []
            for allocation in entry["allocations"]:
                identity = allocation["source_id"]
                source = {"kind": allocation["source"], "amount": allocation["amount"],
                          "id": identity, "missing": False}
                if allocation["source"] == "Expense":
                    row = c.execute("SELECT * FROM expense_purchases WHERE id=?", (identity,)).fetchone()
                    if row is None:
                        source["missing"] = True
                    else:
                        purchase = _load(c, row)
                        supplier = c.execute("SELECT name FROM expense_suppliers WHERE id=?",
                                             (purchase.supplier_id,)).fetchone()
                        categories = dict(c.execute("SELECT id,name FROM expense_categories"))
                        source.update(
                            title=purchase.kind, party=supplier["name"] if supplier else purchase.supplier_id,
                            date=purchase.expense_date, reference=purchase.reference, total=str(purchase.total),
                            tax=str(purchase.tax) if purchase.tax is not None else "",
                            shipping=str(purchase.shipping) if purchase.shipping is not None else "",
                            receipt=purchase.receipt,
                            lines=[dict(category=categories.get(line.category_id, line.category_id),
                                        part=line.supplier_part, description=line.description,
                                        mode=line.pricing_mode, quantity=line.quantity,
                                        price=line.price, total=line.total) for line in purchase.lines],
                        )
                else:
                    row = c.execute("SELECT * FROM invoices WHERE id=?", (identity,)).fetchone()
                    if row is None:
                        source["missing"] = True
                    else:
                        lines = [dict(line) for line in c.execute(
                            "SELECT * FROM invoice_line_items WHERE invoice_id=? ORDER BY position", (identity,)
                        )]
                        source.update(
                            title="Invoice", party=row["customer"], date=row["date"],
                            reference=row["invoice_number"],
                            total=str(sum((amount(str(line["extended_price"])) for line in lines), amount("0"))),
                            paid_date=row["paid_date"], payment_document=row["payment_document"] or "",
                            lines=lines,
                        )
                        if include_invoice_links:
                            invoices.append(source)
                entry["sources"].append(source)
    # Folder lookup may repair a moved link on a second connection. Release the snapshot first.
    if invoices:
        try:
            root = current_document_root()
        except DocumentRootUnavailable:
            root = None
        for source in invoices:
            try:
                source["invoice_link"] = _invoice_link(root, source)
            except (DocumentStoreError, OSError, ValueError) as error:
                source["invoice_warning"] = str(error)
    return report


def _invoice_link(root: Path | None, source: dict) -> str:
    if root is None:
        raise DocumentStoreError("ERP document folder unavailable.")
    customer = customer_by_name(source["party"])
    folder = invoices_folder(customer_folder_relative(root, customer), source["date"])
    invoice = Invoice(entity_id=source["id"], invoice_number=source["reference"])
    return make_link(root.joinpath(*folder.parts) / default_report_filename(invoice), root)


class _Documents:
    def __init__(self, root: Path | None, output: Path, download: Download | None = None):
        self.root = root.resolve() if root else None
        self.download = download
        self.output = output
        self.by_hash: dict[str, tuple[str, Path]] = {}
        self.printable: list[Path] = []
        self.warnings: list[str] = []

    def add_link(self, link: str, label: str, *, expected_hash: str = "") -> str | None:
        if not link:
            self.warnings.append(f"{label}: no document attached.")
            return None
        try:
            if self.download is not None:
                path = relative = Path(workspace_file_key(link))
            else:
                path = resolve_link(link, self.root).resolve()
                if self.root is None or not path.is_relative_to(self.root):
                    raise DocumentStoreError("Document is outside the ERP document folder.")
                relative = path.relative_to(self.root)
                if not path.is_file():
                    raise DocumentStoreError("The linked file was not found.")
            if is_working_file(relative):
                raise DocumentStoreError("Temporary or working files are excluded.")
            if path.suffix.casefold() not in _COPY_TYPES:
                raise DocumentStoreError(f"Unsupported file type {path.suffix or '(none)'}.")
            directory = self.output / "documents"
            directory.mkdir(exist_ok=True)
            temporary = directory / ".attachment.tmp"
            try:
                if self.download is not None:
                    digest = self.download(path.as_posix(), temporary)
                else:
                    digest_builder = hashlib.sha256()
                    with path.open("rb") as source, temporary.open("xb") as copy:
                        for chunk in iter(lambda: source.read(1024 * 1024), b""):
                            digest_builder.update(chunk)
                            copy.write(chunk)
                    digest = digest_builder.hexdigest()
                if expected_hash and digest != expected_hash:
                    raise ValueError("File has changed since import; it was not included.")
                if digest not in self.by_hash:
                    destination = directory / (digest + path.suffix.casefold())
                    temporary.rename(destination)
                    href = "documents/" + quote(destination.name)
                    self.by_hash[digest] = (href, destination)
                    if path.suffix.casefold() in _IMAGE_TYPES | {".pdf"}:
                        try:
                            with fitz.open(destination) as doc:
                                if doc.needs_pass or not doc.page_count:
                                    raise ValueError("File is password protected or has no pages.")
                                if path.suffix.casefold() in _IMAGE_TYPES:
                                    doc.convert_to_pdf()
                            self.printable.append(destination)
                        except (fitz.FileDataError, RuntimeError, ValueError) as error:
                            self.warnings.append(f"{label}: copied, but cannot include in printable PDF: {error}")
                    elif path.suffix.casefold() != ".csv":
                        self.warnings.append(f"{label}: copied, but this file type cannot be printed in the combined PDF.")
            finally:
                temporary.unlink(missing_ok=True)
            return self.by_hash[digest][0]
        except (DatabaseError, DocumentStoreError, OSError, ValueError) as error:
            self.warnings.append(f"{label}: {error}")
            return None

    def invoice_pdf(self, source: dict) -> str | None:
        label = f"Invoice {source['reference']} PDF"
        try:
            if "invoice_warning" in source:
                raise DocumentStoreError(source["invoice_warning"])
            link = source.get("invoice_link", "")
            if "invoice_link" not in source and self.download is None:
                link = _invoice_link(self.root, source)
            return self.add_link(link, label)
        except (DocumentStoreError, OSError, ValueError) as error:
            self.warnings.append(f"{label}: {error}")
            return None


def _link(href: str | None, title: str) -> str:
    return f'<a href="{_text(href)}">{_text(title)}</a>' if href else f"{_text(title)} unavailable"


def _source_html(source: dict) -> str:
    if source["missing"]:
        return f'<div class="warning">Linked {_text(source["kind"])} record is missing: {_text(source["id"])}</div>'
    summary = (f'{_text(source["title"])}: {_text(source["party"])} | {_text(source["date"])} | '
               f'Total ${_text(source["total"])} | Ref {_text(source["reference"] or "(none)")} | '
               f'Allocated ${_text(source["amount"])}')
    if source["kind"] == "Expense":
        rows = "".join(
            "<tr>" + "".join(f"<td>{_text(line[key])}</td>" for key in
                             ("part", "description", "category", "mode", "quantity", "price", "total"))
            + "</tr>" for line in source["lines"]
        )
        content = ("<table><thead><tr><th>Part</th><th>Description</th><th>Category</th><th>Pricing</th>"
                   "<th>Qty</th><th>Price</th><th>Total</th></tr></thead><tbody>" + rows + "</tbody></table>"
                   f'<p>Tax: {_text(source["tax"] or "not recorded")} | '
                   f'Shipping: {_text(source["shipping"] or "not recorded")}</p>'
                   f'<p>{_link(source.get("receipt_href"), "Receipt")}</p>')
    else:
        rows = "".join(
            "<tr>" + "".join(f"<td>{_text(line[key])}</td>" for key in
                             ("part_number", "revision", "quantity_invoiced", "price_each", "extended_price"))
            + "</tr>" for line in source["lines"]
        )
        content = ("<table><thead><tr><th>Part</th><th>Rev</th><th>Qty</th><th>Price</th>"
                   "<th>Total</th></tr></thead><tbody>" + rows + "</tbody></table>"
                   f'<p>Paid date: {_text(source["paid_date"] or "not marked paid")}</p>'
                   f'<p>{_link(source.get("invoice_href"), "Invoice PDF")} | '
                   f'{_link(source.get("payment_href"), "Payment document")}</p>')
    return f"<details><summary>{summary}</summary>{content}</details>"


def _import_html(imported: dict | None) -> str:
    if not imported:
        return "<p>Import evidence unavailable.</p>"
    evidence = json.loads(imported.get("evidence_json") or "{}")
    text = f'CSV: {_text(imported["filename"])} | SHA256: {_text(imported["sha256"])}'
    text += f'<br>{_link(imported.get("csv_href"), "Original CSV")}'
    if evidence:
        text += f'<br>Statement PDF: {_text(evidence["filename"])} | SHA256: {_text(evidence["sha256"])}'
        text += f'<br>{_link(imported.get("pdf_href"), "Original statement PDF")}'
    return f"<details><summary>Bank import evidence</summary><p>{text}</p></details>"


def _write_html(report: dict, docs: _Documents, path: Path) -> None:
    p = report["period"]
    rows = []
    for entry in report["entries"]:
        sources = "".join(_source_html(source) for source in entry["sources"]) or "<em>No linked source.</em>"
        bank = (f'<strong>{_text(entry["date"])} | ${_text(entry["amount"])}</strong><br>'
                f'{_text(entry["description"])}<br>Status: {_text(entry["status"])}'
                f'<br>Unallocated to a source: ${_text(entry["unallocated"])}'
                f'<p>{_text(entry["notes"])}</p>{_import_html(entry["import"])}')
        if entry.get("bank_href"):
            bank += f'<p>{_link(entry["bank_href"], "Attached bank evidence")}</p>'
        rows.append(f"<tr><td>{bank}</td><td>{sources}</td></tr>")
    warnings = "".join(f"<li>{_text(item)}</li>" for item in [*report["warnings"], *docs.warnings])
    import_details = [_import_html(imported) for imported in related_imports(report)]
    state = "Changed since review" if report["changed"] else "Reviewed" if p["reviewed_hash"] else "In progress"
    content = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Reconciliation report</title><style>
body{{font:16px system-ui,sans-serif;max-width:1400px;margin:2em auto;padding:0 1em;color:#202b36}}
table{{border-collapse:collapse;width:100%;margin:.5em 0}}th,td{{border:1px solid #ccd5de;padding:.6em;text-align:left;vertical-align:top}}
th{{background:#edf2f6}}summary{{cursor:pointer;font-weight:600}}details{{margin:.7em 0}}
.warning{{color:#8a3100}} .actions a,.actions button{{display:inline-block;padding:.6em;margin-right:.5em}}
@media print{{.actions{{display:none}} details{{display:block}}}}
</style></head><body><h1>Reconciliation report</h1>
<p>{_text(report["account"]["name"])} | {_text(p["starts"])} through {_text(p["ends"])} | {_text(state)}</p>
<p>{_text(balance_summary(report))}</p>
<p>Snapshot of linked records; amounts may be partial. Reconciliation is not proof of tax approval.</p>
<div class="actions"><button type="button" onclick="window.print()">Print this page</button>
<a href="printable.pdf">Open report and documents for printing</a></div>
<details><summary>Statement import evidence</summary>{''.join(import_details)}</details>
<details><summary>Warnings ({len(report["warnings"]) + len(docs.warnings)})</summary><ul>{warnings}</ul></details>
<table><thead><tr><th>Bank transaction</th><th>Linked expense / invoice</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></body></html>"""
    path.write_text(content, encoding="utf-8")


def _write_printable(report: dict, docs: _Documents, destination: Path) -> None:
    styles = getSampleStyleSheet()
    story = [Paragraph("Reconciliation report", styles["Title"])]
    p = report["period"]
    story.append(Paragraph(_text(f'{report["account"]["name"]} | {p["starts"]} through {p["ends"]}'),
                           styles["Normal"]))
    story.append(Paragraph(_text(balance_summary(report)), styles["Normal"]))
    for imported in related_imports(report):
        evidence = json.loads(imported.get("evidence_json") or "{}")
        description = f'CSV: {imported["filename"]} | SHA256: {imported["sha256"]}'
        if evidence:
            description += f' | PDF: {evidence["filename"]} | SHA256: {evidence["sha256"]}'
        story.append(Paragraph(_text(description), styles["Normal"]))
    story.append(Spacer(1, 0.15 * inch))
    for entry in report["entries"]:
        story.append(Paragraph(_text(f'{entry["date"]} | {entry["amount"]} | {entry["description"]} | '
                                     f'{entry["status"]} | Unallocated to source {entry["unallocated"]}'),
                               styles["Heading4"]))
        for source in entry["sources"]:
            if source["missing"]:
                line = f'{source["kind"]} {source["id"]}: missing'
            else:
                line = (f'{source["title"]}: {source["party"]} | {source["date"]} | '
                        f'{source["reference"] or "(no reference)"} | total {source["total"]} | '
                        f'allocated {source["amount"]}')
            story.append(Paragraph(_text(line), styles["Normal"]))
        if not entry["sources"]:
            story.append(Paragraph("No linked source.", styles["Normal"]))
        story.append(Spacer(1, .05 * inch))
    for warning in [*report["warnings"], *docs.warnings]:
        story.append(Paragraph(_text("Warning: " + warning), styles["Normal"]))
    summary = destination.parent / "_summary.pdf"
    SimpleDocTemplate(str(summary)).build(story)
    try:
        with fitz.open() as packet, fitz.open(summary) as cover:
            packet.insert_pdf(cover)
            for item in docs.printable:
                with fitz.open(item) as source:
                    if item.suffix.casefold() == ".pdf":
                        packet.insert_pdf(source)
                    else:
                        with fitz.open(stream=source.convert_to_pdf(), filetype="pdf") as image_pdf:
                            packet.insert_pdf(image_pdf)
            packet.save(destination, garbage=4, deflate=True)
    except (fitz.FileDataError, RuntimeError) as error:
        raise ValueError(f"Could not create the printable PDF: {error}") from error
    summary.unlink()


def create_reconciliation_report(
    period_id: str, destination: Path, *, snapshot=reconciliation_snapshot, document_root=None,
    download: Download | None = None,
) -> Path:
    """Create a portable folder. With a verified downloader, never look for a local workspace."""
    report = snapshot(period_id)
    root = None
    if download is None:
        try:
            root = (document_root or current_document_root)()
        except DocumentRootUnavailable:
            root = None
    parent = Path(destination)
    if not parent.is_dir():
        raise ValueError("Choose an existing destination folder.")
    base = f"Reconciliation {report['period']['starts']} to {report['period']['ends']}"
    with tempfile.TemporaryDirectory(prefix=".open-erp-report-", dir=parent) as temp:
        staging = Path(temp)
        docs = _Documents(root, staging, download)
        if root is None and download is None:
            docs.warnings.append("ERP document folder unavailable; linked documents were not copied.")
        imports = {item["id"]: item for item in related_imports(report)}
        for imported in imports.values():
            imported["csv_href"] = docs.add_link(imported["csv_link"], f'Bank CSV {imported["filename"]}',
                                                 expected_hash=imported["sha256"])
            evidence = json.loads(imported["evidence_json"] or "{}")
            if evidence.get("sha256"):
                imported["pdf_href"] = docs.add_link(imported["pdf_link"],
                                                     f'Statement PDF {evidence["filename"]}',
                                                     expected_hash=evidence["sha256"])
            else:
                docs.warnings.append(f'{imported["filename"]}: no statement PDF hash was recorded for this import.')
        for entry in report["entries"]:
            # A JSON snapshot has separate copies of the imports on the transaction rows.
            entry["import"] = imports.get(entry["import_id"])
            if entry["evidence"]:
                entry["bank_href"] = docs.add_link(entry["evidence"], f"Bank evidence {entry['date']}")
            for source in entry["sources"]:
                if source["missing"]:
                    docs.warnings.append(f'{source["kind"]} {source["id"]}: linked record is missing.')
                elif source["kind"] == "Expense":
                    source["receipt_href"] = docs.add_link(source["receipt"], f'Receipt {source["reference"]}')
                else:
                    source["invoice_href"] = docs.invoice_pdf(source)
                    if source["payment_document"]:
                        source["payment_href"] = docs.add_link(source["payment_document"],
                                                               f'Payment document {source["reference"]}')
        _write_printable(report, docs, staging / "printable.pdf")
        _write_html(report, docs, staging / "report.html")
        for number in range(1, 10000):
            name = base if number == 1 else f"{base} ({number})"
            target = parent / name
            try:
                target.mkdir()
                break
            except FileExistsError:
                continue
        else:
            raise FileExistsError("Could not find a unique report folder name.")
        try:
            for item in staging.iterdir():
                destination_path = target / item.name
                if destination_path.exists():
                    raise FileExistsError(f"Destination unexpectedly exists: {destination_path}")
                item.rename(destination_path)
        except OSError as error:
            raise OSError(f"Could not finish report; partial output remains at {target}: {error}") from error
    return target / "report.html"
