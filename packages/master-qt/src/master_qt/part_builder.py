"""Part Builder with API-backed drafts and cost calculations."""

from copy import deepcopy
from dataclasses import dataclass, replace
from math import isfinite

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QCompleter, QDialog, QGridLayout, QGroupBox, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMenu, QPushButton, QScrollArea, QSplitter,
    QFormLayout, QInputDialog, QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, RemoteOperationRates, RemotePartBuildStore
from part_builder.part_model import ASSEMBLY_PRICING_POLICIES, ExpenseLine, OperationLine, PartBuild

from .editing import BuilderPage, add_buttons, edit_fields
from .ribbon import unavailable_action
from .widgets import RecordPicker as PartPicker, table


@dataclass
class PartDetails:
    build: PartBuild
    operations: list[list[str]]
    expenses: list[list[str]]
    labor: str
    total: str
    value_add: str
    other: str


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
        build.component_requirements(load)
        linked = {expense.linked_operation_id for expense in build.expense_lines}
        operations = []
        for index, line in enumerate(build.operation_lines, 1):
            purchase = line.is_purchase_stock or line.is_sub_component
            operations.append([
                str(index), line.op_type if line.step_kind == "operation" else line.step_kind.title(),
                line.description,
                f"{line.total_minutes:g}" if line.step_kind == "operation" and not purchase else "",
                f"{line.cost_per_min(rates):.2f}" if not purchase else "",
                f"{line.line_charge:.2f}" if not purchase else "",
                "See Expenses" if purchase or line.entity_id in linked else f"{line.op_total(rates):.2f}",
            ])
        expenses = []
        for expense in build.expense_lines:
            basis = ""
            if expense.is_sub_component:
                component = expense.load_component(load)
                basis = f"{expense.component_quantity} x {component.part_number} Rev {component.revision}"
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
            expenses.append([expense.name, basis, f"{expense.total_cost(rates, load_component=load):.2f}"])
        for profile in build.tooling_churn:
            minutes = build.minutes_for_type(profile.op_type)
            expenses.append([f"Tooling Churn - {profile.op_type}",
                             f"{minutes:g} min; {profile.assigned_percent():.2f}% assigned (no extra markup)",
                             f"{profile.cost(minutes):.4f}"])
        return PartDetails(
            build, operations, expenses,
            f"Total Min.: {build.total_minutes():g}    Total Op Cost: ${build.total_labor_cost(rates):.2f}",
            f"Total Build Cost: ${build.part_cost(rates, load):.2f}",
            f"Value Add Operations: ${build.value_add_cost(rates, load):.2f}",
            f"Other Charges: ${build.non_value_add_cost(rates, load):.2f}",
        )


