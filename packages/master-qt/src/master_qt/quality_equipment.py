"""Assign Equipment: review every characteristic's gauge before an inspection (port of the Tk EquipmentSetup)."""

from __future__ import annotations

from collections.abc import Callable
import copy

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QHBoxLayout, QLabel, QMessageBox, QPushButton, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from inspection_front_end.modules.excel_storage import (
    TWO_GAUGE_MEASUREMENT_TYPE, VISUAL_MEASUREMENT_TYPE, Characteristic,
)
from inspection_front_end.modules.lookup_lists import load_inspection_method_options
from inspection_front_end.modules.tool_lookup import (
    asset_option_matches, asset_options_for_method, load_asset_tag_options,
)

from .widgets import hint, tree

VISUAL_STATUS = "Visual - no gauge needed"
MAIN_FIELDS = ("inspection_method", "asset_tag", "asset_id")
INDICATOR_FIELDS = ("indicator_method", "indicator_asset_tag", "indicator_asset_id")
COLUMNS = (
    ("balloon", "Balloon", 70), ("description", "Description", 200), ("method", "Equipment Category", 150),
    ("asset", "Assigned Asset", 200), ("status", "Status", 180),
)
ASSET, STATUS = 3, 4
SLOT_ROLE = Qt.ItemDataRole.UserRole


def is_visual(characteristic: Characteristic) -> bool:
    return characteristic.measurement_type.strip().casefold() == VISUAL_MEASUREMENT_TYPE


def is_two_gauge(characteristic: Characteristic) -> bool:
    return characteristic.measurement_type.strip().casefold() == TWO_GAUGE_MEASUREMENT_TYPE


def in_process_categories(options: list[dict], characteristics: list[Characteristic]) -> set[str]:
    """Recognize categories even when every tool in one is overdue or out of service."""
    categories = {option.get("category", "").strip().casefold() for option in options}
    methods = {
        method.strip().casefold()
        for item in characteristics if not is_visual(item)
        for method in (item.inspection_method, item.indicator_method if is_two_gauge(item) else "")
        if method.strip()
    }
    # Most plans only use categories already present in the eligible inventory.
    if methods - categories:
        categories.update(name.strip().casefold() for name in load_inspection_method_options())
    categories.discard("")
    return categories


