"""Job-specific inspection setup and workbook creation."""

from __future__ import annotations

import logging
import os
import queue
import threading
from datetime import date
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from qms_common.administrator import restricted_to_self, signed_in_employee
from qms_common.database import DatabaseError, get_database_target
from qms_common.date_picker import DatePicker
from qms_common.document_store import (
    DocumentRootNotConfigured, DocumentStoreError, current_document_root, to_relative,
)
from qms_common.file_field import FileField, register_file_drop, single_file_from_drop
from qms_common.gui_helpers import center_window
from qms_common.save_shortcut import SaveButton
from qms_common.record_picker import RecordPicker
from qms_common.session import read_variables, write_variables
from qms_common.search_field import RecordSearch, SearchResult, Suggestions
from material_certificates.gui import choose_certificate
from material_certificates.persistence import Certificate
from material_certificates.labels import certificate_id_from_scan
from po_builder.persistence import PurchaseOrderLineSummary
from job_traveler import po_review
from job_traveler.scanning import traveler_id_from_scan

from ..document_folders import (
    file_inspection_pdf, file_material_certificate, job_inspection_folder, link_from_job,
    find_inspection_job, inspection_filename,
    inspection_line_id,
)

from ..modules.excel_storage import (
    Batch,
    Document,
    InspectionWorkbook,
    ExcelStorageError,
    create_workbook,
    load_workbook_data,
    load_plan_workbook,
    save_workbook_data,
)
from ..modules.general_inspection import get_inspection_filename
from ..modules.inspectors import inspector_choices
from ..stores import active

logger = logging.getLogger(__name__)


