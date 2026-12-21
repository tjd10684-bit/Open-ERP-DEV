"""Qt editor for shared work-center machine capacity."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QVBoxLayout,
)

from erp_api.client import ApiClient, RemoteMachineCapacityStore
from master_schedule.board_model import FIXED_STAGES
from master_schedule.capacity import Machine, WEEKDAYS, daily_hours

from .requests import RequestOwner
from .toggle_switch import ToggleSwitch
from .widgets import SortItem, tree


class MachineCapacityDialog(RequestOwner, QDialog):
    def __init__(self, parent, client: ApiClient, stages: tuple[str, ...], refresh) -> None:
        super().__init__(parent)
        self.store = RemoteMachineCapacityStore(client)
        self.refresh_board = refresh
        self.machines: list[Machine] = []
        self.current_id: str | None = None
        self.setWindowTitle("Machine Capacity")
        self.resize(850, 560)
        layout = QVBoxLayout(self)
        note = QLabel(
            "Shared machine identities for scheduling and tooling; work-center types are separate.\n"
            "Unclassified tooling machines have zero capacity until configured. Recurring hours are not measured usage."
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        self.table = tree((("name", "Machine", 200), ("station", "Work Center Type", 140),
                           ("hours", "Hours/Day", 90), ("days", "Working Days", 220), ("week", "Hours/Week", 100)))
        self.table.itemSelectionChanged.connect(self.select)
        layout.addWidget(self.table, 1)
        form = QFormLayout()
        self.name = QLineEdit()
        self.name.setAccessibleName("Machine name")
        self.station = QComboBox()
        self.station.setAccessibleName("Work Center Type")
        self.station.addItems(["", *(stage for stage in stages if stage not in FIXED_STAGES)])
        self.hours = QLineEdit("8")
        self.hours.setAccessibleName("Available Hours/Day")
        form.addRow("Machine name", self.name)
        form.addRow("Work Center Type", self.station)
        form.addRow("Available Hours/Day", self.hours)
        layout.addLayout(form)
        days = QHBoxLayout()
        self.days = [ToggleSwitch(label) for label in WEEKDAYS]
        for index, day in enumerate(self.days):
            day.setChecked(index < 5)
            days.addWidget(day)
        layout.addLayout(days)
        self.error = QLabel()
        self.error.setObjectName("warning")
        self.error.setWordWrap(True)
        layout.addWidget(self.error)
        actions = QHBoxLayout()
        for text, callback in (("New", self.new), ("Save Machine", self.save), ("Remove Machine...", self.remove),
                               ("Close", self.reject)):
            button = QPushButton(text)
            button.clicked.connect(callback)
            actions.addWidget(button)
        layout.addLayout(actions)
        self.reload()

    def _failed(self, error: Exception) -> None:
        self.error.setText(str(error))

    def reload(self) -> None:
        def loaded(machines):
            self.machines = machines
            self.table.clear()
            for machine in machines:
                values = {
                    "name": machine.name, "station": machine.station or "(unclassified)",
                    "hours": f"{machine.hours_per_day:g}",
                    "days": ", ".join(WEEKDAYS[day] for day in machine.weekdays),
                    "week": f"{machine.weekly_hours:g}",
                }
                item = SortItem(self.table, tuple(values), values, values)
                item.setData(0, Qt.ItemDataRole.UserRole, machine.entity_id)
                if machine.entity_id == self.current_id:
                    self.table.setCurrentItem(item)
            self.error.clear()

        self.launch(self.store.load, loaded, self._failed, freeze=True)

    def select(self) -> None:
        items = self.table.selectedItems()
        identity = items[0].data(0, Qt.ItemDataRole.UserRole) if items else None
        machine = next((item for item in self.machines if item.entity_id == identity), None)
        if machine is None:
            return
        self.current_id = machine.entity_id
        self.name.setText(machine.name)
        if self.station.findText(machine.station) < 0:
            self.station.addItem(machine.station)
        self.station.setCurrentText(machine.station)
        self.hours.setText(f"{machine.hours_per_day:g}")
        for index, day in enumerate(self.days):
            day.setChecked(index in machine.weekdays)

    def new(self) -> None:
        self.table.clearSelection()
        self.current_id = None
        self.error.clear()
        self.name.clear()
        self.station.setCurrentIndex(0)
        self.hours.setText("8")
        for index, day in enumerate(self.days):
            day.setChecked(index < 5)

    def save(self) -> None:
        if self.busy:
            return
        try:
            identity = {"entity_id": self.current_id} if self.current_id else {}
            machine = Machine(
                self.name.text().strip(), self.station.currentText(), daily_hours(self.hours.text()),
                tuple(index for index, day in enumerate(self.days) if day.isChecked()), **identity,
            )
        except ValueError as error:
            self.error.setText(str(error))
            return

        def saved(_result):
            self.current_id = machine.entity_id
            self.refresh_board()
            self.reload()

        self.launch(lambda: self.store.save(machine), saved, self._failed, freeze=True)

    def remove(self) -> None:
        identity = self.current_id
        if self.busy:
            return
        if not identity:
            self.error.setText("Select a machine to remove.")
            return

        def confirm(assigned):
            unassign = (
                f"\n{assigned} unfinished operation(s) assigned to it will become unassigned "
                "(any machine of that type)." if assigned else ""
            )
            if QMessageBox.question(
                self, "Remove Machine", "Remove this machine and its available capacity?\n"
                "Production routes and progress are not changed." + unassign,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return

            def deleted(_result):
                self.new()
                self.refresh_board()
                self.reload()

            self.launch(lambda: self.store.delete(identity), deleted, self._failed, freeze=True)

        self.launch(lambda: self.store.assigned_operations(identity), confirm, self._failed, freeze=True)

    def reject(self) -> None:
        if not self.busy:
            super().reject()

    def closeEvent(self, event) -> None:
        if self.busy:
            event.ignore()
        else:
            super().closeEvent(event)
