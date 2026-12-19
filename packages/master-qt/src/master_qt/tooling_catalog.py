"""Grouped tool catalog and the catalog-item and supplier editors."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, replace
from datetime import date

from PySide6.QtCore import QSignalBlocker, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QComboBox, QCompleter, QFormLayout, QGridLayout, QHBoxLayout, QLabel,
    QLineEdit, QPlainTextEdit, QTabWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from erp_api.client import RemoteCustomerStore
from tooling_library.catalog import (
    catalog_items, catalog_row, natural_key, optional_int, parse_price, search_size, series_names,
    sort_catalog_items,
)
from tooling_library.model import SupplierPrice, ToolItem, format_inches, format_money, item_types

from .editing import RefreshCombo, button, choose_iso_date
from .flow_layout import flow_row
from .toggle_switch import ToggleSwitch
from .tooling_widgets import (
    ID, ToolEditor, ToolForm, choice, fill_table, length_value, selected_id, text, tool_table,
)
from .widgets import PageLayout, hint, tree

_COLUMNS = (
    ("#0", "Description", 260), ("size", "Size", 150), ("supplier", "Preferred supplier", 142),
    ("part", "Supplier part #", 118), ("price", "Price / pack", 100), ("used", "Used in", 70), ("check", "Check", 130),
)
_GEOMETRY = {
    "diameter_in": "Diameter / size", "shank_in": "Shank", "flutes": "Flutes", "flute_length_in": "Flute length",
    "overall_length_in": "Overall length", "corner_radius_in": "Corner radius", "grade": "Grade / coating",
    "taper": "Taper (holder)", "collet_system": "Collet system", "gauge_length_in": "Gauge length (holder)",
}


def open_product(link: str, status: QLabel) -> None:
    link = link.strip()
    url = QUrl(link if "://" in link else f"https://{link}")
    if not url.isValid() or url.scheme() not in ("http", "https") or not url.host():
        status.setText("Enter a product website address (http or https).")
    elif not QDesktopServices.openUrl(url):
        status.setText(f"Could not open {link}.")
    else:
        status.clear()


class CatalogBrowser(QWidget):
    def __init__(self, actions: list[QWidget]) -> None:
        super().__init__()
        self.items: dict[str, ToolItem] = {}
        self.usage: dict[str, int] = {}
        self.rows: dict[str, QTreeWidgetItem] = {}
        self.groups: dict[tuple[str, str | None], QTreeWidgetItem] = {}
        self.expanded: set[tuple[str, str | None]] = set()
        self.best_match = ""
        self.sort_column = 1
        self.descending = False
        layout = PageLayout(self)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search tools or size (.201, 1/4, 5mm)")
        self.search.setAccessibleName("Search catalog")
        self.search.setFixedWidth(250)
        self.search.setClearButtonEnabled(True)
        self.type_filter = QComboBox()
        self.series_filter = QComboBox()
        for combo, name in ((self.type_filter, "Type"), (self.series_filter, "Series")):
            combo.setAccessibleName(name)
            combo.setFixedWidth(167)
        self.needs_info = ToggleSwitch("Needs info / no price")
        self.show_discontinued = ToggleSwitch("Show discontinued")
        layout.addWidget(flow_row(
            self.search, self.type_filter, self.series_filter, self.needs_info, self.show_discontinued,
        ))
        layout.addWidget(flow_row(
            *actions, button("Expand All", lambda: self.expand_all(True)),
            button("Collapse All", lambda: self.expand_all(False)),
        ))
        self.info = hint()
        self.info.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.info)
        self.view = tree(_COLUMNS, flat=False)
        self.view.setSortingEnabled(False)
        self.view.setSelectionMode(self.view.SelectionMode.SingleSelection)
        self.view.setMinimumHeight(114)
        header = self.view.header()
        header.setStretchLastSection(True)
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(True)
        header.setSortIndicator(self.sort_column, Qt.SortOrder.AscendingOrder)
        header.sectionClicked.connect(self.sort_by)
        self.view.headerItem().setToolTip(4, "Shows pack pricing; sorts by price per piece.")
        self.view.itemExpanded.connect(self._remember)
        self.view.itemCollapsed.connect(self._remember)
        layout.addWidget(self.view, 1)
        self.search.textChanged.connect(self.render)
        self.search.returnPressed.connect(self._choose_match)
        self.type_filter.currentIndexChanged.connect(self._type_changed)
        self.series_filter.currentIndexChanged.connect(self.render)
        self.needs_info.toggled.connect(self.render)
        self.show_discontinued.toggled.connect(self.render)

    def load(self, items: dict[str, ToolItem], usage: dict[str, int], custom: dict[str, bool]) -> None:
        self.items, self.usage = items, usage
        previous = self.type_filter.currentData()
        with QSignalBlocker(self.type_filter):
            self.type_filter.clear()
            self.type_filter.addItem("All types")
            names = item_types(custom)
            historical = sorted({item.item_type for item in items.values()} - set(names), key=natural_key)
            for name in (*names, *historical):
                self.type_filter.addItem(name or "(no type)", name)
            self.type_filter.setCurrentIndex(max(0, self.type_filter.findData(previous)))
        self._series_choices(self.series_filter.currentData())
        self.render()

    def _type_changed(self) -> None:
        self._series_choices(None)
        self.render()

    def _series_choices(self, previous: str | None) -> None:
        kind = self.type_filter.currentData()
        with QSignalBlocker(self.series_filter):
            self.series_filter.clear()
            self.series_filter.addItem("All series")
            for name in series_names(self.items.values(), kind):
                self.series_filter.addItem(name, name)
            if any(not i.series and kind in (None, i.item_type) for i in self.items.values()):
                self.series_filter.addItem("(no series)", "")
            self.series_filter.setCurrentIndex(max(0, self.series_filter.findData(previous)))

    def sort_by(self, column: int) -> None:
        self.descending = not self.descending if column == self.sort_column else False
        self.sort_column = column
        self.view.header().setSortIndicator(
            column, Qt.SortOrder.DescendingOrder if self.descending else Qt.SortOrder.AscendingOrder,
        )
        self.render()

    def expand_all(self, opened: bool) -> None:
        for row in self.groups.values():
            row.setExpanded(opened)

    def _remember(self, row: QTreeWidgetItem) -> None:
        key = row.data(0, ID + 1)
        if key is not None:
            if row.isExpanded():
                self.expanded.add(tuple(key))
            else:
                self.expanded.discard(tuple(key))

    @property
    def selected_id(self) -> str:
        selected = self.view.selectedItems()
        return (selected[0].data(0, ID) or "") if selected else ""

    def _group(self, parent, kind: str, series: str | None, count: int, auto_open: bool) -> QTreeWidgetItem:
        key = kind, series
        title = kind if series is None else series or "(no series)"
        row = QTreeWidgetItem(parent, [f"{title}  ({count})"])
        row.setData(0, ID + 1, key)
        row.setFirstColumnSpanned(True)
        font = row.font(0)
        font.setBold(True)
        row.setFont(0, font)
        row.setExpanded(auto_open or key in self.expanded)
        self.groups[key] = row
        return row

    def render(self) -> None:
        query = self.search.text().strip()
        matches = catalog_items(
            self.items.values(), query, item_type=self.type_filter.currentData(), series=self.series_filter.currentData(),
            needs_info=self.needs_info.isChecked(), show_discontinued=self.show_discontinued.isChecked(),
        )
        ordered = sort_catalog_items(matches, _COLUMNS[self.sort_column][0], self.descending, self.usage)
        groups: dict[str, dict[str, list[ToolItem]]] = {}
        for item in ordered:
            groups.setdefault(item.item_type or "(no type)", {}).setdefault(item.series, []).append(item)
        expand = bool(query or self.needs_info.isChecked() or self.series_filter.currentIndex() > 0)
        selected = self.selected_id
        self.rows.clear()
        self.groups.clear()
        with QSignalBlocker(self.view):
            self.view.clear()
            for kind in sorted(groups, key=natural_key):
                by_series = groups[kind]
                root = self._group(self.view, kind, None, sum(map(len, by_series.values())),
                                   expand or self.type_filter.currentIndex() > 0)
                for series in sorted(by_series, key=lambda name: (not name, natural_key(name))):
                    items = by_series[series]
                    parent = self._group(root, kind, series, len(items), expand) if any(by_series) else root
                    for item in items:
                        values = [item.label(), *map(str, catalog_row(item, self.usage))]
                        row = QTreeWidgetItem(parent, values)
                        row.setData(0, ID, item.entity_id)
                        for index, value in enumerate(values):
                            row.setToolTip(index, value)
                        self.rows[item.entity_id] = row
            if selected in self.rows:
                self.view.setCurrentItem(self.rows[selected])
        note = f"{len(matches)} item{'s' if len(matches) != 1 else ''}"
        self.best_match = next(iter(self.rows), "")
        size = search_size(query)
        if size is not None:
            distances = [(abs(i.diameter_in - size), i) for i in ordered if i.diameter_in is not None]
            if distances:
                _, nearest = min(distances, key=lambda pair: pair[0])
                note += f' - nearest to {format_inches(size)}": {nearest.label()}'
                self.best_match = nearest.entity_id
                self.view.scrollToItem(self.rows[self.best_match])
        self.info.setText(note)
        self.view.itemSelectionChanged.emit()

    def _choose_match(self) -> None:
        if self.best_match:
            self.select(self.best_match)
            self.view.setFocus()

    def select(self, entity_id: str) -> None:
        if entity_id not in self.items:
            return
        if entity_id not in self.rows:
            self.search.clear()
            self.type_filter.setCurrentIndex(0)
            self.series_filter.setCurrentIndex(0)
            self.needs_info.setChecked(False)
            if not self.items[entity_id].is_active:
                self.show_discontinued.setChecked(True)
        row = self.rows[entity_id]
        self.view.setCurrentItem(row)
        self.view.scrollToItem(row)


class SupplierCompleter(QCompleter):
    def pathFromIndex(self, index) -> str:
        return index.data(ID)


class SupplierDialog(ToolForm):
    def __init__(self, parent: QWidget, store: RemoteCustomerStore | None, supplier: SupplierPrice | None = None) -> None:
        super().__init__(parent, "Supplier Price", 530, 390)
        self.original = supplier or SupplierPrice(price_date=date.today().isoformat())
        form = QFormLayout()
        self.body.addLayout(form)
        self.supplier = RefreshCombo(
            (lambda: store.list_summaries(suppliers_only=True, active_only=True)) if store else None,
            self._choices, self.error.setText, editable=True,
        )
        self.supplier.setCompleter(None)
        self.supplier.setEditText(self.original.supplier)
        self.supplier.lineEdit().setPlaceholderText("Supplier name or contact code")
        self.names = QStandardItemModel(self)
        completer = SupplierCompleter(self.names, self)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self.supplier.lineEdit().setCompleter(completer)
        self.part = QLineEdit(self.original.supplier_part)
        self.price = QLineEdit(text(self.original.price))
        self.pack_qty = QLineEdit(text(self.original.pack_qty))
        self.pack_qty.setPlaceholderText("Blank uses the item's pack quantity")
        self.price_date = QLineEdit(self.original.price_date)
        self.price_date.setPlaceholderText("YYYY-MM-DD")
        date_row = QHBoxLayout()
        date_row.addWidget(self.price_date, 1)
        date_row.addWidget(button("Choose...", self.choose_date))
        self.preferred = ToggleSwitch("Preferred supplier")
        self.preferred.setChecked(self.original.is_preferred)
        form.addRow("Supplier", self.supplier)
        form.addRow("Supplier part #", self.part)
        form.addRow("Price per pack", self.price)
        form.addRow("Pack qty for this part #", self.pack_qty)
        form.addRow("Price date", date_row)
        form.addRow(self.preferred)
        self.body.addWidget(hint("Suggestions are active suppliers from Contact Registry. Typed names are kept."))
        self.add_buttons("OK")
        self.supplier.refresh()

    def _choices(self, rows: list[dict[str, str]]) -> None:
        current = self.supplier.currentText()
        with QSignalBlocker(self.supplier):
            self.supplier.clear()
            self.names.clear()
            for row in rows:
                name, code = row["name"], row["customer_code"]
                self.supplier.addItem(name)
                label = QStandardItem(f"{name}  |  {code}" if code else name)
                label.setData(name, ID)
                self.names.appendRow(label)
            self.supplier.setEditText(current)

    def choose_date(self) -> None:
        choose_iso_date(self, "Price Date", self.price_date)

    def value(self) -> SupplierPrice:
        if not self.supplier.currentText().strip():
            raise ValueError("Choose or type a supplier.")
        return replace(
            self.original, supplier=self.supplier.currentText(), supplier_part=self.part.text(),
            price=parse_price(self.price.text()), pack_qty=optional_int(self.pack_qty.text(), "Pack qty"),
            price_date=self.price_date.text(), is_preferred=self.preferred.isChecked(),
        )


class ToolItemDialog(ToolEditor):
    session_key = "tooling_library.item"

    def __init__(
        self, parent: QWidget, *, item: ToolItem | None = None, items: dict[str, ToolItem] | None = None,
        custom_types: dict[str, bool] | None = None, series: dict[str, list[str]] | None = None,
        supplier_store: RemoteCustomerStore | None = None,
    ) -> None:
        super().__init__(parent, "Edit Tool Catalog Item" if item else "Add Tool Catalog Item", 850, 535)
        self.item = item or ToolItem()
        self.items = items or {}
        self.stored_series = series or {}
        self.supplier_store = supplier_store
        self.suppliers = deepcopy(self.item.suppliers)
        self.item_type = choice(item_types(custom_types), self.item.item_type)
        self.series = choice([], self.item.series, editable=True)
        self.series.lineEdit().setPlaceholderText("Choose or type a series")
        self._type_changed()
        self.item_type.currentTextChanged.connect(self._type_changed)
        self.description = QLineEdit(self.item.description)
        self.pack_qty = QLineEdit(str(self.item.pack_qty))
        self.pack_qty.setFixedWidth(70)
        self.discontinued = ToggleSwitch("Discontinued")
        self.discontinued.setChecked(not self.item.is_active)
        self.notes = QPlainTextEdit(self.item.notes)
        self.notes.setFixedHeight(52)
        self.product_link = QLineEdit(self.item.product_link)
        grid = QGridLayout()
        self.body.addLayout(grid)
        grid.addWidget(QLabel("Type"), 0, 0)
        grid.addWidget(self.item_type, 0, 1)
        grid.addWidget(QLabel("Series"), 0, 2)
        grid.addWidget(self.series, 0, 3)
        grid.addWidget(QLabel("Pack qty"), 0, 4)
        grid.addWidget(self.pack_qty, 0, 5)
        grid.addWidget(QLabel("Description"), 1, 0)
        grid.addWidget(self.description, 1, 1, 1, 3)
        grid.addWidget(self.discontinued, 1, 4, 1, 2)
        grid.addWidget(QLabel("Product link"), 2, 0)
        grid.addWidget(self.product_link, 2, 1, 1, 4)
        grid.addWidget(button("Open", lambda: open_product(self.product_link.text(), self.error)), 2, 5)
        grid.addWidget(QLabel("Notes"), 3, 0)
        grid.addWidget(self.notes, 3, 1, 1, 5)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        self.tabs = QTabWidget()
        self.body.addWidget(self.tabs, 1)
        suppliers = QWidget()
        self.tabs.addTab(suppliers, "Suppliers")
        layout = QVBoxLayout(suppliers)
        self.supplier_table = tool_table(
            ("Preferred", 83), ("Supplier", 184), ("Supplier part #", 147), ("Pack", 64),
            ("Pack price", 94), ("Per piece", 88), ("Price date", 105),
        )
        self.supplier_actions = (
            button("Edit...", self.edit_supplier), button("Remove", self.remove_supplier),
            button("Set Preferred", self.set_preferred),
        )
        layout.addWidget(flow_row(button("Add Supplier...", self.add_supplier), *self.supplier_actions))
        layout.addWidget(self.supplier_table, 1)
        self.supplier_table.cellDoubleClicked.connect(lambda *_: self.edit_supplier())
        self.supplier_table.itemSelectionChanged.connect(self._supplier_selection)
        self.pack_qty.textChanged.connect(lambda: self._render_suppliers())
        self._render_suppliers()
        geometry = QWidget()
        self.tabs.addTab(geometry, "Geometry")
        layout = QVBoxLayout(geometry)
        message = "Lengths in inches. You can also enter fractions (1/4, 1-1/2) or millimeters (6mm)."
        if self.item.fusion_type:
            message += " Fusion updates geometry on re-import."
        layout.addWidget(hint(message))
        grid = QGridLayout()
        layout.addLayout(grid)
        self.geometry_fields: dict[str, QLineEdit] = {}
        for index, (key, label) in enumerate(_GEOMETRY.items()):
            column, row = divmod(index, 5)
            field = QLineEdit(text(getattr(self.item, key)))
            grid.addWidget(QLabel(label), row, column * 2)
            grid.addWidget(field, row, column * 2 + 1)
            self.geometry_fields[key] = field
        layout.addStretch(1)
        self.finish_editor("Save Item")

    def _type_changed(self) -> None:
        selected = self.series.currentText()
        self.series.clear()
        self.series.addItems(series_names(self.items.values(), self.item_type.currentText(), self.stored_series))
        self.series.setEditText(selected)

    def _supplier_selection(self) -> None:
        for control in self.supplier_actions:
            control.setEnabled(bool(selected_id(self.supplier_table)))

    def _pack_quantity(self) -> int:
        pack = optional_int(self.pack_qty.text(), "Pack qty")
        if not pack:
            raise ValueError("Pack qty must be at least 1.")
        return pack

    def _render_suppliers(self, select: str = "") -> None:
        self.error.clear()
        try:
            default_pack = self._pack_quantity()
        except ValueError as error:
            self.error.setText(str(error))
            default_pack = None
        rows = []
        for line in self.suppliers:
            pack = line.pack_qty or default_pack
            each = line.price / pack if pack and line.price is not None else None
            rows.append((line.entity_id, (
                "Yes" if line.is_preferred else "", line.supplier, line.supplier_part, pack,
                format_money(line.price), format_money(each), line.price_date,
            )))
        fill_table(self.supplier_table, rows, [select] if select else None)
        self._supplier_selection()

    def store_supplier(self, supplier: SupplierPrice) -> None:
        if not self.suppliers:
            supplier = replace(supplier, is_preferred=True)
        if supplier.is_preferred:
            for other in self.suppliers:
                other.is_preferred = False
        index = next((i for i, line in enumerate(self.suppliers) if line.entity_id == supplier.entity_id), None)
        if index is None:
            self.suppliers.append(supplier)
        else:
            self.suppliers[index] = supplier
        self._render_suppliers(supplier.entity_id)

    def _supplier_dialog(self, supplier: SupplierPrice | None = None) -> None:
        dialog = SupplierDialog(self, self.supplier_store, supplier)
        if dialog.exec():
            self.store_supplier(dialog.value())
        dialog.deleteLater()

    def add_supplier(self) -> None:
        self._supplier_dialog()

    def edit_supplier(self) -> None:
        key = selected_id(self.supplier_table)
        if key:
            self._supplier_dialog(next(line for line in self.suppliers if line.entity_id == key))

    def remove_supplier(self) -> None:
        key = selected_id(self.supplier_table)
        self.suppliers = [line for line in self.suppliers if line.entity_id != key]
        self._render_suppliers()

    def set_preferred(self) -> None:
        key = selected_id(self.supplier_table)
        if key:
            for line in self.suppliers:
                line.is_preferred = line.entity_id == key
            self._render_suppliers(key)

    def value(self) -> ToolItem:
        if not self.item_type.currentText():
            raise ValueError("Choose the item type.")
        pack = self._pack_quantity()
        if not self.description.text().strip() and not any(line.supplier_part for line in self.suppliers):
            raise ValueError("Enter a description or supplier part # before saving.")
        values = {}
        for key, field in self.geometry_fields.items():
            if key.endswith("_in"):
                values[key] = length_value(field, _GEOMETRY[key], getattr(self.item, key))
            elif key == "flutes":
                values[key] = optional_int(field.text(), "Flutes")
            else:
                values[key] = field.text()
        return replace(
            self.item, item_type=self.item_type.currentText(), series=self.series.currentText(),
            description=self.description.text(), pack_qty=pack, notes=self.notes.toPlainText(),
            product_link=self.product_link.text(), is_active=not self.discontinued.isChecked(),
            suppliers=deepcopy(self.suppliers), **values,
        )

    def session_draft(self) -> dict:
        return {
            "entity_id": self.item.entity_id, "manufacturer": self.item.manufacturer,
            "manufacturer_part": self.item.manufacturer_part, "fusion_type": self.item.fusion_type,
            "state": {
                "fields": {
                    "item_type": self.item_type.currentText(), "series": self.series.currentText(),
                    "description": self.description.text(), "pack_qty": self.pack_qty.text(),
                    "product_link": self.product_link.text(), "notes": self.notes.toPlainText(),
                    **{key: field.text() for key, field in self.geometry_fields.items()},
                },
                "discontinued": self.discontinued.isChecked(), "suppliers": [asdict(s) for s in self.suppliers],
            },
        }

    def session_restore(self, draft: dict) -> None:
        self.item = self.items.get(draft["entity_id"]) or ToolItem(
            entity_id=draft["entity_id"], manufacturer=draft["manufacturer"],
            manufacturer_part=draft["manufacturer_part"], fusion_type=draft["fusion_type"],
        )
        state = draft["state"]
        fields = state["fields"]
        if self.item_type.findText(fields["item_type"]) < 0:
            self.item_type.addItem(fields["item_type"])
        self.item_type.setCurrentText(fields["item_type"])
        self.series.setEditText(fields["series"])
        self.description.setText(fields["description"])
        self.product_link.setText(fields["product_link"])
        self.pack_qty.setText(fields["pack_qty"])
        self.notes.setPlainText(fields["notes"])
        for key, field in self.geometry_fields.items():
            field.setText(fields[key])
        self.discontinued.setChecked(state["discontinued"])
        self.suppliers = [SupplierPrice(**row) for row in state["suppliers"]]
        self._render_suppliers()
        self.initial = {}