class JobInfoFrame(ttk.Frame):
    """Collect PO-specific information and create a batch workbook."""

    def __init__(
        self,
        parent,
        plan_frame,
        inspection_frame,
        results_frame=None,
        in_process_frame=None,
    ):
        super().__init__(parent)
        self.plan_frame = plan_frame
        self.inspection_frame = inspection_frame
        self.results_frame = results_frame
        self.in_process_frame = in_process_frame
        self.cert_source_path: Path | None = None
        self.certificate_id: str | None = None
        self._selected_cert_number: str | None = None
        self._saved_cert_number: str | None = None
        self.current_job_path: Path | None = None
        self.plan_output_folder: Path | None = None

        self.po_number_var = tk.StringVar(self)
        self.traveler_scan_var = tk.StringVar(self)
        self.traveler_scan_status_var = tk.StringVar(self, value="Scan a traveler QR, then press Enter or Use Traveler.")
        self.quantity_var = tk.StringVar(self)
        self._selected_po_line: tuple[str, str] | None = None
        self._component_job_id = ""
        self._selected_po_display = ""
        self._selected_po_identity: tuple[str, str, str] | None = None
        self.inspector_var = tk.StringVar(self, value=self._default_inspector())
        self.inspection_date_var = tk.StringVar(self, value=date.today().isoformat())
        self.material_cert_number_var = tk.StringVar(self)
        self.cert_path_var = tk.StringVar(self)
        self.material_tag_var = tk.StringVar(self)
        self.material_tag_status_var = tk.StringVar(
            self,
            value="Click the scan field, scan an Open ERP tag, then press Enter or Use Tag."
        )

        self.build_ui()
        for variable in (
            self.po_number_var, self.quantity_var, self.plan_frame.part_number_var,
            self.plan_frame.revision_var, self.plan_frame.customer_var,
        ):
            variable.trace_add("write", lambda *_args: self._refresh_save_button())
        for variable in (self.po_number_var, self.plan_frame.customer_var,
                         self.plan_frame.part_number_var, self.plan_frame.revision_var):
            variable.trace_add("write", self._clear_changed_po_selection)
        self.bind("<Map>", lambda _event: self._refresh_save_button(), add="+")
        register_file_drop(self, self.handle_dropped_files, include_children=True)
        self._session_saved = self._session_snapshot()

    def build_ui(self):
        self.columnconfigure(1, weight=1)

        scan_frame = ttk.Frame(self)
        scan_frame.grid(row=0, column=0, columnspan=3, sticky="ew", padx=10, pady=7)
        scan_frame.columnconfigure(1, weight=1)
        ttk.Label(scan_frame, text="Scan Traveler:").grid(row=0, column=0, padx=(0, 10))
        self.traveler_scan_entry = ttk.Entry(scan_frame, textvariable=self.traveler_scan_var)
        self.traveler_scan_entry.grid(row=0, column=1, sticky="ew")
        for key in ("<Return>", "<KP_Enter>"):
            self.traveler_scan_entry.bind(key, self.scan_traveler)
        ttk.Button(scan_frame, text="Use Traveler", command=self.scan_traveler).grid(row=0, column=2, padx=(8, 0))
        ttk.Label(scan_frame, textvariable=self.traveler_scan_status_var, style="Hint.TLabel",
                  wraplength=750).grid(row=1, column=1, columnspan=2, sticky="w", pady=(3, 0))

        fields = (
            ("PO Number:", self.po_number_var),
            ("Quantity:", self.quantity_var),
            ("Inspector:", self.inspector_var),
            ("Inspection Date:", self.inspection_date_var),
            ("Material Cert Number:", self.material_cert_number_var),
        )
        for row, (label, variable) in enumerate(fields, start=1):
            ttk.Label(self, text=label).grid(
                row=row,
                column=0,
                sticky="w",
                padx=10,
                pady=7,
            )
            field_parent = self
            if variable in (self.po_number_var, self.inspection_date_var):
                field_parent = ttk.Frame(self)
                field_parent.grid(row=row, column=1, sticky="ew", padx=10, pady=7)
                field_parent.columnconfigure(0, weight=1)
            if variable is self.inspector_var:
                entry = ttk.Combobox(
                    field_parent, textvariable=variable, state="readonly", postcommand=self._refresh_inspectors,
                )
                self.inspector_box = entry
            else:
                entry = ttk.Entry(field_parent, textvariable=variable)
            in_frame = field_parent is not self
            entry.grid(
                row=0 if in_frame else row,
                column=0 if in_frame else 1,
                sticky="ew",
                padx=0 if in_frame else 10,
                pady=0 if in_frame else 7,
            )
            if variable is self.inspection_date_var:
                ttk.Button(field_parent, text="Choose...", command=self._choose_inspection_date).grid(
                    row=0, column=1, padx=(8, 0),
                )
            if row == 1:
                ttk.Button(field_parent, text="Choose PO / Inspection...", command=self.choose_po_inspection).grid(
                    row=0, column=1, padx=(8, 0),
                )
                self.po_search = Suggestions(
                    entry, variable,
                    RecordSearch(self._po_line_records, value_key="po_number", label_keys=("label",)),
                    self._pick_po_line,
                )
            if row == 5:
                self.cert_search = Suggestions(
                    entry, variable,
                    RecordSearch(self._certificate_records, value_key="cert_number",
                                 label_keys=("cert_number", "supplier", "material", "heat_number")),
                    self._pick_certificate,
                    on_edit=self._cert_search_edited,
                )

        cert_row = len(fields) + 1
        ttk.Label(self, text="Material Certificate:").grid(
            row=cert_row, column=0, sticky="w", padx=10, pady=7
        )
        self.cert_field = FileField(
            self,
            variable=self.cert_path_var,
            title="Select Material Certificate",
            filetypes=[("PDF Files", "*.pdf"), ("All Files", "*.*")],
            kind="certificate",
            on_change=self._certificate_selected,
            readonly=True,
        )
        self.cert_field.grid(row=cert_row, column=1, columnspan=2, sticky="ew", padx=10, pady=7)
        ttk.Button(self, text="Choose from Registry...", command=self.choose_registered_certificate).grid(
            row=cert_row + 1, column=1, sticky="w", padx=10,
        )
        ttk.Label(self, text="Scan Material Tag:").grid(
            row=cert_row + 2, column=0, sticky="w", padx=10, pady=7,
        )
        scan_row = ttk.Frame(self)
        scan_row.grid(row=cert_row + 2, column=1, columnspan=2, sticky="ew", padx=10, pady=7)
        scan_row.columnconfigure(0, weight=1)
        self.material_tag_entry = ttk.Entry(scan_row, textvariable=self.material_tag_var)
        self.material_tag_entry.grid(row=0, column=0, sticky="ew")
        self.material_tag_entry.bind("<Return>", self.scan_material_tag)
        self.material_tag_entry.bind("<KP_Enter>", self.scan_material_tag)
        ttk.Button(scan_row, text="Use Tag", command=self.scan_material_tag).grid(
            row=0, column=1, padx=(8, 0),
        )
        ttk.Label(
            self, textvariable=self.material_tag_status_var, wraplength=750, style="Hint.TLabel",
        ).grid(row=cert_row + 3, column=1, columnspan=2, sticky="w", padx=10)

        button_frame = ttk.Frame(self)
        button_frame.grid(
            row=cert_row + 4,
            column=1,
            columnspan=3,
            sticky="w",
            padx=10,
            pady=15,
        )
        ttk.Button(
            button_frame,
            text="New Job",
            command=self.new_job,
        ).pack(side="left", padx=(0, 10))
        self.save_job_button = SaveButton(
            button_frame,
            text="Create Job",
            command=self.save_job,
        )
        self.save_job_button.pack(side="left", padx=(0, 10))
        ttk.Button(
            button_frame,
            text="Load Job",
            command=self.load_job,
        ).pack(side="left", padx=(0, 10))

    def _existing_job_path(self) -> Path | None:
        if self.current_job_path:
            return self.current_job_path if self.current_job_path.is_file() else None
        plan_file = self.plan_frame.current_plan_file
        folder = (
            Path(plan_file).parent if plan_file else
            self.plan_output_folder or self.plan_frame.current_folder
        )
        part = self.plan_frame.part_number_var.get().strip()
        po = self.po_number_var.get().strip()
        quantity = self.quantity_var.get().strip()
        if not folder or not part or not po or not quantity.isdecimal() or int(quantity) <= 0:
            return None
        base = Path(folder)
        if base.name.casefold() == "inspection plan":
            base = base.parent
        line_id = self._component_job_id or (
            self._selected_po_line[1] if self._selected_po_line else ""
        )
        return find_inspection_job(base, part, self.plan_frame.revision_var.get().strip(), po, line_id)

    def _refresh_save_button(self) -> None:
        try:
            self.save_job_button.configure(
                text="Save Job" if self._existing_job_path() else "Create Job", state="normal",
            )
        except (OSError, RuntimeError, ValueError) as error:
            self.save_job_button.configure(state="disabled")
            messagebox.showerror("Find Inspection Job", str(error), parent=self.winfo_toplevel())

    def _load_po_picker_lines(self) -> list[PurchaseOrderLineSummary] | None:
        database_path = get_database_target()
        window = tk.Toplevel(self)
        window.title("Choose PO / Inspection")
        window.transient(self.winfo_toplevel())
        frame = ttk.Frame(window, padding=20)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text="Loading purchase order lines...").pack(anchor=tk.W)
        progress = ttk.Progressbar(frame, mode="indeterminate", length=260)
        progress.pack(fill=tk.X, pady=10)
        progress.start(15)
        results: queue.Queue[tuple[list[PurchaseOrderLineSummary] | None, Exception | None]] = queue.Queue()
        completed: list[tuple[list[PurchaseOrderLineSummary] | None, Exception | None]] = []
        poll_id: str | None = None

        def finish():
            nonlocal poll_id
            if poll_id is not None:
                window.after_cancel(poll_id)
                poll_id = None
            progress.stop()
            window.destroy()

        def worker():
            try:
                results.put((active().production.line_summaries(database_path), None))
            except Exception as error:  # noqa: BLE001 - report all worker failures to the UI.
                logger.exception("Could not load inspection PO picker")
                results.put((None, error))

        def poll():
            nonlocal poll_id
            poll_id = None
            try:
                completed.append(results.get_nowait())
            except queue.Empty:
                poll_id = window.after(50, poll)
                return
            finish()

        def cleanup(event):
            nonlocal poll_id
            if event.widget is window and poll_id is not None:
                window.after_cancel(poll_id)
                poll_id = None

        ttk.Button(frame, text="Cancel", command=finish).pack(anchor=tk.E)
        window.protocol("WM_DELETE_WINDOW", finish)
        window.bind("<Escape>", lambda _event: finish())
        window.bind("<Destroy>", cleanup)
        center_window(window, self)
        previous_grab = window.grab_current()
        window.grab_set()
        threading.Thread(target=worker, name="inspection-po-picker", daemon=True).start()
        poll_id = window.after(50, poll)
        self.wait_window(window)
        if previous_grab is not None and previous_grab.winfo_exists():
            previous_grab.grab_set()
        if not completed:
            return None
        lines, error = completed[0]
        if error is not None:
            raise DatabaseError(f"Could not load purchase order lines: {error}") from error
        if get_database_target() != database_path:
            raise DatabaseError("The selected database changed while loading. Open the picker again.")
        return lines

    def _choose_inspection_date(self):
        DatePicker(self, self.inspection_date_var.get().strip(), self.inspection_date_var.set,
                   title="Inspection Date")

    def choose_po_inspection(self):
        try:
            database_path = get_database_target()
            lines = self._load_po_picker_lines()
            if lines is None:
                return
            records = [
                {
                    "id": line["line_id"], "po": line["display_number"], "customer": line["customer"],
                    "part": line["part_number"], "revision": line["revision"], "quantity": line["quantity"],
                    "line": line["position"], "status": "Closed" if line["closed"] else "Open",
                }
                for line in lines
            ]
            orders_by_line = {line["line_id"]: line["order_id"] for line in lines}
            picker = RecordPicker(
                self, "Choose PO / Inspection", records,
                (("po", "PO", 145), ("customer", "Customer", 145), ("part", "Part", 145),
                 ("revision", "Rev", 70), ("quantity", "Qty", 75), ("line", "Line", 65),
                 ("status", "Status", 75)),
                action_label="Open / Prepare",
                prompt="Choose a PO line to open its inspection or prepare a new one. Uncheck the filter to show closed lines.",
                filter_toggle=("Hide closed lines", lambda record: record["status"] != "Closed"),
                filter_when_checked=True, filter_checked_by_default=True,
            )
            if picker.result is None:
                return
            if get_database_target() != database_path:
                raise DatabaseError("The selected database changed. Open the picker again.")
            order, line = active().production.load_line(orders_by_line[picker.result], picker.result)
            build = po_review.build_for_line(line, store=active().part_builds)
            if build.customer.strip().casefold() != order.customer.strip().casefold():
                raise ValueError("The linked build's customer differs from the PO. Correct the build link first.")
            from part_builder.folders import ensure_part_build_folder
            folder = ensure_part_build_folder(current_document_root(), build)
            existing = find_inspection_job(folder, line.part_number, line.revision, order.display_number, line.entity_id)
            if existing:
                matching_lines = [
                    item for item in order.line_items
                    if (item.part_number.strip().casefold(), item.revision.strip().casefold())
                    == (line.part_number.strip().casefold(), line.revision.strip().casefold())
                ]
                if len(matching_lines) > 1 and not inspection_line_id(existing):
                    raise ValueError(
                        f"Several PO lines share this part and revision, and the inspection has no "
                        f"PO-line link:\n{existing}\nUse Load Job to review the file before choosing a line."
                    )
                load_workbook_data(existing)
                if self.confirm_and_clear_for_plan_change():
                    self.load_job(existing)
                return
            if line.entity_id in active().purchase_orders.closed_line_ids():
                raise ValueError("No saved inspection was found for this closed PO line.")
            if not messagebox.askyesno(
                "Prepare Inspection",
                "No saved inspection was found for this PO line. Load its part and fill in the job information?",
                parent=self.winfo_toplevel(),
            ):
                return
            if not self.plan_frame.select_part_build(build.entity_id):
                return
            self._select_po_line(order.entity_id, line.entity_id)
        except (DatabaseError, OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Choose PO / Inspection", str(error), parent=self.winfo_toplevel())

    def scan_traveler(self, _event=None):
        try:
            if self.current_job_path:
                raise ValueError("A saved inspection job is loaded. Use New Job before scanning another traveler.")
            traveler_id = traveler_id_from_scan(self.traveler_scan_var.get())
            job, _traveler = active().production.require_current(traveler_id)
            from part_builder.folders import ensure_part_build_folder
            root_job = active().production.top_level_job(job.entity_id)
            if root_job is None or not root_job.purchase_order_line_item_id:
                raise ValueError("This traveler is not linked to an assembly PO line.")
            version = active().production.source_version(root_job.purchase_order_id, root_job.purchase_order_line_item_id)
            po, line = active().production.load_line(root_job.purchase_order_id, root_job.purchase_order_line_item_id)
            if line.entity_id in active().purchase_orders.closed_line_ids():
                raise ValueError("This PO line is closed. Reopen it before starting a new inspection job.")
            build = active().part_builds.load(job.part_build_id) if job.parent_job_id else po_review.build_for_line(line, store=active().part_builds)
            if build is None:
                raise ValueError("The part build for this traveler is no longer available.")
            if build.customer.strip() and build.customer.strip().casefold() != po.customer.strip().casefold():
                raise ValueError("The linked build's customer differs from the PO. Correct the build link first.")
            folder = ensure_part_build_folder(current_document_root(), build)
            existing = find_inspection_job(folder, job.part_number, job.revision, po.display_number,
                                           job.purchase_order_line_item_id or job.entity_id,
                                           allow_legacy=not job.parent_job_id)
            if existing:
                active().production.require_current(traveler_id)
                if active().production.source_version(po.entity_id, line.entity_id) != version:
                    raise ValueError("The PO or traveler changed. Scan again to review the latest data.")
                if not self.confirm_and_clear_for_plan_change():
                    return "break"
                if not self.load_job(existing):
                    return "break"
                self.traveler_scan_var.set("")
                self.traveler_scan_status_var.set("Opened the existing inspection job; measurements preserved.")
                return "break"
            if not self.plan_frame.select_part_build(build.entity_id):
                self.traveler_scan_status_var.set("Traveler scan not completed; no PO information was applied.")
                return "break"
            active().production.require_current(traveler_id)
            if active().production.source_version(po.entity_id, line.entity_id) != version:
                raise ValueError("The PO or traveler changed while loading the plan. Scan again to review the latest data.")
            if job.parent_job_id:
                self._select_component_job(job.entity_id, root_job, po, build)
            else:
                self._select_po_line(po.entity_id, line.entity_id)
            self.traveler_scan_var.set("")
            self.traveler_scan_status_var.set(
                f"Loaded {job.part_number} Rev {job.revision} | PO {po.display_number} | Qty {job.quantity}."
            )
        except (DatabaseError, OSError, RuntimeError, ValueError) as error:
            self.traveler_scan_status_var.set(str(error))
            messagebox.showerror("Scan Traveler", str(error), parent=self.winfo_toplevel())
        return "break"

    def _plan_identity(self):
        return tuple(
            variable.get().strip().casefold()
            for variable in (
                self.plan_frame.customer_var, self.plan_frame.part_number_var, self.plan_frame.revision_var,
            )
        )

    def _po_line_records(self) -> list[dict]:
        customer, part, revision = self._plan_identity()
        if not customer or not part:
            return []
        records = []
        closed = active().purchase_orders.closed_line_ids()
        for summary in active().production.production_order_summaries():
            if summary["customer"].strip().casefold() != customer:
                continue
            order = active().production.load_production_order(summary["id"])
            for position, line in enumerate(order.line_items, start=1):
                if line.entity_id in closed or (
                    line.part_number.strip().casefold(), line.revision.strip().casefold()
                ) != (part, revision):
                    continue
                records.append({
                    "id": line.entity_id, "order_id": order.entity_id, "po_number": order.display_number,
                    "label": (
                        f"{order.display_number} | {order.order_type} | Due {line.due_date or '-'}"
                        f" | Qty {line.quantity} | Line {position}"
                        f" | Received {order.date_received} | {order.entity_id[:8]}"
                    ),
                })
        return records

    def _select_po_line(self, order_id: str, line_id: str) -> None:
        if self.current_job_path:
            raise ValueError("A saved inspection job is loaded. Use New Job before selecting another PO line.")
        order, line = active().production.load_line(order_id, line_id)
        if (
            line_id in active().purchase_orders.closed_line_ids()
            or (order.customer.strip().casefold(), line.part_number.strip().casefold(),
                line.revision.strip().casefold()) != self._plan_identity()
        ):
            raise ValueError("This PO line no longer matches the active plan or is closed. Choose it again.")
        self.po_number_var.set(order.display_number)
        self.quantity_var.set(str(line.quantity))
        self._selected_po_line = (order_id, line_id)
        self._component_job_id = ""
        self._selected_po_display = order.display_number
        self._selected_po_identity = self._plan_identity()
        self._refresh_save_button()

    def _select_component_job(self, job_id, root_job, order, build) -> None:
        if self.current_job_path:
            raise ValueError("A saved inspection job is loaded. Use New Job before scanning another traveler.")
        if order.entity_id != root_job.purchase_order_id or (
            build.part_number.strip().casefold(), build.revision.strip().casefold(),
        ) != (
            self.plan_frame.part_number_var.get().strip().casefold(),
            self.plan_frame.revision_var.get().strip().casefold(),
        ):
            raise ValueError("The component plan or order changed. Scan the component traveler again.")
        job = active().production.job(job_id)
        if job is None:
            raise ValueError("The component job no longer exists. Scan its traveler again.")
        self.po_number_var.set(order.display_number)
        self.quantity_var.set(str(job.quantity))
        self._selected_po_line = (root_job.purchase_order_id, root_job.purchase_order_line_item_id)
        self._component_job_id = job_id
        self._selected_po_display = order.display_number
        self._selected_po_identity = self._plan_identity()
        self._refresh_save_button()

    def _clear_changed_po_selection(self, *_args):
        if self._selected_po_line and (
            self.po_number_var.get() != self._selected_po_display
            or self._plan_identity() != self._selected_po_identity
        ):
            self._selected_po_line = None
            self._component_job_id = ""
            self._selected_po_display = ""
            self._selected_po_identity = None

    def _validated_po_line_id(self) -> str:
        if not self._selected_po_line:
            return ""
        if self._component_job_id:
            job = active().production.job(self._component_job_id)
            root = active().production.top_level_job(self._component_job_id)
            if (job is None or root is None or job.parent_job_id == "" or
                    (root.purchase_order_id, root.purchase_order_line_item_id) != self._selected_po_line):
                raise ValueError("The selected component job changed. Scan its traveler again before saving.")
            order = active().purchase_orders.load(root.purchase_order_id)
            if order is None or order.display_number != self.po_number_var.get().strip():
                raise ValueError("The selected component job's order changed. Scan its traveler again.")
            order, line = active().production.load_line(*self._selected_po_line)
            if (
                line.entity_id in active().purchase_orders.closed_line_ids()
                or (order.display_number != self.po_number_var.get().strip())
                or (job.part_number.strip().casefold(), job.revision.strip().casefold())
                != self._plan_identity()[1:]
            ):
                raise ValueError("The selected component job no longer matches this open PO and plan.")
            return job.entity_id
        order_id, line_id = self._selected_po_line
        order, line = active().production.load_line(order_id, line_id)
        if (
            line_id in active().purchase_orders.closed_line_ids()
            or order.display_number != self.po_number_var.get().strip()
            or (order.customer.strip().casefold(), line.part_number.strip().casefold(),
                line.revision.strip().casefold()) != self._plan_identity()
        ):
            raise ValueError("The selected PO line changed or was closed. Choose it again before saving.")
        return line_id

    def _default_inspector(self) -> str:
        """The signed-in employee, or blank when sign-in is off, for new and unassigned jobs."""
        return signed_in_employee(self).name

    def _refresh_inspectors(self) -> None:
        """Offer current registry names each time the list opens; a saved name outside it stays shown."""
        restricted = restricted_to_self(self)
        try:
            names = inspector_choices(self._default_inspector(), restricted=restricted)
        except (DatabaseError, OSError) as error:
            self.inspector_box.configure(values=[])
            messagebox.showerror("Inspector List Failed", str(error), parent=self.winfo_toplevel())
            return
        self.inspector_box.configure(values=names)
        if not names:
            messagebox.showinfo(
                "Inspector",
                "There are no active employees to choose from. Add them in Employee Registry.",
                parent=self.winfo_toplevel(),
            )

    def _job_form_has_content(self):
        return bool(
            self.current_job_path
            or self.po_number_var.get().strip()
            or self.quantity_var.get().strip()
            or self.inspector_var.get().strip() != self._default_inspector()
            or self.material_cert_number_var.get().strip()
            or self.cert_path_var.get().strip()
            or self.material_tag_var.get().strip()
            or self.inspection_date_var.get().strip() != date.today().isoformat()
        )

    def _session_variables(self):
        return {
            "po_number": self.po_number_var,
            "quantity": self.quantity_var,
            "inspector": self.inspector_var,
            "inspection_date": self.inspection_date_var,
            "material_cert_number": self.material_cert_number_var,
            "cert_path": self.cert_path_var,
            "material_tag": self.material_tag_var,
        }

    def _session_snapshot(self):
        return (
            read_variables(self._session_variables()),
            str(self.current_job_path) if self.current_job_path else "",
            str(self.plan_output_folder) if self.plan_output_folder else "",
            str(self.cert_source_path) if self.cert_source_path else "",
            self.certificate_id or "",
            self._saved_cert_number or "",
            self._selected_po_line,
            self._component_job_id,
        )

    # Session timeout (qms_common.session.SessionParticipant)
    session_key = "inspection_front_end.job"

    def has_unsaved_changes(self) -> bool:
        return self._session_snapshot() != self._session_saved

    def session_title(self) -> str:
        po = self.po_number_var.get().strip() or "new job"
        part = self.plan_frame.part_number_var.get().strip()
        return f"Inspection job - {po}" + (f" ({part})" if part else "")

    def session_save(self) -> None:
        if self.current_job_path:
            self.save_job()

    def session_draft(self) -> dict:
        return {
            "fields": read_variables(self._session_variables()),
            "current_job_path": str(self.current_job_path) if self.current_job_path else None,
            "plan_output_folder": str(self.plan_output_folder) if self.plan_output_folder else None,
            "cert_source_path": str(self.cert_source_path) if self.cert_source_path else None,
            "certificate_id": self.certificate_id,
            "saved_cert_number": self._saved_cert_number,
            "selected_po_line": list(self._selected_po_line) if self._selected_po_line else None,
            "component_job_id": self._component_job_id,
            "selected_po_display": self._selected_po_display,
            "selected_po_identity": list(self._selected_po_identity) if self._selected_po_identity else None,
        }

    def session_restore(self, draft: dict) -> None:
        job_path = draft.get("current_job_path")
        if job_path and Path(job_path).is_file():
            try:
                self.load_job(job_path)
            except Exception:  # noqa: BLE001 - the raw draft fields are restored below.
                self.clear_job_fields()
        else:
            self.clear_job_fields()
        write_variables(self._session_variables(), draft.get("fields", {}))
        self.current_job_path = Path(job_path) if job_path else None
        output_folder = draft.get("plan_output_folder")
        self.plan_output_folder = Path(output_folder) if output_folder else None
        cert_source = draft.get("cert_source_path")
        self.cert_source_path = Path(cert_source) if cert_source else None
        self.certificate_id = draft.get("certificate_id")
        self._selected_cert_number = self.material_cert_number_var.get() if self.certificate_id else None
        self._saved_cert_number = draft.get("saved_cert_number")
        selected_line = draft.get("selected_po_line")
        selected_identity = draft.get("selected_po_identity")
        if selected_line and len(selected_line) == 2 and selected_identity and len(selected_identity) == 3:
            self._selected_po_line = (selected_line[0], selected_line[1])
            self._component_job_id = draft.get("component_job_id", "")
            self._selected_po_display = draft.get("selected_po_display", "")
            self._selected_po_identity = (selected_identity[0], selected_identity[1], selected_identity[2])
            self._clear_changed_po_selection()
        self._session_saved = None
        self.material_tag_status_var.set("Recovered draft - check it, then Save")
        self._refresh_save_button()

    def clear_job_fields(self):
        """Clear job-specific fields and views while leaving the plan intact."""
        self.current_job_path = None
        self.cert_source_path = None
        self.certificate_id = None
        self._selected_cert_number = None
        self._saved_cert_number = None
        self._selected_po_line = None
        self._component_job_id = ""
        self._selected_po_display = ""
        self._selected_po_identity = None
        self.po_number_var.set("")
        self.quantity_var.set("")
        self.inspector_var.set(self._default_inspector())
        self.inspection_date_var.set(date.today().isoformat())
        self.material_cert_number_var.set("")
        self.cert_path_var.set("")
        self.traveler_scan_var.set("")
        self.traveler_scan_status_var.set("Scan a traveler QR, then press Enter or Use Traveler.")
        self.material_tag_var.set("")
        self.material_tag_status_var.set(
            "Click the scan field, scan an Open ERP tag, then press Enter or Use Tag."
        )
        self.inspection_frame.clear_job()
        if self.in_process_frame:
            self.in_process_frame.clear_job()
        if self.results_frame:
            self.results_frame.set_job(None)
        self._session_saved = self._session_snapshot()
        self._refresh_save_button()

    def new_job(self):
        if self._job_form_has_content() and not messagebox.askyesno(
            "New Job",
            "Clear the current job information and start a new job?",
            parent=self.winfo_toplevel(),
        ):
            return
        self.clear_job_fields()

    def confirm_and_clear_for_plan_change(self):
        """Confirm clearing job information before replacing the active plan."""
        plan_has_content = bool(
            self.plan_frame.part_number_var.get().strip()
            or self.plan_frame.revision_var.get().strip()
            or self.plan_frame.customer_var.get().strip()
            or self.plan_frame.pdf_var.get().strip()
            or self.plan_frame.tree.get_children()
        )
        if not self._job_form_has_content() and not plan_has_content:
            return True
        if not messagebox.askyesno(
            "Change Inspection Plan",
            "Changing the inspection plan will clear the current plan and "
            "job information. Continue?",
            parent=self.winfo_toplevel(),
        ):
            return False
        self.clear_job_fields()
        self.plan_output_folder = None
        return True

    def _pick_po_line(self, result: SearchResult) -> bool:
        if self.current_job_path:
            messagebox.showwarning("Select PO Line", "Use New Job before selecting another PO line.", parent=self)
            return False
        record = next((row for row in self._po_line_records() if row["id"] == result.id), None)
        if record is None:
            raise ValueError("This PO line no longer matches the plan or is closed. Search again.")
        self._select_po_line(record["order_id"], result.id)
        return True

    def _certificate_records(self) -> list[dict]:
        return [dict(id=record.entity_id, cert_number=record.cert_number, supplier=record.supplier,
                     material=record.material, heat_number=record.heat_number)
                for record in active().certificates.list_records(available_only=True)]

    def _pick_certificate(self, result: SearchResult) -> None:
        record = active().certificates.load(result.id)
        if record is None:
            raise ValueError("This certificate no longer exists. Search again.")
        self._use_registered_certificate(record)

    def _cert_search_edited(self) -> None:
        if self.certificate_id and self.material_cert_number_var.get() != self._selected_cert_number:
            self.certificate_id = None
            self._selected_cert_number = None
            self._saved_cert_number = None
            self.cert_source_path = None
            self.cert_path_var.set("")
            self.material_tag_var.set("")
            self.material_tag_status_var.set("Certificate selection cleared; select a certificate or attach a PDF.")

    def _certificate_selected(self, path):
        self.certificate_id = None
        self._selected_cert_number = None
        self._saved_cert_number = None
        self.cert_source_path = Path(path)
        self.cert_path_var.set(str(self.cert_source_path))
        self.material_tag_var.set("")
        self.material_tag_status_var.set("PDF selected manually; no material tag attached.")

    def choose_registered_certificate(self):
        record = choose_certificate(self, store=active().certificates)
        if record is None:
            return
        try:
            self._use_registered_certificate(record)
        except (DatabaseError, DocumentStoreError, OSError, ValueError) as error:
            messagebox.showerror("Material Certificates", str(error), parent=self)
            return

    def _use_registered_certificate(self, record: Certificate) -> None:
        record = active().certificates.load(record.entity_id)
        active().certificates.require_available(record)
        path = active().certificates.pdf(record)
        self.certificate_id = record.entity_id
        self._selected_cert_number = record.cert_number
        self._saved_cert_number = None
        self.cert_source_path = None
        self.material_cert_number_var.set(record.cert_number)
        self.cert_path_var.set(str(path))
        self.material_tag_var.set("")
        self.material_tag_status_var.set(
            f"Selected cert {record.cert_number} | Supplier: {record.supplier or 'Not recorded'} | "
            f"Heat / Lot: {record.heat_number or 'Not recorded'}"
        )

    def scan_material_tag(self, _event=None):
        if not self.material_tag_var.get().strip():
            # A successful scan clears the field, so a later Use Tag click must not look like a failure.
            if self.certificate_id:
                self.material_tag_status_var.set(
                    f"Tag accepted: cert {self._selected_cert_number} is already selected. "
                    "Scan another tag to change it."
                )
            else:
                self.material_tag_status_var.set("Click the scan field and scan a material tag first.")
            self.material_tag_entry.focus_set()
            return "break"
        try:
            entity_id = certificate_id_from_scan(self.material_tag_var.get())
            record = active().certificates.load(entity_id)
            self._use_registered_certificate(record)
            self.material_tag_status_var.set("Tag accepted: " + self.material_tag_status_var.get())
        except (DatabaseError, DocumentStoreError, OSError, ValueError) as error:
            self.material_tag_status_var.set("Tag not accepted. The current certificate was not changed.")
            messagebox.showerror("Scan Material Tag", str(error), parent=self)
            self.material_tag_entry.focus_set()
            self.material_tag_entry.selection_range(0, tk.END)
            return "break"
        self.material_tag_entry.focus_set()
        return "break"

    def _certificate_document(
        self, job_folder: Path, batch_id: str, *, existing_certificate_id: str | None = None,
    ) -> Document | None:
        number = self.material_cert_number_var.get().strip()
        record = active().certificates.load(self.certificate_id) if self.certificate_id else None
        if record is None and self.cert_source_path is not None:
            try:
                root = current_document_root()
            except DocumentRootNotConfigured:
                root = None
            if root is not None and to_relative(root, job_folder) is not None:
                record, _reused = active().certificates.register(
                    Certificate(cert_number=number), self.cert_source_path,
                )
            else:
                job_folder.mkdir(parents=True, exist_ok=True)
                path = file_material_certificate(self.cert_source_path, job_folder, number)
                return Document(
                    document_id="D-0001", batch_id=batch_id, document_type="Material Certificate",
                    file_name=path.name, relative_path=link_from_job(job_folder, path),
                    description="Material certificate for this PO",
                )
        if record is None:
            return None
        if record.entity_id != existing_certificate_id:
            active().certificates.require_available(record)
        if record.cert_number != number and number != self._saved_cert_number:
            raise ValueError(
                f"This PDF is registered as certificate {record.cert_number!r} (ID {record.entity_id}). "
                "Choose that record from the registry, or select a different PDF."
            )
        path = active().certificates.pdf(record)
        return Document(
            document_id=record.entity_id, batch_id=batch_id, document_type="Material Certificate",
            file_name=path.name, relative_path=link_from_job(job_folder, path),
            description="Registered material certificate",
        )

    def handle_dropped_files(self, paths):
        """Dropping an .xlsx loads that PO inspection; any other file is the material cert."""
        selected, problem = single_file_from_drop(paths, kind="file")
        if selected is None:
            messagebox.showwarning("PO Inspection", problem, parent=self.winfo_toplevel())
        elif selected.suffix.lower() == ".xlsx":
            self.load_job(selected)
        else:
            self.cert_field.set_path(selected)

    def create_job(self):
        try:
            plan_path = self.plan_frame.current_plan_file
            if plan_path:
                plan_path = Path(plan_path)
                if not self.plan_frame.part_number_var.get().strip() and plan_path.is_file():
                    self.plan_frame.display_plan(load_plan_workbook(plan_path))
                plan = self.plan_frame.get_current_plan()
                output_folder = plan_path.parent
            else:
                plan = self.plan_frame.get_current_plan()
                output_folder = (
                    self.plan_output_folder
                    or self.plan_frame.current_folder
                )
            po_number = self.po_number_var.get().strip()
            if not po_number:
                raise ValueError("Enter a PO number.")

            quantity_text = self.quantity_var.get().strip()
            try:
                quantity = int(quantity_text)
            except ValueError as exc:
                raise ValueError("Quantity must be a whole number.") from exc
            if quantity <= 0:
                raise ValueError("Quantity must be greater than zero.")

            if not plan.part_number:
                raise ValueError("The selected plan does not contain a part number.")

            if not output_folder:
                output_folder = self.plan_frame.persist_plan().parent
            job_folder, reused = job_inspection_folder(output_folder, po_number, quantity)
            workbook_path = job_folder / inspection_filename(plan.part_number, po_number)
            line_id = self._validated_po_line_id()
            if workbook_path.exists() and line_id:
                stored_line_id = inspection_line_id(workbook_path)
                if stored_line_id and stored_line_id != line_id:
                    workbook_path = workbook_path.with_stem(f"{workbook_path.stem} - LINE {line_id}")
            if (workbook_path.exists() if reused else job_folder.exists()):
                raise FileExistsError(
                    f"An inspection for this part and PO line already exists:\n"
                    f"{workbook_path}"
                )
            batch_id = f"PO-{po_number}"
            batch = Batch(
                batch_id=batch_id,
                part_number=plan.part_number,
                revision=plan.revision,
                po_number=po_number,
                expected_quantity=quantity,
                inspection_date=self.inspection_date_var.get().strip(),
                inspector=self.inspector_var.get().strip(),
                material_certificate=self.material_cert_number_var.get().strip(),
                status="In Progress",
            )

            document = self._certificate_document(job_folder, batch_id)
            if not self.plan_frame.current_folder and not self.plan_frame.current_plan_file:
                self.plan_frame.current_folder = str(output_folder)
            self.plan_frame.persist_plan()
            plan = self.plan_frame.get_current_plan()
            if plan.inspection_pdf:
                plan.inspection_pdf = str(file_inspection_pdf(
                    Path(plan.inspection_pdf), Path(output_folder), plan.part_number, plan.revision,
                ))
            documents = [document] if document else []
            job_folder.mkdir(parents=True, exist_ok=True)

            inspection = InspectionWorkbook(
                plan=plan,
                batch=batch,
                documents=documents,
            )
            create_workbook(
                workbook_path,
                inspection,
            )
            if line_id:
                from ..traveler_jobs import update_job_header
                update_job_header(workbook_path, line_id=line_id, po_number=po_number,
                                  quantity=quantity, part=plan.part_number, revision=plan.revision)
            self.current_job_path = workbook_path
            self.plan_frame.pdf_source_path = Path(plan.inspection_pdf) if plan.inspection_pdf else None
            self.plan_frame.pdf_var.set(plan.inspection_pdf)
            if document:
                if document.description == "Registered material certificate":
                    self.certificate_id = document.document_id
                    self._selected_cert_number = batch.material_certificate
                    self._saved_cert_number = batch.material_certificate
                self.cert_source_path = None
                self.cert_path_var.set(str((job_folder / document.relative_path).resolve()))
            self.plan_output_folder = Path(output_folder)
            self.inspection_frame.set_job(plan, batch, workbook_path)
            if self.in_process_frame:
                self.in_process_frame.set_job(plan, batch, workbook_path)
            if self.results_frame:
                self.results_frame.set_job(workbook_path)
        except (ValueError, ExcelStorageError, OSError, DocumentStoreError, DatabaseError, BadZipFile, ParseError) as error:
            messagebox.showerror("Create Job Error", str(error))
            return

        messagebox.showinfo(
            "PO Inspection Created",
            f"Created:\n{workbook_path}",
        )
        self._session_saved = self._session_snapshot()
        self._refresh_save_button()

    def load_job(self, job_path=None, *, notify=True):
        if job_path is None:
            try:
                initialdir = current_document_root()
            except DocumentRootNotConfigured:
                initialdir = None
            except (DatabaseError, OSError, DocumentStoreError) as error:
                messagebox.showerror("Load Job Error", str(error), parent=self.winfo_toplevel())
                return False
            job_path = filedialog.askopenfilename(
                parent=self.winfo_toplevel(),
                title="Select Existing PO Inspection",
                filetypes=[("Excel Inspection Workbooks", "*.xlsx")],
                initialdir=str(initialdir) if initialdir else None,
            )
        if not job_path:
            return False

        try:
            inspection = load_workbook_data(job_path)
        except (ExcelStorageError, OSError, ValueError, BadZipFile, ParseError) as error:
            messagebox.showerror("Load Job Error", str(error))
            return False

        self._selected_po_line = None
        self._component_job_id = ""
        self._selected_po_display = ""
        self._selected_po_identity = None
        self.po_number_var.set(inspection.batch.po_number)
        self.quantity_var.set(str(inspection.batch.expected_quantity))
        # A saved inspector is shown as recorded. A job with none gets the signed-in employee, and the
        # Inspection tab's copy of the batch matches so measurements are stamped with what this form shows.
        if not inspection.batch.inspector.strip():
            inspection.batch.inspector = self._default_inspector()
        self.inspector_var.set(inspection.batch.inspector)
        self.inspection_date_var.set(inspection.batch.inspection_date)
        self.material_cert_number_var.set(
            inspection.batch.material_certificate
        )

        document = next(
            (
                item for item in inspection.documents
                if item.document_type == "Material Certificate"
            ),
            None,
        )
        self.cert_source_path = None
        self.certificate_id = (
            document.document_id if document and document.description == "Registered material certificate" else None
        )
        self._saved_cert_number = inspection.batch.material_certificate if self.certificate_id else None
        self._selected_cert_number = self._saved_cert_number
        self.material_tag_var.set("")
        self.material_tag_status_var.set(
            f"Loaded job certificate: {inspection.batch.material_certificate or 'None'}. "
            "Scan a tag to select a different certificate, then Save Job."
        )
        self.cert_path_var.set(
            os.path.normpath(Path(job_path).parent / document.relative_path)
            if document and document.relative_path
            else ""
        )
        self.plan_frame.display_plan(inspection.plan)
        self.current_job_path = Path(job_path)
        job_folder = Path(job_path).parent
        if job_folder.parent.name.casefold() == "jobs":
            self.plan_output_folder = job_folder.parent.parent
        elif job_folder.name.startswith("PO "):
            self.plan_output_folder = job_folder.parent
        else:
            self.plan_output_folder = job_folder
        filename = get_inspection_filename(inspection.plan.revision)
        candidates = (
            self.plan_output_folder / filename,
            self.plan_output_folder / "INSPECTION PLAN" / filename,
        )
        plan_path = next((path for path in candidates if path.is_file()), candidates[0])
        self.plan_frame.current_folder = str(plan_path.parent)
        self.plan_frame.current_plan_file = str(plan_path)
        self.inspection_frame.set_job(inspection.plan, inspection.batch, Path(job_path))
        if self.in_process_frame:
            self.in_process_frame.set_job(
                inspection.plan,
                inspection.batch,
                Path(job_path),
            )
        if self.results_frame:
            self.results_frame.set_job(job_path)
        if notify:
            messagebox.showinfo(
                "Job Loaded",
                f"Loaded:\n{Path(job_path).name}\n\n"
                "Job information and the inspection plan are now available for review.",
            )
        self.plan_frame._session_saved = self.plan_frame._session_snapshot()
        self._session_saved = self._session_snapshot()
        self._refresh_save_button()
        return True

    def save_job(self):
        """Create or update a job, saving its reusable inspection plan as well."""
        try:
            if not self.current_job_path:
                self._validated_po_line_id()
            if not self.current_job_path:
                existing = self._existing_job_path()
                if existing and self._selected_po_line and not inspection_line_id(existing):
                    order, line = active().production.load_line(*self._selected_po_line)
                    if sum(
                        (item.part_number.strip().casefold(), item.revision.strip().casefold())
                        == (line.part_number.strip().casefold(), line.revision.strip().casefold())
                        for item in order.line_items
                    ) > 1:
                        raise ValueError(
                            "Several PO lines match this legacy inspection without a PO-line link. "
                            "Use Load Job to review it before saving."
                        )
                self.current_job_path = existing
                if self.current_job_path is None:
                    self.create_job()
                    return
            inspection = load_workbook_data(self.current_job_path)
            plan = self.plan_frame.get_current_plan()
            if not plan.part_number:
                raise ValueError("The inspection plan must contain a part number.")
            if (inspection.plan.part_number, inspection.plan.revision) != (plan.part_number, plan.revision):
                raise ValueError("The selected inspection belongs to another part/revision; it was not overwritten.")

            quantity_text = self.quantity_var.get().strip()
            try:
                quantity = int(quantity_text)
            except ValueError as exc:
                raise ValueError("Quantity must be a whole number.") from exc
            if quantity <= 0:
                raise ValueError("Quantity must be greater than zero.")
            if quantity < len(inspection.parts):
                raise ValueError("Quantity is below the recorded inspection part count. No data was changed.")

            if not self.po_number_var.get().strip():
                raise ValueError("Enter a PO number.")
            if not self.plan_frame.current_folder and not self.plan_frame.current_plan_file:
                self.plan_frame.current_folder = str(
                    self.plan_output_folder or self.current_job_path.parent
                )
            inspection.batch.po_number = self.po_number_var.get().strip()
            inspection.batch.expected_quantity = quantity
            inspection.batch.inspection_date = (
                self.inspection_date_var.get().strip()
            )
            inspection.batch.inspector = self.inspector_var.get().strip()
            inspection.batch.material_certificate = (
                self.material_cert_number_var.get().strip()
            )
            existing_certificate_id = next((
                item.document_id for item in inspection.documents
                if item.document_type == "Material Certificate"
                and item.description == "Registered material certificate"
            ), None)
            document = self._certificate_document(
                self.current_job_path.parent, inspection.batch.batch_id,
                existing_certificate_id=existing_certificate_id,
            )
            self.plan_frame.persist_plan()
            self.plan_frame.prepare_inspection_pdf(self.current_job_path.parent)
            plan = self.plan_frame.get_current_plan()
            inspection.plan = plan
            # An unchanged registry link may carry a historical material snapshot from Qt.
            if document is not None and document.document_id != existing_certificate_id:
                inspection.documents = [
                    item for item in inspection.documents if item.document_type != "Material Certificate"
                ] + [document]
            save_workbook_data(self.current_job_path, inspection)
            if document:
                if document.description == "Registered material certificate":
                    self.certificate_id = document.document_id
                    self._selected_cert_number = inspection.batch.material_certificate
                    self._saved_cert_number = inspection.batch.material_certificate
                self.cert_source_path = None
                self.cert_path_var.set(str((self.current_job_path.parent / document.relative_path).resolve()))
            self.inspection_frame.set_job(
                inspection.plan,
                inspection.batch,
                self.current_job_path,
            )
            if self.in_process_frame:
                self.in_process_frame.set_job(
                    inspection.plan,
                    inspection.batch,
                    self.current_job_path,
                )
            if self.results_frame:
                self.results_frame.set_job(self.current_job_path)
        except (ValueError, ExcelStorageError, OSError, DocumentStoreError, DatabaseError, BadZipFile, ParseError) as error:
            messagebox.showerror("Save Job Error", str(error))
            return

        messagebox.showinfo(
            "Job Saved",
            f"Saved changes to:\n{self.current_job_path}",
        )
        self._session_saved = self._session_snapshot()
        if hasattr(self.plan_frame, "_session_snapshot"):
            self.plan_frame._session_saved = self.plan_frame._session_snapshot()
        self._refresh_save_button()
