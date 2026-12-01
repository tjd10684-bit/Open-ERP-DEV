"""Job Builder's PO-driven traveler review/print screen."""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from part_builder.lifecycle import confirm_part_use
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder, PurchaseOrderLineItem
from qms_common.database import DatabaseError
from qms_common.document_window import open_record_documents
from qms_common.file_field import register_file_drop
from qms_common.folder_actions import offer_folder_move
from qms_common.generated_files import (
    complete_generated_files, confirm_generated_replacement, generated_destination,
)
from qms_common.part_stock import part_key as stock_key
from qms_common.record_folders import JOB
from qms_common.record_picker import RecordList, RecordPicker
from qms_common.save_shortcut import SaveButton
from qms_common.search_field import RecordSearch, SearchField
from qms_common.session import jsonable, read_variables
from qms_common.theme import add_theme_listener
from qms_common.tooltip import Tooltip

from .job_model import Job, JobTraveler, JobTree, PurchasedComponentRequirement
from .persistence import JobStore, JobTravelerStore
from .folders import ensure_job_folder_by_id, job_target
from .report_generator import default_report_filename, generate_report
from .stock_check import COVERS, NONE, PARTIAL, StockStatus, load_counts, save_count, stock_status
from .stock_dialog import StockDialog
from .traveler_factory import build_job_tree, validate_due_date
from . import po_review