class EquipmentSetupDialog(QDialog):
    """One row per gauge: a two-gauge balloon also gets a row for its indicator."""

    def __init__(
        self, parent: QWidget, characteristics: list[Characteristic], *, requires_category: bool, starting: bool,
        save: Callable[[list[Characteristic]], bool], configure_devices: Callable[[QWidget], None],
    ) -> None:
        super().__init__(parent)
        self.characteristics = copy.deepcopy(sorted(characteristics, key=lambda item: item.balloon))
        self.requires_category = requires_category
        self.save_assignments = save
        self.configure_devices = configure_devices
        self.saved = False
        self.options: list[dict] = []
        self.categories: set[str] = set()
        self.choices: list[dict] = []
        self.setWindowTitle("Assign Equipment")
        self.resize(900, 560)
        self.setMinimumSize(650, 400)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.addWidget(QLabel(
            "Review equipment for the whole inspection before taking readings.\n"
            "Select one or more characteristics, then choose an asset. Ctrl/Shift selects multiple rows."
        ))
        self.tree = tree(COLUMNS)
        self.tree.setSortingEnabled(False)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.itemSelectionChanged.connect(self._selection_changed)
        layout.addWidget(self.tree, 1)
        self.slots: list[tuple[QTreeWidgetItem, Characteristic, tuple[str, str, str]]] = []
        for characteristic in self.characteristics:
            self._add_row(str(characteristic.balloon), characteristic, characteristic.inspection_method, MAIN_FIELDS)
            if is_two_gauge(characteristic):
                self._add_row(
                    f"{characteristic.balloon} (indicator)", characteristic, characteristic.indicator_method,
                    INDICATOR_FIELDS,
                )
        selection = QHBoxLayout()
        selection.addWidget(QLabel("Asset for selected:"))
        self.asset_combo = QComboBox()
        self.asset_combo.setAccessibleName("Asset for selected")
        self.asset_combo.activated.connect(self._assign_selected)
        selection.addWidget(self.asset_combo, 1)
        clear = QPushButton("Clear Assignment")
        clear.clicked.connect(self.clear_selected)
        selection.addWidget(clear)
        layout.addLayout(selection)
        self.hint = hint()
        layout.addWidget(self.hint)
        buttons = QHBoxLayout()
        refresh = QPushButton("Refresh Assets")
        refresh.clicked.connect(self.refresh_assets)
        devices = QPushButton("Measurement Devices...")
        devices.clicked.connect(self.setup_devices)
        buttons.addWidget(refresh)
        buttons.addWidget(devices)
        buttons.addStretch(1)
        self.save_button = QPushButton("Save && Start" if starting else "Save")
        self.save_button.setObjectName("primaryAction")
        self.save_button.setToolTip("Save (Ctrl+S)")
        self.save_button.clicked.connect(self.save)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(self.save_button)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)
        QShortcut(QKeySequence(QKeySequence.StandardKey.Save), self, self.save)
        self.refresh_assets()
        if self.slots:
            self.tree.setCurrentItem(self.slots[0][0])
        self.tree.setFocus()

    def _add_row(self, balloon: str, characteristic: Characteristic, method: str, fields) -> None:
        item = QTreeWidgetItem(self.tree, [balloon, characteristic.description, method, "", ""])
        item.setData(0, SLOT_ROLE, len(self.slots))
        self.slots.append((item, characteristic, fields))

    def _selected_slots(self) -> list[tuple[QTreeWidgetItem, Characteristic, tuple[str, str, str]]]:
        return [self.slots[item.data(0, SLOT_ROLE)] for item in self.tree.selectedItems()]

    def _options_for(self, slot, options: list[dict] | None = None) -> list[dict]:
        _item, characteristic, (method, _tag, _id) = slot
        if is_visual(characteristic):
            return []
        name = getattr(characteristic, method)
        return asset_options_for_method(
            self.options if options is None else options, name,
            requires_category=self.requires_category or name.strip().casefold() in self.categories,
        )

    def _match(self, slot) -> dict | None:
        _item, characteristic, (_method, tag_field, id_field) = slot
        tag, asset_id = getattr(characteristic, tag_field), getattr(characteristic, id_field)
        if not tag and not asset_id:
            return None
        matches = [option for option in self._options_for(slot) if asset_option_matches(option, tag, asset_id)]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _assign(slot, tag: str, asset_id: str) -> None:
        _item, characteristic, (_method, tag_field, id_field) = slot
        setattr(characteristic, tag_field, tag)
        setattr(characteristic, id_field, asset_id)

    def refresh_assets(self) -> bool:
        try:
            self.options = load_asset_tag_options()
            if not self.requires_category:
                self.categories = in_process_categories(self.options, self.characteristics)
        except (RuntimeError, OSError) as error:
            self.options = []
            self.categories.clear()
            self._update_rows()
            self.save_button.setEnabled(False)
            self.hint.setText(str(error))
            QMessageBox.critical(self, "Inspection Assets", str(error))
            return False
        self.save_button.setEnabled(True)
        self._update_rows()
        return True

    def _update_rows(self) -> None:
        for slot in self.slots:
            item, characteristic, (method, tag_field, id_field) = slot
            option = self._match(slot)
            assigned = bool(getattr(characteristic, tag_field) or getattr(characteristic, id_field))
            if is_visual(characteristic):
                status = VISUAL_STATUS
            elif self.requires_category and not getattr(characteristic, method).strip():
                status = "Indicator Method missing" if method == "indicator_method" else "Inspection Method missing"
            elif option:
                status = "Ready"
            elif assigned:
                status = "Asset not eligible"
            elif not self._options_for(slot):
                status = "No eligible assets"
            else:
                status = "Not assigned"
            item.setText(ASSET, option["display"] if option else (
                getattr(characteristic, tag_field) or getattr(characteristic, id_field)
            ))
            item.setText(STATUS, status)
        self._selection_changed()

    def _selection_changed(self) -> None:
        selected = self._selected_slots()
        self.choices = self.options if selected else []
        for slot in selected:
            self.choices = self._options_for(slot, self.choices)
            if not self.choices:
                break
        self.asset_combo.blockSignals(True)
        self.asset_combo.clear()
        self.asset_combo.addItems([option["display"] for option in self.choices])
        common = [self._match(slot) for slot in selected]
        shared = common[0] if common and common[0] and all(item == common[0] for item in common) else None
        self.asset_combo.setCurrentIndex(self.choices.index(shared) if shared in self.choices else -1)
        self.asset_combo.setEnabled(bool(self.choices))
        self.asset_combo.blockSignals(False)
        ready = sum(item.text(STATUS) in ("Ready", VISUAL_STATUS) for item, _c, _f in self.slots)
        text = f"{ready} of {len(self.slots)} rows have eligible equipment or need none."
        if selected and not self.choices:
            text += " No eligible asset fits all selected rows; select rows with compatible categories."
        if not self.requires_category:
            text += " In Process assignments are temporary."
        self.hint.setText(text)

    def _assign_selected(self, index: int) -> None:
        if not 0 <= index < len(self.choices):
            return
        option = self.choices[index]
        for slot in self._selected_slots():
            self._assign(slot, option["tag"], option["id"])
        self._update_rows()

    def clear_selected(self) -> None:
        for slot in self._selected_slots():
            self._assign(slot, "", "")
        self._update_rows()

    def setup_devices(self) -> None:
        try:
            self.configure_devices(self)
        finally:
            self.refresh_assets()

    def save(self) -> None:
        if not self.refresh_assets():
            return
        incomplete = [
            slot[0].text(0) for slot in self.slots if not is_visual(slot[1]) and self._match(slot) is None
        ]
        if incomplete and QMessageBox.question(
            self, "Unassigned Equipment",
            "These characteristics still need eligible equipment:\n" + ", ".join(incomplete)
            + "\n\nContinue and assign it later? Native capture requires an eligible asset; "
            "Final Inspection still checks equipment before recording Pass/Fail.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        for slot in self.slots:
            option = self._match(slot)
            if option:
                self._assign(slot, option["tag"], option["id"])
        if self.save_assignments(self.characteristics):
            self.saved = True
            self.accept()

    def run(self) -> bool:
        self.exec()
        return self.saved
