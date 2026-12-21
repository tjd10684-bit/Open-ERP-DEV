"""Manage Operation Rates: the shop rate and each Op Type's pricing inputs."""

from __future__ import annotations

from dataclasses import replace

from PySide6.QtWidgets import (
    QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QWidget,
)

from erp_api.client import ApiClient, RemoteOperationRates
from part_builder.operation_rates import OperationRate, validate_routing_minutes, validate_work_center

from .editing import ValidatedDialog, add_buttons
from .flow_layout import flow_row
from .formatting import parse_number as number, plain
from .tooling_widgets import ToolDialog, choice, confirm, fill_table, selected_id, tool_table
from .widgets import bold, hint

_CLASSES = ("Yes", "No", "Service")
_FIELDS = (
    ("shop_rate_ratio", "Shop Rate Ratio"), ("min_charge", "Minimum Charge"),
    ("min_cost", "Minimum Cost / Piece"), ("markup", "Markup Multiplier"),
    ("standard_minutes", "Standard Min / Piece"), ("standard_line_charge", "Standard Charge / Piece"),
    ("routing_minutes", "Default Routing Min / Piece"),
)


def classification(operation: OperationRate) -> str:
    return "Service" if operation.is_service else "Yes" if operation.value_add else "No"


class OperationRateDialog(ValidatedDialog):
    """Add or edit one Op Type. Every number is required (enter 0 for none), like Tk."""

    def __init__(
        self, parent: QWidget, initial: OperationRate | None, other_names: list[str], work_centers: list[str],
    ) -> None:
        super().__init__(parent, "Edit Operation" if initial else "Add Operation", min_width=480)
        self.initial = initial or OperationRate("", 1.0, value_add=False)
        self.other_names = {name.strip().casefold() for name in other_names}
        form = QFormLayout(self)
        self.name = QLineEdit(self.initial.name)
        self.name.setAccessibleName("Op Type")
        form.addRow("Op Type", self.name)
        self.fields: dict[str, QLineEdit] = {}
        for key, label in _FIELDS:
            field = QLineEdit(plain(getattr(self.initial, key)))
            field.setAccessibleName(label)
            self.fields[key] = field
            form.addRow(label, field)
        self.classification = choice(_CLASSES, classification(self.initial))
        self.classification.setAccessibleName("Value Add?")
        form.addRow("Value Add?", self.classification)
        centers = list(dict.fromkeys(["", *work_centers, self.initial.work_center]))
        self.work_center = choice(centers, self.initial.work_center)
        self.work_center.setAccessibleName("Work Center Type")
        form.addRow("Work Center Type", self.work_center)
        form.addRow(hint(
            "Yes = value-add; No = non-value-add; Service = outside service with minimums.\n"
            "Ratio x shop rate determines hourly cost. Markup 1.1 means +10%.\n"
            "Standard time/charge are copied with Use Standard Time / Charge in a build.\n"
            "Default routing time is planning only, used when the build time is 0."
        ))
        form.addRow(self.error)
        add_buttons(self, form)

    def value(self) -> OperationRate:
        name = self.name.text().strip()
        if not name:
            raise ValueError("Op Type is required.")
        if name.casefold() in self.other_names:
            raise ValueError("An operation with that name already exists.")
        numbers: dict[str, float] = {}
        for key, label in _FIELDS:
            if not self.fields[key].text().strip():
                raise ValueError(f"{label} is required; enter 0 for none.")
            numbers[key] = number(self.fields[key].text(), label)
        kind = self.classification.currentText()
        if kind not in _CLASSES:
            raise ValueError("Choose Yes, No or Service for Value Add?")
        return OperationRate(
            name=name, value_add=kind == "Yes", is_service=kind == "Service",
            work_center=validate_work_center(self.work_center.currentText()), **numbers,
        )


