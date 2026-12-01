"""Bank Files helper for the selected account and calendar month.

An in-progress CSV adds posted activity before the statement exists. The complete CSV and
statement PDF verify the finished statement. Every import is previewed and confirmed first;
originals are copied into the document folder, never moved, renamed in place or overwritten.
"""

from __future__ import annotations

import csv
import tkinter as tk
from calendar import month_name, monthrange
from datetime import date
from pathlib import Path
from tkinter import messagebox, ttk

from qms_common.database import DatabaseError
from qms_common.document_store import DocumentStoreError, file_sha256
from qms_common.file_field import FileField

from .bank_import_files import attach_import_files, import_with_files, verify_import_files
from .reconciliation import (
    PNC_POSTED_HEADERS, ReconciliationStore as Store, digest, is_interim, parse_interim_statement,
    parse_statement, parse_statement_pair, related_imports,
)

ACTIVITY_HEADERS = ["Transaction Date", "Transaction Description", "Amount"]
RUNNING_BALANCE_HEADERS = [*ACTIVITY_HEADERS, "Balance"]
CSV_TYPES = (("Bank CSV", "*.csv"),)
PDF_TYPES = (("Statement PDF", "*.pdf"),)


def csv_headers(path: Path) -> list[str]:
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        return next(csv.reader(stream), [])


def saved_csv_name(path: Path, today: date | None = None) -> str:
    """Stored in-progress copies start with the upload date so they sort in upload order."""
    return f"{(today or date.today()):%Y%m%d} {Path(path).name}"