class PartBuilderPage(BuilderPage):
    def __init__(self, client: ApiClient | None = None) -> None:
        super().__init__(client)
        self.build: PartBuild | None = None
        self.picker: PartPicker | None = None
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.Shape.NoFrame)
        self.actions: dict[str, QPushButton | QToolButton] = {}
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(14)
        toolbar = QHBoxLayout()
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
        self.include_obsolete = QCheckBox("Include obsolete")
        self.include_obsolete.setEnabled(client is not None)
        toolbar.addStretch()
        layout.addLayout(toolbar)
        self.notice = self.hint(
            "No workspace connected. Part Builder layout only." if client is None else
            "Open a saved part or enter a new build."
        )
        layout.addWidget(self.notice)
        layout.addWidget(self.include_obsolete)

        header = QGroupBox("Part Info")
        fields = QGridLayout(header)
        fields.setContentsMargins(12, 18, 12, 12)
        fields.setHorizontalSpacing(14)
        fields.setVerticalSpacing(8)
        fields.setColumnStretch(1, 1)
        fields.setColumnStretch(3, 1)
        self.part_number = QLineEdit()
        self.part_number.setCompleter(QCompleter([], self.part_number))
        self.revision = QLineEdit()
        self.customer = QComboBox()
        self.customer.setEditable(True)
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
        fields.addWidget(self.unavailable_button("Mark Obsolete..."), 1, 3)
        fields.addWidget(QLabel("Description"), 2, 0)
        fields.addWidget(self.description, 2, 1, 1, 3)
        fields.addWidget(QLabel("Manufacturing\nDrawings"), 3, 0, Qt.AlignmentFlag.AlignTop)
        drawings = QHBoxLayout()
        self.drawings = table(["File", "Modified"], multiple=True)
        self.drawings.setMaximumHeight(130)
        drawings.addWidget(self.drawings, 1)
        drawing_buttons = QVBoxLayout()
        for text in ("Add Drawings...", "Open", "Show in Explorer", "Remove Selected..."):
            drawing_buttons.addWidget(self.unavailable_button(text))
        drawings.addLayout(drawing_buttons)
        fields.addLayout(drawings, 3, 1, 1, 3)
        layout.addWidget(header)

        self.splitter = QSplitter(Qt.Orientation.Vertical)
        operations = QGroupBox("Ordered Build Steps")
        op_layout = QVBoxLayout(operations)
        op_layout.setContentsMargins(12, 18, 12, 12)
        self.operations = table(["Op #", "Op Type", "Description", "Total Min.", "$/Min", "Line Charge", "Op Total"])
        self.operations.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        op_layout.addWidget(self.operations, 1)
        op_layout.addLayout(self.button_row(("Add Step...", "Edit Step...", "Remove Step", "Move Up", "Move Down")))
        self.labor_summary = self.hint("Total Min.: --    Total Op Cost: --")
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
        self.build_summary = QLabel("Total Build Cost: --")
        font = self.build_summary.font()
        font.setBold(True)
        self.build_summary.setFont(font)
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
        expense_layout.addWidget(self.hint("Purchase Stock steps require at least one Additional Expense before saving."))
        self.splitter.addWidget(expenses)
        self.splitter.setChildrenCollapsible(False)
        layout.addWidget(self.splitter, 1)
        self.setWidget(body)
        if client:
            self.build = PartBuild()
            for field in (self.part_number, self.revision, self.description):
                field.setReadOnly(False)
                field.textChanged.connect(self.mark_dirty)
            self.customer.setEnabled(True)
            self.customer.currentTextChanged.connect(self.mark_dirty)
            self.assembly_policy.setEnabled(True)
            self.assembly_policy.currentIndexChanged.connect(self.mark_dirty)
            for name, action in {
                "New Part Build": self.new, "Save": self.save, "Mark Obsolete...": self.change_status,
                "Add Step...": self.edit_step, "Edit Step...": lambda: self.edit_step(True),
                "Remove Step": self.remove_step, "Move Up": lambda: self.move_step(-1),
                "Move Down": lambda: self.move_step(1),
                "Add Expense...": self.edit_expense, "Edit Expense...": lambda: self.edit_expense(True),
                "Remove Expense": self.remove_expense,
            }.items():
                control = self.actions[name]
                control.setEnabled(name != "Mark Obsolete...")
                control.setToolTip("")
                control.clicked.connect(lambda checked=False, fn=action: fn())

    def ribbon_menu(self) -> QMenu:
        menu = QMenu("Part Builder", self)
        unavailable_action(menu, "Manage Operation Rates...")
        menu.addSeparator()
        # Tk keeps this option only in the menu; here it mirrors the page's Include obsolete checkbox.
        self.show_obsolete_action = menu.addAction("Show obsolete in part search")
        self.show_obsolete_action.setCheckable(True)
        self.show_obsolete_action.setChecked(self.include_obsolete.isChecked())
        self.show_obsolete_action.setEnabled(self.include_obsolete.isEnabled())
        self.show_obsolete_action.toggled.connect(self.include_obsolete.setChecked)
        self.include_obsolete.toggled.connect(self.show_obsolete_action.setChecked)
        unavailable_action(menu, "Delete Part Build...")
        return menu

    def draft(self) -> PartBuild:
        return replace(
            deepcopy(self.build), part_number=self.part_number.text().strip(), revision=self.revision.text().strip(),
            description=self.description.text().strip(), customer=self.customer.currentText().strip(),
            assembly_pricing_policy=list(ASSEMBLY_PRICING_POLICIES)[self.assembly_policy.currentIndex()],
        )

    def new(self) -> None:
        if self.confirm_close():
            self.run(lambda: calculate_part(self.client, PartBuild()), lambda result: self.show_part(result, new=True))

    def save(self, *, as_new: bool = False) -> None:
        draft = self.draft()
        if as_new:
            fields = edit_fields(self, "Save As", {"Part #": draft.part_number, "Revision": draft.revision})
            if not fields:
                return
            draft.part_number, draft.revision = fields
        if not draft.part_number:
            self.notice.setText("Part # is required.")
            return
        create = self.is_new or as_new

        def write():
            details = calculate_part(self.client, draft)
            details.build = self.client.save_part_build(draft, as_new=create)
            return details

        def saved(details):
            self.show_part(details)
            self.notice.setText(f"Saved {details.build.part_number} Rev {details.build.revision}.")
            self.changed.emit()

        self.run(write, saved)

    def change_status(self) -> None:
        if self.dirty:
            self.notice.setText("Save changes before changing part status.")
            return
        status = "Active" if self.build.is_obsolete else "Obsolete"
        reason, ok = QInputDialog.getText(self, f"Mark {status}", "Reason")
        if ok:
            key, version = self.build.entity_id, self.build.loaded_version
            self.run(lambda: self.client.set_part_build_status(key, status, reason.strip(), version),
                     lambda _: self.load_part(key))

    def recalculate(self, draft: PartBuild, row: int = -1) -> None:
        def calculated(details):
            self.show_part(details, new=self.is_new)
            self.mark_dirty()
            if row >= 0:
                self.operations.selectRow(row)

        self.run(lambda: calculate_part(self.client, draft), calculated)

    def edit_step(self, edit: bool = False) -> None:
        draft = self.draft()
        index = self.operations.currentRow() if edit else len(draft.operation_lines)
        if index < 0:
            self.notice.setText("Select a build step first.")
            return
        line = draft.operation_lines[index] if edit else OperationLine()

        def choose(result):
            names, centers = result
            dialog = QDialog(self)
            dialog.setWindowTitle("Build Step")
            form = QFormLayout(dialog)
            operation, center = QComboBox(), QComboBox()
            operation.addItems(list(dict.fromkeys(["", *names, line.op_type])))
            operation.setCurrentText(line.op_type)
            center.addItems(list(dict.fromkeys(["", *centers, line.work_center])))
            center.setCurrentText(line.work_center)
            description = QLineEdit(line.description)
            minutes, charge = QLineEdit(str(line.total_minutes)), QLineEdit(str(line.line_charge))
            form.addRow("Operation (blank for note/charge)", operation)
            form.addRow("Description", description)
            form.addRow("Minutes", minutes)
            form.addRow("Line charge", charge)
            form.addRow("Work center override", center)
            add_buttons(dialog, form)
            if not dialog.exec():
                return
            try:
                step = replace(line, op_type=operation.currentText(), work_center=center.currentText(),
                               description=description.text().strip(), total_minutes=float(minutes.text()),
                               line_charge=float(charge.text()))
                if not step.op_type and not step.description:
                    raise ValueError("Enter an operation or a description.")
                if not all(isfinite(n) and n >= 0 for n in (step.total_minutes, step.line_charge)):
                    raise ValueError("Time and charges must be finite and nonnegative.")
                if not step.op_type and step.total_minutes:
                    raise ValueError("Choose an operation to bill minutes.")
            except ValueError as error:
                self.failed(error)
                return
            draft.operation_lines[index:index + 1] = [step]
            if step.is_sub_component:
                self.select_component(draft, step)
            else:
                self.recalculate(draft, index)

        rates = RemoteOperationRates(self.client)
        self.run(lambda: (rates.get_step_names(), rates.work_center_choices()), choose)

    def select_component(self, draft: PartBuild, step: OperationLine) -> None:
        def selected(part):
            qty, ok = QInputDialog.getInt(self, "Sub Component", "Quantity per assembly", 1, 1)
            if not ok:
                return
            draft.expense_lines = [e for e in draft.expense_lines if e.linked_operation_id != step.entity_id]
            draft.expense_lines.append(ExpenseLine(linked_operation_id=step.entity_id,
                                                   component_build_id=part.entity_id, component_quantity=qty))
            self.recalculate(draft)

        self.pick_part(selected)

    def move_step(self, offset: int) -> None:
        draft = self.draft()
        i = self.operations.currentRow()
        if i >= 0 and 0 <= i + offset < len(draft.operation_lines):
            draft.operation_lines.insert(i + offset, draft.operation_lines.pop(i))
            self.recalculate(draft, i + offset)

    def remove_step(self) -> None:
        draft = self.draft()
        i = self.operations.currentRow()
        if i >= 0:
            draft.operation_lines.pop(i)
            self.recalculate(draft)

    def edit_expense(self, edit: bool = False) -> None:
        draft = self.draft()
        index = self.expenses.currentRow() if edit else len(draft.expense_lines)
        if edit and not 0 <= index < len(draft.expense_lines):
            self.notice.setText("Select an expense, not a tooling profile.")
            return
        line = draft.expense_lines[index] if edit else ExpenseLine()
        if line.is_sub_component:
            self.select_component(draft, next(s for s in draft.operation_lines if s.entity_id == line.linked_operation_id))
            return
        if line.is_container_stock or line.is_purchased_component:
            self.notice.setText("Use the existing stock calculator in Tk to change this expense.")
            return
        values = edit_fields(self, "Expense", {"Name": line.name, "Cost": str(line.cost)})
        if values:
            try:
                cost = float(values[1])
                if not values[0] or not isfinite(cost) or cost < 0:
                    raise ValueError("Enter a name and a finite, nonnegative cost.")
                draft.expense_lines[index:index + 1] = [replace(line, name=values[0], cost=cost)]
            except ValueError as error:
                self.failed(error)
                return
            self.recalculate(draft)

    def remove_expense(self) -> None:
        draft = self.draft()
        index = self.expenses.currentRow()
        if not 0 <= index < len(draft.expense_lines) or draft.expense_lines[index].linked_operation_id:
            self.notice.setText("Select an independent expense. Linked expenses follow their build step.")
            return
        draft.expense_lines.pop(index)
        self.recalculate(draft)

    def open_parts(self) -> None:
        if self.client is None or self.busy:
            return
        client = self.client
        include_obsolete = self.include_obsolete.isChecked()
        self.actions["Open..."].setEnabled(False)
        self.notice.setText("Loading saved parts...")
        self.run(lambda: client.part_build_summaries(include_obsolete=include_obsolete), self.show_picker)

    def show_picker(self, summaries: list[dict[str, str]]) -> None:
        self.actions["Open..."].setEnabled(True)
        self.notice.clear()
        self.picker = PartPicker(self, summaries)
        if self.picker.exec() == QDialog.DialogCode.Accepted and self.picker.selected_id is not None:
            self.load_part(self.picker.selected_id)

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
        self.build = details.build
        for field, value in (
            (self.part_number, details.build.part_number), (self.revision, details.build.revision),
            (self.description, details.build.description),
        ):
            field.setText(value)
        self.customer.setCurrentText(details.build.customer)
        self.assembly_policy.setCurrentText(ASSEMBLY_PRICING_POLICIES[details.build.assembly_pricing_policy])
        self.assembly_policy.setVisible(any(line.is_sub_component for line in details.build.operation_lines))
        for widget, rows in ((self.operations, details.operations), (self.expenses, details.expenses)):
            widget.setRowCount(len(rows))
            for row_index, row in enumerate(rows):
                for column, value in enumerate(row):
                    widget.setItem(row_index, column, QTableWidgetItem(value))
        self.labor_summary.setText(details.labor)
        self.build_summary.setText(details.total)
        self.value_add_summary.setText(details.value_add)
        self.other_summary.setText(details.other)
        self.is_new, self.dirty = new, False
        status = self.actions["Mark Obsolete..."]
        status.setEnabled(not new)
        status.setText("Reactivate..." if self.build.is_obsolete else "Mark Obsolete...")
        self.notice.setText(details.build.status)
        self.actions["Open..."].setEnabled(True)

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
