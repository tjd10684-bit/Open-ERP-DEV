"""Ordered tool assemblies and machine-scoped Fusion import."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, replace

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCompleter, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMenu, QPlainTextEdit, QWidget,
)

from erp_api.client import RemoteToolingStore
from qms_common.machines import Machine
from tooling_library.catalog import optional_int
from tooling_library.fusion import FusionTool, ImportResult
from tooling_library.model import (
    ROLES, Component, ToolAssembly, ToolItem, assembly_from_dict, assembly_to_dict, default_role, format_inches,
    format_money,
)

from .editing import RefreshCombo, button
from .flow_layout import flow_row
from .toggle_switch import ToggleSwitch
from .tooling_widgets import (
    CatalogPicker, ToolDialog, ToolEditor, ToolForm, choice, fill_table, length_value, selected_id,
    selected_ids, text, tool_table,
)
from .widgets import hint


class MachineCombo(RefreshCombo):
    """Keep filter identity across renames, but never replace an editor's pending text."""

    def __init__(
        self, store: RemoteToolingStore | None, machines: list[Machine], failed: Callable[[str], None],
        *, value: str | None = None, refreshed: Callable[[list[Machine]], None] | None = None,
    ) -> None:
        super().__init__(store.machine_records if store else None, self.set_records, failed, editable=value is not None)
        self.setAccessibleName("Machine")
        self.refreshed = None
        if value is not None:
            self.setEditText(value)
            self.completer().setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self.set_records(machines)
        self.refreshed = refreshed

    def set_records(self, machines: list[Machine]) -> None:
        name, key = self.currentText(), self.currentData()
        with QSignalBlocker(self):
            self.clear()
            if not self.isEditable():
                self.addItem("All machines", "")
            for record in sorted(machines, key=lambda m: m.name.casefold()):
                self.addItem(record.name, record.entity_id)
            if self.isEditable():
                self.setCurrentIndex(self.findText(name))
                self.setEditText(name)
            else:
                self.setCurrentIndex(max(0, self.findData(key)))
        if self.refreshed:
            self.refreshed(machines)

    def machine_id(self, assembly: ToolAssembly) -> str:
        name = self.currentText().strip().casefold()
        if name and name == assembly.machine.casefold() and assembly.machine_id:
            return assembly.machine_id
        return next((self.itemData(i) for i in range(self.count()) if self.itemText(i).casefold() == name), "")


class ComponentDialog(ToolForm):
    def __init__(
        self, parent: QWidget, items: dict[str, ToolItem], custom_types: dict[str, bool],
        component: Component | None = None,
    ) -> None:
        super().__init__(parent, "Edit Component" if component else "Add Component",
                         650 if component else 860, 215 if component else 445)
        self.items = items
        self.custom_types = custom_types
        self.original = component
        self.item_id = component.item_id if component else ""
        self.picker: CatalogPicker | None = None
        if component:
            item = items.get(component.item_id)
            self.body.addWidget(hint(item.label() if item else "(no longer in the catalog)"))
        else:
            self.picker = CatalogPicker(items)
            self.picker.picked.connect(self._picked)
            self.picker.view.itemDoubleClicked.connect(lambda *_: self.accept())
            self.body.addWidget(self.picker, 1)
        self.quantity = QLineEdit(str(component.quantity if component else 1))
        self.quantity.setFixedWidth(62)
        self.role = choice(ROLES, component.role if component else "", editable=True)
        self.notes = QLineEdit(component.notes if component else "")
        fields = QHBoxLayout()
        for name, widget in (("Qty", self.quantity), ("Role", self.role), ("Note", self.notes)):
            fields.addWidget(QLabel(name))
            fields.addWidget(widget, 1 if widget is self.notes else 0)
        self.body.addLayout(fields)
        self.add_buttons("OK")

    def _picked(self, key: str) -> None:
        if key != self.item_id:
            self.item_id = key
            self.role.setEditText(default_role(self.items[key].item_type, self.custom_types))

    def value(self) -> Component:
        key = self.picker.selected_id if self.picker else self.item_id
        if not key:
            raise ValueError("Choose a catalog item.")
        quantity = optional_int(self.quantity.text(), "Quantity")
        if not quantity:
            raise ValueError("Component quantity must be at least 1.")
        role = self.role.currentText().strip()
        if self.original is not None:
            return replace(self.original, quantity=quantity, role=role, notes=self.notes.text())
        return Component(key, quantity, role or default_role(self.items[key].item_type, self.custom_types),
                         self.notes.text())