class WorkCenterDialog(ValidatedDialog):
    def __init__(self, parent: QWidget, work_centers: list[str], center: str, minutes: float) -> None:
        super().__init__(parent, "Default Work Center")
        form = QFormLayout(self)
        form.addRow(hint(
            "Default work-center type (blank = unassigned).\n"
            "Add custom types in Planning & Reports > Shop Board > Add Work Center."
        ))
        self.work_center = choice(list(dict.fromkeys(["", *work_centers, center])), center)
        self.work_center.setAccessibleName("Work Center Type")
        form.addRow("Work Center Type", self.work_center)
        form.addRow(hint(
            "Default Routing Min/Piece (used when the build time is 0).\n"
            "Planning only; does not change build costs or standard times."
        ))
        self.minutes = QLineEdit(plain(minutes))
        self.minutes.setAccessibleName("Default Routing Min/Piece")
        form.addRow("Routing Min/Piece", self.minutes)
        form.addRow(self.error)
        add_buttons(self, form)

    def value(self) -> tuple[str, float]:
        minutes = validate_routing_minutes(self.minutes.text())
        return validate_work_center(self.work_center.currentText()), minutes


class RatesDialog(ToolDialog):
    """Every change is saved to the workspace at once, as in Tk, so a failed save leaves the old table."""

    def __init__(
        self, parent: QWidget, client: ApiClient, shop_rate: float, operations: list[OperationRate],
        work_centers: list[str],
    ) -> None:
        super().__init__(parent, "Manage Operation Rates", 1040, 520)
        self.store = RemoteOperationRates(client)
        self.shop_rate = shop_rate
        self.operations = list(operations)
        self.work_centers = work_centers
        self.changed = False
        row = QHBoxLayout()
        row.addWidget(bold(QLabel("Shop Rate ($/hr):")))
        self.shop_field = QLineEdit(plain(shop_rate))
        self.shop_field.setAccessibleName("Shop Rate")
        self.shop_field.setMaximumWidth(110)
        self.shop_field.returnPressed.connect(lambda: self.update_shop_rate())
        row.addWidget(self.shop_field)
        row.addWidget(QPushButton("Update", clicked=lambda: self.update_shop_rate()))
        row.addWidget(hint(
            "Every Op Type's cost is Shop Rate x its Shop Rate Ratio. Update this once (e.g. yearly) to re-price everything."
        ), 1)
        self.body.addLayout(row)
        self.view = tool_table(
            ("Op Type", 190), ("Value Add?", 85), ("Shop Rate Ratio", 100), ("Cost $/Hr", 80), ("Cost $/Min", 80),
            ("Min Charge", 80), ("Min Cost", 75), ("Markup", 70), ("Std Min", 70), ("Std Charge", 80),
            ("Work Center Type", 130), ("Default Routing Min/Piece", 160),
        )
        self.view.setMinimumHeight(260)
        self.view.doubleClicked.connect(lambda _index: self.edit())
        self.body.addWidget(self.view, 1)
        self.body.addWidget(flow_row(
            QPushButton("Add...", clicked=self.add), QPushButton("Edit...", clicked=self.edit),
            QPushButton("Remove", clicked=self.remove), QPushButton("Work Center...", clicked=self.set_work_center),
            QPushButton("Move Up", clicked=lambda: self.move(-1)), QPushButton("Move Down", clicked=lambda: self.move(1)),
        ))
        self.body.addWidget(hint("Move operations into your preferred order; Add/Edit Step uses this saved order."))
        self.footer.addStretch(1)
        close = QPushButton("Close", clicked=self.finish)
        close.setObjectName("primaryAction")
        self.footer.addWidget(close)
        for control in self.findChildren(QPushButton):
            control.setAutoDefault(False)
        self.render()

    def render(self, select: str | None = None) -> None:
        rows = []
        for index, operation in enumerate(self.operations):
            hourly = self.shop_rate * operation.shop_rate_ratio
            rows.append((str(index), (
                operation.name, classification(operation), plain(operation.shop_rate_ratio), f"{hourly:.2f}",
                f"{hourly / 60:.2f}", f"{operation.min_charge:.2f}", f"{operation.min_cost:.2f}",
                f"{operation.markup:.2f}", plain(operation.standard_minutes), f"{operation.standard_line_charge:.2f}",
                operation.work_center or "(unassigned)", plain(operation.routing_minutes),
            )))
        fill_table(self.view, rows, [select] if select is not None else [])

    def selected(self) -> int | None:
        key = selected_id(self.view)
        return int(key) if key else None

    def persist(self, shop_rate: float, operations: list[OperationRate], select: int | None = None, after=None) -> None:
        def saved(_result) -> None:
            self.shop_rate, self.operations, self.changed = shop_rate, operations, True
            self.shop_field.setText(plain(shop_rate))
            self.render(str(select) if select is not None else None)
            if after is not None:
                after()

        self.run(lambda: self.store.save(shop_rate, operations), saved)

    def update_shop_rate(self, after=None) -> None:
        try:
            shop_rate = number(self.shop_field.text(), "Shop Rate")
        except ValueError as error:
            self.error.setText(str(error))
            self.shop_field.setText(plain(self.shop_rate))
            return
        if shop_rate == self.shop_rate:
            if after is not None:
                after()
            return
        self.persist(shop_rate, self.operations, self.selected(), after)

    def finish(self) -> None:
        if not self.busy:
            self.update_shop_rate(after=self.accept)

    def prompt(self, initial: OperationRate | None, index: int | None) -> OperationRate | None:
        others = [operation.name for position, operation in enumerate(self.operations) if position != index]
        dialog = OperationRateDialog(self, initial, others, self.work_centers)
        accepted = dialog.exec() and dialog.result is not None
        result = dialog.result
        dialog.deleteLater()
        return result if accepted else None

    def add(self) -> None:
        operation = self.prompt(None, None)
        if operation is not None:
            self.persist(self.shop_rate, [*self.operations, operation], len(self.operations))

    def edit(self) -> None:
        index = self.selected()
        if index is None:
            self.error.setText("Select a rate to edit first.")
            return
        operation = self.prompt(self.operations[index], index)
        if operation is not None:
            updated = list(self.operations)
            updated[index] = operation
            self.persist(self.shop_rate, updated, index)

    def remove(self) -> None:
        index = self.selected()
        if index is None:
            self.error.setText("Select a rate to remove first.")
            return
        if confirm(self, "Remove Rate", f'Remove "{self.operations[index].name}" from the list?'):
            self.persist(self.shop_rate, [op for position, op in enumerate(self.operations) if position != index])

    def set_work_center(self) -> None:
        index = self.selected()
        if index is None:
            self.error.setText("Select an operation type first.")
            return
        operation = self.operations[index]
        dialog = WorkCenterDialog(self, self.work_centers, operation.work_center, operation.routing_minutes)
        if dialog.exec() and dialog.result is not None:
            center, minutes = dialog.result
            updated = list(self.operations)
            updated[index] = replace(operation, work_center=center, routing_minutes=minutes)
            self.persist(self.shop_rate, updated, index)
        dialog.deleteLater()

    def move(self, offset: int) -> None:
        index = self.selected()
        if index is None:
            self.error.setText("Select an operation to move first.")
            return
        target = index + offset
        if 0 <= target < len(self.operations):
            reordered = list(self.operations)
            reordered[index], reordered[target] = reordered[target], reordered[index]
            self.persist(self.shop_rate, reordered, target)


def load_rates(client: ApiClient) -> tuple[float, list[OperationRate], list[str]]:
    store = RemoteOperationRates(client)
    shop_rate, operations = store.load()
    return shop_rate, operations, store.work_center_choices()


def open_rates(parent: QWidget, client: ApiClient, loaded: tuple[float, list[OperationRate], list[str]]) -> bool:
    """Show the rates manager; True when anything was saved, so the page can re-price its build."""
    shop_rate, operations, work_centers = loaded
    dialog = RatesDialog(parent, client, shop_rate, operations, work_centers)
    dialog.exec()
    changed = dialog.changed
    dialog.deleteLater()
    return changed
