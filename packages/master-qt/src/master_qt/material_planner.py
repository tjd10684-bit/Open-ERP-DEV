"""Plan bar purchases and print cut sheets using the connected workspace."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QFormLayout, QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox,
    QTreeWidget, QTreeWidgetItem, QWidget,
)

from erp_api.client import (
    ApiClient, ApiError, RemoteCertificateStore, RemoteMaterialPlannerStore, RemotePartBuildStore,
    RemotePurchaseOrderStore,
)
from material_planner.model import (
    MaterialPlan, PlanLine, format_inches, material_colors, material_totals, normalize_material, parse_bar_length,
    parse_inches, plan_from_dict,
)
from material_planner.persistence import check_order_can_be_added, part_builder_stock, refresh_from_part_builder
from material_planner.report import write_plan_pdf
from qms_common.document_store import PRODUCTION_FOLDER, ensure_folder
from qms_common.number_input import positive_whole_number
from qms_common.session_core import jsonable

from .editing import BuilderPage, ValidatedDialog, add_buttons, button, confirm_discard
from .flow_layout import flow_row
from .generated_files import complete_generated_files, confirm_generated_replacement, generated_destination
from .requests import RequestOwner, api_context
from .widgets import PO_CUSTOMER_FILTER, PageLayout, RecordPicker, hint, tree

ROLE = Qt.ItemDataRole.UserRole
PLAN_COLUMNS = (
    ("name", "Saved Plans", 210), ("sources", "Sources", 280), ("line_count", "Lines", 65),
    ("quantity", "Parts", 75), ("updated_at", "Updated", 175),
)
LINE_COLUMNS = (
    ("part", "Part #", 120), ("revision", "Rev", 54), ("quantity", "Qty", 62), ("cut", "Max cut (in)", 95),
    ("stock_note", "Stock note (Part Builder)", 220), ("material", "Material", 180), ("bar", "Bar (in)", 80),
    ("stock", "Purchase stock", 210), ("cert", "Cert", 110), ("source", "Source", 160), ("check", "Check", 340),
)
TOTAL_COLUMNS = (
    ("material", "Material to Order", 200), ("bar", "Bar (in)", 120), ("bars", "Bars", 60),
    ("feet", "Bar ft", 70), ("cuts", "Total ft", 75), ("quantity", "Parts", 65),
    ("lengths", "Max cuts (in)", 130), ("drop", "Drop (in)", 90), ("check", "Check", 340),
)


def add_row(view: QTreeWidget, key: str, values: tuple, color: str = "") -> QTreeWidgetItem:
    item = QTreeWidgetItem(view, [str(value) for value in values])
    item.setData(0, ROLE, key)
    for column in range(item.columnCount()):
        item.setToolTip(column, item.text(column))
        if color:
            item.setBackground(column, QColor(color))
            item.setForeground(column, QColor("black"))
    return item


def selected_keys(view: QTreeWidget) -> set[str]:
    return {item.data(0, ROLE) for item in view.selectedItems() if item.data(0, ROLE)}


class LineDialog(RequestOwner, ValidatedDialog):
    DRAFT_FIELDS = ("customer", "part", "rev", "quantity", "cut", "bar")

    def __init__(self, page: MaterialPlannerPage, line: PlanLine, suggestions: list[str]) -> None:
        super().__init__(page, "Edit Line" if line.part_number else "Add Line", min_width=430)
        self.page = page
        self.line = line
        form = QFormLayout(self)
        self.customer = QLineEdit(line.customer)
        self.part = QLineEdit(line.part_number)
        self.rev = QLineEdit(line.revision)
        self.quantity = QLineEdit(str(line.quantity))
        self.cut = QLineEdit(str(line.max_cut_in) if line.max_cut_in else "")
        self.bar = QLineEdit(str(line.bar_length_in) if line.bar_length_in else "")
        self.material = QComboBox()
        self.material.setEditable(True)
        self.material.addItems(suggestions)
        self.material.setCurrentText(line.material)
        for label, field in (
            ("Customer", self.customer), ("Part #", self.part), ("Revision", self.rev),
            ("Quantity", self.quantity), ("Max cut (in)", self.cut), ("Bar length (in)", self.bar),
            ("Material", self.material),
        ):
            form.addRow(label, field)
        self.stock = hint()
        self.message = hint(line.note)
        self.show_stock()
        fill = button("Fill from Part Builder", self.fill_stock)
        fill.setAutoDefault(False)
        form.addRow(fill)
        form.addRow(self.stock)
        form.addRow(self.message)
        form.addRow(self.error)
        add_buttons(self, form)

    def session_draft(self) -> dict:
        if self.busy:
            raise RuntimeError("Wait for the Part Builder lookup to finish before keeping the line draft.")
        return {
            "line": jsonable(self.line),
            "fields": {name: getattr(self, name).text() for name in self.DRAFT_FIELDS},
            "material": self.material.currentText(),
        }

    def session_restore(self, draft: dict) -> None:
        if not isinstance(draft, dict) or set(draft) != {"line", "fields", "material"}:
            raise ValueError("The material line draft has invalid fields.")
        fields = draft["fields"]
        if (not isinstance(fields, dict) or set(fields) != set(self.DRAFT_FIELDS)
                or not all(isinstance(value, str) for value in fields.values())
                or not isinstance(draft["material"], str)):
            raise ValueError("The material line draft has invalid fields.")
        line = PlanLine(**draft["line"])
        if not isinstance(line.entity_id, str) or not line.entity_id:
            raise ValueError("The material line draft has an invalid identity.")
        self.line = line
        for name, value in fields.items():
            getattr(self, name).setText(value)
        self.material.setCurrentText(draft["material"])
        self.show_stock()
        self.message.setText(line.note)

    def show_stock(self) -> None:
        self.stock.setText(" | ".join(text for text in (self.line.stock_description, self.line.stock_note) if text))

    def identity(self) -> PlanLine:
        customer, part, rev = (field.text().strip() for field in (self.customer, self.part, self.rev))
        if not part:
            raise ValueError("Enter a part number.")
        line = self.line
        if (customer, part, rev) != (line.customer, line.part_number, line.revision):
            line = replace(line, customer=customer, part_number=part, revision=rev,
                           part_build_id="", stock_description="", stock_note="", note="")
        return line

    def fill_stock(self) -> None:
        self.error.clear()
        try:
            line = self.identity()
        except ValueError as error:
            self.error.setText(str(error))
            return
        need_material = not self.material.currentText().strip()

        def read():
            stock = part_builder_stock(
                line.customer, line.part_number, line.revision, line.part_build_id, part_build_store=self.page.parts,
            )
            material = self.page.store.remembered_material(line.part_number, line.revision) if need_material else ""
            return stock, material

        def filled(result):
            stock, material = result
            if stock.max_cut_in:
                self.cut.setText(str(stock.max_cut_in).removesuffix(".0"))
            if stock.bar_length_in:
                self.bar.setText(str(stock.bar_length_in).removesuffix(".0"))
            if material:
                self.material.setCurrentText(material)
            self.line = replace(line, part_build_id=stock.part_build_id, stock_description=stock.stock_description,
                                stock_note=stock.stock_note, note=stock.note)
            self.show_stock()
            self.message.setText(stock.note or "Filled from Part Builder.")

        self.message.setText("Checking Part Builder...")
        self.launch(read, filled, lambda error: self.error.setText(str(error)), freeze=True)

    def value(self) -> PlanLine:
        return replace(
            self.identity(), quantity=positive_whole_number(self.quantity.text(), "Quantity"),
            max_cut_in=parse_inches(self.cut.text(), "Max cut"),
            bar_length_in=parse_inches(self.bar.text(), "Bar length"),
            material=" ".join(self.material.currentText().split()),
        )


class MaterialPlannerPage(BuilderPage):
    session_key = "material_planner.plan"

    def __init__(
        self, client: ApiClient | None = None, *, open_part: Callable[[str, str, str, str], None] | None = None,
    ) -> None:
        super().__init__(client)
        self.open_part = open_part
        self._active_line_editor = None
        self._pending_line_editor = None
        self._refreshing_plans = False
        if client:
            self.store = RemoteMaterialPlannerStore(client)
            self.orders = RemotePurchaseOrderStore(client)
            self.parts = RemotePartBuildStore(client)
            self.certificates = RemoteCertificateStore(client)
        self.cert_numbers: dict[str, str] = {}
        self.setWidgetResizable(True)
        self.setFrameShape(self.Shape.NoFrame)
        body = QWidget()
        layout = PageLayout(body)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(8)
        self.save_button = button("Save", self.save)
        self.save_button.setShortcut(QKeySequence.StandardKey.Save)
        self.reload_button = button("Reload Plan", lambda: self.load_plan(self.plan.entity_id))
        self.delete_button = button("Delete Plan", self.delete_plan)
        self.pdf_button = button("Cut Sheet PDF...", self.cut_sheet)
        layout.addWidget(flow_row(
            button("New Plan", self.new_plan), self.save_button, self.reload_button, self.delete_button,
            self.pdf_button, button("Refresh List", self.refresh_plans),
        ))
        self.plans = tree(PLAN_COLUMNS)
        self.plans.setSortingEnabled(False)
        self.plans.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.plans.setMinimumHeight(90)
        self.plans.setMaximumHeight(138)
        self.plans.itemSelectionChanged.connect(self.open_selected)
        layout.addWidget(self.plans, 1)
        form = QFormLayout()
        self.name, self.notes = QLineEdit(), QLineEdit()
        form.addRow("Plan name", self.name)
        form.addRow("Notes", self.notes)
        self.name.textChanged.connect(self.header_changed)
        self.notes.textChanged.connect(self.header_changed)
        layout.addLayout(form)
        self.notice = hint()
        layout.addWidget(self.notice)
        self.resume_line = button("Resume Line Draft...", self.resume_line_editor)
        self.discard_line = button("Discard Line Draft...", self.discard_line_editor)
        self.resume_line.hide()
        self.discard_line.hide()
        layout.addWidget(flow_row(self.resume_line, self.discard_line))
        self.lines = tree(LINE_COLUMNS)
        self.totals = tree(TOTAL_COLUMNS)
        self.line_actions = {
            "Edit Line...": self.edit_line, "Remove Lines": self.remove_lines,
            "Move Up": lambda: self.move_lines(-1), "Move Down": lambda: self.move_lines(1),
            "Set Material...": self.set_material, "Choose Cert...": self.choose_certificate,
            "Clear Cert": lambda: self.assign_certificate("", ""),
        }
        self.bar_actions = {
            "Set Bar Length...": self.set_bar_length, "Use Part Builder Bar Length": lambda: self.set_bar_length(True),
        }
        self.po_button = button("Add from PO...", self.add_from_po)
        layout.addWidget(flow_row(
            self.po_button, button("Add Line...", lambda: self.edit_line(new=True)),
            *(button(label, action) for label, action in self.line_actions.items()),
        ))
        layout.addWidget(self.lines, 3)
        self.lines.itemDoubleClicked.connect(lambda: self.edit_line())
        for keys, step in (("Alt+Up", -1), ("Alt+Down", 1)):
            shortcut = QShortcut(QKeySequence(keys), self.lines)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(lambda delta=step: self.move_lines(delta))
        layout.addWidget(flow_row(
            QLabel("Material to Order"), *(button(label, action) for label, action in self.bar_actions.items()),
        ))
        layout.addWidget(self.totals, 2)
        self.totals.itemDoubleClicked.connect(lambda: self.set_bar_length())
        for view in (self.lines, self.totals):
            view.setSortingEnabled(False)
            view.setMinimumHeight(114)
            view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
            view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            view.customContextMenuRequested.connect(lambda pos, table=view: self.context_menu(table, pos))
        self.setWidget(body)
        self.display(MaterialPlan(), new=True)
        if client:
            self.refresh_plans()
        else:
            self.notice.setText("Connect to a workspace to load and edit material plans.")
            body.setEnabled(False)

    def ribbon_menu(self) -> QMenu:
        menu = QMenu("Material Planner", self)
        menu.addAction("Open in Part Builder...", self.open_build).setEnabled(self.open_part is not None)
        menu.addAction("Refresh from Part Builder", self.refresh_selected).setEnabled(self.client is not None)
        return menu

    def context_menu(self, view: QTreeWidget, pos) -> None:
        item = view.itemAt(pos)
        if not item:
            return
        if not item.isSelected():
            view.setCurrentItem(item)
        menu = QMenu(self)
        if view is self.lines:
            if self.open_part:
                menu.addAction("Open in Part Builder...", self.open_build).setEnabled(len(view.selectedItems()) == 1)
            menu.addAction("Refresh from Part Builder", self.refresh_selected)
            menu.addSeparator()
        actions = self.line_actions if view is self.lines else self.bar_actions
        for label, action in actions.items():
            menu.addAction(label, action)
        menu.exec(view.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def header_changed(self) -> None:
        self.plan.name = self.name.text().strip()
        self.plan.notes = self.notes.text().strip()
        self.update_status()

    def has_unsaved_changes(self) -> bool:
        return self.dirty or self._active_line_editor is not None or self._pending_line_editor is not None

    def confirm_close(self) -> bool:
        return not self.busy and (
            not self.has_unsaved_changes() or confirm_discard(self, "Unsaved Changes")
        )

    def _set_pending_line(self, pending: dict | None) -> None:
        self._pending_line_editor = pending
        self.resume_line.setVisible(pending is not None)
        self.discard_line.setVisible(pending is not None)

    def session_title(self) -> str:
        return f"Material plan - {self.name.text().strip() or 'new plan'}"

    def session_draft(self) -> dict:
        if self.busy or any(dialog.isVisible() and (
            self._active_line_editor is None or dialog is not self._active_line_editor[0]
        ) for dialog in self.findChildren(QDialog)):
            raise RuntimeError("Close the current Material Planner dialog and wait for its work to finish first.")
        line_editor = deepcopy(self._pending_line_editor)
        if self._active_line_editor is not None:
            dialog, original = self._active_line_editor
            line_editor = {
                "original": jsonable(original) if original is not None else None,
                "editor": dialog.session_draft(),
            }
        return {
            "plan": jsonable(self.plan), "persisted": not self.is_new,
            "baseline": jsonable(self.baseline),
            "fields": {"name": self.name.text(), "notes": self.notes.text()},
            "certificate_numbers": dict(self.cert_numbers),
            "line_editor": line_editor,
        }

    def session_restore(self, draft: dict) -> None:
        if (self.busy and not self._refreshing_plans) or any(
            dialog.isVisible() for dialog in self.findChildren(QDialog)
        ):
            raise RuntimeError("Close the current Material Planner dialog and wait for its work to finish first.")
        if "baseline" not in draft:
            raise ValueError("This draft does not contain the original plan needed for safe conflict checks.")
        plan = plan_from_dict(draft["plan"])
        baseline = plan_from_dict(draft["baseline"])
        if draft["persisted"] and plan.entity_id != baseline.entity_id:
            raise ValueError("The material plan draft has inconsistent record identifiers.")
        line_editor = draft.get("line_editor")
        if line_editor is not None:
            if not isinstance(line_editor, dict) or set(line_editor) != {"original", "editor"}:
                raise ValueError("The material plan draft has an invalid line editor.")
            original = line_editor["original"]
            if original is not None:
                if (not isinstance(original, dict) or not isinstance(original.get("entity_id"), str)
                        or not original["entity_id"]):
                    raise ValueError("The material line draft has an invalid original identity.")
                PlanLine(**original)
            dialog = LineDialog(self, PlanLine(), [])
            try:
                dialog.session_restore(line_editor["editor"])
            finally:
                dialog.deleteLater()
            if original is not None and line_editor["editor"]["line"]["entity_id"] != original["entity_id"]:
                raise ValueError("The material line draft has inconsistent identities.")
        self.cert_numbers = dict(draft["certificate_numbers"])
        self.display(plan, new=not draft["persisted"])
        self._set_pending_line(deepcopy(line_editor))
        self.baseline = baseline
        self.name.setText(draft["fields"]["name"])
        self.notes.setText(draft["fields"]["notes"])
        self.dirty = True
        self.notice.setText("Recovered draft - check it, then Save.")

    def update_status(self, message: str = "") -> None:
        self.dirty = self.plan != self.baseline
        self.notice.setText(("Unsaved changes. " if self.dirty else "") + message)

    def display(self, plan: MaterialPlan, *, new: bool = False) -> None:
        self._set_pending_line(None)
        self.plan = plan
        self.baseline = deepcopy(plan)
        self.is_new = new
        for field, text in ((self.name, plan.name), (self.notes, plan.notes)):
            with QSignalBlocker(field):
                field.setText(text)
        self.reload_button.setEnabled(not new)
        self.delete_button.setEnabled(not new)
        self.render()
        self.update_status("Add parts from a PO or enter a line." if new else f"Loaded {plan.name}.")

    def refresh_plans(self) -> None:
        if self.client is None or self.busy:
            return
        self._refreshing_plans = True

        def loaded(rows):
            self._refreshing_plans = False
            with QSignalBlocker(self.plans):
                self.plans.clear()
                for row in rows:
                    item = add_row(self.plans, row["id"], (
                        row["name"], row["sources"], row["line_count"], row["quantity"],
                        str(row["updated_at"])[:19].replace("T", " "),
                    ))
                    if row["id"] == self.plan.entity_id:
                        self.plans.setCurrentItem(item)

        def failed(error):
            self._refreshing_plans = False
            self.failed(error)

        self.launch(lambda: self.store.list_summaries(), loaded, failed, freeze=True)

    def open_selected(self) -> None:
        selected = self.plans.selectedItems()
        if selected and selected[0].data(0, ROLE) != self.plan.entity_id:
            self.load_plan(selected[0].data(0, ROLE))

    def load_plan(self, key: str) -> None:
        if not self.confirm_close():
            self.restore_selection()
            return

        def load():
            plan = self.store.load(key)
            numbers = {}
            if any(line.certificate_id for line in plan.lines):
                numbers = {record.entity_id: record.cert_number for record in self.certificates.list_records()}
            return plan, numbers

        def loaded(result):
            plan, self.cert_numbers = result
            self.display(plan)

        self.run(load, loaded)

    def restore_selection(self) -> None:
        with QSignalBlocker(self.plans):
            self.plans.setCurrentItem(None)
            for index in range(self.plans.topLevelItemCount()):
                item = self.plans.topLevelItem(index)
                if item.data(0, ROLE) == self.plan.entity_id:
                    self.plans.setCurrentItem(item)
                    break

    def failed(self, error: Exception) -> None:
        self.restore_selection()
        message = str(error)
        if isinstance(error, ApiError) and isinstance(error.detail, dict):
            message = error.detail.get("message") or message
        self.update_status(message)

    def new_plan(self) -> None:
        if self.confirm_close():
            self.display(MaterialPlan(), new=True)
            self.plans.setCurrentItem(None)
            self.name.setFocus()

    def check_current(self) -> None:
        if not self.is_new and self.store.load(self.plan.entity_id) != self.baseline:
            raise ValueError("The saved plan changed. Use Reload Plan before saving or deleting.")

    def save(self) -> None:
        if self._pending_line_editor is not None:
            QMessageBox.warning(self, "Save Material Plan", "Resume or discard the recovered line before saving.")
            return
        if not self.plan.name:
            self.update_status("Enter a plan name before saving.")
            self.name.setFocus()
            return
        draft = deepcopy(self.plan)
        draft.bar_overrides = draft.used_bar_overrides()

        def write():
            self.check_current()
            prior = {line.entity_id: line.certificate_id for line in self.baseline.lines}
            for key in {line.certificate_id for line in draft.lines
                        if line.certificate_id and line.certificate_id != prior.get(line.entity_id)}:
                self.certificates.require_available(self.certificates.load(key))
            self.store.save(draft)

        def saved(_):
            self.display(draft)
            self.update_status(f"Saved {draft.name}. Assigned materials are remembered per part.")
            self.refresh_plans()

        self.run(write, saved)

    def delete_plan(self) -> None:
        if self.is_new or QMessageBox.question(
            self, "Delete Plan", f"Delete {self.baseline.name} and discard any edits? Remembered materials are kept.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return

        def delete():
            self.check_current()
            self.store.delete(self.plan.entity_id)

        def deleted(_):
            self.display(MaterialPlan(), new=True)
            self.refresh_plans()

        self.run(delete, deleted)

    def render(self, select: set[str] | None = None) -> None:
        selected = selected_keys(self.lines) if select is None else select
        materials = selected_keys(self.totals)
        colors = material_colors(self.plan.lines)
        self.lines.clear()
        for line in self.plan.lines:
            item = add_row(self.lines, line.entity_id, (
                line.part_number, line.revision, line.quantity, format_inches(line.max_cut_in), line.stock_note,
                line.material or "-", format_inches(line.bar_length_in), line.stock_description,
                self.cert_numbers.get(line.certificate_id, line.certificate_id), line.source,
                "; ".join(filter(None, [*line.problems(), line.note])),
            ), colors.get(normalize_material(line.material), ""))
            item.setSelected(line.entity_id in selected)
        self.totals.clear()
        for total in material_totals(self.plan.lines, self.plan.bar_overrides):
            key = normalize_material(total.material) if total.assigned else ""
            bar = format_inches(total.bar_length_in) if total.bar_length_in else "-"
            check = "; ".join(total.problems()) or "OK"
            if total.overridden:
                bar += " (override)"
                original = ", ".join(format_inches(length) for length in total.part_builder_lengths) or "none"
                check += f" - Part Builder bar: {original} in"
            bars = total.bars
            bought = bars * total.bar_length_in if bars is not None else None
            item = add_row(self.totals, key, (
                total.material, bar, bars if bars is not None else "-",
                f"{bought / 12:,.2f}" if bought is not None else "-", f"{total.total_ft:,.2f}", total.quantity,
                ", ".join(format_inches(cut) for cut in total.max_cuts),
                f"{bought - total.total_in:,.2f}" if bought is not None else "-", check,
            ), colors.get(key, ""))
            item.setSelected(key in materials)
        self.pdf_button.setEnabled(bool(self.plan.lines))
        self.update_status()

    def selected_lines(self) -> list[PlanLine]:
        ids = selected_keys(self.lines)
        if not ids:
            self.update_status("Select one or more part lines first.")
        return [line for line in self.plan.lines if line.entity_id in ids]

    def add_from_po(self) -> None:
        def pick(rows):
            picker = RecordPicker(self, rows, title="Add Parts from PO", multiple=True, action="Add Selected",
                                  prompt="Select one or more orders. Only open lines are added.", columns=(
                                      ("PO / Release", "display_number"), ("Customer", "customer"),
                                      ("Type", "order_type"), ("Received", "date_received"),
                                  ), **PO_CUSTOMER_FILTER)
            if picker.exec() and picker.selected_ids:
                self.add_orders(picker.selected_ids)

        self.run(lambda: self.orders.list_summaries(exclude_fully_closed=True), pick)

    def add_orders(self, order_ids: list[str]) -> None:
        draft = deepcopy(self.plan)

        def read():
            summaries = {row["id"]: row for row in self.orders.list_summaries()}
            messages = []
            for key in order_ids:
                summary = summaries.get(key)
                if not summary:
                    messages.append("A selected PO is no longer saved.")
                    continue
                try:
                    check_order_can_be_added(draft, summary, purchase_order_store=self.orders)
                    lines = self.store.lines_from_purchase_order(key)
                except ValueError as error:
                    messages.append(str(error))
                    continue
                draft.lines.extend(lines)
                flagged = sum(bool(line.problems()) for line in lines)
                messages.append(f"PO {summary['display_number']}: added {len(lines)} open line(s)."
                                + (f" {flagged} need lengths." if flagged else ""))
            return messages

        def added(messages):
            self.plan = draft
            if not draft.name and draft.lines:
                self.name.setText(", ".join(draft.sources()))
            self.render()
            self.update_status(" ".join(messages))

        self.run(read, added)

    def suggestions(self) -> list[str]:
        saved = self.store.material_suggestions()
        current = [line.material for line in self.plan.lines if line.material]
        return sorted({normalize_material(text): text for text in [*saved, *current]}.values(), key=str.casefold)

    def edit_line(self, *, new: bool = False) -> None:
        if self._pending_line_editor is not None:
            self.update_status("Resume or discard the recovered line before editing another.")
            return
        lines = [] if new else self.selected_lines()
        if not new and len(lines) != 1:
            self.update_status("Select one part line to edit.")
            return

        def edit(suggestions):
            original = deepcopy(lines[0]) if lines else None
            self._edit_line_dialog(LineDialog(self, deepcopy(original) if original else PlanLine(), suggestions),
                                   original)

        self.run(self.suggestions, edit)

    def _edit_line_dialog(self, dialog: LineDialog, original: PlanLine | None, *, resume: bool = False) -> None:
        self._active_line_editor = (dialog, original)
        try:
            if not dialog.exec():
                return
            if original is not None:
                matches = [(index, line) for index, line in enumerate(self.plan.lines)
                           if line.entity_id == original.entity_id]
                if len(matches) != 1 or matches[0][1] != original:
                    self._set_pending_line({"original": jsonable(original), "editor": dialog.session_draft()})
                    QMessageBox.warning(self, "Resume Material Line", "The original line changed; the draft was kept.")
                    return
                self.plan.lines[matches[0][0]] = dialog.result
            else:
                self.plan.lines.append(dialog.result)
            if resume:
                self._set_pending_line(None)
            self.render({dialog.result.entity_id})
            selected = self.lines.selectedItems()
            if selected:
                self.lines.scrollToItem(selected[0])
        finally:
            self._active_line_editor = None
            dialog.deleteLater()

    def resume_line_editor(self) -> None:
        if self.client is None or self.busy or self._pending_line_editor is None:
            return

        def resume(suggestions):
            pending = self._pending_line_editor
            if pending is None:
                return
            original = PlanLine(**pending["original"]) if pending["original"] is not None else None
            if original is not None:
                matches = [line for line in self.plan.lines if line.entity_id == original.entity_id]
                if len(matches) != 1 or matches[0] != original:
                    QMessageBox.warning(self, "Resume Material Line", "The original line changed; the draft was kept.")
                    return
            dialog = LineDialog(self, deepcopy(original) if original else PlanLine(), suggestions)
            dialog.session_restore(pending["editor"])
            self._edit_line_dialog(dialog, original, resume=True)

        self.run(self.suggestions, resume)

    def discard_line_editor(self) -> None:
        if self._pending_line_editor is not None and QMessageBox.question(
            self, "Discard Material Line Draft", "Discard the recovered material line editor?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes:
            self._set_pending_line(None)

    def remove_lines(self) -> None:
        ids = {line.entity_id for line in self.selected_lines()}
        if ids:
            self.plan.lines = [line for line in self.plan.lines if line.entity_id not in ids]
            self.render()

    def move_lines(self, step: int) -> None:
        selected = selected_keys(self.lines)
        if not selected:
            self.update_status("Select one or more part lines first.")
            return
        lines = self.plan.lines
        indexes = range(len(lines)) if step < 0 else reversed(range(len(lines)))
        for index in indexes:
            target = index + step
            if (lines[index].entity_id in selected and 0 <= target < len(lines)
                    and lines[target].entity_id not in selected):
                lines[index], lines[target] = lines[target], lines[index]
        self.render(selected)
        self.lines.scrollToItem(self.lines.selectedItems()[0 if step < 0 else -1])

    def set_material(self) -> None:
        lines = self.selected_lines()
        if not lines:
            return

        def choose(suggestions):
            materials = {line.material for line in lines}
            initial = materials.pop() if len(materials) == 1 else ""
            options = [initial, *(text for text in suggestions if text != initial)]
            value, ok = QInputDialog.getItem(self, "Set Material", "Material (blank clears it)", options, 0, True)
            if ok:
                for line in lines:
                    line.material = " ".join(value.split())
                self.render()

        self.run(self.suggestions, choose)

    def choose_certificate(self) -> None:
        if not self.selected_lines():
            return

        def choose(records):
            rows = [vars(record) | {"id": record.entity_id} for record in records]
            picker = RecordPicker(self, rows, title="Choose Material Certificate", columns=(
                ("Cert #", "cert_number"), ("Material", "material"), ("Supplier", "supplier"),
                ("Heat / Lot", "heat_number"),
            ))
            if picker.exec() and picker.selected_id:
                record = next(record for record in records if record.entity_id == picker.selected_id)
                self.assign_certificate(record.entity_id, record.cert_number)

        self.run(lambda: self.certificates.list_records(available_only=True), choose)

    def assign_certificate(self, key: str, number: str) -> None:
        lines = self.selected_lines()
        if not lines:
            return
        self.cert_numbers[key] = number
        for line in lines:
            line.certificate_id = key
        self.render()

    def set_bar_length(self, clear: bool = False) -> None:
        keys = selected_keys(self.totals)
        if not keys:
            self.update_status("Select one or more assigned materials in Material to Order.")
            return
        if clear:
            for key in keys:
                self.plan.bar_overrides.pop(key, None)
        else:
            current = {self.plan.bar_overrides.get(key) for key in keys}
            initial = format_inches(current.pop()) if len(current) == 1 and None not in current else ""
            value, ok = QInputDialog.getText(
                self, "Set Bar Length", "Purchase length in inches (144) or feet (12 ft).\n"
                "Applies to every line of the selected materials in this plan only.", text=initial,
            )
            if not ok:
                return
            try:
                length = parse_bar_length(value)
            except ValueError as error:
                self.failed(error)
                return
            self.plan.bar_overrides.update(dict.fromkeys(keys, length))
        self.render()

    def open_build(self) -> None:
        if self.busy:
            return
        lines = self.selected_lines()
        if len(lines) != 1 or self.open_part is None:
            self.update_status("Select one part line to open in Part Builder.")
            return
        line = lines[0]
        self.open_part(line.customer, line.part_number, line.revision, line.part_build_id)

    def refresh_selected(self) -> None:
        if lines := self.selected_lines():
            self.refresh_lines(lines)

    def refresh_lines(self, lines: list[PlanLine] | None = None) -> None:
        targets = self.plan.lines if lines is None else lines
        if not targets or not self.client or self.busy:
            return

        def read():
            return {line.entity_id: line for line in deepcopy(targets)
                    if refresh_from_part_builder(line, part_build_store=self.parts)}

        def refreshed(changes):
            if changes:
                self.plan.lines = [changes.get(line.entity_id, line) for line in self.plan.lines]
                self.render()
                names = ", ".join(dict.fromkeys(line.part_number for line in changes.values()))
                self.update_status(f"Updated from Part Builder: {names}. Save the plan to keep these changes.")
            elif lines is not None:
                self.update_status("Selected lines match Part Builder.")

        self.run(read, refreshed)

    def cut_sheet(self) -> None:
        if not self.client or self.busy or not self.plan.lines:
            return
        plan = deepcopy(self.plan)
        name = plan.name.strip() or "Untitled"
        title = "Material Plan Cut Sheet"
        with api_context(self.client):
            result = generated_destination(
                self, title, lambda root: ensure_folder(root, f"{PRODUCTION_FOLDER}/MATERIAL PLANS"),
                f"Material Plan {name}.pdf", extension=".pdf", filter="PDF (*.pdf)",
            )
        if not result:
            return
        target, managed = result
        if target.suffix.lower() != ".pdf":
            self.update_status("Choose a PDF filename for the cut sheet.")
            return
        if not confirm_generated_replacement(self, title, [target]):
            return

        def written(path):
            complete_generated_files(
                self, title, [path], downloads_subfolder="Open ERP - Material Plans", open_output=True,
                erp_message=f"ERP copy saved: {path}" if managed else f"Saved outside ERP: {path}",
            )

        numbers = self.cert_numbers.copy()
        self.run(lambda: write_plan_pdf(plan, target, lambda key: numbers.get(key, key)), written)