class POReviewFrame(ttk.Frame):
    """Select a PO line, review its frozen operations, then create/update and print its traveler."""

    session_key = "job_traveler.job"

    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent, padding=16)
        self.job = Job()
        self.traveler = JobTraveler()
        self.job_tree: JobTree | None = None
        self._review_build = None
        self._due_date_overrides: dict[tuple[str, ...], str] = {}
        self._received_overrides: dict[tuple[str, ...], bool] = {}
        self._receipt_keys: dict[str, tuple[str, ...]] = {}
        self._component_rows: dict[str, tuple[str, JobTree | PurchasedComponentRequirement]] = {}
        self.current_traveler_id: str | None = None
        self._active_purchase_order: PurchaseOrder | None = None
        self._po_line_index = 0
        self.on_traveler_saved: Callable[[Job, JobTraveler], tuple[Path | None, str]] | None = None
        # The host window can restrict who may change the shelf count (Crystal Ball's permission).
        self.stock_update_allowed: Callable[[], bool] = lambda: True
        self._stock_counts: dict[tuple[str, str, str], tuple[int, str]] | None = {}
        self._stock_level = NONE
        self._stock_colors: dict[str, str] = {}
        self._build_ui()
        register_file_drop(self, self._documents, include_children=True)
        self._refresh_operation_steps()
        self.bind("<Map>", self._on_shown, add="+")

    def _on_shown(self, event: tk.Event) -> None:
        if event.widget is self:
            self.after_idle(self.auto_load_newest_po)

    def _build_ui(self) -> None:
        self._reviewed_version: tuple | None = None
        self._review_line_id = ""
        self._loading_lines = False
        self._selection_valid = False
        self._selected_po_id = ""
        toolbar = ttk.Frame(self)
        toolbar.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(toolbar, text="Find PO").pack(side=tk.LEFT)
        self.po_lookup_var = tk.StringVar(self)
        self.po_selector = SearchField(
            toolbar, textvariable=self.po_lookup_var, width=24,
            search=RecordSearch(
                # Fully closed POs drop out, as in Invoice Builder (Master Schedule > Close Line).
                lambda: PurchaseOrderStore.list_summaries(exclude_fully_closed=True, exclude_blankets=True),
                value_key="display_number", label_keys=("display_number", "customer", "date_received", "order_type"),
            ),
            on_pick=lambda result: self._load_purchase_order_for_review(result.id),
            on_edit=self._invalidate_lookup,
        )
        self.po_selector.pack(side=tk.LEFT, padx=8)
        ttk.Button(toolbar, text="Choose PO...", command=self._choose_po).pack(side=tk.LEFT)
        ttk.Button(toolbar, text="Refresh", command=self._refresh_review).pack(side=tk.LEFT, padx=8)
        self.file_label = ttk.Label(self, text="Select a PO to review its lines.", style="Hint.TLabel")
        self.file_label.pack(fill=tk.X, pady=(0, 8))

        lines = ttk.LabelFrame(self, text="PO Lines - select a line to review", padding=8)
        lines.pack(fill=tk.X, pady=(0, 8))
        self.po_lines = RecordList(
            lines, [],
            (("part_number", "Part #", 180), ("revision", "Revision", 80), ("quantity", "Qty", 80),
             ("due_date", "Due Date", 120), ("stock", "Stock", 130), ("review_status", "Traveler", 200)),
        )
        self.po_lines.tree.configure(height=4)
        self.po_lines.pack(fill=tk.X)
        self.po_lines.tree.bind("<<TreeviewSelect>>", self._line_selected)
        self.po_lines.tree.bind("<Double-1>", lambda _event: self._retry_line())

        header = ttk.LabelFrame(self, text="Job Info - from selected PO line (read-only)", padding=10)
        header.pack(fill=tk.X, pady=(0, 8))
        self.part_number_var = tk.StringVar(self)
        self.revision_var = tk.StringVar(self)
        self.customer_var = tk.StringVar(self)
        self.po_number_var = tk.StringVar(self)
        self.quantity_var = tk.StringVar(self)
        self.due_date_var = tk.StringVar(self)
        for index, (label, variable) in enumerate((
            ("PO #", self.po_number_var), ("Customer", self.customer_var),
            ("Part #", self.part_number_var), ("Revision", self.revision_var),
            ("Quantity", self.quantity_var), ("Due Date", self.due_date_var),
        )):
            row, pair = divmod(index, 2)
            column = pair * 2
            ttk.Label(header, text=label).grid(row=row, column=column, sticky=tk.W, padx=(0, 8), pady=3)
            ttk.Entry(header, textvariable=variable, state="readonly", width=24).grid(
                row=row, column=column + 1, sticky=tk.EW, padx=(0, 16), pady=3,
            )
            header.columnconfigure(column + 1, weight=1)
        self.part_build_label = ttk.Label(header, style="Hint.TLabel")
        self.part_build_label.grid(row=3, column=0, columnspan=4, sticky=tk.W)
        self.stock_label = ttk.Label(header, wraplength=640)
        self.stock_label.grid(row=4, column=0, columnspan=3, sticky=tk.W, pady=(4, 0))
        self.stock_button = ttk.Button(header, text="Update Stock...", command=self._update_stock, state="disabled")
        self.stock_button.grid(row=4, column=3, sticky=tk.E, pady=(4, 0))
        add_theme_listener(self.stock_label, self._recolor_stock)
        self.review_status = ttk.Label(self, text="Select a PO line.", wraplength=850, style="Hint.TLabel")
        self.review_status.pack(fill=tk.X, pady=(0, 8))
        self.relink_frame = ttk.Frame(self)
        self.relink_prompt = ttk.Label(self.relink_frame, text="Relink to existing part")
        self.relink_prompt.pack(side=tk.LEFT, padx=(0, 8))
        self.relink_link = ttk.Label(self.relink_frame, cursor="hand2", takefocus=True,
                                    font=("", 10, "underline"))
        add_theme_listener(self.relink_link, lambda colors: self.relink_link.configure(foreground=colors["charge"]))
        self.relink_link.bind("<Button-1>", lambda _event: self._relink_selected())
        self.relink_link.bind("<Return>", lambda _event: self._relink_selected())
        self.relink_link.bind("<space>", lambda _event: self._relink_selected())
        self.relink_choice = ttk.Combobox(self.relink_frame, state="readonly", width=65)
        self.relink_choice.bind("<<ComboboxSelected>>", lambda _event: self._relink_selected())
        self._relink_candidates: list[dict[str, str]] = []
        self._relink_version: tuple | None = None
        components = ttk.LabelFrame(self, text="Assembly Components", padding=8)
        self.component_frame = components
        self.component_tree = ttk.Treeview(
            components, columns=("kind", "part", "revision", "quantity", "due_date", "status"),
            show="tree headings", height=4,
        )
        self.component_tree.column("#0", width=32, minwidth=24, stretch=False)
        for key, label, width in (
            ("kind", "Type", 100), ("part", "Part / Requirement", 220), ("revision", "Rev", 65),
            ("quantity", "Required Qty", 95), ("due_date", "Due Date", 110), ("status", "Readiness", 110),
        ):
            self.component_tree.heading(key, text=label)
            self.component_tree.column(key, width=width, minwidth=45)
        self.component_tree.pack(fill=tk.X)
        self.component_tree.bind("<Double-1>", self._edit_component_cell)
        self.component_tree.bind("<<TreeviewSelect>>", self._component_selection_changed)
        self.component_readiness = ttk.Label(components, text="", style="Hint.TLabel")
        self.component_readiness.pack(anchor=tk.W, pady=(4, 0))
        actions = ttk.Frame(self)
        self.actions = actions
        actions.pack(fill=tk.X, pady=(0, 8))
        self.save_button = SaveButton(actions, text="Create Traveler", command=self._save_selected)
        self.save_tooltip = Tooltip(self.save_button, "Saves record to database.")
        self.report_button = ttk.Button(actions, text="Generate PDF", command=self._generate_report)
        self.component_report_button = ttk.Button(
            actions, text="Component PDF...", command=self._generate_component_report,
        )
        self.packet_button = ttk.Button(actions, text="Traveler Packet...", command=self._traveler_packet)
        for button in (self.save_button, self.report_button, self.component_report_button, self.packet_button):
            button.pack(side=tk.LEFT, padx=(0, 8))
            button.configure(state="disabled")
        self._review_buttons = (
            self.save_button, self.report_button, self.component_report_button, self.packet_button,
        )
        steps = ttk.LabelFrame(self, text="Operation Review", padding=8)
        steps.pack(fill=tk.BOTH, expand=True)
        self.steps_tree = ttk.Treeview(
            steps, columns=("position", "op_type", "description", "value_add"), show="headings", height=8,
        )
        for key, label, width in (
            ("position", "Step", 60), ("op_type", "Op Type", 150),
            ("description", "Description", 450), ("value_add", "Value Add", 90),
        ):
            self.steps_tree.heading(key, text=label)
            self.steps_tree.column(key, width=width, minwidth=50)
        self.steps_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll = ttk.Scrollbar(steps, orient=tk.VERTICAL, command=self.steps_tree.yview)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.steps_tree.configure(yscrollcommand=scroll.set)

    def _refresh_operation_steps(self) -> None:
        self.steps_tree.delete(*self.steps_tree.get_children())
        for index, step in enumerate(self.traveler.operation_steps, start=1):
            self.steps_tree.insert(
                "", tk.END, iid=str(index),
                values=(
                    index,
                    step.op_type if step.step_kind == "operation" else "Note",
                    step.description,
                    "Yes" if step.value_add else "No",
                ),
            )

    def _refresh_component_tree(self) -> None:
        selected = self.component_tree.selection()
        expanded = {iid: self.component_tree.item(iid, "open") for iid in self._component_rows}
        self.component_tree.delete(*self.component_tree.get_children())
        self._component_rows.clear()
        self._receipt_keys.clear()
        tree = self.job_tree
        if tree is None or not tree.children and not tree.purchased_requirements:
            self.component_frame.pack_forget()
            self._component_selection_changed()
            return

        def append_node(node: JobTree, parent_iid: str = "") -> None:
            iid = "job:" + "/".join(node.component_path)
            status = "Complete" if node.job.status.casefold() == "complete" else "Open"
            self.component_tree.insert(
                parent_iid, tk.END, iid=iid,
                values=("Manufactured", node.job.part_number, node.job.revision,
                        node.job.quantity, node.job.due_date, status),
                open=expanded.get(iid, True),
            )
            self._component_rows[iid] = ("job", node)
            for requirement in node.purchased_requirements:
                key = (*node.component_path, requirement.source_expense_id)
                req_iid = "req:" + "/".join(key)
                self.component_tree.insert(
                    iid, tk.END, iid=req_iid,
                    values=("Purchased", requirement.name, "", requirement.required_quantity, "",
                            "Received" if requirement.received else "Needed"),
                )
                self._component_rows[req_iid] = ("requirement", requirement)
                self._receipt_keys[req_iid] = key
            for child in node.children:
                append_node(child, iid)

        for child in tree.children:
            append_node(child)
        for requirement in tree.purchased_requirements:
            iid = f"req:{requirement.source_expense_id}"
            self.component_tree.insert(
                "", tk.END, iid=iid,
                values=("Purchased", requirement.name, "", requirement.required_quantity, "",
                        "Received" if requirement.received else "Needed"),
            )
            self._component_rows[iid] = ("requirement", requirement)
            self._receipt_keys[iid] = (requirement.source_expense_id,)
        self.component_frame.pack(fill=tk.X, pady=(0, 8), before=self.actions)
        all_requirements = []
        all_jobs = []

        def gather(node: JobTree) -> None:
            all_requirements.extend(node.purchased_requirements)
            all_jobs.extend(node.children)
            for child in node.children:
                gather(child)

        gather(tree)
        ready = sum(item.received for item in all_requirements) + sum(
            item.job.status.casefold() == "complete" for item in all_jobs
        )
        total = len(all_requirements) + len(all_jobs)
        self.component_readiness.configure(
            text=f"Ready: {ready} of {total} (informational). Double-click a due date or Received status to edit; "
            "save with the traveler. Edited dates stay fixed.",
        )
        self.component_tree.selection_set([iid for iid in selected if self.component_tree.exists(iid)])
        self._component_selection_changed()

    def _component_selection_changed(self, _event=None) -> None:
        selection = self.component_tree.selection()
        record = self._component_rows.get(selection[0]) if selection else None
        enabled = bool(
            self.current_traveler_id and record and isinstance(record[1], JobTree)
            and record[1].job.entity_id != self.job.entity_id
            and not self.has_unsaved_changes() and self.report_button.instate(["!disabled"])
        )
        self.component_report_button.configure(state="normal" if enabled else "disabled")

    def _refresh_job_tree(self) -> None:
        if self._review_build is None or self._active_purchase_order is None:
            self.job_tree = None
            self._refresh_component_tree()
            return
        tree = po_review.build_review_tree(
            self._active_purchase_order, self._active_purchase_order.line_items[self._po_line_index],
            self._review_build,
            existing_job=self.job if self.current_traveler_id else None,
            existing_traveler=self.traveler if self.current_traveler_id else None,
            due_date_overrides=self._due_date_overrides,
            received_overrides=self._received_overrides,
        )
        self.job_tree = tree
        if not self.current_traveler_id:
            self.job, self.traveler = tree.job, tree.traveler
        self._refresh_component_tree()
        if self.has_unsaved_changes():
            self.review_status.configure(
                text="Unsaved component changes. Save with Create / Update Traveler before printing.",
                style="Warning.TLabel",
            )
            for button in (self.report_button, self.component_report_button, self.packet_button):
                button.configure(state="disabled")

    def _edit_component_cell(self, event: tk.Event) -> None:
        iid = self.component_tree.identify_row(event.y)
        column = self.component_tree.identify_column(event.x)
        record = self._component_rows.get(iid)
        if not record:
            return
        _, item = record
        if isinstance(item, JobTree) and column == "#5":
            node = item
            value = simpledialog.askstring(
                "Component Due Date", f"Due date for {node.job.part_number}:",
                initialvalue=node.job.due_date, parent=self,
            )
            if value is None:
                return
            try:
                self._due_date_overrides[node.component_path] = validate_due_date(value)
                self._refresh_job_tree()
            except (DatabaseError, OSError, RuntimeError, ValueError) as error:
                messagebox.showerror("Component Due Date", str(error), parent=self)
        elif isinstance(item, PurchasedComponentRequirement) and column == "#6":
            requirement = item
            try:
                self._received_overrides[self._receipt_keys[iid]] = not requirement.received
                self._refresh_job_tree()
            except (DatabaseError, OSError, RuntimeError, ValueError) as error:
                messagebox.showerror("Purchased Component", str(error), parent=self)

    def _confirm_discard_components(self) -> bool:
        if not self.has_unsaved_changes():
            return True
        if not messagebox.askyesno(
            "Unsaved Component Changes", "Discard the edited component dates and Received changes?",
            parent=self,
        ):
            if self._active_purchase_order:
                self.po_lookup_var.set(self._active_purchase_order.display_number)
            if self.po_lines.tree.exists(self._review_line_id):
                self.po_lines.tree.selection_set(self._review_line_id)
            if self._reviewed_version is not None and self._review_build is not None:
                self._selection_valid = True
                self.save_button.configure(state="normal")
                self.review_status.configure(
                    text="Unsaved component changes. Save with Create / Update Traveler before printing.",
                    style="Warning.TLabel",
                )
            return False
        self._due_date_overrides.clear()
        self._received_overrides.clear()
        return True

    def _invalidate_lookup(self) -> None:
        if self._active_purchase_order and self.po_lookup_var.get() == self._active_purchase_order.display_number:
            return
        self._selection_valid = False
        self._hide_relink()
        for button in self._review_buttons:
            button.configure(state="disabled")
        self.review_status.configure(text="Choose a matching PO to review it.", style="Hint.TLabel")

    def auto_load_newest_po(self) -> None:
        if self._selected_po_id:
            return
        try:
            newest = PurchaseOrderStore.newest_id(
                exclude_prefix="INT", exclude_blankets=True, exclude_fully_closed=True,
            )
            if newest:
                self._load_purchase_order_for_review(newest)
        except (DatabaseError, OSError, RuntimeError, ValueError, BadZipFile, ParseError) as error:
            messagebox.showerror("Traveler Review", str(error), parent=self)

    def _choose_po(self) -> None:
        try:
            selected = RecordPicker(
                self, "Choose PO for Traveler Review",
                PurchaseOrderStore.list_summaries(exclude_fully_closed=True, exclude_blankets=True),
                (("display_number", "PO / Release", 170), ("customer", "Customer", 240),
                 ("date_received", "Received", 140), ("order_type", "Type", 100)),
            ).result
            if selected:
                self._load_purchase_order_for_review(selected)
        except (DatabaseError, OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Traveler Review", str(error), parent=self)

    def _refresh_review(self) -> None:
        if self._selected_po_id:
            self._load_purchase_order_for_review(self._selected_po_id, self._review_line_id)
        else:
            self._choose_po()

    def _load_purchase_order_for_review(
        self, purchase_order_id: str, line_id: str = "", traveler_id: str | None = None,
    ) -> bool:
        if not self._confirm_discard_components():
            return False
        self._selection_valid = False
        for button in self._review_buttons:
            button.configure(state="disabled")
        try:
            po = PurchaseOrderStore.load(purchase_order_id)
            if po is None:
                raise ValueError("The PO no longer exists.")
            if po.order_type == "Blanket":
                raise ValueError("Choose a Standard PO or Release, not a Blanket commitment.")
            from qms_common.database import open_connection
            from .persistence import ensure_schema
            with open_connection() as connection:
                ensure_schema(connection)
                mismatches = po_review.out_of_sync_lines(connection, po.entity_id)
            jobs = JobStore.list_for_purchase_order(po.entity_id)
            covered = {job["purchase_order_line_item_id"] for job in jobs}
            self._stock_counts = self._read_stock_counts()
            records = []
            for line in po.line_items:
                status = self._line_stock(po.customer, line.part_number, line.revision, line.quantity)
                records.append(dict(
                    id=line.entity_id, part_number=line.part_number, revision=line.revision,
                    quantity=line.quantity, due_date=line.due_date,
                    stock=status.column_text if status else "-",
                    review_status="OUT OF SYNC" if line.entity_id in mismatches else
                    ("Saved traveler" if line.entity_id in covered else "Not created"),
                ))
            self._active_purchase_order = po
            self._selected_po_id = po.entity_id
            self.po_lookup_var.set(po.display_number)
            self._loading_lines = True
            self.po_lines.records = records
            self.po_lines.refresh()
            if line_id and not any(line.entity_id == line_id for line in po.line_items):
                raise ValueError("The requested PO line no longer exists. Choose another line.")
            wanted = line_id if any(line.entity_id == line_id for line in po.line_items) else (
                po.line_items[0].entity_id if po.line_items else ""
            )
            if wanted:
                self.po_lines.search_var.set("")
                self.po_lines.tree.selection_set(wanted)
                self.po_lines.tree.focus(wanted)
            self._loading_lines = False
            if wanted:
                return self._review_line(wanted, traveler_id)
            self._clear_review()
            self.review_status.configure(text="This PO has no lines.", style="Hint.TLabel")
            return True
        except (DatabaseError, OSError, RuntimeError, ValueError) as error:
            self._loading_lines = False
            self._clear_review()
            messagebox.showerror("Traveler Review", str(error), parent=self)
            return False

    def _clear_review(self) -> None:
        self._hide_relink()
        self.save_button.configure(text="Create Traveler")
        self._selection_valid = False
        self._review_line_id = ""
        self.current_traveler_id = None
        self.job, self.traveler = Job(), JobTraveler()
        self.job_tree = None
        self._review_build = None
        self._due_date_overrides.clear()
        self._received_overrides.clear()
        self._refresh_component_tree()
        for variable in self._session_variables().values():
            variable.set("")
        self._refresh_operation_steps()
        self.part_build_label.configure(text="")
        self._show_stock()
        self.file_label.configure(text="No traveler selected.")
        for button in self._review_buttons:
            button.configure(state="disabled")

    # ---------- shelf stock (Crystal Ball's hand counts) ----------

    @staticmethod
    def _read_stock_counts() -> dict[tuple[str, str, str], tuple[int, str]] | None:
        try:
            return load_counts()
        except (DatabaseError, OSError, RuntimeError, ValueError):
            return None

    def _line_stock(self, customer: str, part_number: str, revision: str, quantity: int) -> StockStatus | None:
        if self._stock_counts is None:
            return None
        return stock_status(self._stock_counts, customer, part_number, revision, quantity)

    def _selected_part(self) -> tuple[str, str, str, int]:
        try:
            quantity = int(self.quantity_var.get().replace(",", "") or 0)
        except ValueError:
            quantity = 0
        return (self.customer_var.get(), self.part_number_var.get(), self.revision_var.get(), quantity)

    def _show_stock(self) -> None:
        customer, part_number, revision, quantity = self._selected_part()
        if not part_number:
            self.stock_label.configure(text="")
            self.stock_button.configure(state="disabled")
            return
        status = self._line_stock(customer, part_number, revision, quantity)
        if status is None:
            self._stock_level = NONE
            self.stock_label.configure(text="Stock: not available right now.")
        else:
            self._stock_level = status.level
            self.stock_label.configure(text=status.message)
        self._recolor_stock()
        self.stock_button.configure(state="normal")

    def _recolor_stock(self, colors: dict[str, str] | None = None) -> None:
        if colors is not None:
            self._stock_colors = colors
        if not self._stock_colors:
            return
        role = {COVERS: "success", PARTIAL: "calendar_due_soon"}.get(self._stock_level, "note")
        self.stock_label.configure(foreground=self._stock_colors[role])

    def _update_stock(self) -> None:
        customer, part_number, revision, _quantity = self._selected_part()
        if not part_number:
            return
        if not self.stock_update_allowed():
            messagebox.showinfo(
                "Update Stock", "You don't have access to change stock counts. Ask an administrator.", parent=self,
            )
            return
        current = (self._stock_counts or {}).get(stock_key(customer, part_number, revision))
        dialog = StockDialog(
            self, "Update Stock",
            f"Parts on the shelf for {part_number}" + (f" Rev {revision}" if revision else "")
            + ".\nToday's date is recorded as the count date. Leave blank to clear.",
            None if current is None else current[0],
        ).wait()
        if not dialog.accepted:
            return
        try:
            save_count(customer, part_number, revision, dialog.count)
        except (DatabaseError, OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Update Stock", str(error), parent=self)
            return
        self._refresh_stock()

    def _refresh_stock(self) -> None:
        """Re-read the counts and update the list and the line summary without reloading the PO."""
        self._stock_counts = self._read_stock_counts()
        po = self._active_purchase_order
        if po is not None:
            lines = {line.entity_id: line for line in po.line_items}
            for record in self.po_lines.records:
                line = lines.get(record["id"])
                if line is not None:
                    status = self._line_stock(po.customer, line.part_number, line.revision, line.quantity)
                    record["stock"] = status.column_text if status else "-"
            self._loading_lines = True
            try:
                self.po_lines.refresh()
            finally:
                self._loading_lines = False
        self._show_stock()

    def _hide_relink(self) -> None:
        self.relink_frame.pack_forget()
        self.relink_link.pack_forget()
        self.relink_choice.pack_forget()
        self._relink_candidates = []
        self._relink_version = None

    def _offer_relink(self, line: PurchaseOrderLineItem, version: tuple) -> None:
        self._relink_candidates = po_review.matching_builds(line)
        self._relink_version = version
        if not self._relink_candidates:
            self.review_status.configure(
                text="This PO line has no available matching part build. Link a saved build in PO Builder first.",
                style="Warning.TLabel",
            )
            return
        self.review_status.configure(text="This PO line has no available matching part build.", style="Warning.TLabel")
        self.relink_frame.pack(fill=tk.X, pady=(0, 8), after=self.review_status)
        if len(self._relink_candidates) == 1:
            self.relink_prompt.configure(text="Relink to existing part")
            build = self._relink_candidates[0]
            self.relink_link.configure(text=f"{build['part_number']} (Rev {build['revision']})")
            self.relink_link.pack(side=tk.LEFT)
        else:
            self.relink_prompt.configure(text="Please choose existing part")
            self.relink_choice.configure(values=[
                f"{build['part_number']} (Rev {build['revision']}) | {build['customer']} | {build['id']}"
                for build in self._relink_candidates
            ])
            self.relink_choice.set("")
            self.relink_choice.pack(side=tk.LEFT, fill=tk.X, expand=True)

    def _relink_selected(self) -> None:
        if not self._relink_candidates or self._relink_version is None:
            return
        index = 0 if len(self._relink_candidates) == 1 else self.relink_choice.current()
        if index < 0:
            return
        build = self._relink_candidates[index]
        if not messagebox.askyesno(
            "Relink Part Build",
            f"Relink this PO line to {build['part_number']} (Rev {build['revision']})?"
            f"\nCustomer: {build['customer']}\nBuild: {build['id']}"
            "\n\nOnly the build link will change. Existing travelers must still be reviewed and updated separately.",
            parent=self,
        ):
            return
        try:
            po_review.relink_build(
                self._selected_po_id, self._review_line_id, build["id"],
                reviewed_version=self._relink_version,
            )
            self._load_purchase_order_for_review(
                self._selected_po_id, self._review_line_id, self.current_traveler_id,
            )
        except (DatabaseError, OSError, RuntimeError, ValueError) as error:
            self._hide_relink()
            messagebox.showerror("Relink Part Build", str(error), parent=self)

    def _line_selected(self, _event=None) -> None:
        if self._loading_lines:
            return
        selected = self.po_lines.tree.selection()
        if selected and selected[0] != self._review_line_id:
            self._review_line(selected[0])

    def _retry_line(self) -> None:
        selected = self.po_lines.tree.selection()
        if selected and not self._selection_valid:
            self._review_line(selected[0])

    def _review_line(self, line_id: str, traveler_id: str | None = None) -> bool:
        if not self._confirm_discard_components():
            return False
        self._clear_review()
        try:
            po_id = self._selected_po_id
            version = po_review.source_version(po_id, line_id)
            po, line = po_review.load_line(po_id, line_id)
            self._active_purchase_order = po
            self._review_line_id = line_id
            self._po_line_index = next(i for i, item in enumerate(po.line_items) if item.entity_id == line_id)
            for name, value in po_review.expected_header(po, line).items():
                getattr(self, {"part_number": "part_number_var", "revision": "revision_var",
                               "quantity": "quantity_var", "due_date": "due_date_var",
                               "customer": "customer_var", "po_number": "po_number_var"}[name]).set(str(value))
            self.po_number_var.set(po.display_number)
            self._show_stock()
            try:
                build = po_review.build_for_line(line)
            except ValueError:
                build = None
            self._review_build = build
            saved = JobTravelerStore.list_for_po_line(po_id, line_id)
            if saved:
                if traveler_id is None and len(saved) > 1:
                    traveler_id = RecordPicker(
                        self, "Choose Saved Traveler", saved,
                        (("id", "Traveler ID", 300), ("quantity", "Qty", 80),
                         ("due_date", "Due Date", 140), ("updated_at", "Last Saved", 170)),
                        prompt="Older duplicate travelers exist for this PO line. Choose one; no copies will be deleted.",
                    ).result
                    if traveler_id is None:
                        self.review_status.configure(text="Double-click the line or Refresh to choose a saved traveler.")
                        return False
                traveler_id = traveler_id or saved[0]["id"]
                if traveler_id not in {row["id"] for row in saved}:
                    raise ValueError("The requested traveler is not linked to this PO line.")
                traveler = JobTravelerStore.load(traveler_id)
                job = JobStore.load(traveler.job_id) if traveler else None
                if traveler is None or job is None:
                    raise ValueError("The saved job/traveler is no longer available.")
                self.job, self.traveler = job, traveler
                self.current_traveler_id = traveler.entity_id
                self.save_button.configure(text="Update Traveler")
                changes = sorted(set(po_review.differences(po, line, job, traveler)
                                     + po_review.tree_changes(po_id, line_id)))
                self.file_label.configure(text=f"Saved traveler [{traveler.entity_id[:8]}]")
                self.part_build_label.configure(text="Showing saved operation instructions.")
                self.review_status.configure(
                    text=("OUT OF SYNC: " + ", ".join(changes) + ". Review, then Update Traveler before printing.")
                    if changes else "Saved traveler matches the PO. Ready to print.",
                    style="Warning.TLabel" if changes else "Hint.TLabel",
                )
                self.save_button.configure(state="normal")
                self.report_button.configure(state="disabled" if changes else "normal")
                self.packet_button.configure(state="disabled" if changes else "normal")
            else:
                if any(row["purchase_order_line_item_id"] == line_id
                       for row in JobStore.list_for_purchase_order(po_id)):
                    raise ValueError("This line has a saved job but no traveler. Repair the record before creating another job.")
                if build is None:
                    self._offer_relink(line, version)
                    return False
                self.job_tree = build_job_tree(
                    build, line.quantity, line.due_date, po.customer, po.po_number, po_id, line_id,
                )
                self.job, self.traveler = self.job_tree.job, self.job_tree.traveler
                self.file_label.configure(text="Preview only - traveler not created")
                self.part_build_label.configure(text="Preview from the linked part build; browsing does not save it.")
                self.review_status.configure(text="No saved traveler. Review operations, then Create Traveler.", style="Hint.TLabel")
                self.save_button.configure(state="normal")
            if build is None:
                self._offer_relink(line, version)
                self.save_button.configure(state="disabled")
                self.report_button.configure(state="disabled")
                self.packet_button.configure(state="disabled")
            if po_review.source_version(po_id, line_id) != version:
                raise ValueError("Records changed while loading. Refresh to review the latest data.")
            self._reviewed_version = version
            self._selection_valid = True
            self._refresh_operation_steps()
            self._refresh_job_tree()
            return True
        except (DatabaseError, OSError, RuntimeError, ValueError) as error:
            self._hide_relink()
            for button in self._review_buttons:
                button.configure(state="disabled")
            self.review_status.configure(text=str(error), style="Warning.TLabel")
            return False

    def _save_selected(self) -> None:
        if not self._selection_valid or self._reviewed_version is None:
            messagebox.showerror("Traveler Review", "Select and review a PO line first.", parent=self)
            return
        updating = self.current_traveler_id is not None
        try:
            po, line = po_review.load_line(self._selected_po_id, self._review_line_id)
            rebuild = not updating or po_review.needs_rebuild(line, self.job, self.traveler)
            if rebuild and not confirm_part_use(self, po_review.build_for_line(line)):
                return
            if updating and not messagebox.askyesno(
                "Update Traveler",
                "Update this saved job/traveler from the selected PO line?\n\n"
                + ("The part/revision changed. Operation instructions will be rebuilt from the linked build."
                   if rebuild else "Saved operation instructions will be preserved.")
                + "\n\nPreviously generated PDFs are not rewritten. Generate a fresh report/packet afterward.",
                parent=self,
            ):
                return
            removed_components: list[str] = []
            if self.job_tree:
                nodes = [self.job_tree]
                while nodes:
                    node = nodes.pop()
                    removed_components.extend(node.removed_job_ids)
                    nodes.extend(node.children)
            if removed_components and not messagebox.askyesno(
                "Remove Obsolete Component Jobs",
                f"The current BOM removes {len(removed_components)} saved component job(s).\n\n"
                "Their travelers and Shop Board routes will be removed. Continue?",
                parent=self,
            ):
                return
            job, traveler = po_review.save_reviewed(
                po.entity_id, line.entity_id,
                self.current_traveler_id if updating else None, reviewed_version=self._reviewed_version,
                due_date_overrides=self._due_date_overrides,
                received_overrides=self._received_overrides,
                allow_component_removal=bool(removed_components),
            )
            self._due_date_overrides.clear()
            self._received_overrides.clear()
            self._load_purchase_order_for_review(po.entity_id, line.entity_id, traveler.entity_id)
            if updating:
                offer_folder_move(self, "Update Traveler", JOB, job.entity_id, lambda root: job_target(root, job))
        except (DatabaseError, OSError, RuntimeError, ValueError) as error:
            if not self.has_unsaved_changes():
                self._selection_valid = False
                for button in self._review_buttons:
                    button.configure(state="disabled")
            self.review_status.configure(text=str(error), style="Warning.TLabel")
            messagebox.showerror("Traveler Review", str(error), parent=self)
            return
        if self.on_traveler_saved is not None:
            try:
                _path, note = self.on_traveler_saved(job, traveler)
                self.review_status.configure(text=note)
            except (DatabaseError, OSError, RuntimeError, ValueError) as error:
                messagebox.showerror(
                    "Traveler Saved - Inspection Setup Needs Attention",
                    f"The traveler was saved. Inspection setup was not completed:\n{error}\n\n"
                    "Existing inspection data was not replaced. Correct the problem and Update Traveler to retry.",
                    parent=self,
                )

    def _print_ready(self) -> bool:
        if self.has_unsaved_changes():
            messagebox.showerror(
                "Traveler Review", "Save the component changes with Create / Update Traveler before printing.",
                parent=self,
            )
            return False
        try:
            if not self._selection_valid or not self.current_traveler_id:
                raise ValueError("Select a PO line and create its traveler before printing.")
            if po_review.source_version(self._selected_po_id, self._review_line_id) != self._reviewed_version:
                raise ValueError("The PO, part build or traveler changed since review. Review the refreshed line before printing.")
            job, traveler = po_review.require_current(self.current_traveler_id)
            if (job.purchase_order_id, job.purchase_order_line_item_id) != (self._selected_po_id, self._review_line_id):
                raise ValueError("The selected PO line changed. Refresh before printing.")
            if po_review.source_version(self._selected_po_id, self._review_line_id) != self._reviewed_version:
                raise ValueError("Records changed while preparing the traveler. Refresh before printing.")
            self.job, self.traveler = job, traveler
            return True
        except (DatabaseError, OSError, ValueError) as error:
            messagebox.showerror("Traveler Review", str(error), parent=self)
            self._refresh_review()
            return False

    def _report_component_context(
        self, job: Job | None = None,
    ) -> tuple[str, list[tuple[str, str, str, str, str]]]:
        job = job or self.job
        if job.parent_job_id:
            parent = JobStore.load(job.parent_job_id)
            if parent is None:
                raise ValueError("The parent assembly job no longer exists.")
            reference = f"{parent.part_number} Rev {parent.revision} | PO {job.po_number}"
        else:
            reference = ""
        rows = [
            ("Manufactured", child.part_number, child.revision, str(child.quantity),
             f"Job {child.entity_id[:8]}")
            for child in JobStore.children(job.entity_id)
        ]
        rows.extend(
            ("Purchased", item.name, "", f"{item.required_quantity:g}",
             "Received" if item.received else "Needed")
            for item in JobStore.purchased_requirements(job.entity_id)
        )
        return reference, rows

    def _generate_component_report(self) -> None:
        selection = self.component_tree.selection()
        record = self._component_rows.get(selection[0]) if selection else None
        if not record or not isinstance(record[1], JobTree) or not self._active_purchase_order:
            return
        if not self._print_ready():
            return
        node = record[1]
        try:
            travelers = JobTravelerStore.list_for_job(node.job.entity_id)
            if len(travelers) != 1:
                raise ValueError("Update the assembly traveler before printing this component traveler.")
            job, traveler = po_review.require_current(travelers[0].entity_id)
            if job.entity_id != node.job.entity_id:
                raise ValueError("The selected component changed. Refresh the assembly traveler and try again.")
        except (DatabaseError, OSError, ValueError) as error:
            messagebox.showerror("Component Traveler", str(error), parent=self)
            return

        result = generated_destination(
            self, "Generate Component Traveler PDF",
            lambda root: ensure_job_folder_by_id(root, job.entity_id),
            default_report_filename(traveler, self._active_purchase_order.display_number),
            extension=".pdf", filetypes=[("PDF Document", "*.pdf")],
        )
        if result is None:
            return
        destination, managed = result
        if not confirm_generated_replacement(self, "Replace Component Traveler PDF", [destination]):
            return
        if not self._print_ready():
            return
        try:
            job, traveler = po_review.require_current(traveler.entity_id)
            assembly_reference, component_rows = self._report_component_context(job)
            path = generate_report(
                traveler, destination, order_reference=self._active_purchase_order.display_number,
                assembly_reference=assembly_reference, component_requirements=component_rows,
            )
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Generate Component PDF", str(error), parent=self)
            return
        complete_generated_files(
            self, "Component Traveler PDF Generated", [path], downloads_subfolder="Open ERP - Travelers",
            erp_message=("ERP copy saved in the component job's traveler folder." if managed else
                         f"Saved at the chosen location (not an ERP copy):\n{path}"),
        )

    def _generate_report(self) -> None:
        if not self._print_ready():
            return
        result = generated_destination(
            self, "Generate Traveler PDF", lambda root: ensure_job_folder_by_id(root, self._saved_job_id()),
            default_report_filename(self.traveler, self._active_purchase_order.display_number),
            extension=".pdf", filetypes=[("PDF Document", "*.pdf")],
        )
        if result is None:
            return
        destination, managed = result
        if not confirm_generated_replacement(self, "Replace Traveler PDF", [destination]) or not self._print_ready():
            return
        try:
            assembly_reference, component_rows = self._report_component_context()
            path = generate_report(
                self.traveler, destination,
                order_reference=self._active_purchase_order.display_number,
                assembly_reference=assembly_reference,
                component_requirements=component_rows,
            )
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Generate PDF", str(error), parent=self)
            return
        complete_generated_files(
            self, "Traveler PDF Generated", [path], downloads_subfolder="Open ERP - Travelers",
            erp_message=("ERP copy saved in the job's traveler folder." if managed else
                         f"Saved at the chosen location (not an ERP copy):\n{path}"),
        )

    def _traveler_packet(self) -> None:
        if not self._print_ready():
            return
        from .document_gathering import DocumentPart, collect_documents
        from qms_common.document_store import (
            DOCUMENT_PACKETS_FOLDER, current_document_root, ensure_folder, sanitize_component,
        )
        from qms_common.pdf_packet import PdfPacketDialog
        try:
            root = current_document_root()
            gathered = collect_documents(
                root, self.job.customer,
                [DocumentPart(self.job.part_number, self.job.revision,
                              self._review_line_id, self.job.part_build_id)],
                self._selected_po_id,
            )
            filename = default_report_filename(self.traveler, self._active_purchase_order.display_number)
            if not any(path.name.casefold() == filename.casefold() for path in gathered.paths):
                gathered.warnings.append(
                    "No saved PDF for this traveler was found. Use Generate PDF to save it "
                    "in the ERP job folder, then gather documents again."
                )
            job_folder = ensure_job_folder_by_id(root, self._saved_job_id())
            packet_folder = ensure_folder(root, (job_folder.relative_to(root) / DOCUMENT_PACKETS_FOLDER).as_posix())
            PdfPacketDialog(
                self, gathered.unique_documents(),
                initialdir=packet_folder,
                filename=f"{sanitize_component(self.job.part_number)} TRAVELER PACKET.pdf",
                before_output=self._validate_packet,
                warnings=gathered.warnings,
                categories=gathered.categories,
            ).show()
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Traveler Packet", str(error), parent=self)

    def _validate_packet(self) -> None:
        if self.has_unsaved_changes():
            raise ValueError("Save the component changes before reopening the traveler packet.")
        if not self._selection_valid or not self.current_traveler_id:
            raise ValueError("The review selection changed. Reopen the traveler packet.")
        po_review.require_current(self.current_traveler_id)
        if po_review.source_version(self._selected_po_id, self._review_line_id) != self._reviewed_version:
            raise ValueError("Records changed while the packet was open. Close it and refresh the traveler review.")

    def open_po_line(self, purchase_order_id: str, line_id: str) -> bool:
        try:
            component = JobStore.load(line_id)
            if component is None or not component.parent_job_id:
                return self._load_purchase_order_for_review(purchase_order_id, line_id)
            root = JobStore.top_level(component.entity_id)
            if root is None or root.purchase_order_id != purchase_order_id:
                raise ValueError("This component no longer belongs to the selected order.")
            if not self._load_purchase_order_for_review(purchase_order_id, root.purchase_order_line_item_id):
                return False
            for iid, (_kind, item) in self._component_rows.items():
                if isinstance(item, JobTree) and item.job.entity_id == component.entity_id:
                    self.component_tree.selection_set(iid)
                    self.component_tree.focus(iid)
                    self.component_tree.see(iid)
                    self._component_selection_changed()
                    return True
            raise ValueError("This component is no longer in the current BOM. Review the assembly changes.")
        except (DatabaseError, OSError, ValueError) as error:
            messagebox.showerror("Traveler Review", str(error), parent=self)
            return False

    def _saved_job_id(self) -> str:
        return self.job.entity_id if self.current_traveler_id is not None else ""

    def _documents(self, files=()):
        title = "Job Documents"
        if not self._selection_valid:
            messagebox.showerror(title, "Select and review a PO line first.", parent=self)
            return
        job_id = self._saved_job_id()
        if not job_id:
            messagebox.showinfo(title, "Save the traveler first.", parent=self)
            return
        return open_record_documents(self, title, lambda root: ensure_job_folder_by_id(root, job_id), files)

    # Session timeout (qms_common.session.SessionParticipant)

    def _session_variables(self) -> dict[str, tk.Variable]:
        return {
            "part_number": self.part_number_var,
            "revision": self.revision_var,
            "customer": self.customer_var,
            "po_number": self.po_number_var,
            "quantity": self.quantity_var,
            "due_date": self.due_date_var,
        }

    def has_unsaved_changes(self) -> bool:
        return bool(self._due_date_overrides or self._received_overrides)

    def session_title(self) -> str:
        part = self.part_number_var.get().strip() or self.traveler.part_number or "new job"
        po_number = self.po_number_var.get().strip() or self.traveler.po_number
        return f"Job Traveler - {part}" + (f" ({po_number})" if po_number else "")

    def session_draft(self) -> dict:
        return {
            "job": jsonable(self.job),
            "traveler": jsonable(self.traveler),
            "fields": read_variables(self._session_variables()),
            "current_traveler_id": self.current_traveler_id or "",
            "active_purchase_order_id": self._active_purchase_order.entity_id if self._active_purchase_order else "",
            "po_line_index": self._po_line_index,
            "component_edits": {
                "dates": [{"path": list(path), "value": value} for path, value in self._due_date_overrides.items()],
                "receipts": [{"path": list(path), "value": value} for path, value in self._received_overrides.items()],
                "version": jsonable(self._reviewed_version),
            } if self.has_unsaved_changes() else None,
            "component_selection": next(iter(self.component_tree.selection()), ""),
        }

    def session_save(self) -> None:
        # Review-only selections must never be autosaved as jobs.
        if self.has_unsaved_changes():
            raise ValueError("Save the component changes explicitly with Create / Update Traveler in Job Builder.")

    def session_restore(self, draft: dict) -> None:
        job = draft.get("job", {})
        po_id = job.get("purchase_order_id") or draft.get("active_purchase_order_id")
        if not po_id:
            raise ValueError("This legacy draft has no saved PO. Recreate the order in PO Builder first; the draft is retained.")
        if not self._load_purchase_order_for_review(po_id, job.get("purchase_order_line_item_id", "")):
            raise ValueError("Could not restore the PO review. The legacy draft is retained.")
        edits = draft.get("component_edits")
        if edits:
            if edits["version"] != jsonable(self._reviewed_version):
                raise ValueError("Records changed since the component draft. The draft is retained; review the saved assembly.")
            self._due_date_overrides = {
                tuple(item["path"]): validate_due_date(item["value"]) for item in edits["dates"]
            }
            self._received_overrides = {tuple(item["path"]): item["value"] for item in edits["receipts"]}
            self._refresh_job_tree()
            selected = draft.get("component_selection", "")
            if self.component_tree.exists(selected):
                self.component_tree.selection_set(selected)
                self.component_tree.see(selected)
            return
        messagebox.showinfo(
            "Legacy Job Draft", "Opened the saved PO for review. Unsaved legacy job edits were not applied; "
            "Job Info now comes from the PO. Create or update its traveler explicitly.", parent=self,
        )
