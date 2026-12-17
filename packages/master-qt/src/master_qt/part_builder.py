"""Part Builder layout; workspace-backed actions are wired in the next migration step."""

from dataclasses import dataclass

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QCompleter, QDialog, QGridLayout, QGroupBox, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMenu, QPushButton, QScrollArea, QSplitter,
    QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, RemoteOperationRates
from part_builder.part_model import ASSEMBLY_PRICING_POLICIES, PartBuild

from .requests import Request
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
    rates = RemoteOperationRates(client)
    cache: dict[str, PartBuild | None] = {entity_id: build}

    def load(key: str) -> PartBuild | None:
        if key not in cache:
            cache[key] = client.part_build(key)
        return cache[key]

    with rates.snapshot():
        build.sync_non_value_add_expenses(rates)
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


class PartBuilderPage(QScrollArea):
    def __init__(self, client: ApiClient | None = None) -> None:
        super().__init__()
        self.client = client
        self.request: Request | None = None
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
        save_menu.addAction("Save As...")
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
            "No workspace connected. Part Builder layout migration: data loading, editing, pricing, "
            "and saving are not connected yet." if client is None else
            "Read-only API connection. Open a saved part to view it. Editing, saving and documents are not migrated yet."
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

    @property
    def busy(self) -> bool:
        return self.request is not None and self.request.running

    def open_parts(self) -> None:
        if self.client is None or self.busy:
            return
        client = self.client
        include_obsolete = self.include_obsolete.isChecked()
        self.actions["Open..."].setEnabled(False)
        self.notice.setText("Loading saved parts...")
        self.request = Request(
            self, lambda: client.part_build_summaries(include_obsolete=include_obsolete),
            self.show_picker, self.failed,
        )

    def show_picker(self, summaries: list[dict[str, str]]) -> None:
        self.actions["Open..."].setEnabled(True)
        self.notice.setText("Read-only API connection. Saving is disabled.")
        self.picker = PartPicker(self, summaries)
        if self.picker.exec() == QDialog.DialogCode.Accepted and self.picker.selected_id is not None:
            self.load_part(self.picker.selected_id)

    def load_part(self, entity_id: str) -> None:
        if self.client is None or self.busy:
            return
        client = self.client
        self.actions["Open..."].setEnabled(False)
        self.notice.setText("Loading part details and costs...")
        self.request = Request(self, lambda: read_part(client, entity_id), self.show_part, self.failed)

    def failed(self, error: Exception) -> None:
        self.actions["Open..."].setEnabled(self.client is not None)
        self.notice.setText(f"Could not load Part Builder data: {error}")

    def show_part(self, details: PartDetails) -> None:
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
        self.notice.setText(f"{details.build.status} | Read-only API data. Saving is disabled.")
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
