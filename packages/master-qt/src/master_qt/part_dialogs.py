"""Part Builder dialogs for build steps, expenses and Sub Component links."""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from PySide6.QtWidgets import (
    QComboBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QStackedWidget, QVBoxLayout, QWidget,
)

from erp_api.client import ApiClient, RemoteOperationRates
from part_builder.operation_rates import (
    PURCHASE_COMPONENT_OP_TYPE, PURCHASE_STOCK_OP_TYPE, SUB_COMPONENT_OP_TYPE, OperationRate,
    default_work_center,
)
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild, component_quantity

from .editing import ValidatedDialog, add_buttons
from .formatting import parse_number as number, plain
from .requests import Request
from .toggle_switch import ToggleSwitch
from .tooling_widgets import ToolForm, confirm
from .widgets import RecordPicker, bold, hint, segmented


@dataclass
class RateBook:
    """Operation rates read once, so dialogs never wait on the API while the user types."""

    shop_rate: float = 0.0
    operations: list[OperationRate] = field(default_factory=list)
    step_names: list[str] = field(default_factory=list)
    work_centers: list[str] = field(default_factory=list)

    def get(self, name: str) -> OperationRate | None:
        return next((operation for operation in self.operations if operation.name == name), None)

    def markup(self, name: str) -> float:
        operation = self.get(name)
        return operation.markup if operation is not None else 1.0

    def has_no_time_or_charge(self, op_type: str) -> bool:
        """Purchase Stock, Sub Component and Service types are costed elsewhere, never by minutes."""
        if op_type.casefold() in (PURCHASE_STOCK_OP_TYPE.casefold(), SUB_COMPONENT_OP_TYPE.casefold()):
            return True
        operation = self.get(op_type)
        return operation is not None and operation.is_service


def load_rate_book(client: ApiClient) -> RateBook:
    rates = RemoteOperationRates(client)
    with rates.snapshot():
        shop_rate, operations = rates.load()
        names = rates.get_step_names()
    return RateBook(shop_rate, operations, names, list(rates.work_center_choices()))