class BankFilesDialog(tk.Toplevel):
    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.account_id = page.account_id
        self.year, self.month = page.calendar_selection
        self.starts = date(self.year, self.month, 1).isoformat()
        self.ends = date(self.year, self.month, monthrange(self.year, self.month)[1]).isoformat()
        account = next(a for a in page.accounts if a["id"] == self.account_id)
        self.month_label = f"{month_name[self.month]} {self.year}"
        self.title(f"Bank Files - {account['name']} - {self.month_label}")
        self.transient(page.winfo_toplevel())
        body = ttk.Frame(self, padding=10)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Drag a file from your downloads onto a box, or use Browse. Each import shows a "
                  "preview before anything is saved; your original files are copied, never changed.",
                  wraplength=640, style="Hint.TLabel").pack(fill="x", pady=(0, 8))

        progress = ttk.LabelFrame(body, text="In-progress CSV - posted activity so far this month", padding=8)
        progress.pack(fill="x", pady=4)
        self.latest = tk.StringVar(self)
        ttk.Label(progress, textvariable=self.latest, wraplength=620).pack(fill="x")
        self.progress_field = FileField(
            progress, title="Select in-progress bank CSV", filetypes=CSV_TYPES, kind="bank CSV", readonly=True,
            on_change=lambda path: self.run(lambda: self.import_progress(path)),
        )
        self.progress_field.pack(fill="x", pady=(4, 0))

        complete = ttk.LabelFrame(body, text="Complete month - final CSV and statement PDF", padding=8)
        complete.pack(fill="x", pady=4)
        complete.columnconfigure(1, weight=1)
        ttk.Label(complete, text="Complete CSV").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=2)
        self.csv_field = FileField(complete, title="Select complete bank CSV", filetypes=CSV_TYPES,
                                   kind="bank CSV", readonly=True,
                                   on_change=lambda _path: self.run(self.import_statement))
        self.csv_field.grid(row=0, column=1, sticky="ew", pady=2)
        ttk.Label(complete, text="Statement PDF").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=2)
        self.pdf_field = FileField(complete, title="Select bank statement PDF", filetypes=PDF_TYPES,
                                   kind="statement PDF", readonly=True,
                                   on_change=lambda _path: self.run(self.import_statement))
        self.pdf_field.grid(row=1, column=1, sticky="ew", pady=2)
        ttk.Label(complete, text="The import starts once both files are present.",
                  style="Hint.TLabel").grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))

        self.status = tk.StringVar(self)
        ttk.Label(body, textvariable=self.status, wraplength=640, justify="left").pack(fill="x", pady=8)
        ttk.Button(body, text="Close", command=self.destroy).pack(anchor="e")
        self.update_status()
        self.grab_set()

    def run(self, action):
        try:
            action()
        except (ValueError, DatabaseError, DocumentStoreError, OSError, UnicodeError) as error:
            messagebox.showerror("Bank Files", str(error), parent=self)

    def statements(self):
        report = self.page.report
        return report.get("statements", [report]) if report else []

    def interim_statement(self, statements):
        interim = [s for s in statements if is_interim(s["period"])]
        if len(interim) == 1:
            return interim[0]
        return self.page.statement_report(interim_only=True) if interim else None

    def saved_import(self, path):
        sha256 = file_sha256(path)
        imports = self.page.report["imports"] if self.page.report else []
        return next((item for item in imports if item["sha256"] == sha256), None)

    def update_status(self):
        statements = self.statements()
        saved = [item for s in statements for item in related_imports(s) if not item["evidence_json"]]
        latest = max(saved, key=lambda item: item["imported_at"], default=None)
        self.latest.set(f"Latest: {latest['filename']}" if latest else
                        "No in-progress CSV saved for this month yet.")
        lines = [
            f"Statement {s['period']['starts']} through {s['period']['ends']}: "
            + ("balance verification pending." if is_interim(s["period"]) else "verified with the bank statement.")
            for s in statements
        ] or [f"Nothing imported for {self.month_label} yet."]
        checks = [(imports, not is_interim(s["period"]) and not any(item["evidence_json"] for item in imports))
                  for s in statements for imports in [related_imports(s)]]
        if any(imports for imports, _require_pdf in checks):
            try:
                warnings = [warning for imports, require_pdf in checks if imports
                            for warning in verify_import_files(imports, require_pdf=require_pdf)]
            except (DocumentStoreError, OSError, ValueError) as error:
                warnings = [f"Saved files could not be checked: {error}"]
            lines.append("Saved original files: " + ("all match their recorded hashes." if not warnings else
                                                     "check these files:\n" + "\n".join(dict.fromkeys(warnings))))
        self.status.set("\n".join(lines))

    def finish(self, message):
        self.page.changed()
        self.update_status()
        messagebox.showinfo("Bank Files Saved", message, parent=self)

    def link_missing_originals(self, existing, csv_path, pdf_path=None):
        csv_missing = not existing["csv_link"]
        pdf_missing = pdf_path is not None and not existing["pdf_link"]
        if not (csv_missing or pdf_missing):
            messagebox.showinfo("Already Saved", f"This CSV was already imported as {existing['filename']}. "
                                "There is nothing new to import.", parent=self)
            return False
        if not messagebox.askyesno(
            "Link Original Files", f"This CSV was already imported as {existing['filename']}. The missing original "
            "files will be checked against the saved hashes and linked. Transactions and matches will not change. "
            "Continue?", parent=self,
        ):
            return False
        attach_import_files(existing["id"], csv_path=csv_path if csv_missing else None,
                            pdf_path=pdf_path if pdf_missing else None)
        self.finish("Original files linked. No transactions or matches changed.")
        return True

    def import_progress(self, path):
        try:
            self._import_progress(Path(path))
        finally:
            self.progress_field.variable.set("")

    def _import_progress(self, path):
        existing = self.saved_import(path)
        if existing:
            self.link_missing_originals(existing, path)
            return
        statements = self.statements()
        target = self.interim_statement(statements)
        if target is None and any(is_interim(s["period"]) for s in statements):
            return
        if target is None and statements:
            raise ValueError(f"{self.month_label} already has a verified bank statement. "
                             "Use the complete CSV and statement PDF boxes for statement files.")
        headers = csv_headers(path)
        if headers in (PNC_POSTED_HEADERS, ACTIVITY_HEADERS):
            preview = parse_interim_statement(path)
        elif headers == RUNNING_BALANCE_HEADERS:
            preview = parse_statement(path)
        else:
            raise ValueError("Unsupported CSV columns. Select the CSV downloaded from PNC.")
        starts, ends = (target["period"]["starts"], target["period"]["ends"]) if target else (self.starts, self.ends)
        if not preview.rows:
            raise ValueError("The CSV has no posted transactions; nothing was imported.")
        outside = sum(not starts <= row.date <= ends for row in preview.rows)
        if outside:
            raise ValueError(f"The CSV contains {outside} posted transactions outside {starts} through {ends}. "
                             "Download a CSV for this month only; nothing was imported.")
        name = saved_csv_name(path)
        dates = sorted(row.date for row in preview.rows)
        description = (
            ("Adds to the in-progress month " if target else f"Starts {self.month_label} as an in-progress month ")
            + f"({starts} through {ends}). Balance verification stays pending until the statement arrives.\n"
            f"{len(preview.rows)} posted rows from {dates[0]} through {dates[-1]}; "
            f"{len(preview.pending)} pending excluded. Rows already in Open ERP are kept with their matches.\n"
            + ("PNC categories stay in the original CSV only; no classifications are applied.\n"
               if headers == PNC_POSTED_HEADERS else "")
            + "\n".join(preview.warnings)
            + f"\nThe CSV will be saved as \"{name}\".\nImport?"
        )
        if not messagebox.askyesno("In-progress CSV Preview", description, parent=self):
            return
        count = import_with_files(
            self.account_id, preview, path, period_id=target["period"]["id"] if target else None,
            create_period=None if target else (starts, ends, "", ""), saved_name=name,
        )
        self.finish(f"{count} new posted rows saved; rows already imported were kept.")

    def import_statement(self):
        csv_path, pdf_path = self.csv_field.path(), self.pdf_field.path()
        if csv_path is None or pdf_path is None:
            return
        statements = self.statements()
        target = self.interim_statement(statements)
        if target is None and any(is_interim(s["period"]) for s in statements):
            return
        complete = target is not None
        if not complete:
            existing = self.saved_import(csv_path)
            if existing:
                if self.link_missing_originals(existing, csv_path, pdf_path):
                    self.clear_statement_fields()
                return
        if csv_headers(csv_path) not in (PNC_POSTED_HEADERS, ACTIVITY_HEADERS):
            raise ValueError("Select the CSV downloaded from PNC for the complete month.")
        preview = parse_statement_pair(csv_path, pdf_path)
        evidence = preview.evidence
        if evidence.ends < self.starts or evidence.starts > self.ends:
            raise ValueError(f"This statement covers {evidence.starts} through {evidence.ends}. "
                             "Select that month first; nothing was imported.")
        if not complete:
            target = next((s for s in statements if s["period"]["starts"] <= evidence.starts
                           and s["period"]["ends"] >= evidence.ends), None)
        outside = sum(not evidence.starts <= row.date <= evidence.ends for row in preview.rows)
        description = (
            f"Bank statement {evidence.starts} through {evidence.ends}: opening {evidence.opening}, "
            f"closing {evidence.closing}. Posted dates and amounts in the CSV match the PDF.\n"
            + ("Completes the in-progress month. Existing transactions must appear in the statement; their "
               "matches are kept and missing statement transactions are added.\n" if complete else
               "" if target else "Creates this statement from the PDF dates and balances.\n")
            + (f"WARNING: {outside} posted rows fall outside the statement dates and will also be imported.\n"
               if outside and not complete else "")
            + f"{len(preview.rows)} posted rows; {len(preview.pending)} pending excluded.\n"
            + "\n".join(preview.warnings)
            + "\nThe original files will be copied into the document folder. The month is not marked reviewed."
            "\nImport?"
        )
        if not messagebox.askyesno("Statement Preview", description, parent=self):
            return
        period_id = target["period"]["id"] if target else None
        count = import_with_files(
            self.account_id, preview, csv_path, pdf_path=pdf_path, period_id=period_id,
            complete_interim=complete,
            expected_period=digest(Store.report(period_id)["period"]) if complete else None,
            create_period=None if target else (evidence.starts, evidence.ends, evidence.opening, evidence.closing),
        )
        self.clear_statement_fields()
        self.finish(f"Statement saved with {count} new posted rows. Existing matches were kept.")

    def clear_statement_fields(self):
        self.csv_field.variable.set("")
        self.pdf_field.variable.set("")
