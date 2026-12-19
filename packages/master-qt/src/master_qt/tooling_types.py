"""Workspace type and series management for the Tooling Library."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable

from PySide6.QtWidgets import (
    QDialog, QFormLayout, QGroupBox, QHBoxLayout, QInputDialog, QLineEdit, QVBoxLayout, QWidget,
)

from erp_api.client import RemoteToolingStore
from tooling_library.catalog import series_names
from tooling_library.model import CUTTER_TYPES, ToolItem, is_builtin_type, item_types

from .editing import add_buttons, button
from .flow_layout import flow_row
from .tooling_widgets import ToolDialog, choice, confirm, fill_table, selected_id, tool_table
from .widgets import hint


class ManageTypesDialog(ToolDialog):
    def __init__(self, parent: QWidget, store: RemoteToolingStore) -> None:
        super().__init__(parent, "Types & Series", 855, 520)
        self.store = store
        self.changed = False
        self.items: dict[str, ToolItem] = {}
        self.custom: dict[str, bool] = {}
        self.stored: dict[str, list[str]] = {}
        self.body.addWidget(hint(
            "Built-in types are fixed. Churn includes custom cutters, not custom components. Changes apply immediately."
        ))
        panes = QHBoxLayout()
        self.body.addLayout(panes, 1)
        self.type_box = QGroupBox("Types")
        self.series_box = QGroupBox("Series")
        panes.addWidget(self.type_box, 6)
        panes.addWidget(self.series_box, 5)
        self.types = tool_table(("Type", 187), ("Kind", 155), ("Items", 58))
        self.series = tool_table(("Series", 237), ("Items", 70))
        self.edit_button = button("Edit...", lambda: self._prompt_type(True))
        self.remove_type_button = button("Remove", self.remove_type)
        self.rename_button = button("Rename...", lambda: self._prompt_series(True))
        self.remove_series_button = button("Remove", self.remove_series)
        types = QVBoxLayout(self.type_box)
        types.addWidget(flow_row(
            button("Add...", lambda: self._prompt_type(False)), self.edit_button, self.remove_type_button,
        ))
        types.addWidget(self.types, 1)
        series = QVBoxLayout(self.series_box)
        series.addWidget(flow_row(
            button("Add...", lambda: self._prompt_series(False)), self.rename_button, self.remove_series_button,
        ))
        series.addWidget(self.series, 1)
        self.types.itemSelectionChanged.connect(self._render_series)
        self.types.cellDoubleClicked.connect(lambda *_: self.edit_button.click())
        self.series.itemSelectionChanged.connect(self._series_selection)
        self.series.cellDoubleClicked.connect(lambda *_: self.rename_button.click())
        self.footer.addWidget(button("Refresh", self.reload))
        self.footer.addStretch(1)
        self.footer.addWidget(button("Close", self.reject))
        self.reload()

    def reload(self, kind: str = "", series: str = "") -> None:
        kind = kind or selected_id(self.types)
        self.type_box.setEnabled(False)
        self.series_box.setEnabled(False)

        def loaded(result) -> None:
            self.items, self.custom, self.stored = result
            counts = Counter(item.item_type.casefold() for item in self.items.values())
            names = item_types(self.custom)
            rows = []
            for name in names:
                if is_builtin_type(name):
                    label = "Cutter (built-in)" if name in CUTTER_TYPES else "Component (built-in)"
                else:
                    label = "Component" if self.custom[name] else "Cutter"
                rows.append((name, (name, label, counts[name.casefold()])))
            fill_table(self.types, rows, [kind if kind in names else names[0]])
            self.type_box.setEnabled(True)
            self._render_series(series)

        self.run(lambda: (self.store.items(), self.store.custom_types(), self.store.stored_series()), loaded)

    def _render_series(self, select: str = "") -> None:
        kind = selected_id(self.types)
        self.edit_button.setEnabled(kind in self.custom and not is_builtin_type(kind))
        self.remove_type_button.setEnabled(self.edit_button.isEnabled())
        self.series_box.setEnabled(bool(kind))
        self.series_box.setTitle(f"Series - {kind}" if kind else "Series")
        self.series_names = series_names(self.items.values(), kind, self.stored)
        counts = Counter(item.series for item in self.items.values() if item.item_type == kind)
        fill_table(self.series, [(name, (name, counts[name])) for name in self.series_names], [select])
        self._series_selection()

    def _series_selection(self) -> None:
        self.rename_button.setEnabled(bool(selected_id(self.series)))
        self.remove_series_button.setEnabled(bool(selected_id(self.series)))

    def _apply(self, action: Callable, kind: str = "", series: str = "") -> None:
        def saved(_result) -> None:
            self.changed = True
            self.reload(kind, series)

        self.run(action, saved)

    def _prompt_type(self, edit: bool) -> None:
        old = selected_id(self.types) if edit else ""
        dialog = QDialog(self)
        dialog.setWindowTitle("Edit Type" if edit else "Add Type")
        form = QFormLayout(dialog)
        name = QLineEdit(old)
        category = choice(("Cutter", "Component"), "Component" if self.custom.get(old) else "Cutter")
        form.addRow("Name", name)
        form.addRow("Kind", category)
        add_buttons(dialog, form)
        if dialog.exec():
            self.save_type(old, name.text(), category.currentText() == "Component")
        dialog.deleteLater()

    def save_type(self, old: str, new: str, is_component: bool) -> None:
        new = " ".join(new.split())
        if not new:
            self.error.setText("Enter a type name.")
            return
        if not old:
            self._apply(lambda: self.store.add_type(new, is_component), new)
            return
        if is_builtin_type(old):
            self.error.setText(f"{old} is a built-in type and cannot be changed.")
            return
        target = next((name for name in item_types(self.custom) if name.casefold() == new.casefold()), None)
        if target and target.casefold() != old.casefold():
            count = sum(i.item_type.casefold() == old.casefold() for i in self.items.values())
            if not confirm(
                self, "Merge Tool Types", f"Merge {old} into {target}?\n\n"
                f"{count} catalog item(s) and the {old} series will move to {target}. "
                f"{target} keeps its kind and {old} is removed. This can't be undone.",
            ):
                return
            new = target
        self._apply(lambda: self.store.update_type(old, new, is_component), new)

    def remove_type(self) -> None:
        name = selected_id(self.types)
        if not name or is_builtin_type(name):
            self.error.setText("Select a custom type to remove.")
            return
        count = sum(i.item_type.casefold() == name.casefold() for i in self.items.values())
        if count:
            self.error.setText(f"{count} catalog item(s) use {name}. Change their type or merge {name} first.")
            return
        if confirm(self, "Remove Tool Type", f"Remove {name} and its stored series?"):
            self._apply(lambda: self.store.remove_type(name))

    def _prompt_series(self, rename: bool) -> None:
        kind = selected_id(self.types)
        old = selected_id(self.series) if rename else ""
        new, accepted = QInputDialog.getText(self, "Rename Series" if rename else "Add Series",
                                             f"Series name for {kind}:", text=old)
        if accepted:
            self.save_series(old, new)

    def _series_count(self, name: str) -> int:
        kind = selected_id(self.types)
        return sum(i.item_type == kind and i.series.casefold() == name.casefold() for i in self.items.values())

    def save_series(self, old: str, new: str) -> None:
        kind = selected_id(self.types)
        new = " ".join(new.split())
        if not kind or not new:
            self.error.setText("Choose a type and enter a series name.")
            return
        if not old:
            self._apply(lambda: self.store.add_series(kind, new), kind, new)
            return
        target = next((name for name in self.series_names if name.casefold() == new.casefold()), None)
        if target and target.casefold() != old.casefold():
            if not confirm(
                self, "Merge Series", f"Merge {old} into {target}?\n\n{self._series_count(old)} catalog "
                f"item(s) will move to {target}. This can't be undone.",
            ):
                return
            new = target
        if new != old:
            self._apply(lambda: self.store.rename_series(kind, old, new), kind, new)

    def remove_series(self) -> None:
        kind, name = selected_id(self.types), selected_id(self.series)
        if kind and name and confirm(
            self, "Remove Series", f"Remove {name}?\n\n{self._series_count(name)} catalog item(s) "
            f"will remain in {kind} with no series.",
        ):
            self._apply(lambda: self.store.remove_series(kind, name), kind)