class StepDialog(ValidatedDialog):
    """Add or edit one ordered build step."""

    def __init__(
        self, parent: QWidget, book: RateBook, line: OperationLine | None = None, title: str = "",
    ) -> None:
        super().__init__(parent, title or ("Edit Build Step" if line else "Add Build Step"), min_width=460)
        self.book = book
        self.line = line
        form = QFormLayout(self)
        self.op_type = QComboBox()
        self.op_type.setEditable(True)
        self.op_type.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.op_type.addItems(["", *book.step_names])
        self.op_type.setCurrentText(line.op_type if line else "")
        self.op_type.setAccessibleName("Op Type")
        self.description = QLineEdit(line.description if line else "")
        self.description.setAccessibleName("Description / Notes")
        self.minutes = QLineEdit(plain(line.total_minutes) if line else "0")
        self.minutes.setAccessibleName("Total Min.")
        self.charge = QLineEdit(plain(line.line_charge) if line else "0")
        self.charge.setAccessibleName("Line Charge")
        self.source_hint = hint()
        self.standard = QPushButton("Use Standard Time / Charge")
        self.standard.setAutoDefault(False)
        self.standard.clicked.connect(self.use_standard)
        centers = list(dict.fromkeys(["", *book.work_centers, *([line.work_center] if line else [])]))
        self.work_center = QComboBox()
        self.work_center.addItems(centers)
        self.work_center.setCurrentText(line.work_center if line else "")
        self.work_center.setAccessibleName("Work Center Override")
        self.center_hint = hint()
        form.addRow("Op Type (optional)", self.op_type)
        form.addRow("Description / Notes", self.description)
        form.addRow("Total Min.", self.minutes)
        form.addRow("Line Charge ($)", self.charge)
        form.addRow(self.source_hint)
        form.addRow(self.standard)
        form.addRow("Work Center Override", self.work_center)
        form.addRow(self.center_hint)
        form.addRow(self.error)
        add_buttons(self, form)
        self.op_type.currentTextChanged.connect(self.refresh)
        self.refresh()

    def session_draft(self) -> dict:
        return {
            "op_type": self.op_type.currentText(),
            "description": self.description.text(),
            "minutes": self.minutes.text(),
            "charge": self.charge.text(),
            "work_center": self.work_center.currentText(),
        }

    def session_restore(self, draft: dict) -> None:
        if not isinstance(draft, dict) or set(draft) != {
            "op_type", "description", "minutes", "charge", "work_center",
        } or not all(isinstance(value, str) for value in draft.values()):
            raise ValueError("The recovered build step has invalid fields.")
        self.op_type.setCurrentText(draft["op_type"])
        if self.work_center.findText(draft["work_center"]) < 0:
            self.work_center.addItem(draft["work_center"])
        self.work_center.setCurrentText(draft["work_center"])
        self.description.setText(draft["description"])
        self.minutes.setText(draft["minutes"])
        self.charge.setText(draft["charge"])

    def refresh(self) -> None:
        op_type = self.op_type.currentText().strip()
        operation = self.book.get(op_type)
        locked = self.book.has_no_time_or_charge(op_type)
        center = operation.work_center if operation else default_work_center(op_type)
        self.work_center.setEnabled(bool(op_type))
        self.center_hint.setText(
            f"Blank uses type default: {center or '(unassigned)'}. Work centers are types, not specific machines."
            if op_type else "Notes and charges have no work center."
        )
        self.standard.setEnabled(bool(operation and operation.value_add and not locked))
        if locked:
            self.minutes.setText("0")
            self.charge.setText("0")
        self.minutes.setEnabled(bool(op_type) and not locked)
        self.charge.setEnabled(not locked)
        if op_type.casefold() == SUB_COMPONENT_OP_TYPE.casefold():
            message = "Select the saved component and quantity per assembly on the linked Additional Expense row."
        elif op_type.casefold() == PURCHASE_STOCK_OP_TYPE.casefold():
            message = "Purchase Stock has no time or line charge; enter its cost under Additional Expenses."
        elif locked:
            message = ("This Op Type is priced as a quantity-dependent Service in Quote Builder; "
                       "it has no time or line charge here.")
        else:
            message = ""
        self.source_hint.setText(message)
        self.source_hint.setVisible(bool(message))

    def use_standard(self) -> None:
        operation = self.book.get(self.op_type.currentText().strip())
        if operation is None or not operation.value_add:
            self.error.setText("Select a value-add operation first.")
            return
        self.error.clear()
        self.minutes.setText(plain(operation.standard_minutes))
        self.charge.setText(plain(operation.standard_line_charge))

    def value(self) -> OperationLine:
        op_type = self.op_type.currentText().strip()
        locked = self.book.has_no_time_or_charge(op_type)
        minutes = number(self.minutes.text(), "Total Min.") if op_type and not locked else 0.0
        charge = number(self.charge.text(), "Line Charge") if not locked else 0.0
        description = self.description.text().strip()
        if not op_type and not description:
            raise ValueError("Enter a description or production note for a note or charge-only row.")
        identity = {"entity_id": self.line.entity_id} if self.line is not None else {}
        return OperationLine(
            op_type=op_type, description=description, total_minutes=minutes, line_charge=charge,
            work_center=self.work_center.currentText() if op_type else "", **identity,
        )