def stick_text(assembly: ToolAssembly) -> str:
    length = assembly.stick_out()
    if length is None:
        return ""
    return f'{format_inches(length)}"' + (" *" if assembly.stick_out_override_in is not None else "")


class AssemblyDialog(ToolEditor):
    session_key = "tooling_library.assembly"

    def __init__(
        self, parent: QWidget, *, items: dict[str, ToolItem], machines: list[Machine],
        assembly: ToolAssembly | None = None, custom_types: dict[str, bool] | None = None,
        store: RemoteToolingStore | None = None, initial_machine: str = "",
        print_sheet: Callable[[ToolAssembly, bool], None] | None = None, include_cost: bool = False,
    ) -> None:
        super().__init__(parent, "Edit Tool Assembly" if assembly else "Add Tool Assembly", 960, 550)
        self.assembly = assembly or ToolAssembly(machine=initial_machine)
        self.components = deepcopy(self.assembly.components)
        self.items = items
        self.custom_types = custom_types or {}
        self.print_sheet = print_sheet
        self.name = QLineEdit(self.assembly.name)
        self.machine = MachineCombo(store, machines, self.error.setText, value=self.assembly.machine)
        self.machine.lineEdit().setPlaceholderText("Choose or type a machine")
        self.number = QLineEdit(text(self.assembly.tool_number))
        self.number.setPlaceholderText("T7")
        self.number.setMaximumWidth(85)
        self.override = QLineEdit(text(self.assembly.stick_out_override_in))
        self.override.setPlaceholderText("Inches, 1-1/4 or 32mm")
        self.notes = QPlainTextEdit(self.assembly.notes)
        self.notes.setFixedHeight(52)
        grid = QGridLayout()
        self.body.addLayout(grid)
        grid.addWidget(QLabel("Name"), 0, 0)
        grid.addWidget(self.name, 0, 1)
        grid.addWidget(QLabel("Machine"), 0, 2)
        grid.addWidget(self.machine, 0, 3)
        grid.addWidget(QLabel("Tool #"), 0, 4)
        grid.addWidget(self.number, 0, 5)
        grid.addWidget(QLabel("Stick-out override"), 1, 0)
        grid.addWidget(self.override, 1, 1)
        self.fusion = hint()
        grid.addWidget(self.fusion, 1, 2, 1, 4)
        grid.addWidget(QLabel("Notes"), 2, 0)
        grid.addWidget(self.notes, 2, 1, 1, 5)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        self.edit = button("Edit...", self.edit_component)
        self.remove = button("Remove", self.remove_components)
        self.up = button("Move Up", lambda: self.move_component(-1))
        self.down = button("Move Down", lambda: self.move_component(1))
        self.open_item = button("Open in Catalog", self.open_in_catalog)
        self.open_item.setToolTip("Keep pending assembly changes as a draft and go to the catalog item.")
        self.body.addWidget(flow_row(
            button("Add Component...", self.add_component), self.edit, self.remove, self.up, self.down, self.open_item,
        ))
        self.component_table = tool_table(
            ("Qty", 48), ("Role", 86), ("Description", 195), ("Size", 128), ("Supplier", 116),
            ("Part #", 93), ("Each", 72), ("Extended", 84), ("Note", 145), multiple=True,
        )
        self.body.addWidget(self.component_table, 1)
        self.component_table.itemSelectionChanged.connect(self._selection)
        self.component_table.cellDoubleClicked.connect(lambda *_: self.edit_component())
        self.component_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.component_table.customContextMenuRequested.connect(self._menu)
        for sequence, control in (("Alt+Up", self.up), ("Alt+Down", self.down)):
            shortcut = QShortcut(QKeySequence(sequence), self.component_table, control.click)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            control.setToolTip(sequence)
        self.totals = hint()
        self.totals.setTextFormat(Qt.TextFormat.PlainText)
        self.body.addWidget(self.totals)
        self.override.textChanged.connect(self._totals)
        self.number.textChanged.connect(self._totals)
        self._render()
        self.include_cost = ToggleSwitch("Include cost")
        self.include_cost.setChecked(include_cost)
        if print_sheet:
            self.footer.addWidget(button("Build Sheet PDF...", self._print))
            self.footer.addWidget(self.include_cost)
        self.finish_editor("Save Assembly")

    def _selection(self) -> None:
        keys = selected_ids(self.component_table)
        self.edit.setEnabled(len(keys) == 1)
        self.open_item.setEnabled(len(keys) == 1)
        self.remove.setEnabled(bool(keys))
        self.up.setEnabled(bool(keys) and self.components[0].entity_id not in keys)
        self.down.setEnabled(bool(keys) and self.components[-1].entity_id not in keys)

    def _render(self, select: list[str] | None = None) -> None:
        stick = self.assembly.stick_out_in
        source = f'Fusion stick-out: {format_inches(stick)}" (blank override uses it).' if stick is not None else (
            "No Fusion stick-out. Enter an override."
        )
        if self.assembly.fusion_guid:
            source += " Re-import updates the cutter, holder, stick-out and tool #."
        self.fusion.setText(source)
        rows = []
        for component in self.components:
            item = self.items.get(component.item_id)
            supplier = item.preferred_supplier() if item else None
            each = item.unit_price() if item else None
            description = item.label() if item else "(no longer in the catalog)"
            if item and not item.is_active:
                description += " (DISCONTINUED)"
            rows.append((component.entity_id, (
                component.quantity, component.role, description, item.size_text() if item else "",
                supplier.supplier if supplier else "", supplier.supplier_part if supplier else "", format_money(each),
                format_money(each * component.quantity) if each is not None else "", component.notes,
            )))
        fill_table(self.component_table, rows, select)
        self._selection()
        self._totals()

    def _totals(self) -> None:
        try:
            assembly = self._collect()
        except ValueError as error:
            self.totals.setText(str(error))
            return
        cost, complete = assembly.cost(self.items)
        stick = assembly.stick_out()
        length = f'{format_inches(stick)}" ({assembly.stick_out_source()})' if stick is not None else "-"
        self.totals.setText(
            f"Stick-out: {length}    Cost: {format_money(cost)}{'' if complete else ' (some prices missing)'}"
            f"\nCheck: {'; '.join(assembly.problems(self.items)) or 'OK'}"
        )

    def _menu(self, position) -> None:
        row = self.component_table.rowAt(position.y())
        if row < 0:
            return
        if not self.component_table.item(row, 0).isSelected():
            self.component_table.selectRow(row)
        menu = QMenu(self)
        for control in (self.open_item, self.edit, self.up, self.down, self.remove):
            action = menu.addAction(control.text())
            action.setEnabled(control.isEnabled())
            action.triggered.connect(control.click)
        menu.exec(self.component_table.viewport().mapToGlobal(position))
        menu.deleteLater()

    def add_component(self) -> None:
        dialog = ComponentDialog(self, self.items, self.custom_types)
        if dialog.exec():
            component = dialog.value()
            self.components.append(component)
            self._render([component.entity_id])
        dialog.deleteLater()

    def edit_component(self) -> None:
        key = selected_id(self.component_table)
        if not key:
            self.error.setText("Select one component to edit.")
            return
        index = next(i for i, part in enumerate(self.components) if part.entity_id == key)
        dialog = ComponentDialog(self, self.items, self.custom_types, self.components[index])
        if dialog.exec():
            self.components[index] = dialog.value()
            self._render()
        dialog.deleteLater()

    def remove_components(self) -> None:
        keys = set(selected_ids(self.component_table))
        self.components = [part for part in self.components if part.entity_id not in keys]
        self._render()

    def move_component(self, step: int) -> None:
        keys = set(selected_ids(self.component_table))
        indices = [i for i, part in enumerate(self.components) if part.entity_id in keys]
        if not indices or indices[0] + step < 0 or indices[-1] + step >= len(self.components):
            return
        for index in sorted(indices, reverse=step > 0):
            self.components.insert(index + step, self.components.pop(index))
        self._render()

    def open_in_catalog(self) -> None:
        key = selected_id(self.component_table)
        part = next((part for part in self.components if part.entity_id == key), None)
        if not part or part.item_id not in self.items:
            self.error.setText("Select one component that is still in the catalog.")
            return
        self.target_item = part.item_id
        if self.has_unsaved_changes():
            self.keep_draft()
        else:
            self.reject()

    def _collect(self) -> ToolAssembly:
        return replace(
            self.assembly, name=self.name.text(), machine=self.machine.currentText(),
            machine_id=self.machine.machine_id(self.assembly),
            tool_number=optional_int(self.number.text(), "Tool #", tool_number=True) or None,
            stick_out_override_in=length_value(self.override, "Stick-out override", self.assembly.stick_out_override_in),
            notes=self.notes.toPlainText(), components=deepcopy(self.components),
        )

    def value(self) -> ToolAssembly:
        assembly = self._collect()
        if not assembly.name:
            raise ValueError("Enter an assembly name before saving.")
        return assembly

    def _print(self) -> None:
        try:
            assembly = self._collect()
        except ValueError as error:
            self.error.setText(str(error))
            return
        if not assembly.components:
            self.error.setText("Add at least one component before printing.")
        elif self.print_sheet:
            self.print_sheet(assembly, self.include_cost.isChecked())

    def session_draft(self) -> dict:
        return {
            "assembly": assembly_to_dict(self.assembly),
            "state": {
                "fields": {
                    "name": self.name.text(), "machine": self.machine.currentText(), "tool_number": self.number.text(),
                    "stick_out": self.override.text(), "notes": self.notes.toPlainText(),
                },
                "components": [asdict(part) for part in self.components],
            },
        }

    def session_restore(self, draft: dict) -> None:
        self.assembly = assembly_from_dict(draft["assembly"])
        fields = draft["state"]["fields"]
        self.name.setText(fields["name"])
        self.machine.setEditText(fields["machine"])
        self.number.setText(fields["tool_number"])
        self.override.setText(fields["stick_out"])
        self.notes.setPlainText(fields["notes"])
        self.components = [Component(**part) for part in draft["state"]["components"]]
        self._render()
        self.initial = {}


