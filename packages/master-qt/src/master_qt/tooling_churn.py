"""Reusable tooling wear estimates. Part Builder keeps independent copies."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QGridLayout, QLabel, QLineEdit, QPlainTextEdit, QWidget

from erp_api.client import RemoteToolingStore
from tooling_library.catalog import parse_price
from tooling_library.churn import ChurnProfile, WearLine, consumables, duration_minutes
from tooling_library.model import ToolItem, format_money

from .editing import button
from .flow_layout import flow_row
from .tooling_widgets import CatalogPicker, ToolEditor, ToolForm, choice, confirm, fill_table, selected_id, text, tool_table
from .widgets import hint

_UNITS = ("Minutes", "Hours")


def _source(line: WearLine) -> str:
    supplier = " / ".join(value for value in (line.supplier, line.supplier_part) if value)
    return supplier or ("Catalog (no supplier)" if line.item_id else "Manual estimate")


class WearLineDialog(ToolForm):
    def __init__(
        self, parent: QWidget, items: dict[str, ToolItem], line: WearLine | None = None,
        component_types: set[str] | frozenset[str] = frozenset(),
    ) -> None:
        super().__init__(parent, "Consumable Wear", 880, 550)
        self.line = replace(line) if line else WearLine()
        self.body.addWidget(hint(
            "Choose a cutter or insert, or enter a manual estimate. Selecting a different item takes a new price snapshot."
        ))
        self.picker = CatalogPicker(consumables(items, component_types))
        self.body.addWidget(self.picker, 1)
        self.picker.picked.connect(self.pick_item)
        self.source = hint()
        self.source.setTextFormat(Qt.TextFormat.PlainText)
        self.body.addWidget(self.source)
        self.description = QLineEdit(self.line.description)
        self.price = QLineEdit(text(self.line.unit_cost))
        self.life = QLineEdit(text(self.line.life_minutes))
        self.life_unit = choice(_UNITS, "Minutes")
        self.usage = QLineEdit(str(self.line.usage_percent))
        self.fusion = QLineEdit(text(self.line.fusion_minutes))
        self.fusion_unit = choice(_UNITS, "Minutes")
        self.quantity = QLineEdit(str(self.line.quantity))
        self.edges = QLineEdit(str(self.line.usable_edges))
        self.notes = QLineEdit(self.line.notes)
        grid = QGridLayout()
        self.body.addLayout(grid)
        for row, (label, field, unit) in enumerate((
            ("Description", self.description, None), ("Price per piece", self.price, None),
            ("Life per usable edge", self.life, self.life_unit), ("Fusion tool time (optional)", self.fusion, self.fusion_unit),
        )):
            grid.addWidget(QLabel(label), row, 0)
            grid.addWidget(field, row, 1, 1, 1 if unit else 2)
            if unit:
                grid.addWidget(unit, row, 2)
        for row, (label, field) in enumerate((
            ("Usage %", self.usage), ("Pieces replaced together", self.quantity),
            ("Usable edges per piece", self.edges), ("Notes", self.notes),
        )):
            grid.addWidget(QLabel(label), row, 3)
            grid.addWidget(field, row, 4)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(4, 1)
        self.body.addWidget(hint("Solid cutters usually use one piece and one edge. For inserts, enter life per edge."))
        self.footer.addWidget(button("Use Manual Estimate", self.manual))
        self.add_buttons("OK")
        self._render_source()

    def _render_source(self) -> None:
        self.source.setText(f"Price snapshot: {_source(self.line)}")

    def pick_item(self, key: str) -> None:
        if key == self.line.item_id:
            return
        snapshot = WearLine.from_item(self.picker.items[key])
        self.line.item_id = snapshot.item_id
        self.line.supplier = snapshot.supplier
        self.line.supplier_part = snapshot.supplier_part
        self.description.setText(snapshot.description)
        self.price.setText(text(snapshot.unit_cost))
        self._render_source()

    def manual(self) -> None:
        self.picker.view.clearSelection()
        self.line.item_id = self.line.supplier = self.line.supplier_part = ""
        self._render_source()

    def value(self) -> WearLine:
        try:
            usage = float(self.usage.text())
            pieces = int(self.quantity.text())
            edges = int(self.edges.text())
        except ValueError:
            raise ValueError("Usage must be a percentage; pieces and usable edges must be whole numbers.") from None
        line = replace(
            self.line, description=self.description.text().strip(), unit_cost=parse_price(self.price.text()),
            life_minutes=duration_minutes(self.life.text(), self.life_unit.currentText()),
            fusion_minutes=duration_minutes(self.fusion.text(), self.fusion_unit.currentText(), optional=True),
            usage_percent=usage, quantity=pieces, usable_edges=edges, notes=self.notes.text().strip(),
        )
        line.validate()
        return line


class ChurnProfileDialog(ToolEditor):
    session_key = "tooling_library.churn"

    def __init__(
        self, parent: QWidget, *, items: dict[str, ToolItem], profile: ChurnProfile | None = None,
        store: RemoteToolingStore | None = None, custom_types: dict[str, bool] | None = None,
        part_minutes: float | None = None,
    ) -> None:
        """``part_minutes`` edits a part's own copy: no profile name, a fixed operation type and its cost."""
        title = "Edit Tooling Churn Profile" if profile else "New Tooling Churn Profile"
        if part_minutes is not None:
            title = f"Part Tooling Churn - {profile.op_type}" if profile else "Part Tooling Churn"
        super().__init__(parent, title, 960, 535)
        self.part_minutes = part_minutes
        self.profile = deepcopy(profile) if profile else ChurnProfile()
        self.store = store
        self.items = items
        self.component_types = {name for name, component in (custom_types or {}).items() if component}
        self.name = QLineEdit(self.profile.name)
        self.op_type = choice(("Mill", "Turn"), self.profile.op_type, editable=True)
        self.total = QLineEdit(text(self.profile.fusion_total_minutes))
        self.total_unit = choice(_UNITS, "Minutes")
        self.notes = QPlainTextEdit(self.profile.notes)
        self.notes.setFixedHeight(48)
        fields = QGridLayout()
        self.body.addLayout(fields)
        name_label = QLabel("Profile name")
        fields.addWidget(name_label, 0, 0)
        fields.addWidget(self.name, 0, 1, 1, 2)
        if part_minutes is not None:
            name_label.hide()
            self.name.hide()
            self.op_type.setEnabled(False)
        fields.addWidget(QLabel("Operation type"), 0, 3)
        fields.addWidget(self.op_type, 0, 4)
        fields.addWidget(QLabel("Fusion program time"), 1, 0)
        fields.addWidget(self.total, 1, 1)
        fields.addWidget(self.total_unit, 1, 2)
        fields.addWidget(button("Calculate % from Fusion Times", self.calculate_usage), 1, 3, 1, 2)
        fields.addWidget(QLabel("Notes"), 2, 0)
        fields.addWidget(self.notes, 2, 1, 1, 4)
        fields.setColumnStretch(1, 1)
        self.body.addWidget(hint(
            "Fusion times set proportions only. Part Builder uses the actual operation time. "
            "* marks a percentage adjusted from the Fusion ratio."
        ))
        self.edit = button("Edit...", self.edit_line)
        self.remove = button("Remove", self.remove_line)
        self.update_button = button("Update Prices from Catalog", self.update_prices)
        self.body.addWidget(flow_row(
            button("Add Consumable...", self.add_line), self.edit, self.remove, self.update_button,
        ))
        self.line_list = tool_table(
            ("Consumable", 189), ("Supplier / part #", 159), ("$/piece", 79), ("Pieces", 63), ("Edges", 59),
            ("Life/edge min", 110), ("Fusion min", 92), ("Usage %", 80), ("Notes", 125),
        )
        self.line_list.cellDoubleClicked.connect(lambda *_: self.edit_line())
        self.line_list.itemSelectionChanged.connect(self._selection)
        self.body.addWidget(self.line_list, 1)
        self.summary = hint()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.body.addWidget(self.summary)
        self.total.textChanged.connect(lambda: self._render_lines())
        self.total_unit.currentIndexChanged.connect(lambda: self._render_lines())
        self._render_lines()
        if part_minutes is None:
            self.finish_editor("Save Profile")
        else:
            # A part's copy is applied or cancelled with its dialog; there is no draft to keep aside.
            self.initial = self.session_draft()
            self.add_buttons("Apply")

    def _selection(self) -> None:
        selected = bool(selected_id(self.line_list))
        self.edit.setEnabled(selected)
        self.remove.setEnabled(selected)
        self.update_button.setEnabled(bool(self.profile.lines))

    def _collect(self) -> ChurnProfile:
        return replace(
            self.profile, name=self.name.text().strip(), op_type=self.op_type.currentText().strip(),
            fusion_total_minutes=duration_minutes(self.total.text(), self.total_unit.currentText(), optional=True),
            notes=self.notes.toPlainText().strip(), lines=deepcopy(self.profile.lines),
        )

    def _render_lines(self, select: str = "") -> None:
        total = None
        try:
            profile = self._collect()
            total = profile.fusion_total_minutes
            profile.validate()
        except ValueError as error:
            self.summary.setText(str(error))
        else:
            percent = profile.assigned_percent()
            self.summary.setText(f"Assigned: {percent:.2f}%    Non-cutting / unassigned: {max(0, 100 - percent):.2f}%")
            if self.part_minutes is not None:
                self.summary.setText(
                    f"{self.summary.text()}    {self.part_minutes:g} part min: ${profile.cost(self.part_minutes):.4f}"
                )
        rows = []
        for line in self.profile.lines:
            rows.append((line.entity_id, (
                line.description, _source(line), format_money(line.unit_cost) or "Missing", line.quantity,
                line.usable_edges, line.life_minutes, line.fusion_minutes,
                f"{line.usage_percent:.2f}" + (" *" if line.adjusted_usage(total) else ""), line.notes,
            )))
        fill_table(self.line_list, rows, [select] if select else None)
        self._selection()

    def _line_dialog(self, original: WearLine | None = None) -> None:
        def choose(result) -> None:
            self.items, self.component_types = result
            dialog = WearLineDialog(self, self.items, original, self.component_types)
            if dialog.exec():
                line = dialog.value()
                if original is None:
                    self.profile.lines.append(line)
                else:
                    self.profile.lines[self.profile.lines.index(original)] = line
                self._render_lines(line.entity_id)
            dialog.deleteLater()

        store = self.store
        if store:
            self.run(lambda: (store.items(), store.component_types()), choose)
        else:
            choose((self.items, self.component_types))

    def add_line(self) -> None:
        self._line_dialog()

    def edit_line(self) -> None:
        key = selected_id(self.line_list)
        if key:
            self._line_dialog(next(line for line in self.profile.lines if line.entity_id == key))

    def remove_line(self) -> None:
        key = selected_id(self.line_list)
        self.profile.lines = [line for line in self.profile.lines if line.entity_id != key]
        self._render_lines()

    def calculate_usage(self) -> None:
        if not confirm(
            self, "Calculate Usage %", "Replace usage percentages for tools with Fusion times? "
            "Tools without Fusion times keep their current percentages.",
        ):
            return
        try:
            profile = self._collect()
            profile.calculate_percentages()
        except ValueError as error:
            self.error.setText(str(error))
            return
        self.error.clear()
        self.profile.lines = profile.lines
        self._render_lines()

    def update_prices(self) -> None:
        if not confirm(
            self, "Update Prices", "Replace all price and supplier snapshots with current catalog unit prices? "
            "If a tool or price is missing, nothing will change.",
        ):
            return

        def update(items: dict[str, ToolItem]) -> None:
            try:
                self.profile.update_prices(items)
            except ValueError as error:
                self.error.setText(str(error))
                return
            self.items = items
            self.error.clear()
            self._render_lines()

        if self.store:
            self.run(self.store.items, update)
        else:
            update(self.items)

    def value(self) -> ChurnProfile:
        profile = self._collect()
        if not profile.name and self.part_minutes is None:
            raise ValueError("Enter a profile name.")
        profile.validate()
        return profile

    def session_draft(self) -> dict:
        return {"state": {
            "profile": self.profile.to_dict(), "name": self.name.text(), "op_type": self.op_type.currentText(),
            "total": self.total.text(), "total_unit": self.total_unit.currentText(), "notes": self.notes.toPlainText(),
        }}

    def session_restore(self, draft: dict) -> None:
        state = draft["state"]
        self.profile = ChurnProfile.from_dict(state["profile"])
        self.name.setText(state["name"])
        self.op_type.setEditText(state["op_type"])
        self.total.setText(state["total"])
        self.total_unit.setCurrentText(state["total_unit"])
        self.notes.setPlainText(state["notes"])
        self._render_lines()
        self.initial = {}
