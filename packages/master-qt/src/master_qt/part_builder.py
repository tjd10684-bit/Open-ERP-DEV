"""Part Builder with API-backed drafts and cost calculations."""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path

from PySide6.QtCore import QEvent, QRect, QSignalBlocker, Qt
from PySide6.QtGui import QAction, QBrush, QColor, QIcon
from PySide6.QtWidgets import (
    QComboBox, QCompleter, QDialog, QFormLayout, QGridLayout, QGroupBox, QHBoxLayout,
    QHeaderView, QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox, QPushButton, QScrollArea, QSplitter,
    QSizePolicy, QStyle, QStyleOptionToolButton, QStylePainter, QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, RemoteOperationRates, RemotePartBuildStore
from part_builder.part_model import ASSEMBLY_PRICING_POLICIES, ExpenseLine, OperationLine, PartBuild
from qms_common.session_core import jsonable

from .document_panel import DocumentStrip
from .editing import BuilderPage, RefreshCombo, confirm_discard
from .part_churn import PartChurnDialog, load_churn_context
from .opening import open_local_or_alert
from .part_dialogs import ExpenseDialog, RateBook, SaveAsDialog, StepDialog, SubComponentDialog, load_rate_book
from .part_files import (
    DRAWINGS, copy_drawings, drawings_to_copy, move_part_folder, part_folder, planned_folder_move,
)
from .part_rates import load_rates, open_rates
from .part_search import PartCompleter, PartPicker
from .ribbon import unavailable_action
from .tooling_widgets import confirm
from .widgets import IconButton, bold, table

ROW_COLORS = {"note": "#6b7280", "charge": "#b45309", "purchase_stock": "#0f766e"}
STEP_MOVES = (
    ("Move Up", "ph.arrow-up-light", "Move the selected step earlier in the build order."),
    ("Move Down", "ph.arrow-down-light", "Move the selected step later in the build order."),
)
DUPLICATE_MESSAGE = (
    "A part build already exists for this customer, part number and revision. "
    "Open that part build and use Save to update it; no duplicate was saved."
)


@dataclass
class PartDetails:
    build: PartBuild
    operations: list[list[str]]
    expenses: list[list[str]]
    labor: str
    total: str
    value_add: str
    other: str
    kinds: list[str] = field(default_factory=list)
    expense_keys: list[int | None] = field(default_factory=list)


def read_part(client: ApiClient, entity_id: str) -> PartDetails:
    build = client.part_build(entity_id)
    if build is None:
        raise ValueError("This part no longer exists. Open the part list again.")
    return calculate_part(client, build)


def calculate_part(client: ApiClient, build: PartBuild) -> PartDetails:
    rates = RemoteOperationRates(client)
    cache: dict[str, PartBuild | None] = {build.entity_id: build}

    def load(key: str) -> PartBuild | None:
        if key not in cache:
            cache[key] = client.part_build(key)
        return cache[key]

    with rates.snapshot():
        build.sync_non_value_add_expenses(rates)
        problem = ""
        try:
            requirements = build.component_requirements(load)
            value_add = sum(part.own_value_add_cost(rates) * quantity for part, quantity in requirements)
            other = sum(part.own_non_value_add_cost(rates, load) * quantity for part, quantity in requirements)
        except (RuntimeError, OSError, ValueError) as error:
            problem = str(error)
        linked = {expense.linked_operation_id for expense in build.expense_lines}
        operations, kinds = [], []
        for index, line in enumerate(build.operation_lines, 1):
            purchase = line.is_purchase_stock or line.is_sub_component
            kinds.append("purchase_stock" if purchase else line.step_kind)
            operations.append([
                str(index), line.op_type if line.step_kind == "operation" else line.step_kind.title(),
                line.description,
                f"{line.total_minutes:g}" if line.step_kind == "operation" and not purchase else "",
                f"{line.cost_per_min(rates):.2f}" if not purchase else "",
                f"{line.line_charge:.2f}" if not purchase else "",
                "See Expenses" if purchase or line.entity_id in linked else f"{line.op_total(rates):.2f}",
            ])
        expenses: list[list[str]] = []
        keys: list[int | None] = []
        for index, expense in enumerate(build.expense_lines):
            basis, cost = "", ""
            if expense.is_sub_component:
                try:
                    component = expense.load_component(load)
                    basis = f"{expense.component_quantity} x {component.part_number} Rev {component.revision}"
                except (RuntimeError, OSError, ValueError) as error:
                    basis, cost = str(error), "--"
            elif expense.is_purchased_component:
                basis = (f"{expense.assembly_quantity:g} of {expense.package_quantity:g} "
                         f"@ ${expense.cost_per_package:.2f}/pkg")
            elif expense.is_container_stock:
                container = "plate" if expense.stock_kind == "plate" else "bar"
                basis = (f"{expense.parts_per_container:g} parts/{container} "
                         f"@ ${expense.cost_per_container:.2f}/{container}")
            if expense.is_purchased_component or expense.is_container_stock:
                markup = expense.markup_factor(rates)
                if markup != 1:
                    basis += f" (x{markup:.2f} markup)"
            if expense.linked_operation_id is not None:
                step = next((line for line in build.operation_lines
                             if line.entity_id == expense.linked_operation_id), None)
                basis = ("Priced per quantity in Quote Builder" if step is not None and step.is_service(rates)
                         else f"Linked to build step - {basis}" if basis else "Linked to build step")
            if not cost:
                try:
                    cost = f"{expense.total_cost(rates, load_component=load):.2f}"
                except (RuntimeError, OSError, ValueError) as error:
                    if not expense.is_sub_component:
                        raise
                    basis, cost = str(error), "--"
            expenses.append([expense.name, basis, cost])
            keys.append(index)
        for profile in build.tooling_churn:
            minutes = build.minutes_for_type(profile.op_type)
            expenses.append([f"Tooling Churn - {profile.op_type}",
                             f"{minutes:g} min x wear estimate; {profile.assigned_percent():.2f}% assigned (no extra markup)",
                             f"{profile.cost(minutes):.4f}"])
            keys.append(None)
        linked_cost = sum(
            expense.total_cost(rates, load_component=load) for expense in build.expense_lines
            if expense.linked_operation_id is not None and not expense.is_sub_component
        )
        labor = (
            f"Total Min.: {build.total_minutes():g}    Value Add: ${build.own_value_add_cost(rates):.2f}    "
            f"Other Op Charges (in Expenses): ${build.non_value_add_operation_cost(rates) + linked_cost:.2f}"
        )
        if problem:
            return PartDetails(build, operations, expenses, labor, f"Build cost unavailable: {problem}", "", "", kinds, keys)
        return PartDetails(
            build, operations, expenses, labor, f"Total Build Cost: ${value_add + other:.2f}",
            f"Value Add Operations: ${value_add:.2f}", f"Other Charges: ${other:.2f}", kinds, keys,
        )


def reject_duplicate(client: ApiClient, build: PartBuild, create: bool, saved_id: str) -> None:
    """Refuse a save that would give two part builds one customer, part number and revision."""

    def identity(customer: str, part_number: str, revision: str) -> tuple[str, str, str]:
        return customer.strip().casefold(), part_number.strip().casefold(), revision.strip().casefold()

    wanted = identity(build.customer, build.part_number, build.revision)
    summaries = client.part_build_summaries(include_obsolete=True)
    saved = next(
        (identity(s["customer"], s["part_number"], s["revision"]) for s in summaries if s["id"] == saved_id), None,
    )
    # Legacy duplicates stay editable in place but cannot create new conflicts.
    if (create or wanted != saved) and any(
        (create or s["id"] != saved_id) and identity(s["customer"], s["part_number"], s["revision"]) == wanted
        for s in summaries
    ):
        raise ValueError(DUPLICATE_MESSAGE)


class CustomerCombo(RefreshCombo):
    """Use the same searchable popup for typing and the dropdown arrow."""

    def __init__(self, client: ApiClient | None, failed: Callable[[str], None]) -> None:
        super().__init__(
            (lambda: client.customer_summaries(customers_only=True, active_only=True)) if client else None,
            self._choices, failed, editable=True,
        )
        self.completer().setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self.completer().setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.completer().setFilterMode(Qt.MatchFlag.MatchContains)
        self._loaded = False
        self._show_all = False
        self.lineEdit().textEdited.connect(self._typed)

    def _typed(self, text: str) -> None:
        self._show_all = False
        if text and not self._loaded:
            self.refresh()

    def showPopup(self) -> None:
        self._show_all = not self.lineEdit().isModified() or not self.currentText()
        self.refresh()

    def hidePopup(self) -> None:
        self.completer().popup().hide()
        super().hidePopup()

    def _choices(self, rows: list[dict[str, str]]) -> None:
        editor = self.lineEdit()
        current = editor.text()
        modified = editor.isModified()
        cursor, start, length = editor.cursorPosition(), editor.selectionStart(), editor.selectionLength()
        with QSignalBlocker(self), QSignalBlocker(editor):
            self.clear()
            for row in rows:
                self.addItem(row["name"], row["id"])
            self.setCurrentIndex(self.findText(current, Qt.MatchFlag.MatchFixedString))
            self.setEditText(current)
            editor.setModified(modified)
            if length:
                editor.setSelection(start, length)
            else:
                editor.setCursorPosition(cursor)
        self._loaded = True
        if self.isVisible() and self.hasFocus() and (self._show_all or (modified and current)):
            self.completer().setCompletionPrefix("" if self._show_all else current)
            self.completer().complete()


class StepMoveButton(IconButton):
    def paintEvent(self, event) -> None:
        option = QStyleOptionToolButton()
        self.initStyleOption(option)
        option.icon = QIcon()
        painter = QStylePainter(self)
        painter.drawComplexControl(QStyle.ComplexControl.CC_ToolButton, option)
        # Keep the stroke in proportion to the label font as the step table grows.
        size = min(self.width() - 6, 2 * self.fontMetrics().height())
        height = min(self.height() - 6, 2 * size)
        painter.translate((self.width() - size) / 2, (self.height() - height) / 2)
        painter.scale(1, height / size)
        mode = QIcon.Mode.Normal if self.isEnabled() else QIcon.Mode.Disabled
        self.icon().paint(painter, QRect(0, 0, size, size), Qt.AlignmentFlag.AlignCenter, mode)


class PartBuilderPage(BuilderPage):
    session_key = "part_builder.part"

    def __init__(self, client: ApiClient | None = None) -> None:
        super().__init__(client)
        self.build: PartBuild | None = None
        self._active_line_editor = None
        self._pending_line_editor = None
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.Shape.NoFrame)
        self.actions: dict[str, QPushButton | QToolButton] = {}
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(14)
        toolbar = QHBoxLayout()
        toolbar.setSpacing(6)
        for text in ("New Part Build", "Open..."):
            toolbar.addWidget(self.unavailable_button(text))
        self.actions["Open..."].setEnabled(client is not None)
        self.actions["Open..."].clicked.connect(self.open_parts)
        self.save_button = QToolButton()
        self.save_button.setText("Save")
        self.save_button.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        save_menu = QMenu(self.save_button)
        save_menu.addAction("Save As...", lambda: self.save(as_new=True))
        self.save_button.setMenu(save_menu)
        self.save_button.setEnabled(False)
        self.save_button.setToolTip("Requires a connected workspace; not yet migrated.")
        self.actions["Save"] = self.save_button
        toolbar.addWidget(self.save_button)
        toolbar.addWidget(self.unavailable_button("Documents..."))
        self.show_obsolete_action = QAction("Show obsolete in part search", self)
        self.show_obsolete_action.setCheckable(True)
        self.show_obsolete_action.setEnabled(client is not None)
        self.notice = self.hint("No workspace connected. Part Builder layout only." if client is None else "")
        actions = QFormLayout()
        actions.setSpacing(6)
        actions.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        actions.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        actions.setLayout(0, QFormLayout.ItemRole.LabelRole, toolbar)
        actions.setWidget(0, QFormLayout.ItemRole.FieldRole, self.notice)
        layout.addLayout(actions)
        recovery = QHBoxLayout()
        self.resume_line = QPushButton("Resume Part Line Draft...")
        self.resume_line.clicked.connect(self.resume_line_editor)
        self.discard_line = QPushButton("Discard Part Line Draft...")
        self.discard_line.clicked.connect(self.discard_line_editor)
        for control in (self.resume_line, self.discard_line):
            control.hide()
            recovery.addWidget(control)
        recovery.addStretch()
        layout.addLayout(recovery)
        drawings = DocumentStrip(client, DRAWINGS)
        self.drawing_panel = drawings.panel
        self.actions.update(self.drawing_panel.buttons)
        self.rate_book: RateBook | None = None
        self.approvals: set[tuple[str, str]] = set()
        self.expense_keys: list[int | None] = []

        header = QGroupBox("Part Info")
        fields = QGridLayout(header)
        fields.setContentsMargins(12, 18, 12, 12)
        fields.setHorizontalSpacing(14)
        fields.setVerticalSpacing(8)
        fields.setColumnStretch(1, 1)
        fields.setColumnStretch(3, 1)
        self.part_number = QLineEdit()
        self.revision = QLineEdit()
        self.customer = CustomerCombo(client, lambda error: self.notice.setText(f"Customer lookup: {error}"))
        self._before_search = ("", False)
        self.part_number.installEventFilter(self)
        self.part_completer = PartCompleter(
            self, self.part_number, self.customer.currentText, self._open_suggestion, obsolete=self.show_obsolete_action,
        )
        self.description = QLineEdit()
        for field, name in (
            (self.part_number, "Part number"), (self.revision, "Revision"),
            (self.customer, "Customer"), (self.description, "Description"),
        ):
            field.setAccessibleName(name)
            field.setEnabled(False)
            if isinstance(field, QLineEdit):
                field.setReadOnly(True)
                field.setEnabled(client is not None)
        fields.addWidget(QLabel("Part #"), 0, 0)
        fields.addWidget(self.part_number, 0, 1)
        fields.addWidget(QLabel("Revision"), 0, 2)
        fields.addWidget(self.revision, 0, 3)
        fields.addWidget(QLabel("Customer"), 1, 0)
        fields.addWidget(self.customer, 1, 1)
        self.lifecycle_label = QLabel("ACTIVE")
        self.lifecycle_label.setWordWrap(True)
        status = QHBoxLayout()
        status.addWidget(self.lifecycle_label, 1)
        status.addWidget(self.unavailable_button("Mark Obsolete..."))
        fields.addLayout(status, 1, 2, 1, 2)
        fields.addWidget(QLabel("Description"), 2, 0)
        fields.addWidget(self.description, 2, 1, 1, 3)
        layout.addWidget(header)
        layout.addWidget(drawings)

        self.splitter = QSplitter(Qt.Orientation.Vertical)
        operations = QGroupBox("Ordered Build Steps")
        op_layout = QVBoxLayout(operations)
        op_layout.setContentsMargins(12, 18, 12, 12)
        self.operations = table(["Op #", "Op Type", "Description", "Total Min.", "$/Min", "Line Charge", "Op Total"])
        header_row = self.operations.horizontalHeader()
        header_row.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        step_area = QHBoxLayout()
        reorder = QVBoxLayout()

        def align_reorder_buttons() -> None:
            frame = self.operations.frameWidth()
            reorder.setContentsMargins(0, header_row.height() + frame, 0, frame)

        header_row.geometriesChanged.connect(align_reorder_buttons)
        for name, glyph, detail in STEP_MOVES:
            button = StepMoveButton(glyph, name, detail)
            button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
            button.setEnabled(False)
            self.actions[name] = button
            reorder.addWidget(button, 1)
        step_area.addLayout(reorder)
        step_area.addWidget(self.operations, 1)
        op_layout.addLayout(step_area, 1)
        op_layout.addLayout(self.button_row(("Add Step...", "Edit Step...", "Remove Step")))
        self.labor_summary = self.hint("Total Min.: --    Value Add: --    Other Op Charges (in Expenses): --")
        op_layout.addWidget(self.labor_summary)
        self.splitter.addWidget(operations)

        expenses = QGroupBox("Additional Expenses")
        expense_layout = QVBoxLayout(expenses)
        expense_layout.setContentsMargins(12, 18, 12, 12)
        expense_hint = self.hint(
            "Materials, other charges and linked Sub Components. Operation-linked rows appear "
            "automatically; edit each row to choose its component or define its cost."
        )
        expense_hint.setWordWrap(True)
        expense_layout.addWidget(expense_hint)
        self.expenses = table(["Name", "Basis", "Cost"])
        expense_layout.addWidget(self.expenses, 1)
        expense_layout.addLayout(self.button_row(("Add Expense...", "Edit Expense...", "Remove Expense", "Tooling Churn...")))
        self.build_summary = bold(QLabel("Total Build Cost: --"))
        expense_layout.addWidget(self.build_summary)
        self.value_add_summary = self.hint("Value Add Operations: --")
        self.other_summary = self.hint("Other Charges: --")
        expense_layout.addWidget(self.value_add_summary)
        expense_layout.addWidget(self.other_summary)
        self.assembly_policy = QComboBox()
        self.assembly_policy.addItems(list(ASSEMBLY_PRICING_POLICIES.values()))
        self.assembly_policy.setAccessibleName("Assembly pricing policy")
        self.assembly_policy.setEnabled(False)
        self.assembly_policy.hide()
        expense_layout.addWidget(self.assembly_policy)
        self.policy_hint = self.hint("")
        expense_layout.addWidget(self.policy_hint)
        self.requirement_label = self.hint("")
        expense_layout.addWidget(self.requirement_label)
        self.refresh_hints(PartBuild())
        self.splitter.addWidget(expenses)
        self.splitter.setChildrenCollapsible(False)
        layout.addWidget(self.splitter, 1)
        self.setWidget(body)
        self.delete_action: QAction | None = None
        self.rates_action: QAction | None = None
        if client:
            self.build = PartBuild()
            self.part_number.setReadOnly(False)
            self.part_number.textChanged.connect(super().mark_dirty)
            for field in (self.revision, self.description):
                field.setReadOnly(False)
                field.textChanged.connect(self.mark_dirty)
            self.customer.setEnabled(True)
            self.customer.currentTextChanged.connect(self.mark_dirty)
            self.assembly_policy.setEnabled(True)
            self.assembly_policy.currentIndexChanged.connect(self.mark_dirty)
            self.assembly_policy.currentIndexChanged.connect(lambda _index: self.refresh_hints(self.build))
            self.operations.doubleClicked.connect(lambda _index: self.edit_step(True))
            self.expenses.doubleClicked.connect(lambda _index: self.edit_expense(True))
            self.expenses.setToolTip("Double-click a row to edit it.")
            for name, action in {
                "New Part Build": self.new, "Save": self.save, "Mark Obsolete...": self.change_status,
                "Documents...": self.open_documents,
                "Add Step...": self.edit_step, "Edit Step...": lambda: self.edit_step(True),
                "Remove Step": self.remove_step, "Move Up": lambda: self.move_step(-1),
                "Move Down": lambda: self.move_step(1),
                "Add Expense...": self.edit_expense, "Edit Expense...": lambda: self.edit_expense(True),
                "Remove Expense": self.remove_expense, "Tooling Churn...": self.edit_churn,
            }.items():
                control = self.actions[name]
                control.setEnabled(name != "Mark Obsolete...")
                if not isinstance(control, IconButton):
                    control.setToolTip("")
                control.clicked.connect(lambda checked=False, fn=action: fn())

    def ribbon_menu(self) -> QMenu:
        menu = QMenu("Part Builder", self)
        if self.client is None:
            unavailable_action(menu, "Manage Operation Rates...")
        else:
            self.rates_action = menu.addAction("Manage Operation Rates...", self.manage_rates)
        menu.addSeparator()
        menu.addAction(self.show_obsolete_action)
        if self.client is None:
            unavailable_action(menu, "Delete Part Build...")
        else:
            self.delete_action = menu.addAction("Delete Part Build...", self.delete_part)
        return menu

    def draft(self) -> PartBuild:
        return replace(
            deepcopy(self.build), part_number=self.part_number.text().strip(), revision=self.revision.text().strip(),
            description=self.description.text().strip(), customer=self.customer.currentText().strip(),
            assembly_pricing_policy=list(ASSEMBLY_PRICING_POLICIES)[self.assembly_policy.currentIndex()],
        )

    def has_unsaved_changes(self) -> bool:
        return (self.dirty or self._active_line_editor is not None or self._pending_line_editor is not None
                or any(dialog.isVisible() for dialog in self.findChildren(QDialog)))

    def confirm_close(self) -> bool:
        if self.busy or (self.has_unsaved_changes() and not confirm_discard(self, "Unsaved Changes")):
            return False
        self._set_pending_line(None)
        return True

    def _set_pending_line(self, pending: dict | None) -> None:
        self._pending_line_editor = pending
        self.resume_line.setVisible(pending is not None)
        self.discard_line.setVisible(pending is not None)

    def session_title(self) -> str:
        part = self.part_number.text().strip() or "new part"
        revision = self.revision.text().strip()
        return f"Part - {part}" + (f" Rev {revision}" if revision else "")

    def session_draft(self) -> dict:
        if self.build is None:
            raise ValueError("There is no part build to recover.")
        if self.busy or any(dialog.isVisible() and (
            self._active_line_editor is None or dialog is not self._active_line_editor[0]
        ) for dialog in self.findChildren(QDialog)):
            raise RuntimeError("Close the current Part Builder dialog and wait for its work to finish first.")
        line_editor = deepcopy(self._pending_line_editor)
        if self._active_line_editor is not None:
            dialog, kind, original = self._active_line_editor
            line_editor = {"kind": kind, "original": jsonable(original) if original is not None else None,
                           "fields": dialog.session_draft()}
        return {
            "entity_id": None if self.is_new else self.build.entity_id,
            "part_build": jsonable(self.build),
            "fields": {
                "part_number": self.part_number.text(), "revision": self.revision.text(),
                "description": self.description.text(), "customer": self.customer.currentText(),
                "assembly_pricing_policy": self.assembly_policy.currentText(),
            },
            "line_editor": line_editor,
        }

    def session_restore(self, draft: dict) -> None:
        if self.client is None:
            raise ValueError("Connect to a workspace before restoring a part draft.")
        if self.busy or any(dialog.isVisible() for dialog in self.findChildren(QDialog)):
            raise RuntimeError("Close the current Part Builder dialog and wait for its work to finish first.")
        build = PartBuild.from_dict(draft["part_build"])
        fields = draft["fields"]
        build.part_number = fields["part_number"]
        build.revision = fields["revision"]
        build.description = fields["description"]
        build.customer = fields["customer"]
        policy = next(
            (key for key, label in ASSEMBLY_PRICING_POLICIES.items() if label == fields["assembly_pricing_policy"]),
            None,
        )
        if policy is None:
            raise ValueError("The part draft has an unknown assembly pricing policy.")
        build.assembly_pricing_policy = policy
        is_new = not draft["entity_id"]
        if not is_new and draft["entity_id"] != build.entity_id:
            raise ValueError("The part draft has inconsistent record identifiers.")
        line_editor = draft.get("line_editor")
        if line_editor is not None:
            if not isinstance(line_editor, dict) or set(line_editor) != {"kind", "original", "fields"}:
                raise ValueError("The part draft has an invalid line editor.")
            original_data = line_editor["original"]
            if original_data is not None and (
                not isinstance(original_data, dict) or not isinstance(original_data.get("entity_id"), str)
                or not original_data["entity_id"]
            ):
                raise ValueError("The recovered part line has an invalid original identity.")
            if line_editor["kind"] == "step":
                original = OperationLine(**original_data) if original_data is not None else None
                editor = StepDialog(self, RateBook(), original)
            elif line_editor["kind"] == "expense":
                original = ExpenseLine(**original_data) if original_data is not None else None
                if original is not None and original.is_sub_component:
                    raise ValueError("The recovered expense is a sub-component.")
                editor = ExpenseDialog(self, RateBook(), original)
            else:
                raise ValueError("The part draft has an unknown line editor.")
            try:
                editor.session_restore(line_editor["fields"])
            finally:
                editor.deleteLater()
        operations = [
            [str(index), line.op_type if line.step_kind == "operation" else line.step_kind.title(),
             line.description, str(line.total_minutes), "", str(line.line_charge), "..."]
            for index, line in enumerate(build.operation_lines, 1)
        ]
        expenses = [[expense.name, "", "..."] for expense in build.expense_lines]
        self.show_part(
            PartDetails(build, operations, expenses, "Calculating...", "Calculating...", "", "",
                        [line.step_kind for line in build.operation_lines], list(range(len(expenses)))),
            new=is_new,
        )
        self._set_pending_line(deepcopy(line_editor))
        self.mark_dirty()

        def calculated(details: PartDetails) -> None:
            self.show_part(details, new=is_new)
            self.mark_dirty()
            self.notice.setText("Recovered draft - check it, then Save.")

        self.run(lambda: calculate_part(self.client, deepcopy(build)), calculated)

    def new(self) -> None:
        if self.confirm_close():
            self.run(lambda: calculate_part(self.client, PartBuild()), lambda result: self.show_part(result, new=True))

    def save(self, *, as_new: bool = False) -> None:
        if self.busy:
            return
        if self._pending_line_editor is not None:
            QMessageBox.warning(self, "Save Part Build", "Resume or discard the recovered part line before saving.")
            return
        client = self.client
        draft = self.draft()
        source_id = "" if self.is_new else self.build.entity_id
        copy = False
        if as_new:
            dialog = SaveAsDialog(self, draft.part_number, draft.revision, bool(source_id))
            accepted = dialog.exec() and dialog.result is not None
            if not accepted:
                dialog.deleteLater()
                return
            draft.part_number, draft.revision, copy = dialog.result
            dialog.deleteLater()
            draft.status, draft.status_changed_at, draft.status_changed_by, draft.status_reason = "Active", "", "", ""
        if not draft.part_number:
            self.notice.setText("Part # is required before saving.")
            return
        create = self.is_new or as_new

        def write() -> tuple[PartDetails, str, tuple | None]:
            details = calculate_part(client, draft)
            drawings = drawings_to_copy(client, source_id, draft) if copy else []
            reject_duplicate(client, draft, create, "" if self.is_new else self.build.entity_id)
            saved = client.save_part_build(draft, as_new=create)
            details.build = saved
            problem = copy_drawings(client, saved.entity_id, drawings) if copy else ""
            move = None if create else planned_folder_move(client, saved)
            return details, problem, move

        def saved(result: tuple[PartDetails, str, tuple | None]) -> None:
            details, problem, move = result
            self.show_part(details)
            self.notice.setText(f"Saved {details.build.part_number} Rev {details.build.revision}.")
            self.changed.emit()
            if problem:
                QMessageBox.warning(
                    self, "Save Part Build As",
                    f"The new part build was saved, but some or all drawings could not be copied:\n{problem}\n\n"
                    "Use Add Drawings on this new build to finish; do not create another copy.",
                )
            if move is not None:
                self.offer_folder_move(details.build, move)

        self.run(write, saved)

    def offer_folder_move(self, build: PartBuild, move: tuple) -> None:
        current, destination = move
        if not confirm(
            self, "Save Part Build",
            f"This record's folder no longer matches its details.\n\nRename\n{current}\nto\n{destination}?",
        ):
            return
        client = self.client
        if client is None:
            return

        def moved(_folder: Path) -> None:
            self.drawing_panel.refresh()

        self.drawing_panel.queue_folder_move(lambda: move_part_folder(client, build), moved, self.failed)

    def change_status(self) -> None:
        if not self.lifecycle_ready():
            return
        status = "Active" if self.build.is_obsolete else "Obsolete"
        reason, ok = QInputDialog.getText(
            self, "Reactivate Part" if status == "Active" else "Mark Part Obsolete",
            f"Change {self.build.part_number} Rev {self.build.revision or '-'} to {status}?\n"
            "History and documents will be kept.\n\nReason (optional):",
        )
        if ok:
            key, version, client = self.build.entity_id, self.build.loaded_version, self.client
            self.run(lambda: client.set_part_build_status(key, status, reason.strip(), version),
                     lambda _: self.load_part(key))

    def lifecycle_ready(self) -> bool:
        if self.is_new:
            QMessageBox.information(self, "Part Lifecycle", "Save the part build first.")
            return False
        if self.dirty:
            QMessageBox.information(
                self, "Part Lifecycle", "Save or discard your changes before changing status or deleting.",
            )
            return False
        return True

    def delete_part(self) -> None:
        if self.busy or not self.lifecycle_ready():
            return
        client, build = self.client, self.build

        def check() -> tuple[list[str], str]:
            blockers, version = client.part_build_deletion_references(build.entity_id)
            if version != build.loaded_version:
                raise ValueError("This part changed on another computer. Reopen it and try again.")
            return blockers, version

        self.run(check, lambda result: self.confirm_delete(*result))

    def confirm_delete(self, blockers: list[str], version: str) -> None:
        build, client = self.build, self.client
        if blockers:
            if QMessageBox.question(
                self, "Part Is Used - Cannot Delete",
                "This part has references/history:\n\n" + "\n".join(blockers) +
                "\n\nIts records and documents must be preserved. Mark it Obsolete instead?",
            ) == QMessageBox.StandardButton.Yes and not build.is_obsolete:
                self.change_status()
            return
        typed, ok = QInputDialog.getText(
            self, "Permanently Delete Part",
            f"Delete {build.part_number} Rev {build.revision or '-'}?\n"
            "A recovery snapshot will be created first. Document files/folders will NOT be deleted.\n"
            "Only database and known part-folder history can be checked; externally stored files remain untouched.\n\n"
            "Type DELETE to confirm:",
        )
        if ok and typed == "DELETE":
            self.run(lambda: client.delete_part_build(build.entity_id, version), self.deleted)

    def deleted(self, result: tuple[str, str | None]) -> None:
        snapshot, folder = result
        self.run(lambda: calculate_part(self.client, PartBuild()), lambda details: self.after_delete(details, snapshot, folder))

    def after_delete(self, details: PartDetails, snapshot: str, folder: str | None) -> None:
        self.show_part(details, new=True)
        self.changed.emit()
        QMessageBox.information(self, "Part Deleted", f"Recovery snapshot:\n{snapshot}\n\nDocument folders were kept.")
        kept = Path(folder) if folder else None
        if kept is not None and kept.is_dir() and confirm(
            self, "Part Documents Kept", "Show the retained part folder in File Explorer?",
        ):
            open_local_or_alert(self, "Part Documents", kept, "the part folder")

    def open_documents(self) -> None:
        if self.is_new or self.client is None or self.busy:
            QMessageBox.information(self, "Part Documents", "Save the part build first.")
            return
        client, key, panel = self.client, self.build.entity_id, self.drawing_panel

        def opened(folder: Path) -> None:
            open_local_or_alert(self, "Part Documents", folder, "the part folder")
            panel.refresh()

        self.run(lambda: part_folder(client, key), opened)

    def manage_rates(self) -> None:
        if self.client is None or self.busy:
            return
        client = self.client

        def opened(loaded) -> None:
            if open_rates(self, client, loaded):
                self.rate_book = None
                dirty = self.dirty
                self.recalculate(self.draft(), keep_dirty=dirty)

        self.run(lambda: load_rates(client), opened)

    def edit_churn(self) -> None:
        if self.client is None or self.busy:
            return
        client, draft = self.client, self.draft()

        def opened(context) -> None:
            dialog = PartChurnDialog(self, client, draft, context)
            if dialog.exec() and dialog.result is not None:
                draft.tooling_churn = dialog.result
                self.recalculate(draft)
            dialog.deleteLater()

        self.run(lambda: load_churn_context(client), opened)

    def recalculate(self, draft: PartBuild, row: int = -1, *, keep_dirty: bool = True, on_success=None) -> None:
        def calculated(details):
            self.show_part(details, new=self.is_new)
            if keep_dirty:
                self.mark_dirty()
            if row >= 0:
                self.operations.selectRow(row)
            if on_success is not None:
                on_success()

        self.run(lambda: calculate_part(self.client, draft), calculated)

    def with_rates(self, finished) -> None:
        client = self.client
        self.run(lambda: load_rate_book(client), finished)

    def edit_step(self, edit: bool = False) -> None:
        if self.client is None or self.busy:
            return
        if self._pending_line_editor is not None:
            self.notice.setText("Resume or discard the recovered part line before editing another.")
            return
        draft = self.draft()
        index = self.operations.currentRow() if edit else len(draft.operation_lines)
        if edit and not 0 <= index < len(draft.operation_lines):
            self.notice.setText("Select an operation to edit first.")
            return

        def choose(book: RateBook) -> None:
            original = draft.operation_lines[index] if edit else None
            self._edit_line_dialog(StepDialog(self, book, original), "step", original, draft, index)

        self.with_rates(choose)

    def edit_linked_component(self, draft: PartBuild, index: int) -> None:
        dialog = SubComponentDialog(self, self.client, draft.expense_lines[index], draft, self.approvals)
        if dialog.exec() and dialog.result is not None:
            draft.expense_lines[index] = dialog.result
            self.recalculate(draft)
        dialog.deleteLater()

    def move_step(self, offset: int) -> None:
        draft = self.draft()
        i = self.operations.currentRow()
        if i >= 0 and 0 <= i + offset < len(draft.operation_lines):
            draft.operation_lines[i], draft.operation_lines[i + offset] = (
                draft.operation_lines[i + offset], draft.operation_lines[i],
            )
            self.recalculate(draft, i + offset)

    def remove_step(self) -> None:
        draft = self.draft()
        i = self.operations.currentRow()
        if 0 <= i < len(draft.operation_lines):
            draft.operation_lines.pop(i)
            self.recalculate(draft)
        else:
            self.notice.setText("Select an operation to remove first.")

    def edit_expense(self, edit: bool = False) -> None:
        if self.client is None or self.busy:
            return
        if self._pending_line_editor is not None:
            self.notice.setText("Resume or discard the recovered part line before editing another.")
            return
        draft = self.draft()
        index = len(draft.expense_lines)
        if edit:
            row = self.expenses.currentRow()
            if not 0 <= row < len(self.expense_keys):
                self.notice.setText("Select an expense to edit first.")
                return
            if self.expense_keys[row] is None:
                self.edit_churn()
                return
            index = self.expense_keys[row]
            if draft.expense_lines[index].is_sub_component:
                self.edit_linked_component(draft, index)
                return

        def choose(book: RateBook) -> None:
            original = draft.expense_lines[index] if edit else None
            self._edit_line_dialog(ExpenseDialog(self, book, original), "expense", original, draft, index)

        self.with_rates(choose)

    def _edit_line_dialog(self, dialog, kind: str, original, draft: PartBuild, index: int, *, resume=False) -> None:
        self._active_line_editor = (dialog, kind, original)
        try:
            if dialog.exec() and dialog.result is not None:
                if resume:
                    self._set_pending_line({
                        "kind": kind, "original": jsonable(original) if original is not None else None,
                        "fields": dialog.session_draft(),
                    })
                lines = draft.operation_lines if kind == "step" else draft.expense_lines
                lines[index:index + 1] = [dialog.result]
                self.recalculate(
                    draft, index if kind == "step" else -1,
                    on_success=(lambda: self._set_pending_line(None)) if resume else None,
                )
        finally:
            self._active_line_editor = None
            dialog.deleteLater()

    def resume_line_editor(self) -> None:
        if self.client is None or self.busy or self._pending_line_editor is None:
            return

        def choose(book: RateBook) -> None:
            pending = self._pending_line_editor
            if pending is None:
                return
            draft = self.draft()
            kind, original_data = pending["kind"], pending["original"]
            lines = draft.operation_lines if kind == "step" else draft.expense_lines
            index = len(lines)
            original = None
            if original_data is not None:
                matches = [(index, line) for index, line in enumerate(lines)
                           if line.entity_id == original_data["entity_id"]]
                if len(matches) != 1 or jsonable(matches[0][1]) != original_data:
                    QMessageBox.warning(self, "Resume Part Line", "The original line changed; the draft was kept.")
                    return
                index, original = matches[0]
            dialog = StepDialog(self, book, original) if kind == "step" else ExpenseDialog(self, book, original)
            dialog.session_restore(pending["fields"])
            self._edit_line_dialog(dialog, kind, original, draft, index, resume=True)

        self.with_rates(choose)

    def discard_line_editor(self) -> None:
        if self._pending_line_editor is not None and QMessageBox.question(
            self, "Discard Part Line Draft", "Discard the recovered part line editor?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes:
            self._set_pending_line(None)

    def remove_expense(self) -> None:
        row = self.expenses.currentRow()
        if not 0 <= row < len(self.expense_keys):
            self.notice.setText("Select an expense to remove first.")
            return
        index = self.expense_keys[row]
        if index is None:
            self.edit_churn()
            return
        draft = self.draft()
        if draft.expense_lines[index].linked_operation_id is not None:
            self.notice.setText(
                "This expense is generated from a non-value-add operation. Remove or change the operation instead."
            )
            return
        draft.expense_lines.pop(index)
        self.recalculate(draft)

    def open_parts(self) -> None:
        if self.client is None or self.busy:
            return
        client = self.client
        self.actions["Open..."].setEnabled(False)
        self.notice.setText("Loading saved parts...")
        self.run(lambda: client.part_build_summaries(include_obsolete=True), self.show_picker)

    def show_picker(self, summaries: list[dict[str, str]]) -> None:
        self.actions["Open..."].setEnabled(True)
        self.notice.clear()
        key = PartPicker(
            self, summaries, customer=self.customer.currentText(), obsolete=self.show_obsolete_action,
        ).choose()
        if key:
            self.load_part(key)

    def mark_dirty(self) -> None:
        super().mark_dirty()
        # A recalculation or draft restore can mark the build dirty without moving focus.
        self._before_search = (self._before_search[0], True)

    def eventFilter(self, watched, event) -> bool:
        if event.type() == QEvent.Type.FocusIn and watched is self.part_number:
            if event.reason() != Qt.FocusReason.PopupFocusReason:
                self._before_search = (self.part_number.text(), self.dirty)
        return super().eventFilter(watched, event)

    def _open_suggestion(self, entity_id: str) -> None:
        # The search itself isn't an edit to discard. Cancel must keep the previous build intact.
        number, self.dirty = self._before_search
        with QSignalBlocker(self.part_number):
            self.part_number.setText(number)
        self.load_part(entity_id)

    def load_part(self, entity_id: str) -> None:
        if self.client is None or not self.confirm_close():
            return
        client = self.client
        self.actions["Open..."].setEnabled(False)
        self.notice.setText("Loading part details and costs...")
        self.run(lambda: read_part(client, entity_id), self.show_part)

    def open_part_for(self, customer: str, part_number: str, revision: str, build_id: str = "") -> None:
        client = self.client
        if not client or self.build is None or self.busy:
            return
        if self.dirty and build_id == self.build.entity_id:
            return

        def lookup() -> tuple[PartDetails, bool]:
            store = RemotePartBuildStore(client)
            build = store.load(build_id) if build_id else None
            if build is None:
                key = store.find_id(customer, part_number, revision)
                if key:
                    return read_part(client, key), False
                draft = PartBuild(customer=customer, part_number=part_number, revision=revision)
                return calculate_part(client, draft), True
            return calculate_part(client, build), False

        def opened(result: tuple[PartDetails, bool]) -> None:
            details, new = result
            if self.dirty and self.build is not None and self.build.entity_id == details.build.entity_id:
                return
            if self.confirm_close():
                self.show_part(details, new=new)

        self.run(lookup, opened)

    def failed(self, error: Exception) -> None:
        self.actions["Open..."].setEnabled(self.client is not None)
        self.notice.setText(f"Part Builder: {error}")

    def show_part(self, details: PartDetails, *, new: bool = False) -> None:
        self.build = build = details.build
        for field, value in (
            (self.part_number, build.part_number), (self.revision, build.revision),
            (self.description, build.description),
        ):
            field.setText(value)
        self.customer.setCurrentText(build.customer)
        self.assembly_policy.setCurrentText(ASSEMBLY_PRICING_POLICIES[build.assembly_pricing_policy])
        self.assembly_policy.setVisible(any(line.is_sub_component for line in build.operation_lines))
        self.expense_keys = details.expense_keys
        for widget, rows in ((self.operations, details.operations), (self.expenses, details.expenses)):
            widget.setRowCount(len(rows))
            for row_index, row in enumerate(rows):
                for column, value in enumerate(row):
                    widget.setItem(row_index, column, QTableWidgetItem(value))
        for row_index, kind in enumerate(details.kinds):
            color = ROW_COLORS.get(kind)
            for column in range(self.operations.columnCount()):
                item = self.operations.item(row_index, column)
                if item is not None and color:
                    item.setForeground(QBrush(QColor(color)))
        self.labor_summary.setText(details.labor)
        self.build_summary.setText(details.total)
        self.value_add_summary.setText(details.value_add)
        self.other_summary.setText(details.other)
        self.refresh_hints(build)
        self.is_new, self.dirty = new, False
        self._before_search = (build.part_number, False)
        status = self.actions["Mark Obsolete..."]
        status.setEnabled(not new)
        status.setText("Reactivate..." if build.is_obsolete else "Mark Obsolete...")
        self.lifecycle_label.setText(
            f"OBSOLETE - {build.status_reason or 'No reason recorded'}\n"
            f"Changed {build.status_changed_at} by {build.status_changed_by}" if build.is_obsolete else "ACTIVE"
        )
        customer = f"{build.customer} - " if build.customer.strip() else ""
        self.part_number.setToolTip(
            "" if new else f"{customer}{build.part_number} Rev {build.revision} [{build.entity_id[:8]}]"
        )
        self.drawing_panel.set_record("" if new else build.entity_id)
        self.notice.clear()
        self.actions["Open..."].setEnabled(True)

    def refresh_hints(self, build: PartBuild) -> None:
        has_sub = any(line.is_sub_component for line in build.operation_lines)
        has_stock = any(line.is_purchase_stock for line in build.operation_lines)
        commodity = list(ASSEMBLY_PRICING_POLICIES)[self.assembly_policy.currentIndex()] == "commodity"
        if not has_sub:
            policy = "Purchase Stock steps require at least one Additional Expense before saving."
        elif commodity:
            policy = (
                "Commodity: only assembly labor gets quantity markup; components pass through at build cost.\n"
                "All outside services use Min Cost/Piece x Service Markup, assuming batches large enough to reach the floor."
            )
        else:
            policy = "Component labor remains value-add. Quantity-dependent outside services are included in Quote Builder."
        self.policy_hint.setText(policy)
        if has_sub:
            requirement = "Sub Component: edit its linked expense to select a saved part and quantity per assembly."
        elif has_stock:
            requirement = (
                "Purchase Stock has no built-in time/line cost - set its cost on the linked Additional Expense "
                "row below, using the Flat/Purchased Component/Bar Stock/Plate Stock calculators."
            )
        else:
            requirement = ""
        self.requirement_label.setText(requirement)
        self.requirement_label.setVisible(bool(requirement))

    @staticmethod
    def hint(text: str) -> QLabel:
        widget = QLabel(text)
        widget.setObjectName("hint")
        widget.setWordWrap(True)
        return widget

    def unavailable_button(self, text: str) -> QPushButton:
        button = QPushButton(text)
        button.setEnabled(False)
        button.setToolTip("Requires a connected workspace; not yet migrated.")
        self.actions[text] = button
        return button

    def button_row(self, names: tuple[str, ...]) -> QGridLayout:
        row = QGridLayout()
        for index, name in enumerate(names):
            row.addWidget(self.unavailable_button(name), index // 3, index % 3)
        row.setColumnStretch(3, 1)
        return row