class FusionImportDialog(ToolDialog):
    def __init__(
        self, parent: QWidget, store: RemoteToolingStore, tools: list[FusionTool], machine: str, machines: list[Machine],
    ) -> None:
        super().__init__(parent, "Fusion Import Preview", 900, 520)
        self.store = store
        self.tools = tools
        self.imported: ImportResult | None = None
        self.previewed = ""
        self.machine_id = ""
        self.machine = MachineCombo(store, machines, self.error.setText, value=machine)
        self.refresh_button = button("Refresh Preview", self.refresh_preview)
        controls = QHBoxLayout()
        controls.addWidget(QLabel("Machine"))
        controls.addWidget(self.machine, 1)
        controls.addWidget(self.refresh_button)
        self.body.addLayout(controls)
        self.body.addWidget(hint(
            f"{len(tools)} tool{'s' if len(tools) != 1 else ''}. "
            "Fusion updates geometry, stick-out, tool numbers and Fusion cutters/holders. "
            "Your names, prices, suppliers, notes and added components are kept. Nothing is saved until Apply Import."
        ))
        self.rows = tool_table(("Kind", 90), ("Action", 120), ("Description", 280), ("Detail", 350))
        self.body.addWidget(self.rows, 1)
        self.summary = hint()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.body.addWidget(self.summary)
        self.add_buttons("Apply Import")
        self.machine.currentTextChanged.connect(self._invalidate)
        self.refresh_preview()

    def _invalidate(self) -> None:
        self.previewed = ""
        self.machine_id = ""
        self.rows.setRowCount(0)
        self.save_button.setEnabled(False)
        self.summary.setText("Choose a machine and refresh the preview before importing.")

    def failed(self, error: Exception) -> None:
        self._invalidate()
        super().failed(error)

    def refresh_preview(self) -> None:
        name = self.machine.currentText().strip()
        self._invalidate()
        if not name:
            return
        self.summary.setText("Loading preview...")

        def load():
            known = self.store.find_machine(name)
            return known, self.store.preview_import(self.tools, known.name if known else name)

        def preview(result) -> None:
            known, report = result
            if name != self.machine.currentText().strip():
                self._invalidate()
                return
            self.machine.setEditText(known.name if known else name)
            self.previewed = self.machine.currentText()
            self.machine_id = known.entity_id if known else ""
            fill_table(self.rows, (
                (str(i), (row.kind, row.action, row.description, row.detail)) for i, row in enumerate(report.rows)
            ))
            target = f"Shared machine: {known.name}" if known else (
                "New machine: unclassified with zero capacity until configured in Machine Capacity."
            )
            self.summary.setText(f"{report.summary()}\n{target}")
            self.save_button.setEnabled(True)

        self.run(load, preview)

    def accept(self) -> None:
        name = self.previewed
        if not name or name != self.machine.currentText():
            self._invalidate()
            return
        key = self.machine_id

        def apply() -> ImportResult:
            known = self.store.find_machine(name)
            if (known.entity_id if known else "") != key or (known and known.name != name):
                raise ValueError("This machine has changed. Refresh the preview before importing.")
            return self.store.apply_import(self.tools, name)

        def done(report: ImportResult) -> None:
            self.imported = report
            super(FusionImportDialog, self).accept()

        self.run(apply, done)