class ExpenseDialog(ValidatedDialog):
    """Add or edit one Additional Expense: flat, purchased component, bar stock or plate stock."""

    MODES = (("flat", "Flat cost"), ("component", "Purchased component"), ("bar", "Bar stock"), ("plate", "Plate stock"))
    DRAFT_FIELDS = (
        "name", "cost", "package_quantity", "assembly_quantity", "cost_per_package",
        "bar_ft", "bar_in", "cut_in", "parts_per_bar", "cost_per_bar",
        "part_x", "part_y", "plate_x", "plate_y", "parts_per_plate", "cost_per_plate",
    )

    def __init__(self, parent: QWidget, book: RateBook, expense: ExpenseLine | None = None) -> None:
        linked = expense is not None and expense.linked_operation_id is not None
        super().__init__(
            parent, "Edit Linked Expense" if linked else "Edit Expense" if expense else "Add Expense", min_width=460,
        )
        self.expense = expense
        self.component_markup = book.markup(PURCHASE_COMPONENT_OP_TYPE)
        self.stock_markup = book.markup(PURCHASE_STOCK_OP_TYPE)
        layout = QVBoxLayout(self)
        if linked:
            layout.addWidget(hint(
                "This expense is linked to a non-value-add build step; its name stays in sync "
                "automatically. Use the calculators below to set its actual cost."
            ))
        header = QFormLayout()
        self.name = QLineEdit(expense.name if expense else "")
        self.name.setAccessibleName("Name")
        self.name.setEnabled(not linked)
        header.addRow("Name *", self.name)
        layout.addLayout(header)
        initial = "flat"
        if expense is not None and expense.is_purchased_component:
            initial = "component"
        elif expense is not None and expense.is_container_stock:
            initial = "plate" if expense.stock_kind == "plate" else "bar"
        switch, self.mode_group = segmented([label for _mode, label in self.MODES], initial=dict(self.MODES)[initial])
        self.mode_buttons = {mode: button for (mode, _label), button in zip(self.MODES, self.mode_group.buttons())}
        modes = QHBoxLayout()
        modes.addWidget(switch)
        modes.addStretch()
        layout.addLayout(modes)
        self.pages = QStackedWidget()
        layout.addWidget(self.pages)
        self.cost = self._field("0")
        self._flat_page()
        self.package_quantity, self.assembly_quantity, self.cost_per_package = (
            self._field("1"), self._field("1"), self._field("0"))
        self.component_raw, self.component_charge = self._preview_labels("Cost per Asm (raw)")
        self._component_page()
        self.bar_ft, self.bar_in, self.cut_in = self._field("0"), self._field("0"), self._field("0")
        self.parts_per_bar, self.cost_per_bar = self._field("0"), self._field("0")
        self.bar_raw, self.bar_charge = self._preview_labels("Cost per part (raw)")
        self._bar_page()
        self.part_x, self.part_y = self._field("0"), self._field("0")
        self.plate_x, self.plate_y = self._field("0"), self._field("0")
        self.parts_per_plate, self.cost_per_plate = self._field("0"), self._field("0")
        self.plate_raw, self.plate_charge = self._preview_labels("Cost per part (raw)")
        self._plate_page()
        if expense is not None:
            self._load(expense)
        layout.addWidget(self.error)
        form = QFormLayout()
        layout.addLayout(form)
        add_buttons(self, form)
        self.mode_group.idClicked.connect(self.pages.setCurrentIndex)
        self.pages.setCurrentIndex(self.mode_group.checkedId())
        self.refresh_previews()

    def session_draft(self) -> dict:
        return {"mode": self.mode, "fields": {name: getattr(self, name).text() for name in self.DRAFT_FIELDS}}

    def session_restore(self, draft: dict) -> None:
        if not isinstance(draft, dict) or set(draft) != {"mode", "fields"}:
            raise ValueError("The recovered expense has invalid fields.")
        fields = draft["fields"]
        if (draft["mode"] not in self.mode_buttons or not isinstance(fields, dict)
                or set(fields) != set(self.DRAFT_FIELDS)
                or not all(isinstance(value, str) for value in fields.values())):
            raise ValueError("The recovered expense has invalid fields.")
        self.mode_buttons[draft["mode"]].setChecked(True)
        self.pages.setCurrentIndex(self.mode_group.checkedId())
        for name, value in fields.items():
            getattr(self, name).setText(value)

    def _field(self, text: str) -> QLineEdit:
        field_ = QLineEdit(text)
        field_.textChanged.connect(lambda: self.refresh_previews())
        return field_

    @staticmethod
    def _preview_labels(raw_text: str) -> tuple[QLabel, QLabel]:
        return bold(QLabel(f"{raw_text}: $0.00")), QLabel("Charge (with markup): $0.00")

    def _page(self, rows: list[tuple[str, QWidget]], *extras: QWidget) -> None:
        page = QWidget()
        form = QFormLayout(page)
        for label, widget in rows:
            form.addRow(label, widget)
        for extra in extras:
            form.addRow(extra)
        self.pages.addWidget(page)

    def _flat_page(self) -> None:
        self._page([("Cost ($)", self.cost)])

    def _component_page(self) -> None:
        self._page([
            ("Pkg Qty (units per package)", self.package_quantity),
            ("Asm Qty (units used)", self.assembly_quantity),
            ("Cost per Pkg ($)", self.cost_per_package),
        ], self.component_raw, self.component_charge)

    @staticmethod
    def _calculate_button(text: str, action) -> QPushButton:
        control = QPushButton(text)
        control.setAutoDefault(False)
        control.clicked.connect(lambda: action())
        return control

    def _bar_page(self) -> None:
        self._page([
            ("Bar Length (ft)", self.bar_ft), ("Bar Length (in)", self.bar_in), ("Cut Length (in)", self.cut_in),
        ], self._calculate_button("Calculate Parts Per Bar", self.calculate_bar))
        page = self.pages.widget(self.pages.count() - 1)
        form = page.layout()
        form.addRow("Parts Per Bar", self.parts_per_bar)
        form.addRow("Cost Per Bar ($)", self.cost_per_bar)
        form.addRow(self.bar_raw)
        form.addRow(self.bar_charge)

    def _plate_page(self) -> None:
        self._page([
            ("Part Dimension X (in)", self.part_x), ("Part Dimension Y (in)", self.part_y),
            ("Plate Dimension X (in)", self.plate_x), ("Plate Dimension Y (in)", self.plate_y),
        ], self._calculate_button("Calculate Parts Per Plate", self.calculate_plate))
        form = self.pages.widget(self.pages.count() - 1).layout()
        form.addRow("Parts Per Plate", self.parts_per_plate)
        form.addRow("Cost Per Plate ($)", self.cost_per_plate)
        form.addRow(self.plate_raw)
        form.addRow(self.plate_charge)

    def _load(self, expense: ExpenseLine) -> None:
        if expense.is_purchased_component:
            self.package_quantity.setText(plain(expense.package_quantity))
            self.assembly_quantity.setText(plain(expense.assembly_quantity))
            self.cost_per_package.setText(plain(expense.cost_per_package))
        elif expense.is_container_stock and expense.stock_kind == "plate":
            for control, value in (
                (self.part_x, expense.part_dimension_x), (self.part_y, expense.part_dimension_y),
                (self.plate_x, expense.plate_dimension_x), (self.plate_y, expense.plate_dimension_y),
                (self.parts_per_plate, expense.parts_per_container), (self.cost_per_plate, expense.cost_per_container),
            ):
                control.setText(plain(value))
        elif expense.is_container_stock:
            for control, value in (
                (self.bar_ft, expense.bar_length_ft), (self.bar_in, expense.bar_length_in),
                (self.cut_in, expense.cut_length_in), (self.parts_per_bar, expense.parts_per_container),
                (self.cost_per_bar, expense.cost_per_container),
            ):
                control.setText(plain(value))
        else:
            self.cost.setText(plain(expense.cost))

    @property
    def mode(self) -> str:
        return self.MODES[self.mode_group.checkedId()][0]

    def calculate_bar(self) -> None:
        try:
            feet, inches = number(self.bar_ft.text(), "Bar Length (ft)"), number(self.bar_in.text(), "Bar Length (in)")
            cut = number(self.cut_in.text(), "Cut Length (in)")
            if cut <= 0:
                raise ValueError("Cut Length must be greater than zero.")
        except ValueError as error:
            self.error.setText(str(error))
            return
        self.error.clear()
        self.parts_per_bar.setText(str(int((feet * 12 + inches) // cut)))

    def calculate_plate(self) -> None:
        try:
            part_x, part_y = number(self.part_x.text(), "Part Dimension X"), number(self.part_y.text(), "Part Dimension Y")
            plate_x, plate_y = number(self.plate_x.text(), "Plate Dimension X"), number(self.plate_y.text(), "Plate Dimension Y")
            if part_x <= 0 or part_y <= 0:
                raise ValueError("Part Dimensions must be greater than zero.")
        except ValueError as error:
            self.error.setText(str(error))
            return
        self.error.clear()
        self.parts_per_plate.setText(str(int(plate_x // part_x) * int(plate_y // part_y)))

    def refresh_previews(self) -> None:
        def raw_cost(total: QLineEdit, count: QLineEdit) -> float:
            try:
                parts = number(count.text(), "Parts")
                return number(total.text(), "Cost") / parts if parts else 0.0
            except ValueError:
                return 0.0

        try:
            packages = number(self.package_quantity.text(), "Pkg Qty")
            component = (number(self.cost_per_package.text(), "Cost per Pkg") / packages
                         * number(self.assembly_quantity.text(), "Asm Qty")) if packages else 0.0
        except ValueError:
            component = 0.0
        self.component_raw.setText(f"Cost per Asm (raw): ${component:.2f}")
        self.component_charge.setText(
            f"Charge (with markup \u00d7{self.component_markup:.2f}): ${component * self.component_markup:.2f}")
        for raw_label, charge_label, total, count in (
            (self.bar_raw, self.bar_charge, self.cost_per_bar, self.parts_per_bar),
            (self.plate_raw, self.plate_charge, self.cost_per_plate, self.parts_per_plate),
        ):
            cost = raw_cost(total, count)
            raw_label.setText(f"Cost per part (raw): ${cost:.2f}")
            charge_label.setText(f"Charge (with markup \u00d7{self.stock_markup:.2f}): ${cost * self.stock_markup:.2f}")

    def value(self) -> ExpenseLine:
        name = self.name.text().strip()
        if not name:
            raise ValueError("Name is required.")
        identity = (
            {"entity_id": self.expense.entity_id, "linked_operation_id": self.expense.linked_operation_id}
            if self.expense is not None else {}
        )
        mode = self.mode
        if mode == "component":
            packages = number(self.package_quantity.text(), "Pkg Qty")
            if packages <= 0:
                raise ValueError("Pkg Qty must be greater than zero.")
            return ExpenseLine(
                name=name, package_quantity=packages, assembly_quantity=number(self.assembly_quantity.text(), "Asm Qty"),
                cost_per_package=number(self.cost_per_package.text(), "Cost per Pkg"), **identity,
            )
        if mode == "bar":
            parts, cost = number(self.parts_per_bar.text(), "Parts Per Bar"), number(self.cost_per_bar.text(), "Cost Per Bar")
            extra = {
                "bar_length_ft": number(self.bar_ft.text(), "Bar Length (ft)"),
                "bar_length_in": number(self.bar_in.text(), "Bar Length (in)"),
                "cut_length_in": number(self.cut_in.text(), "Cut Length (in)"),
            }
        elif mode == "plate":
            parts = number(self.parts_per_plate.text(), "Parts Per Plate")
            cost = number(self.cost_per_plate.text(), "Cost Per Plate")
            extra = {
                "part_dimension_x": number(self.part_x.text(), "Part Dimension X"),
                "part_dimension_y": number(self.part_y.text(), "Part Dimension Y"),
                "plate_dimension_x": number(self.plate_x.text(), "Plate Dimension X"),
                "plate_dimension_y": number(self.plate_y.text(), "Plate Dimension Y"),
            }
        else:
            return ExpenseLine(name=name, cost=number(self.cost.text(), "Cost"), **identity)
        if parts <= 0:
            raise ValueError("Parts Per Bar/Plate must be greater than zero.")
        return ExpenseLine(
            name=name, parts_per_container=parts, cost_per_container=cost, stock_kind=mode, **extra, **identity,
        )


@dataclass
class ComponentPreview:
    expense: ExpenseLine
    component: PartBuild
    text: str
    obsolete: list[PartBuild]


def read_component(client: ApiClient, expense: ExpenseLine, assembly: PartBuild) -> tuple[PartBuild, list]:
    """The linked saved part and its requirements; refuses a link that would contain the assembly itself."""
    component = expense.load_component(client.part_build)
    requirements = component.component_requirements(client.part_build)
    if any(build.entity_id == assembly.entity_id for build, _quantity in requirements):
        raise ValueError("Circular Sub Component link: an assembly cannot contain itself.")
    return component, requirements


class SubComponentDialog(ToolForm):
    """Choose the saved part, and quantity per assembly, behind a Sub Component build step."""

    def __init__(
        self, parent: QWidget, client: ApiClient, expense: ExpenseLine, assembly: PartBuild,
        approvals: set[tuple[str, str]],
    ) -> None:
        super().__init__(parent, "Edit Sub Component", 580, 360)
        self.client = client
        self.expense = expense
        self.assembly = assembly
        self.approvals = approvals
        self.component_id = expense.component_build_id or ""
        self.result: ExpenseLine | None = None
        self.save_action = self.check
        self.token = 0
        self.revert_to: str | None = None
        title = bold(QLabel(expense.name))
        self.part_label = QLabel()
        self.part_label.setWordWrap(True)
        self.choose = QPushButton("Select Part...")
        self.choose.clicked.connect(self.pick)
        self.quantity = QLineEdit(str(expense.component_quantity))
        self.quantity.setAccessibleName("Quantity per assembly")
        self.cost_label = QLabel()
        self.cost_label.setWordWrap(True)
        self.body.addWidget(title)
        row = QHBoxLayout()
        row.addWidget(self.part_label, 1)
        row.addWidget(self.choose)
        self.body.addLayout(row)
        form = QFormLayout()
        form.addRow("Quantity per assembly", self.quantity)
        self.body.addLayout(form)
        self.body.addWidget(self.cost_label)
        self.body.addWidget(hint(
            "Uses the saved component's current build costs, not its selling price.\n"
            "Outside services are priced at the required quantity in Quote Builder."
        ))
        self.body.addStretch(1)
        self.add_buttons("Save")
        self.quantity.textChanged.connect(lambda: self.refresh_preview())
        self.refresh_preview()

    def candidate(self) -> ExpenseLine:
        return replace(
            self.expense, component_build_id=self.component_id,
            component_quantity=component_quantity(self.quantity.text()),
        )

    def pick(self) -> None:
        client = self.client
        self.run(lambda: client.part_build_summaries(include_obsolete=True), self._show_picker)

    def _show_picker(self, summaries: list[dict[str, str]]) -> None:
        picker = RecordPicker(
            self, summaries, title="Select Sub Component", action="Select",
            filter_toggle=("Hide obsolete", lambda row: row.get("status") != "Obsolete"),
        )
        if picker.exec() and picker.selected_id:
            self.revert_to, self.component_id = self.component_id, picker.selected_id
            self.refresh_preview()
        picker.deleteLater()

    def refresh_preview(self) -> None:
        self.token += 1
        token = self.token
        if not self.component_id:
            self.part_label.setText("Select a saved part and revision.")
            self.cost_label.clear()
            return
        client, assembly = self.client, self.assembly
        try:
            expense = self.candidate()
        except ValueError as error:
            self.cost_label.setText(str(error))
            return

        def preview() -> ComponentPreview:
            component, requirements = read_component(client, expense, assembly)
            rates = RemoteOperationRates(client)
            with rates.snapshot():
                value_add = component.value_add_cost(rates, client.part_build)
                other = component.non_value_add_cost(rates, client.part_build)
            each = value_add + other
            quantity = expense.component_quantity
            text = (
                f"Build cost each: ${each:.2f}\n"
                f"Contribution per assembly ({quantity}): ${each * quantity:.2f}\n"
                f"Value add: ${value_add * quantity:.2f}    Other charges: ${other * quantity:.2f}"
            )
            return ComponentPreview(expense, component, text, [build for build, _ in requirements if build.is_obsolete])

        def shown(result: ComponentPreview) -> None:
            if token != self.token:
                return
            previous, self.revert_to = self.revert_to, None
            if previous is not None and not self.approve(result.obsolete):
                self.component_id = previous
                self.refresh_preview()
                return
            component = result.component
            self.part_label.setText(f"{component.customer}\n{component.part_number} Rev {component.revision}\n{component.description}")
            self.cost_label.setText(result.text)

        def failed(error: Exception) -> None:
            if token == self.token:
                self.part_label.setText("Select a saved part and revision.")
                self.cost_label.setText(str(error))

        # Previews must not freeze the dialog, or typing a quantity would lose keyboard focus.
        Request(self, preview, shown, failed)

    def approve(self, obsolete: list[PartBuild]) -> bool:
        for build in obsolete:
            key = (build.entity_id, build.status_changed_at)
            if key in self.approvals:
                continue
            if not confirm(
                self, "Obsolete Part",
                f"{build.part_number} Rev {build.revision or '-'} is OBSOLETE.\n\n"
                f"{build.status_reason or 'No reason recorded.'}\n\n"
                "Use this obsolete part for new work anyway? It will remain obsolete.",
            ):
                return False
            self.approvals.add(key)
        return True

    def value(self) -> ExpenseLine:
        if not self.component_id:
            raise ValueError("Select a saved component part.")
        return self.candidate()

    def check(self, record: ExpenseLine) -> None:
        read_component(self.client, record, self.assembly)
        rates = RemoteOperationRates(self.client)
        with rates.snapshot():
            record.total_cost(rates, load_component=self.client.part_build)
        self.result = record


class SaveAsDialog(ValidatedDialog):
    """A new part number and revision for a copy; drawings are copied only on request."""

    def __init__(self, parent: QWidget, part_number: str, revision: str, can_copy_drawings: bool) -> None:
        super().__init__(parent, "Save Part Build As")
        form = QFormLayout(self)
        self.part_number = QLineEdit(part_number)
        self.part_number.setAccessibleName("New Part #")
        self.revision = QLineEdit(revision)
        self.revision.setAccessibleName("New Revision")
        self.copy_drawings = ToggleSwitch("Copy manufacturing drawings")
        self.copy_drawings.setEnabled(can_copy_drawings)
        if not can_copy_drawings:
            self.copy_drawings.setToolTip("Save the original part build first.")
        form.addRow("New Part #", self.part_number)
        form.addRow("New Revision", self.revision)
        form.addRow(self.copy_drawings)
        form.addRow(self.error)
        add_buttons(self, form)

    def value(self) -> tuple[str, str, bool]:
        part_number = self.part_number.text().strip()
        if not part_number:
            raise ValueError("Part # is required.")
        return part_number, self.revision.text().strip(), self.copy_drawings.isChecked()
